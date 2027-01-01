"""Volume proposé sur le marché, par jour, loan, tranche de durée et de taux (et
décote / prime sur le marché secondaire), dans l'onglet Google Sheets "marché
robots" (affiché par la web app).

La sonde (monitors/market_probe.py) enregistre (`record`) les prêts qu'elle
voit, sans les critères de la config robot, puis écrit (`record_market`) le
total du jour. Un prêt est compté une seule fois par jour, à son montant
disponible le plus élevé vu ; un prêt encore proposé le lendemain compte aussi
ce jour-là. "Heures vues" : heure (Paris) de chaque passage de la sonde qui a vu
au moins un prêt de la ligne ce jour-là, suivie du montant arrivé depuis le
passage précédent ("09:01 +1 500 €" : prêts nouveaux et hausses des prêts déjà
proposés). Une heure sans montant n'a pas de passage précédent à comparer.
Vient ensuite le montant disponible à ce passage ("09:01 +1 500 € =4 000 €"),
absent si la lecture a échoué en cours de route.
La durée réelle suit entre crochets, en mois et jours ("[5m12]" ou "[5m3-5m27]",
la plus courte et la plus longue) : celle des prêts arrivés ; sans arrivée, celle
des prêts vus, notée tant que la ligne n'en a aucune ce jour-là.

Onglet : B1 = nombre de jours d'historique (réglé depuis la web app). Chaque
plateforme a son bloc de colonnes, pour que les sondes, qui tournent en
parallèle, n'écrasent jamais les lignes des autres."""

import json
import logging
from datetime import date, datetime, timedelta
from math import ceil, floor
from zoneinfo import ZoneInfo

import gspread

from shared.google_sheet import _call_with_retry, get_worksheet_by_name
from shared.robot_config import CONFIG_SHEET_NAME, add_months

log = logging.getLogger(__name__)

MARKET_SHEET_NAME = "marché robots"
# L'ordre donne le bloc de colonnes de chaque plateforme dans l'onglet : ajouter les nouvelles à la fin.
PLATFORMS = ["Afranga", "Income Marketplace", "Lendermarket", "Mintos", "Swaper", "Loanch", "Nectaro", "Peerberry"]
HEADERS = ["Date", "Société", "Marché", "Durée", "Taux %", "Volume €", "Décote / prime %", "Heures vues"]
BLOCK_STRIDE = len(HEADERS)
FIRST_DATA_ROW = 4
DEFAULT_HISTORY_DAYS = 90
UNKNOWN_DURATION = "inconnue"
LOOP_ENTRY_MINUTES = 10
# Tranches d'avant celles d'un mois : leurs lignes sont retirées à la prochaine écriture.
OBSOLETE_TRANCHES = {"0-30 j", "31-60 j", "61-90 j", "3-6 mois", "6-12 mois", "+12 mois"}


def duration_tranche(months: float | None) -> str:
    """Tranche d'un mois : "1-2 mois" = plus d'1 mois, 2 mois au plus (comme les
    durées min / max de la config robot). La web app trie sur le premier nombre."""
    if months is None:
        return UNKNOWN_DURATION
    upper = max(1, ceil(months))
    return f"{upper - 1}-{upper} mois"


def _now() -> datetime:
    return datetime.now(ZoneInfo("Europe/Paris"))


def _today() -> date:
    return _now().date()


def _months_days(months: float | None) -> list | None:
    """[mois, jours] restants : l'inverse de `months_from_days`."""
    if months is None:
        return None
    today, whole = _today(), int(months)
    start, end = add_months(today, whole), add_months(today, whole + 1)
    days = round((months - whole) * (end - start).days)
    return [whole + 1, 0] if days == (end - start).days else [whole, days]


def _keep_largest(offers: dict, offer_id: str, offer: list) -> None:
    """Garde le plus grand montant vu, mais la première tranche, le premier taux
    et la première décote / prime du jour : la ligne déjà écrite dans l'onglet
    n'est jamais réduite, un prêt qui change de ligne y serait compté deux fois."""
    known = offers.setdefault(offer_id, offer)
    if offer[0] > known[0]:
        offers[offer_id] = [offer[0], *known[1:]]


def _time_entry(time: str, amount: float | None, terms: list | None = None, available: float | None = None) -> str:
    """Un passage de "Heures vues". `terms` : durées [mois, jours] la plus courte
    et la plus longue."""
    entry = time if amount is None else f"{time} +{amount:,.0f} €".replace(",", " ")
    if available is not None:
        entry += f" ={available:,.0f} €".replace(",", " ")
    if not terms:
        return entry
    low, high = (f"{months}m{days}" for months, days in terms)
    return f"{entry} [{low}]" if low == high else f"{entry} [{low}-{high}]"


def _grouped_entry(times: dict, time: str) -> str:
    """Heure sous laquelle noter une arrivée vue en boucle : la dernière notée si elle a moins de
    LOOP_ENTRY_MINUTES, pour qu'une boucle ne remplisse pas la cellule "Heures vues"."""
    def minutes(value: str) -> int:
        return int(value[:2]) * 60 + int(value[3:])

    last = max(times, default=None)
    return last if last and minutes(time) - minutes(last) < LOOP_ENTRY_MINUTES else time


class MarketLog:
    def __init__(self):
        self._seen: dict = {}

    def record(self, market: str, loan: str, offer_id, rate, months, amount, premium=None) -> None:
        """Un prêt proposé sur le marché `market` ("primaire" / "secondaire"),
        à `months` mois de son échéance. `premium` : décote (négative) ou prime
        en %, sur le marché secondaire."""
        if offer_id is None or not amount or amount <= 0:
            return
        offers = self._seen.setdefault(f"{market}|{loan}", {})
        _keep_largest(offers, str(offer_id), [
            amount, duration_tranche(months), "" if rate is None else floor(rate + 1e-9),
            "" if premium is None else round(premium, 1) + 0.0,  # + 0.0 : pas de "-0.0"
            _months_days(months),
        ])

    def day_rows(self, state: dict, now: datetime, watched=(), complete: bool = True, repeat: bool = False,
                 unread=(), steady=()) -> list:
        """Fusionne les prêts enregistrés, vus à `now`, dans `state` (conservé
        d'un run à l'autre, remis à zéro chaque jour sauf les montants du run
        précédent) et retourne les lignes du jour. `watched` : les (marché,
        société) lus, même sans prêt ; `complete` : False si la lecture a échoué ;
        `repeat` : passage d'une boucle après le premier, noté dans "Heures
        vues" seulement pour ce qui est arrivé ; `unread` : marchés pas lus à ce
        passage, dont les montants précédents sont gardés ; `steady` : marchés
        lus à leur fréquence pendant la boucle, notés à chaque lecture."""
        today, time = now.date().isoformat(), now.strftime("%H:%M")
        previous = state.get("previous", {})
        if state.get("date") != today or state.get("tranches") != "mois":
            state.clear()
            state.update(date=today, tranches="mois", offers={}, written=None)
        for key, offers in self._seen.items():
            day = state["offers"].setdefault(key, {})
            for offer_id, offer in offers.items():
                _keep_largest(day, offer_id, offer)

        totals: dict = {}
        added: dict = {}  # lignes vues à ce run : montant arrivé depuis le précédent, None sans précédent
        seen_terms: dict = {}  # durées réelles des prêts vus à ce run
        new_terms: dict = {}  # et de ceux qui viennent d'arriver
        present: dict = {}  # montant disponible à ce run
        for key, offers in state["offers"].items():
            market, loan = key.split("|", 1)
            before = previous.get(key)
            # Les prêts relevés avant l'ajout de la décote / prime n'en ont pas.
            for offer_id, (amount, tranche, rate, *premium) in offers.items():
                row_key = (loan, market, tranche, rate, premium[0] if premium else "")
                totals[row_key] = totals.get(row_key, 0.0) + amount
                offer = self._seen.get(key, {}).get(offer_id)
                if offer is None:
                    continue
                present[row_key] = present.get(row_key, 0.0) + offer[0]
                term = offer[4]
                if term is not None:
                    seen_terms.setdefault(row_key, []).append(term)
                if before is None:
                    added[row_key] = None
                else:
                    arrived = max(0.0, offer[0] - before.get(offer_id, 0.0))
                    added[row_key] = added.get(row_key, 0.0) + arrived
                    if arrived and term is not None:
                        new_terms.setdefault(row_key, []).append(term)

        current = {key: {offer_id: offer[0] for offer_id, offer in offers.items()} for key, offers in self._seen.items()}
        if complete:
            keys = {*current, *(f"{market}|{loan}" for market, loan in watched)}
            previous = {
                **{key: amounts for key, amounts in previous.items() if key.split("|", 1)[0] in unread},
                **{key: current.get(key, {}) for key in keys},
            }
        else:
            # Lecture partielle : les prêts non relus ne doivent pas passer pour nouveaux au run suivant.
            for key in previous:
                previous[key].update(current.get(key, {}))
        state["previous"] = previous
        self._seen = {}

        seen = state.setdefault("seen", {})
        durations = state.setdefault("durations", {})
        available = state.setdefault("available", {})
        rows = []
        for row_key, volume in sorted(totals.items(), key=lambda item: str(item[0])):
            times = seen.setdefault(json.dumps(row_key), {})
            terms = durations.setdefault(json.dumps(row_key), {})
            stocks = available.setdefault(json.dumps(row_key), {})
            looped = repeat and row_key[1] not in steady
            if row_key in added and (added[row_key] or not looped):
                entry = _grouped_entry(times, time) if looped else time
                if complete:
                    stocks[entry] = present[row_key]
                amount = added[row_key]
                times[entry] = times.get(entry) if amount is None else (times.get(entry) or 0.0) + amount
                noted = new_terms.get(row_key) or ([] if terms else seen_terms.get(row_key, []))
                if noted:
                    noted = [*terms.get(entry, []), *noted]
                    terms[entry] = [min(noted), max(noted)]
            loan, market, tranche, rate, premium = row_key
            hours = ", ".join(
                _time_entry(t, amount, terms.get(t), stocks.get(t)) for t, amount in sorted(times.items()))
            rows.append([today, loan, market, tranche, rate, round(volume, 2), premium, hours])
        return rows


market_log = MarketLog()


def _worksheet():
    try:
        return get_worksheet_by_name(MARKET_SHEET_NAME)
    except gspread.exceptions.WorksheetNotFound:
        pass
    spreadsheet = get_worksheet_by_name(CONFIG_SHEET_NAME).spreadsheet
    columns = len(PLATFORMS) * BLOCK_STRIDE
    try:
        worksheet = _call_with_retry(spreadsheet.add_worksheet, title=MARKET_SHEET_NAME, rows=1000, cols=columns)
    except gspread.exceptions.APIError:
        return get_worksheet_by_name(MARKET_SHEET_NAME)  # créé entre-temps par une autre sonde
    platform_row, header_row = [""] * columns, [""] * columns
    for index, platform in enumerate(PLATFORMS):
        start = index * BLOCK_STRIDE
        platform_row[start] = platform
        header_row[start:start + len(HEADERS)] = HEADERS
    values = [["Historique (jours)", DEFAULT_HISTORY_DAYS], platform_row, header_row]
    _call_with_retry(worksheet.update, range_name="A1", values=values, value_input_option="RAW")
    _call_with_retry(worksheet.freeze, rows=FIRST_DATA_ROW - 1)
    _call_with_retry(worksheet.format, "1:3", {"textFormat": {"bold": True}})
    formats = []
    for header, cell_format in (
        ("Volume €", {"numberFormat": {"type": "NUMBER", "pattern": "#,##0.00 €"}}),
        ("Décote / prime %", {"numberFormat": {"type": "NUMBER", "pattern": "+0.0;-0.0;0.0"}}),
        ("Heures vues", {"wrapStrategy": "CLIP"}),
    ):
        for index in range(len(PLATFORMS)):
            column = gspread.utils.rowcol_to_a1(1, index * BLOCK_STRIDE + HEADERS.index(header) + 1).rstrip("1")
            formats.append({"range": f"{column}{FIRST_DATA_ROW}:{column}", "format": cell_format})
    _call_with_retry(worksheet.batch_format, formats)
    return worksheet


def merge_history(existing: list, rows: list, history_days: int, today: date) -> list:
    """Lignes du bloc après ajout de celles du jour : garde le plus grand volume
    et toutes les heures d'une même ligne (l'état du run peut avoir été perdu),
    retire les jours plus anciens que l'historique ; jour le plus récent
    d'abord."""
    merged = {}
    for row in [*existing, *rows]:
        row = [*row, *[""] * (len(HEADERS) - len(row))]
        if not row[0] or row[3] in OBSOLETE_TRANCHES:
            continue
        key = (*row[:5], row[6])
        volume, times = merged.get(key, (0.0, {}))
        for entry in filter(None, str(row[7]).split(", ")):
            # Une heure sans montant (état perdu) n'efface pas le montant déjà écrit.
            known = times.get(entry[:5])
            if known is None or "+" in entry or ("+" not in known and ("[" in entry or "=" in entry)):
                times[entry[:5]] = entry
        merged[key] = (max(volume, float(row[5] or 0)), times)
    cutoff = (today - timedelta(days=history_days - 1)).isoformat()
    kept = [
        [*key[:5], volume, key[5], ", ".join(times[time] for time in sorted(times))]
        for key, (volume, times) in merged.items() if key[0] >= cutoff
    ]
    kept.sort(key=lambda row: str([*row[1:5], row[6]]))
    kept.sort(key=lambda row: row[0], reverse=True)
    return kept


def _write(platform: str, rows: list) -> None:
    worksheet = _worksheet()
    start = PLATFORMS.index(platform) * BLOCK_STRIDE + 1
    first = gspread.utils.rowcol_to_a1(FIRST_DATA_ROW, start)
    last_column = gspread.utils.rowcol_to_a1(1, start + len(HEADERS) - 1).rstrip("1")
    history, existing = _call_with_retry(
        worksheet.batch_get, ["B1", f"{first}:{last_column}"], value_render_option="UNFORMATTED_VALUE",
    )
    try:
        history_days = max(1, int(history[0][0]))
    except (IndexError, TypeError, ValueError):
        history_days = DEFAULT_HISTORY_DAYS
    block = merge_history(list(existing), rows, history_days, _today())
    block += [[""] * len(HEADERS)] * (len(existing) - len(block))
    if not block:
        return
    last_row = FIRST_DATA_ROW + len(block) - 1
    if last_row > worksheet.row_count:
        _call_with_retry(worksheet.add_rows, last_row - worksheet.row_count + 500)
    _call_with_retry(
        worksheet.update, range_name=f"{first}:{last_column}{last_row}", values=block, value_input_option="RAW",
    )


def record_market(platform: str, state: dict, probe, watched=(), repeat: bool = False, write: bool = True,
                  unread=(), steady=()) -> bool:
    """Sonde le marché (`probe()`, qui retourne False s'il n'a pas pu être lu)
    puis écrit les volumes du jour si quelque chose a changé, même après une
    lecture interrompue par une erreur. `watched`, `repeat`, `unread`, `steady` :
    voir `MarketLog.day_rows`. `write` : False = écriture laissée à un passage
    suivant ou à `flush_market`. Retourne False si le marché n'a pas pu être lu."""
    seen_at = _now()
    if state.get("date") != seen_at.date().isoformat():
        flush_market(platform, state)  # une boucle qui passe minuit : les lignes de la veille d'abord
    complete = False
    try:
        complete = probe() is not False
    finally:
        state["pending"] = market_log.day_rows(state, seen_at, watched, complete, repeat, unread, steady)
        if write:
            flush_market(platform, state)
    return complete


def flush_market(platform: str, state: dict) -> None:
    """Écrit les lignes du jour pas encore écrites."""
    rows = state.get("pending")
    if rows and rows != state.get("written"):
        _write(platform, rows)
        state["written"] = rows
