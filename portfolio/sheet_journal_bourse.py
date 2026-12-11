"""Add the Trade Republic trades (PEA and CTO) missing from the 'Journal bourse' tab of the Google Sheet.

Reads the last TR_LOOKBACK_DAYS days (default 120, or --days) of Trade Republic transactions and appends only
the trades that the journal does not already contain. Nothing is stored locally; each run asks you to confirm
the login in the Trade Republic app. A trade older than the window is never looked at.

Only the input columns A:G (Date, Type, Enveloppe, Actif, Quantité, Prix unitaire, Frais) are written:
the formulas of H:O are pre-filled on the whole height of the sheet. Their running cost / PRU look at
the rows above, so rows are kept in chronological order (purchases before sales on the same day) and a
missing past trade is inserted at its place, shifting the rows below.

Executions of the same day, side, envelope and asset are merged into one row (weighted average price,
fees added up), like the existing rows. A trade is considered already present when the journal has a
row of the same type, envelope and asset, with the same quantity and either a date within
DATE_TOLERANCE_DAYS or the same price within MATCH_WINDOW_DAYS (the journal dates monthly purchases on the
1st, Trade Republic executes them mid-month). The same price with another quantity is only reported.

ISIN -> journal asset name: kept in the 'ISIN bourse' tab of the Sheet (created on first run; columns
ISIN, Actif, Nom Trade Republic, Origine). The journal uses its own names ("S&P 500"), so a new ISIN is
resolved in this order:
  1. its trades match existing journal rows (same type and envelope, same price, date within
     MATCH_WINDOW_DAYS) of one asset -> that asset ("déduit du journal");
  2. all its trades are after the last journal row -> a genuinely new investment, created under the
     Trade Republic name ("nouvel actif");
  3. otherwise (old trades that match nothing) it could duplicate history under another name: the ISIN is
     added to the tab with an empty Actif, nothing is written for it, and the exit code is 1 until the
     Actif is filled in the tab.
You can rename an Actif in the tab for future rows; rows already written keep their name.

Usage:
  python -m portfolio.sheet_journal_bourse --dry-run   # show what would be written
  python -m portfolio.sheet_journal_bourse             # write the missing rows
  python -m portfolio.sheet_journal_bourse --days 800  # look further back (first import)

Everything is logged to the console and to portfolio_logs/sync.log (warnings for anything
skipped or unexpected, errors for what stops the run, traceback of crashes, summary line at the end).
The exit code is 0 only when no error was logged.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from portfolio.run_log import run_logged

log = logging.getLogger(__name__)

SHEET_NAME = "Journal bourse"
TIMEZONE = ZoneInfo("Europe/Paris")
EXCEL_EPOCH = date(1899, 12, 30)
INPUT_COLS = 7  # A:G
FORMULA_LAST_ROW = 300  # the 'Portefeuille actuel' SUMIFS stop at this row
DATE_TOLERANCE_DAYS = 3
MATCH_WINDOW_DAYS = 20  # the journal dates monthly purchases on the 1st, Trade Republic executes them mid-month
PRICE_TOLERANCE = 1e-3
AMOUNT_TOLERANCE = 0.011  # event amounts are rounded to the cent
BUY, SELL = "Achat", "Vente"

MAPPING_SHEET = "ISIN bourse"
MAPPING_HEADER = ["ISIN", "Actif", "Nom Trade Republic", "Origine"]
LOG_DIR = Path(__file__).resolve().parents[1] / "portfolio_logs"

SAVEBACK_EVENT = "SAVEBACK_AGGREGATE"  # bought in the CTO, with no cash account on the event
TRADE_EVENT_TYPES = ("TRADING_TRADE_EXECUTED", "TRADING_SAVINGSPLAN_EXECUTED", SAVEBACK_EVENT)
ISIN_IN_ICON = re.compile(r"logos/([A-Z]{2}[A-Z0-9]{9}[0-9])/")
FAILED_PLAN_EVENT = "TRADING_SAVINGSPLAN_EXECUTION_FAILED"
# Events about securities that the journal does not record; any other event of this kind is reported.
INVESTMENT_WORDS = ("TRADING", "SAVINGSPLAN", "SAVEBACK", "ORDER", "DIVIDEND", "SECURIT", "STOCK", "CORPORATE", "SPLIT")


@dataclass
class Trade:
    day: date
    side: str
    envelope: str
    isin: str
    title: str
    shares: float
    price: float
    fees: float
    gross: float | None = None  # exact cash amount of the execution, fees excluded

    @property
    def unit_price(self) -> float:
        return self.gross / self.shares if self.gross is not None and self.shares else self.price


@dataclass
class Decision:
    isin: str
    title: str
    actif: str  # "" when it has to be filled in by hand
    origin: str


@dataclass
class Row:
    day: date
    side: str
    envelope: str
    asset: str
    shares: float
    price: float
    fees: float

    @property
    def serial(self) -> int:
        return (self.day - EXCEL_EPOCH).days

    def cells(self) -> list:
        return [self.serial, self.side, self.envelope, self.asset, self.shares, self.price, self.fees or ""]


def _number(text: str) -> float:
    return float(re.sub(r"[^\d,.\-]", "", text.replace("\xa0", "")).replace(",", "."))


def paris_day(timestamp: str) -> date:
    text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", timestamp.replace("Z", "+00:00"))
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(TIMEZONE).date()


def _summary_rows(detail: dict | None) -> dict:
    """{row title: text} of the 'Synthèse' section, or of the first section that has a 'Transaction' row."""
    sections = [s for s in (detail or {}).get("sections", []) if isinstance(s.get("data"), list)]
    rows = [
        {d["title"]: (d.get("detail") or {}).get("text") for d in s["data"] if isinstance(d, dict) and "title" in d}
        for s in sections
    ]
    named = next((r for s, r in zip(sections, rows) if s.get("title") == "Synthèse"), None)
    return named or next((r for r in rows if "Transaction" in r), {})


def parse_trades(ledger: dict) -> tuple[list[Trade], list[str]]:
    """Executed trades of the ledger, and a note for each one that could not be read."""
    trades, notes = [], []
    for entry in ledger.values():
        item = entry["item"]
        if item.get("eventType") not in TRADE_EVENT_TYPES:
            continue
        label = f"{item.get('title')} {str(item.get('timestamp', ''))[:10]}"
        match = ISIN_IN_ICON.search(str(item.get("icon")))
        info = _summary_rows(entry.get("detail"))
        envelope = "CTO" if item.get("eventType") == SAVEBACK_EVENT else entry.get("account")
        if not match or not envelope or "Transaction" not in info:
            notes.append(
                f"Transaction ignorée (ISIN, détail ou compte manquant ; lignes du détail : {sorted(info)}) : {label}"
            )
            continue
        try:
            shares_text, price_text = re.split(r"\s[×x]\s", info["Transaction"].strip(), maxsplit=1)
            fees = 0.0 if info.get("Frais") in (None, "Gratuit") else _number(info["Frais"])
            trade = Trade(
                day=paris_day(item["timestamp"]),
                side=SELL if "vente" in str(item.get("subtitle", "")).lower() else BUY,
                envelope=envelope,
                isin=match.group(1),
                title=str(item.get("title") or match.group(1)),
                shares=_number(shares_text),
                price=_number(price_text),
                fees=fees,
            )
            value = (item.get("amount") or {}).get("value")
            if isinstance(value, (int, float)) and value:
                # A purchase empties the cash by the amount plus fees, a sale credits it net of fees.
                trade.gross = abs(value) - fees if trade.side == BUY else abs(value) + fees
                if abs(trade.gross - trade.shares * trade.price) > AMOUNT_TOLERANCE + PRICE_TOLERANCE * trade.gross:
                    notes.append(
                        f"Montant de l'événement ({trade.gross:.2f}) différent de quantité x prix du détail "
                        f"({trade.shares * trade.price:.2f}) : {label}"
                    )
            trades.append(trade)
        except (KeyError, ValueError, AttributeError):
            notes.append(f"Transaction ignorée (format inattendu) : {label}")
    return trades, notes


def unhandled_events(ledger: dict) -> list[str]:
    """Notes about investment events that are not turned into journal rows (failed plans, unknown event types)."""
    notes, unknown = [], Counter()
    for entry in ledger.values():
        item = entry["item"]
        kind = str(item.get("eventType") or "")
        label = f"{item.get('title')} {str(item.get('timestamp', ''))[:10]}"
        if kind == FAILED_PLAN_EVENT:
            notes.append(f"Plan d'épargne non exécuté par Trade Republic (aucune ligne à ajouter) : {label}")
        elif kind not in TRADE_EVENT_TYPES and any(word in kind for word in INVESTMENT_WORDS) \
                and kind != "PEA_SAVINGS_PLAN_PAY_IN":
            unknown[kind] += 1
    notes += [
        f"Type d'événement non géré ({count} fois) : {kind} - vérifier s'il faut l'ajouter au journal"
        for kind, count in unknown.items()
    ]
    return notes


def group_trades(trades: list[Trade], assets: dict) -> tuple[list[Row], dict]:
    """One Row per (day, side, envelope, asset); unknown ISINs are returned as {isin: title}."""
    groups: dict = defaultdict(lambda: [0.0, 0.0, 0.0])
    unknown: dict = {}
    for trade in trades:
        asset = assets.get(trade.isin)
        if asset is None:
            unknown[trade.isin] = trade.title
            continue
        bucket = groups[(trade.day, trade.side, trade.envelope, asset)]
        bucket[0] += trade.shares
        bucket[1] += trade.shares * trade.unit_price
        bucket[2] += trade.fees
    rows = [
        Row(day, side, envelope, asset, round(shares, 6), round(amount / shares, 6), round(fees, 2))
        for (day, side, envelope, asset), (shares, amount, fees) in groups.items()
        if shares > 0
    ]
    return sorted(rows, key=sort_key), unknown


def sort_key(row: Row) -> tuple:
    return (row.day, 0 if row.side == BUY else 1)


def parse_sheet_date(value) -> date | None:
    if isinstance(value, (int, float)):
        return date.fromordinal(EXCEL_EPOCH.toordinal() + int(value))
    try:
        return datetime.strptime(str(value).strip(), "%d/%m/%Y").date()
    except ValueError:
        return None


def parse_journal(values: list[list]) -> list[Row]:
    """Rows of A:G (UNFORMATTED_VALUE) that hold an operation."""
    rows = []
    for raw in values:
        cells = list(raw) + [""] * (INPUT_COLS - len(raw))
        day = parse_sheet_date(cells[0])
        if day is None or cells[1] not in (BUY, SELL):
            continue
        try:
            rows.append(
                Row(day, cells[1], str(cells[2]), str(cells[3]), float(cells[4] or 0), float(cells[5] or 0),
                    float(cells[6] or 0))
            )
        except (TypeError, ValueError):
            continue
    return rows


def layout_problem(values: list[list], journal: list[Row]) -> str | None:
    """Writing rewrites the rows below an insertion: refuse if a row is blank or unreadable in the middle."""
    filled = [index for index, raw in enumerate(values) if any(str(cell).strip() for cell in raw)]
    if filled != list(range(len(journal))):
        return (
            "Le journal contient une ligne vide ou illisible parmi les opérations "
            f"(lignes remplies : {len(filled)}, lignes lues : {len(journal)}) : rien n'est écrit."
        )
    return None


def _same_quantity(left: float, right: float) -> bool:
    return abs(left - right) <= max(1e-5, 1e-4 * abs(right))


def _same_price(left: float, right: float, shares: float) -> bool:
    # A price derived from an amount rounded to the cent is off by up to half a cent per share.
    return abs(left - right) <= max(PRICE_TOLERANCE * abs(right), 0.006 / max(shares, 1e-9))


def _journal_days(journal: list[Row]) -> dict:
    """{(side, envelope, asset): {day: [shares, amount]}} - rows of the same day are added up."""
    days: dict = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))
    for row in journal:
        bucket = days[(row.side, row.envelope, row.asset)][row.day]
        bucket[0] += row.shares
        bucket[1] += row.shares * row.price
    return days


def find_missing(wanted: list[Row], journal: list[Row]) -> tuple[list[Row], list[str]]:
    """Rows of `wanted` absent from the journal, plus warnings for look-alikes that were left alone.

    The journal may date a purchase at the start of the month while Trade Republic executes it mid-month:
    the same price within MATCH_WINDOW_DAYS identifies the execution. With the same quantity it is a match;
    with another quantity it is only reported, never added.
    """
    available = _journal_days(journal)
    undecided, warnings = [], []
    for row in wanted:
        days = available[(row.side, row.envelope, row.asset)]
        candidates = sorted(
            (abs((day - row.day).days), day, shares, amount / shares)
            for day, (shares, amount) in days.items()
            if shares and abs((day - row.day).days) <= MATCH_WINDOW_DAYS
        )
        exact = next(
            (c for c in candidates
             if _same_quantity(c[2], row.shares)
             and (c[0] <= DATE_TOLERANCE_DAYS or _same_price(c[3], row.price, row.shares))),
            None,
        )
        if exact:
            del days[exact[1]]
            continue
        similar = next(
            (c for c in candidates if _same_price(c[3], row.price, row.shares) or c[0] <= DATE_TOLERANCE_DAYS), None
        )
        if similar:
            del days[similar[1]]
            warnings.append(_look_alike(row, similar, "à vérifier à la main"))
            continue
        undecided.append(row)

    # Second pass, once the sure matches have taken their rows: the same quantity in the window with another
    # price is more likely a typo in the journal than a new trade.
    missing = []
    for row in undecided:
        days = available[(row.side, row.envelope, row.asset)]
        typo = next(
            (
                (abs((day - row.day).days), day, shares, amount / shares)
                for day, (shares, amount) in sorted(days.items())
                if shares and abs((day - row.day).days) <= MATCH_WINDOW_DAYS and _same_quantity(shares, row.shares)
            ),
            None,
        )
        if typo:
            del days[typo[1]]
            warnings.append(_look_alike(row, typo, "prix différent, faute de frappe ?"))
        else:
            missing.append(row)
    return missing, warnings


def _look_alike(row: Row, found: tuple, reason: str) -> str:
    return (
        f"{row.day:%d/%m/%Y} {row.side} {row.envelope} {row.asset} {row.shares:g} part(s) à {row.price:g} : "
        f"le journal a {found[2]:g} part(s) à {found[3]:g} le {found[1]:%d/%m/%Y} : non ajouté ({reason})."
    )


def drop_unbacked_sales(journal: list[Row], missing: list[Row]) -> tuple[list[Row], list[str]]:
    """A sale larger than the position held in that envelope would break the PRU: report it, do not add it."""
    held: dict = defaultdict(float)
    new_rows = {id(row) for row in missing}
    kept, warnings = [], []
    for row in sorted(journal + missing, key=sort_key):
        key = (row.envelope, row.asset)
        is_new = id(row) in new_rows
        if row.side == BUY:
            held[key] += row.shares
        elif is_new and row.shares > held[key] + 1e-6:
            warnings.append(
                f"{row.day:%d/%m/%Y} Vente {row.envelope} {row.asset} {row.shares:g} part(s) : le journal n'a que "
                f"{held[key]:g} part(s) dans cette enveloppe : non ajoutée, à vérifier à la main."
            )
            continue
        else:
            held[key] -= row.shares
        if is_new:
            kept.append(row)
    return kept, warnings


def merge_rows(journal: list[Row], missing: list[Row]) -> list[Row]:
    return sorted(journal + missing, key=sort_key)


def changed_from(old: list[Row], new: list[Row]) -> int:
    """Index of the first row that differs, i.e. where writing has to start."""
    for index, (before, after) in enumerate(zip(old, new)):
        if before is not after:
            return index
    return len(old)


def resolve_new_isins(trades: list[Trade], mapping: dict, journal: list[Row]) -> list[Decision]:
    """Decide the journal asset of each ISIN that is not in the mapping yet (see the module docstring)."""
    known = set(mapping)
    by_isin: dict = defaultdict(list)
    for trade in trades:
        if trade.isin not in known:
            by_isin[trade.isin].append(trade)

    last_day = max((row.day for row in journal), default=None)
    decisions = []
    for isin, isin_trades in by_isin.items():
        title = isin_trades[0].title
        daily: dict = defaultdict(lambda: [0.0, 0.0])
        for trade in isin_trades:
            bucket = daily[(trade.day, trade.side, trade.envelope)]
            bucket[0] += trade.shares
            bucket[1] += trade.shares * trade.price
        votes: dict = defaultdict(int)
        for (day, side, envelope), (shares, amount) in daily.items():
            names = {
                row.asset
                for row in journal
                if row.side == side and row.envelope == envelope
                and abs((row.day - day).days) <= MATCH_WINDOW_DAYS and _same_price(row.price, amount / shares, shares)
            }
            for name in names:
                votes[name] += 1
        ranking = sorted(votes.items(), key=lambda item: -item[1])
        if ranking and (len(ranking) == 1 or ranking[0][1] > ranking[1][1]):
            decisions.append(Decision(isin, title, ranking[0][0], "déduit du journal"))
        elif not votes and (last_day is None or all(day > last_day for day, _, _ in daily)):
            decisions.append(Decision(isin, title, title, "nouvel actif"))
        else:
            decisions.append(Decision(isin, title, "", "à renseigner"))
    return decisions


def load_mapping(spreadsheet_tab) -> dict:
    """{ISIN: Actif} from the mapping tab; an ISIN with an empty Actif is kept (value "")."""
    if spreadsheet_tab is None:
        return {}
    from shared.google_sheet import _call_with_retry

    rows = _call_with_retry(spreadsheet_tab.get_all_values)
    return {r[0].strip(): (r[1].strip() if len(r) > 1 else "") for r in rows[1:] if r and r[0].strip()}


def find_mapping_tab():
    import gspread

    from shared.google_sheet import get_worksheet_by_name

    try:
        return get_worksheet_by_name(MAPPING_SHEET)
    except gspread.exceptions.WorksheetNotFound:
        return None


def save_decisions(tab, decisions: list[Decision]):
    """Append the new ISINs to the mapping tab, creating it when needed; returns the tab."""
    from shared.google_sheet import _call_with_retry, get_worksheet_by_name

    if tab is None:
        spreadsheet = get_worksheet_by_name(SHEET_NAME).spreadsheet
        tab = _call_with_retry(spreadsheet.add_worksheet, title=MAPPING_SHEET, rows=100, cols=len(MAPPING_HEADER))
        _call_with_retry(tab.update, "A1", [MAPPING_HEADER])
        _call_with_retry(tab.freeze, rows=1)
    _call_with_retry(
        tab.append_rows, [[d.isin, d.actif, d.title, d.origin] for d in decisions], value_input_option="RAW"
    )
    return tab


def run(args: argparse.Namespace) -> int:
    from portfolio.trade_republic_fetch import fetch_recent

    ledger = fetch_recent(args.days)
    trades, notes = parse_trades(ledger)
    notes += unhandled_events(ledger)
    log.info("%d exécution(s) d'ordre lue(s) sur %d événement(s).", len(trades), len(ledger))

    from shared.google_sheet import _call_with_retry, get_worksheet_by_name

    worksheet = get_worksheet_by_name(SHEET_NAME)
    values = _call_with_retry(worksheet.get, f"A2:G{worksheet.row_count}", value_render_option="UNFORMATTED_VALUE")
    journal = parse_journal(values)
    problem = layout_problem(values, journal)
    if problem:
        log.error("%s", problem)
        return 1

    tab = find_mapping_tab()
    mapping = load_mapping(tab)
    decisions = resolve_new_isins(trades, mapping, journal)
    for decision in decisions:
        target = decision.actif or f"(à renseigner dans l'onglet {MAPPING_SHEET})"
        level = logging.INFO if decision.actif else logging.WARNING
        log.log(level, "Nouvel ISIN %s (%s) -> %s [%s]", decision.isin, decision.title, target, decision.origin)
        mapping[decision.isin] = decision.actif
    if decisions and not args.dry_run:
        tab = save_decisions(tab, decisions)
        log.info("%d ISIN ajouté(s) à l'onglet '%s'.", len(decisions), MAPPING_SHEET)
    for decision in decisions:
        if decision.origin == "nouvel actif":
            log.warning(
                "« %s » est un nouvel actif : l'ajouter à la liste déroulante de la colonne D "
                "et au bloc « Portefeuille actuel » du journal.", decision.actif,
            )

    wanted, unknown = group_trades(trades, {isin: actif for isin, actif in mapping.items() if actif})
    missing, warnings = find_missing(wanted, journal)
    missing, unbacked = drop_unbacked_sales(journal, missing)
    warnings += unbacked
    merged = merge_rows(journal, missing)

    for note in notes + warnings:
        log.warning("%s", note)
    log.info(
        "%d exécution(s) Trade Republic, %d ligne(s) attendue(s), %d déjà présente(s), %d à ajouter.",
        len(trades), len(wanted), len(wanted) - len(missing) - len(warnings), len(missing),
    )
    for row in missing:
        log.info(
            "  + %s %s %s %s %g x %g (frais %g)",
            f"{row.day:%d/%m/%Y}", row.side, row.envelope, row.asset, row.shares, row.price, row.fees,
        )

    if missing:
        last_row = 1 + len(merged)
        if last_row > worksheet.row_count:
            log.error("Le journal dépasse les %d lignes de l'onglet : rien n'est écrit.", worksheet.row_count)
            return 1
        if last_row > FORMULA_LAST_ROW:
            log.warning("Au-delà de la ligne %d, le bloc « Portefeuille actuel » n'additionne plus.", FORMULA_LAST_ROW)
        first = changed_from(journal, merged)
        if args.dry_run:
            log.info("Simulation : %d ligne(s) seraient écrites à partir de la ligne %d.", len(merged) - first, 2 + first)
        else:
            # Rows hold only A:G; the formulas on the right are already there and are not touched.
            _call_with_retry(
                worksheet.batch_update,
                [{"range": f"A{2 + first}:G{1 + len(merged)}", "values": [r.cells() for r in merged[first:]]}],
                value_input_option="USER_ENTERED",
            )
            log.info("%d ligne(s) ajoutée(s) dans '%s' (à partir de la ligne %d).", len(missing), SHEET_NAME, 2 + first)

    for isin, title in unknown.items():
        log.error(
            "ISIN %s (%s) sans actif : à renseigner dans l'onglet '%s' (colonne B), puis relancer. "
            "Ses opérations ne sont pas ajoutées.", isin, title, MAPPING_SHEET,
        )
    return 1 if unknown else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Ajoute à « Journal bourse » les opérations Trade Republic absentes.")
    parser.add_argument("--dry-run", action="store_true", help="Affiche sans écrire dans le Sheet.")
    parser.add_argument("--days", type=int, help="Nombre de jours relus chez Trade Republic (TR_LOOKBACK_DAYS, 120 par défaut).")
    args = parser.parse_args()
    title = "Synchro Trade Republic -> Journal bourse" + (" (simulation)" if args.dry_run else "")
    return run_logged(LOG_DIR, title, lambda: run(args))


if __name__ == "__main__":
    sys.exit(main())
