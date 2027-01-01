"""Synchronise OKX (bonus Earn, intérêts de staking, échanges, retraits) dans l'onglet Google Sheet
"Journal crypto".

Opérations importées (clé API OKX en lecture seule) :
- Bonus : crédits "Received" (type 48) du compte de financement, p. ex. le bonus dépôt de 8 % versé
  en USDC toutes les deux semaines -> ligne "Bonus" ;
- Intérêts : gains du Liquid Staking, quel que soit l'actif (BETH compté comme de l'ETH, OKSOL comme du SOL...),
  agrégés par mois civil terminé
  -> ligne "Intérêt" datée du dernier jour du mois ; intérêts Simple Earn d'une position soldée
  (rachats - souscriptions) -> ligne "Intérêt" datée du rachat ;
- Échanges : ordres spot (regroupés par ordre) et conversions "Convert" ; EUR -> crypto = "Achat €",
  crypto -> EUR = "Vente €", crypto <-> crypto (USDC, BTC, ETH...) = "Swap", dans les deux sens.
  BETH <-> ETH est le même actif pour le journal : aucune ligne (le rachat du Earn est neutre) ;
- Retraits de crypto : ligne "Ajustement" (quantité retirée + frais réseau) pour garder la feuille
  alignée sur le solde OKX. Dépôts et virements en euros ne sont pas des opérations du journal.
- Dashboard : la ligne "OKX en-cours" du tableau "ALL" du "Dashboard <année en cours>" reçoit le solde
  en euros restant chez OKX (les achats de crypto en sortent, ils sont comptés par "Cryptomonaie").
  Si la feuille de l'année n'existe pas encore, rien n'est écrit.

Les actifs suivis sont ceux qui ont des colonnes "Qté <actif>" dans la feuille. Une opération sur un actif
sans colonnes n'est pas écrite (elle fausserait les quantités) : elle est listée dans le journal et le script
se termine en erreur, une fois les autres opérations écrites.

Chaque ligne est insérée à la bonne place chronologique, comme l'écran "Journaux" de la web app
(JournalForm.js) : seules les colonnes de saisie A:J sont décalées, les formules des colonnes de
droite sont pré-remplies sur toute la hauteur de la feuille. La valeur en € est la quantité
multipliée par le cours OKX de la paire <actif>-EUR à la minute de l'opération (clôture de la bougie
d'une minute ; swaps, intérêts Earn, et chaque crédit de staking), avec repli sur la clôture
quotidienne si aucune bougie récente n'existe. Exception : un bonus reprend la valeur du premier bonus
du journal de même actif et même quantité (OKX affiche toujours la même valeur en € pour un bonus de dépôt).

Idempotent : chaque ligne créée porte un marqueur "[OKX:...]" dans le commentaire ; les lignes
saisies à la main sont reconnues par (date, type, actif reçu, quantité reçue).

Email (shared.notifier.send_okx_sync_email) : en cas d'échec, de mouvement OKX non reconnu (signalé une seule fois,
mémorisé dans okx_unknown_bills_state.json), d'opération non importée, de ligne de dashboard introuvable, de cours
manquant, ou quand un nouvel actif est créé dans la feuille. Rien n'est envoyé en DRY_RUN.

Lancement : python -m scripts.sync_okx_journal
Variables : OKX_API_KEY, OKX_SECRET_KEY, OKX_PASSPHRASE (+ OKX_BASE_URL), GOOGLE_SHEET_ID,
GOOGLE_CREDENTIALS, SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, EMAIL_FROM, EMAIL_TO ;
LOOKBACK_DAYS (défaut 120) ; DRY_RUN=1 pour ne rien écrire ; TEST_EMAIL=1 pour envoyer seulement un email de test.
"""
import logging
import os
import re
import sys
import traceback
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from gspread.utils import rowcol_to_a1

from scripts.journal_crypto_assets import ensure_asset
from shared.google_sheet import (SPREADSHEET_ID, _call_with_retry, find_cell_by_value, get_latest_dashboard_worksheet,
                                 get_worksheet_by_name)
from shared.notifier import send_okx_sync_email
from shared.okx import OkxClient, OkxError
from shared.state import load_state, save_state

log = logging.getLogger(__name__)

SHEET_NAME = "Journal crypto"
UNKNOWN_STATE_FILE = Path(__file__).parent / "okx_unknown_bills_state.json"  # mouvements inconnus déjà signalés par email
DASHBOARD_ALL_LABEL = "ALL"
DASHBOARD_ENCOURS_LABEL = "OKX en-cours"
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS") or 120)
TIMEZONE = ZoneInfo("Europe/Paris")

INPUT_COLS = 10  # colonnes de saisie A:J (J = "Capital de référence (€)")
COL_DATE, COL_TYPE, COL_CEDE, COL_QTE_OUT, COL_RECU, COL_QTE_IN, COL_MONTANT, COL_FRAIS, COL_COMMENT, COL_CAPITAL = range(INPUT_COLS)
EXCEL_EPOCH = date(1899, 12, 30)

DEFAULT_ASSETS = {"BTC", "ETH", "USDC"}  # repli si aucune colonne "Qté <actif>" n'est trouvée
QTY_HEADER_RE = re.compile(r"^Qté (.+)$")
WITHDRAWAL_SUCCESS_STATE = "2"
BONUS_BILL_TYPE = "48"
EARN_SUBSCRIPTION_BILL_TYPE = "75"
EARN_REDEMPTION_BILL_TYPE = "76"
# Liquid Staking : OKX donne un type de bill par actif (ETH : 137/138/139, SOL : 329/330/328...) mais toujours la même
# note ; on se fie donc aux notes, ce qui couvre automatiquement un futur actif staké.
STAKING_NOTE = "liquid staking"
# Repli quand l'historique du compte de financement (~100 jours) ne contient plus la souscription qui donne le jeu de jetons
KNOWN_STAKING_RECEIPTS = {"BETH": "ETH", "OKSOL": "SOL"}
# Types de bills du compte de financement déjà traités (ou neutres) ; les autres sont signalés dans le journal d'exécution
HANDLED_FUNDING_BILL_TYPES = {"1", "2", "48", "75", "76", "130", "131", "137", "138", "139", "328", "329", "330"}
TAG_RE = re.compile(r"\[OKX:([^\]]+)\]")


@dataclass
class Operation:
    day: date
    ts: int  # ms, départage les opérations du même jour
    type: str
    cede: str
    qte_out: float | None
    recu: str
    qte_in: float | None
    montant: float
    frais: float | None
    comment: str
    tag: str
    capital_ref: float | None = None

    @property
    def serial(self) -> int:
        return (self.day - EXCEL_EPOCH).days

    def key(self) -> tuple:
        return (self.serial, self.type, self.recu, round(self.qte_in or 0, 6))

    def row(self) -> list:
        def cell(value):
            return "" if value is None else value

        return [self.serial, self.type, self.cede, cell(self.qte_out), self.recu, cell(self.qte_in), self.montant,
                cell(self.frais), f"{self.comment} [OKX:{self.tag}]", cell(self.capital_ref)]


class Assets:
    """Actifs suivis par le journal et opérations OKX écartées faute de colonnes dans la feuille."""

    def __init__(self, tracked: set):
        self.tracked = set(tracked)
        self.skipped: list = []
        self.missing: set = set()
        self.receipts: dict = dict(KNOWN_STAKING_RECEIPTS)  # jeton de staking -> actif staké (1 OKSOL ~ 1 SOL, 1 BETH = 1 ETH)
        self.funding_bills: list = []

    def reset(self):
        self.skipped.clear()
        self.missing.clear()

    def canonical(self, ccy: str) -> str:
        return self.receipts.get(ccy, ccy)

    def load_funding(self, client: OkxClient, since_ms: int):
        """Charge l'historique du compte de financement et en déduit les jetons de staking (souscription -> jeton reçu)."""
        self.funding_bills = client.get_all("/api/v5/asset/bills-history", {"begin": str(since_ms)})
        subscriptions = {b["ts"]: b["ccy"] for b in self.funding_bills if staking_note(b, "subscription")}
        for bill in self.funding_bills:
            underlying = subscriptions.get(bill["ts"])
            if staking_note(bill, "swapping") and underlying and underlying != bill["ccy"]:
                self.receipts[bill["ccy"]] = underlying

    def accepts(self, ccy: str, what: str) -> bool:
        """Vrai si `ccy` (ou EUR) est suivi ; sinon l'opération est mémorisée pour l'ajout de l'actif / le rapport final."""
        asset = self.canonical(ccy)
        if asset == "EUR" or asset in self.tracked:
            return True
        self.skipped.append(f"{what} (actif {asset} non suivi)")
        self.missing.add(asset)
        return False


def to_day(ts_ms) -> date:
    return datetime.fromtimestamp(int(ts_ms) / 1000, TIMEZONE).date()


def number(value, digits: int = 10) -> float:
    return float(round(Decimal(value), digits))


class PriceBook:
    """Clôtures quotidiennes <actif>-EUR d'OKX, chargées une fois par actif.

    Un actif sans marché en EUR (fréquent pour les petites cryptos) est valorisé via son marché en USDC ou USDT,
    converti en euros avec le cours du jour de cette devise.
    """
    INSTRUMENT_NOT_FOUND = "51001"
    QUOTES = ("EUR", "USDC", "USDT")

    def __init__(self, client: OkxClient, since: date):
        self.client = client
        self.since_ms = int(datetime.combine(since - timedelta(days=7), datetime.min.time(), timezone.utc).timestamp() * 1000)
        self._closes: dict = {}
        self._minute_closes: dict = {}

    def _load(self, ccy: str, quotes: tuple):
        if ccy not in self._closes:
            for quote in quotes:
                try:
                    closes = self.client.daily_closes(f"{ccy}-{quote}", self.since_ms)
                except OkxError as error:
                    if self.INSTRUMENT_NOT_FOUND not in str(error):
                        raise
                    continue
                if closes:
                    self._closes[ccy] = (quote, closes)
                    break
            else:
                raise OkxError(f"Aucun marché OKX {ccy}-{'/'.join(quotes)}")
        return self._closes[ccy]

    def eur(self, ccy: str, day: date) -> Decimal:
        if ccy == "EUR":
            return Decimal(1)
        quote, closes = self._load(ccy, self.QUOTES if ccy not in ("USDC", "USDT") else ("EUR",))
        for back in range(6):  # repli sur le dernier cours connu si la bougie du jour manque
            close = closes.get((day - timedelta(days=back)).isoformat())
            if close is not None:
                return Decimal(str(close)) * self.eur(quote, day)
        raise OkxError(f"Cours {ccy}-{quote} introuvable pour le {day.isoformat()}")

    def eur_at(self, ccy: str, ts_ms: int) -> Decimal:
        """Cours en euros à la minute de `ts_ms` ; repli sur la clôture du jour si aucune bougie récente n'existe."""
        if ccy == "EUR":
            return Decimal(1)
        day = to_day(ts_ms)
        quote, _ = self._load(ccy, self.QUOTES if ccy not in ("USDC", "USDT") else ("EUR",))
        key = (f"{ccy}-{quote}", ts_ms // 60_000)
        if key not in self._minute_closes:
            self._minute_closes[key] = self.client.minute_close(key[0], ts_ms)
        close = self._minute_closes[key]
        if close is None:
            return self.eur(ccy, day)
        return Decimal(str(close)) * self.eur_at(quote, ts_ms)


def collect_bonus(client: OkxClient, prices: PriceBook, assets: Assets, since_ms: int, journal: list) -> list:
    bills = client.get_all("/api/v5/asset/bills-history", {"type": BONUS_BILL_TYPE, "begin": str(since_ms)})
    operations = []

    for bill in bills:
        amount = Decimal(bill["balChg"])
        if amount <= 0:
            continue
        ccy = assets.canonical(bill["ccy"])
        if not assets.accepts(ccy, f"Bonus {bill['balChg']} {bill['ccy']} ({bill['billId']})"):
            continue

        day = to_day(bill["ts"])
        reference = reference_bonus_value(journal, ccy, amount)
        if reference is not None:
            value, basis = reference, "valeur affichée par OKX, identique aux bonus précédents de même quantité"
        else:
            value, basis = number(amount * prices.eur_at(ccy, int(bill["ts"])), 2), f"quantité × cours {ccy}/EUR OKX à la minute du versement"
        operations.append(Operation(
            day=day, ts=int(bill["ts"]), type="Bonus", cede="", qte_out=None, recu=ccy, qte_in=number(amount),
            montant=value, frais=None,
            comment=f"Bonus OKX — {basis}", tag=f"bill:{bill['billId']}",
            capital_ref=last_capital_reference(journal, ccy),
        ))

    return operations


def reference_bonus_value(journal: list, ccy: str, amount: Decimal):
    """Valeur du premier bonus du journal pour le même actif et la même quantité (OKX affiche toujours la même valeur en €)."""
    for row in journal:
        if (row[COL_TYPE] == "Bonus" and row[COL_RECU] == ccy and isinstance(row[COL_QTE_IN], (int, float))
                and isinstance(row[COL_MONTANT], (int, float)) and round(row[COL_QTE_IN], 6) == round(float(amount), 6)):
            return row[COL_MONTANT]
    return None


def last_capital_reference(journal: list, ccy: str):
    """Capital de référence du dernier bonus du même actif (colonne facultative, saisie à la main)."""
    for row in reversed(journal):
        if row[COL_TYPE] == "Bonus" and row[COL_RECU] == ccy and isinstance(row[COL_CAPITAL], (int, float)):
            return row[COL_CAPITAL]
    return None


def staking_note(bill: dict, kind: str) -> bool:
    note = str(bill.get("notes") or "").lower()
    return STAKING_NOTE in note and kind in note


def staking_credits(client: OkxClient, assets: Assets, since_ms: int) -> list:
    """Gains de staking (ccy, horodatage en ms, quantité), un par crédit quotidien.

    L'historique du compte de financement est limité à ~100 jours ; pour les jours plus anciens, on lit les
    transferts entrants du même jeton sur le compte de trading, qui remontent plus loin. Le transfert qui suit
    une souscription (SOL -> OKSOL...) n'est pas un gain et est écarté.
    """
    credits = [(b["ccy"], int(b["ts"]), Decimal(b["balChg"])) for b in assets.funding_bills if staking_note(b, "earnings")]
    covered = {(ccy, to_day(ts)) for ccy, ts, _ in credits}
    subscribed = {(b["ccy"], int(b["ts"]) // 1000, Decimal(b["balChg"])) for b in assets.funding_bills if staking_note(b, "swapping")}

    for bill in client.get_all("/api/v5/account/bills-archive", {"begin": str(since_ms)}):
        if bill["ccy"] not in assets.receipts or bill["type"] != "1" or bill["subType"] != "11":
            continue
        amount = Decimal(bill["balChg"])
        if (bill["ccy"], to_day(bill["ts"])) in covered or (bill["ccy"], int(bill["ts"]) // 1000, amount) in subscribed:
            continue
        credits.append((bill["ccy"], int(bill["ts"]), amount))

    return credits


def collect_staking(client: OkxClient, prices: PriceBook, assets: Assets, since_ms: int, since: date, today: date) -> list:
    months: dict = defaultdict(lambda: {"qty": Decimal(0), "eur": Decimal(0), "ccy": ""})

    for ccy, ts, amount in staking_credits(client, assets, since_ms):
        asset = assets.canonical(ccy)
        day = to_day(ts)
        if amount <= 0 or not assets.accepts(asset, f"Intérêt de staking {ccy} du {day.isoformat()}"):
            continue
        month = months[(day.year, day.month, asset)]
        month["qty"] += amount
        month["eur"] += amount * prices.eur_at(asset, ts)
        month["ccy"] = ccy

    operations = []
    current_month = today.replace(day=1)

    for (year, month_number, asset), total in sorted(months.items()):
        first_day = date(year, month_number, 1)
        # Mois en cours ou entamé avant le début de la fenêtre : total incomplet, on attend / on ignore
        if first_day >= current_month or first_day < since:
            continue
        last_day = (first_day.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        label = f"{year}-{month_number:02d}"
        operations.append(Operation(
            day=last_day, ts=int(datetime.combine(last_day, datetime.max.time(), TIMEZONE).timestamp() * 1000),
            type="Intérêt", cede="", qte_out=None, recu=asset, qte_in=number(total["qty"]),
            montant=number(total["eur"], 2), frais=None,
            comment=f"Intérêt Liquid Staking OKX ({total['ccy']}) {label} — date = fin du mois, valeur = Σ quantité × cours {asset}/EUR à la minute de chaque crédit",
            tag=f"stk:{label}:{asset}",
        ))

    return operations


def collect_earn_interest(client: OkxClient, prices: PriceBook, assets: Assets, since_ms: int) -> list:
    """Intérêts Simple Earn d'une position soldée : rachats - souscriptions du cycle (OKX n'isole pas les intérêts).

    Un cycle commence à une souscription (type 75) et se termine par un rachat (type 76) ; une position
    encore ouverte n'est pas traitée car ses intérêts ne sont pas définitifs.
    """
    events = client.get_all("/api/v5/asset/bills-history", {"type": EARN_SUBSCRIPTION_BILL_TYPE}) \
        + client.get_all("/api/v5/asset/bills-history", {"type": EARN_REDEMPTION_BILL_TYPE})
    operations = []

    for ccy in sorted({e["ccy"] for e in events}):
        still_open = sum(Decimal(s["amt"]) for s in client.get("/api/v5/finance/savings/balance", {"ccy": ccy})) > 0
        cycles: list = []
        cycle = {"sub": Decimal(0), "red": Decimal(0), "ts": 0, "bill": ""}

        for event in sorted((e for e in events if e["ccy"] == ccy), key=lambda e: int(e["ts"])):
            amount = Decimal(event["balChg"])
            if event["type"] == EARN_SUBSCRIPTION_BILL_TYPE:
                if cycle["red"] > 0:
                    cycles.append(cycle)
                    cycle = {"sub": Decimal(0), "red": Decimal(0), "ts": 0, "bill": ""}
                cycle["sub"] += -amount
            else:
                cycle.update(red=cycle["red"] + amount, ts=int(event["ts"]), bill=event["billId"])
        if cycle["red"] > 0 and not still_open:
            cycles.append(cycle)

        for cycle in cycles:
            interest = cycle["red"] - cycle["sub"]
            if interest <= 0 or cycle["ts"] < since_ms:
                continue
            day = to_day(cycle["ts"])
            asset = assets.canonical(ccy)
            if not assets.accepts(asset, f"Intérêt Simple Earn {ccy} du {day.isoformat()}"):
                continue
            operations.append(Operation(
                day=day, ts=cycle["ts"], type="Intérêt", cede="", qte_out=None, recu=asset, qte_in=number(interest),
                montant=number(interest * prices.eur_at(asset, cycle["ts"]), 2), frais=None,
                comment=f"Intérêt Simple Earn OKX {ccy} — rachat moins souscriptions, date = rachat, valeur = quantité × cours {asset}/EUR à la minute du rachat",
                tag=f"earn:{ccy}:{cycle['bill']}",
            ))

    return operations


def exchange_operation(prices: PriceBook, assets: Assets, tag: str, ts: int, sent: str, sent_qty: Decimal,
                       received: str, received_qty: Decimal, fees: dict, note: str = ""):
    """Ligne du journal pour un échange `sent` -> `received` (EUR, USDC, BTC, ETH...).

    `fees` : frais réellement prélevés en plus, { devise: quantité } ; ils ne servent qu'à la colonne "Frais".
    """
    sent, received = assets.canonical(sent), assets.canonical(received)
    if sent == received:  # BETH <-> ETH, OKSOL <-> SOL : même actif pour le journal
        return None
    day = to_day(ts)
    what = f"Échange {sent} → {received} du {day.isoformat()} ({tag})"
    if not (assets.accepts(sent, what) and assets.accepts(received, what)):
        return None

    if sent == "EUR":
        kind, value = "Achat €", sent_qty
    elif received == "EUR":
        kind, value = "Vente €", received_qty
    else:
        kind = "Swap"
        try:
            value = sent_qty * prices.eur_at(sent, ts)
        except OkxError:  # pas de marché <actif>-EUR : on valorise l'autre jambe
            value = received_qty * prices.eur_at(received, ts)

    fees_eur = sum(quantity * prices.eur_at(assets.canonical(ccy), ts) for ccy, quantity in fees.items())
    if kind == "Swap":
        note = f"{sent} → {received} (pas de fait générateur)" + (f" ; {note}" if note else "")

    return Operation(
        day=day, ts=ts, type=kind, cede=sent, qte_out=number(sent_qty), recu=received, qte_in=number(received_qty),
        montant=number(value, 2), frais=number(fees_eur, 4) or None, comment=note, tag=tag,
    )


def collect_exchanges(client: OkxClient, prices: PriceBook, assets: Assets, since_ms: int) -> list:
    """Ordres spot (achats et ventes, regroupés par ordre) et conversions "Convert" terminées."""
    fills = client.get_all("/api/v5/trade/fills-history", {"instType": "SPOT", "begin": str(since_ms)})
    orders: dict = defaultdict(list)
    for fill in fills:
        orders[fill["ordId"]].append(fill)

    operations = []

    for order_id, order_fills in orders.items():
        base, quote = order_fills[0]["instId"].split("-")
        side = order_fills[0]["side"]
        traded = sum(Decimal(f["fillSz"]) for f in order_fills)  # quantité de `base`
        amount = sum(Decimal(f["fillPx"]) * Decimal(f["fillSz"]) for f in order_fills)  # montant en `quote`
        fee_base = sum(Decimal(f["fee"] or 0) for f in order_fills if f["feeCcy"] == base)
        fee_quote = sum(Decimal(f["fee"] or 0) for f in order_fills if f["feeCcy"] == quote)
        average_price = amount / traded
        ts = max(int(f["ts"]) for f in order_fills)

        # Un frais est négatif quand il est prélevé (positif = remise). Achat : les frais en `base` sont déjà
        # retirés de la quantité reçue, ceux en `quote` s'ajoutent au montant payé. Vente : l'inverse.
        if side == "buy":
            sent, sent_qty, received, received_qty = quote, amount - fee_quote, base, traded + fee_base
        else:
            sent, sent_qty, received, received_qty = base, traded - fee_base, quote, amount + fee_quote
        charged_base, charged_quote = max(Decimal(0), -fee_base), max(Decimal(0), -fee_quote)
        fees = {quote: charged_base * average_price + charged_quote}
        note = "Frais déjà déduits de la quantité" if side == "buy" and fee_base < 0 else f"{base}-{quote}"

        operation = exchange_operation(prices, assets, f"ord:{order_id}", ts, sent, sent_qty, received, received_qty,
                                       fees, note)
        if operation:
            operations.append(operation)

    for trade in client.get_all("/api/v5/asset/convert/history", cursor="ts"):
        if trade["state"] != "fullyFilled" or int(trade["ts"]) < since_ms:
            continue
        base_qty, quote_qty = Decimal(trade["fillBaseSz"]), Decimal(trade["fillQuoteSz"])
        if trade["side"] == "buy":
            sent, sent_qty, received, received_qty = trade["quoteCcy"], quote_qty, trade["baseCcy"], base_qty
        else:
            sent, sent_qty, received, received_qty = trade["baseCcy"], base_qty, trade["quoteCcy"], quote_qty
        operation = exchange_operation(prices, assets, f"cvt:{trade['tradeId']}", int(trade["ts"]), sent, sent_qty,
                                       received, received_qty, {}, f"Convert OKX {trade['instId']}")
        if operation:
            operations.append(operation)

    return operations


def collect_withdrawals(client: OkxClient, prices: PriceBook, assets: Assets, since_ms: int) -> list:
    """Retraits de crypto : "Ajustement" (quantité + frais réseau) pour rester aligné sur le solde OKX."""
    operations = []

    for withdrawal in client.get_all("/api/v5/asset/withdrawal-history", cursor="ts"):
        if withdrawal["state"] != WITHDRAWAL_SUCCESS_STATE or int(withdrawal["ts"]) < since_ms:
            continue
        ccy = assets.canonical(withdrawal["ccy"])
        day = to_day(withdrawal["ts"])
        if not assets.accepts(ccy, f"Retrait {withdrawal['amt']} {withdrawal['ccy']} du {day.isoformat()}"):
            continue
        total = Decimal(withdrawal["amt"]) + Decimal(withdrawal.get("fee") or 0)
        operations.append(Operation(
            day=day, ts=int(withdrawal["ts"]), type="Ajustement", cede=ccy, qte_out=number(total), recu="", qte_in=None,
            montant=0, frais=None,
            comment=f"Retrait OKX {withdrawal['amt']} {withdrawal['ccy']} + frais réseau {withdrawal.get('fee') or 0} — aligne la feuille sur le solde OKX",
            tag=f"wd:{withdrawal['wdId']}",
        ))

    return operations


def read_journal(worksheet) -> list:
    """Lignes de saisie A:J, de la ligne 2 à la dernière ligne dont la date (colonne A) est renseignée."""
    rows = _call_with_retry(worksheet.get, f"A2:J{worksheet.row_count}", value_render_option="FORMULA")
    rows = [list(row) + [""] * (INPUT_COLS - len(row)) for row in rows]
    last = max((i for i, row in enumerate(rows) if str(row[COL_DATE]).strip() != ""), default=-1)
    return rows[:last + 1]


def drop_known(operations: list, journal: list) -> list:
    tags = {m.group(1) for row in journal for m in [TAG_RE.search(str(row[COL_COMMENT]))] if m}
    manual = Counter()
    for row in journal:
        if isinstance(row[COL_DATE], (int, float)) and isinstance(row[COL_QTE_IN], (int, float)):
            manual[(int(row[COL_DATE]), row[COL_TYPE], row[COL_RECU], round(row[COL_QTE_IN], 6))] += 1

    new = []
    for operation in operations:
        if operation.tag in tags:
            continue
        if manual[operation.key()] > 0:
            manual[operation.key()] -= 1  # une ligne saisie à la main ne couvre qu'une seule opération
            continue
        new.append(operation)
    return new


def merge(journal: list, operations: list) -> tuple:
    """Insère chaque opération avant la première ligne de date strictement postérieure (comme JournalForm.js).

    Retourne (nouvelles lignes du journal, indice de la première ligne modifiée).
    """
    rows = [list(row) for row in journal]
    first_changed = len(rows)

    for operation in sorted(operations, key=lambda op: (op.serial, op.ts)):
        index = next((i for i, row in enumerate(rows)
                      if isinstance(row[COL_DATE], (int, float)) and row[COL_DATE] > operation.serial), len(rows))
        rows.insert(index, operation.row())
        first_changed = min(first_changed, index)

    return rows, first_changed


def ensure_capacity(worksheet, last_row: int):
    """Ajoute des lignes à la feuille pleine en recopiant la dernière (formules de calcul incluses)."""
    missing = last_row - worksheet.row_count
    if missing <= 0:
        return

    source_row = worksheet.row_count
    sheet_id = worksheet.id
    columns = worksheet.col_count
    _call_with_retry(worksheet.add_rows, missing)
    _call_with_retry(worksheet.spreadsheet.batch_update, {"requests": [{"copyPaste": {
        "source": {"sheetId": sheet_id, "startRowIndex": source_row - 1, "endRowIndex": source_row,
                   "startColumnIndex": 0, "endColumnIndex": columns},
        "destination": {"sheetId": sheet_id, "startRowIndex": source_row, "endRowIndex": source_row + missing,
                        "startColumnIndex": 0, "endColumnIndex": columns},
        "pasteType": "PASTE_NORMAL",
    }}]})


def write_rows(worksheet, rows: list, first_changed: int):
    ensure_capacity(worksheet, 1 + len(rows))
    changed = rows[first_changed:]
    start = 2 + first_changed
    _call_with_retry(worksheet.batch_update,
                     [{"range": f"A{start}:J{start + len(changed) - 1}", "values": changed}],
                     value_input_option="USER_ENTERED")


def tracked_assets(worksheet) -> set:
    """Actifs ayant des colonnes "Qté <actif>" dans l'en-tête : ce sont les seuls dont la feuille suit les quantités."""
    headers = _call_with_retry(worksheet.row_values, 1)
    found = {m.group(1).strip() for header in headers for m in [QTY_HEADER_RE.match(str(header).strip())] if m}
    return found or set(DEFAULT_ASSETS)


def collect_all(client: OkxClient, prices: PriceBook, assets: Assets, journal: list, since: date, today: date) -> list:
    since_ms = int(datetime.combine(since, datetime.min.time(), TIMEZONE).timestamp() * 1000)
    return (collect_bonus(client, prices, assets, since_ms, journal)
            + collect_staking(client, prices, assets, since_ms, since, today)
            + collect_earn_interest(client, prices, assets, since_ms)
            + collect_exchanges(client, prices, assets, since_ms)
            + collect_withdrawals(client, prices, assets, since_ms))


def add_missing_assets(worksheet, prices: PriceBook, assets: Assets, now_ms: int, issues: list, notices: list):
    """Ajoute à la feuille les actifs inconnus rencontrés chez OKX ; retourne la feuille rafraîchie."""
    for asset in sorted(assets.missing):
        try:
            price = number(prices.eur_at(asset, now_ms), 5)
        except OkxError:
            price = 0  # le cours sera renseigné par la mise à jour des cours de la web app
            issues.append(f"Aucun cours EUR/USDC/USDT OKX pour {asset} : cours à 0 en attendant la mise à jour des cours "
                          "de la web app (OKX puis Coinbase), valeurs en € des opérations à vérifier")
        worksheet = ensure_asset(worksheet, asset, price)
        assets.tracked.add(asset)
        notices.append(f"Actif {asset} ajouté à « {SHEET_NAME} » (colonnes Qté/Coût éco/Prix moyen et ligne du portefeuille)")
    assets.reset()
    return worksheet


def update_dashboard_encours(client: OkxClient):
    """Écrit les euros restants chez OKX dans la ligne "OKX en-cours" du tableau "ALL" du Dashboard de l'année en cours.

    Les achats de crypto sortent de cet en-cours (ils sont comptés dans la ligne "Cryptomonaie", calculée
    depuis le Journal crypto) ; l'en-cours est donc le solde EUR d'OKX, à droite du libellé.
    Sans feuille "Dashboard <année en cours>", rien n'est fait.
    """
    worksheet = get_latest_dashboard_worksheet(SPREADSHEET_ID, exact_year_only=True)
    if worksheet is None:
        return True

    balance = float(round(client.eur_balance(), 2))
    grid = _call_with_retry(worksheet.get_all_values)

    all_pos = find_cell_by_value(grid, DASHBOARD_ALL_LABEL)
    row = col = None
    if all_pos:
        label_col = all_pos[1]
        for r in range(all_pos[0] + 1, len(grid) + 1):
            cells = grid[r - 1]
            if len(cells) >= label_col and cells[label_col - 1].strip() == DASHBOARD_ENCOURS_LABEL:
                row, col = r, label_col + 1
                break
    if row is None:
        log.error("Ligne '%s' introuvable sous '%s' dans '%s' : en-cours OKX non mis à jour.",
                  DASHBOARD_ENCOURS_LABEL, DASHBOARD_ALL_LABEL, worksheet.title)
        return False

    address = rowcol_to_a1(row, col)
    if DRY_RUN:
        log.info("DRY_RUN : '%s'!%s = %s €, aucune écriture.", worksheet.title, address, balance)
    else:
        _call_with_retry(worksheet.update, address, [[balance]], value_input_option="USER_ENTERED")
        log.info("'%s' mis à jour dans '%s' (%s) : %s €.", DASHBOARD_ENCOURS_LABEL, worksheet.title, address, balance)
    return True


def unhandled_bills(assets: Assets) -> dict:
    """Mouvements du compte de financement que le script ne sait pas classer (nouveau produit OKX) : {identité: message}."""
    unknown = Counter((b["type"], b.get("notes", ""), b["ccy"]) for b in assets.funding_bills
                      if b["type"] not in HANDLED_FUNDING_BILL_TYPES)
    return {f"{bill_type}|{notes}|{ccy}": f"Mouvement OKX non géré : type {bill_type} « {notes} » ({ccy}), {count} fois "
                                          "— à classer dans scripts/sync_okx_journal.py"
            for (bill_type, notes, ccy), count in sorted(unknown.items())}


def fresh_unhandled(unknown: dict) -> tuple:
    """(messages jamais signalés par email, état à enregistrer une fois l'email parti)."""
    state = load_state(UNKNOWN_STATE_FILE, {"notified": []})
    fresh = {key: message for key, message in unknown.items() if key not in state["notified"]}
    state["notified"] = sorted(set(state["notified"]) | set(fresh))
    return list(fresh.values()), state


def main() -> int:
    now = datetime.now(TIMEZONE)
    since = now.date() - timedelta(days=LOOKBACK_DAYS)
    issues: list = []
    notices: list = []

    client = OkxClient()
    prices = PriceBook(client, since)
    worksheet = get_worksheet_by_name(SHEET_NAME)
    assets = Assets(tracked_assets(worksheet))
    assets.load_funding(client, int(datetime.combine(since, datetime.min.time(), TIMEZONE).timestamp() * 1000))
    unknown = unhandled_bills(assets)
    for message in unknown.values():
        log.warning(message)
    unknown_messages, unknown_state = fresh_unhandled(unknown)
    issues += unknown_messages
    journal = read_journal(worksheet)
    log.info("Journal crypto : %s ligne(s), actifs suivis : %s ; synchronisation OKX depuis le %s.",
             len(journal), ", ".join(sorted(assets.tracked)), since.isoformat())

    operations = collect_all(client, prices, assets, journal, since, now.date())

    if assets.missing and not DRY_RUN:
        log.info("Nouvel(s) actif(s) chez OKX : %s -> ajout à '%s'.", ", ".join(sorted(assets.missing)), SHEET_NAME)
        worksheet = add_missing_assets(worksheet, prices, assets, int(now.timestamp() * 1000), issues, notices)
        operations = collect_all(client, prices, assets, journal, since, now.date())

    new = drop_known(operations, journal)
    log.info("%s opération(s) OKX lue(s), %s nouvelle(s).", len(operations), len(new))

    if new:
        rows, first_changed = merge(journal, new)
        for operation in sorted(new, key=lambda op: (op.serial, op.ts)):
            log.info("  + %s %s %s %s -> %s %s (%s €)", operation.day.isoformat(), operation.type, operation.cede,
                     operation.qte_out if operation.qte_out is not None else "", operation.recu,
                     operation.qte_in if operation.qte_in is not None else "", operation.montant)

        if DRY_RUN:
            log.info("DRY_RUN : aucune écriture.")
        else:
            # Reprend un ajout d'actif interrompu avant d'écrire des lignes qui en dépendent
            for asset in sorted({a for op in new for a in (op.cede, op.recu) if a and a != "EUR"}):
                worksheet = ensure_asset(worksheet, asset, 0)
            write_rows(worksheet, rows, first_changed)
            log.info("%s ligne(s) écrite(s) dans '%s' à partir de la ligne %s.", len(new), SHEET_NAME, 2 + first_changed)

    dashboard_ok = update_dashboard_encours(client)
    if not dashboard_ok:
        issues.append(f"Ligne « {DASHBOARD_ENCOURS_LABEL} » introuvable sous « {DASHBOARD_ALL_LABEL} » du dashboard de l'année : "
                      "en-cours OKX non mis à jour")

    for item in assets.skipped:
        log.error("Non importé : %s", item)
        issues.append(f"Non importé : {item}")
    if assets.skipped:
        log.error("Ajoutez ces actifs à '%s' (colonnes 'Qté <actif>' / 'Coût éco <actif>' / 'Prix moyen <actif>' et ligne du bloc "
                  "'Portefeuille actuel') puis relancez.", SHEET_NAME)

    email_ok = True
    if not DRY_RUN and (issues or notices):
        email_ok = send_okx_sync_email(issues, notices)
        if email_ok:
            save_state(UNKNOWN_STATE_FILE, unknown_state)
        else:
            log.error("Email d'alerte non envoyé : le run est en échec pour que GitHub le signale.")
    return 0 if dashboard_ok and not assets.skipped and email_ok else 1


def send_test_email() -> int:
    ok = send_okx_sync_email(["TEST : vérification de l'envoi des alertes OKX (aucune action requise)."])
    log.info("Email de test %s.", "envoyé" if ok else "NON envoyé")
    return 0 if ok else 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    try:
        if os.environ.get("TEST_EMAIL", "").strip().lower() in ("1", "true", "yes"):
            sys.exit(send_test_email())
        sys.exit(main())
    except Exception:
        log.exception("Synchronisation OKX -> Journal crypto en échec")
        if not DRY_RUN:
            send_okx_sync_email([], error=traceback.format_exc())
        sys.exit(1)
