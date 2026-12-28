"""Historique des investissements des robots, dans l'onglet Google Sheets
"historique robots" (affiché par la page "Configuration robots" de la web app).

Chaque robot enregistre (`record`) ses achats réussis au fil du run, puis les
écrit (`flush`) à la fin. Une écriture en échec ne fait jamais échouer le
robot : les lignes sont alors laissées dans les logs.

Onglet : B1 = nombre de jours d'historique (réglé depuis la web app). Chaque
plateforme a son bloc de colonnes, pour que les robots, qui tournent en
parallèle, n'écrasent jamais les lignes des autres."""

import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import gspread

from shared.google_sheet import _call_with_retry, get_worksheet_by_name
from shared.robot_config import CONFIG_SHEET_NAME

log = logging.getLogger(__name__)

HISTORY_SHEET_NAME = "historique robots"
# L'ordre donne le bloc de colonnes de chaque plateforme dans l'onglet : ajouter les nouvelles à la fin.
PLATFORMS = ["Afranga", "Income Marketplace", "Lendermarket", "Mintos", "Swaper", "PeerBerry"]
HEADERS = [
    "Date", "Heure", "Société", "Marché", "Montant €", "Capital €", "Taux %",
    "Durée (jours)", "Décote / prime %", "Prêt", "Remarque",
]
BLOCK_STRIDE = len(HEADERS)
FIRST_DATA_ROW = 4
DEFAULT_HISTORY_DAYS = 365


def _now() -> datetime:
    return datetime.now(ZoneInfo("Europe/Paris"))


def _number(value, digits: int):
    """`value` arrondi, ou "" (cellule vide) s'il est absent ou illisible."""
    try:
        return round(float(value), digits) + 0.0  # + 0.0 : pas de "-0.0"
    except (TypeError, ValueError):
        return ""


class InvestHistory:
    def __init__(self):
        self._rows: list = []

    def record(self, loan: str, amount: float, rate=None, term_days=None, market: str = "primaire",
               premium=None, principal=None, ref=None, note: str = "") -> None:
        """Un achat réussi. `amount` : somme débitée ; `principal` : capital acquis
        (différent sur le marché secondaire) ; `premium` : décote (négative) ou
        prime en % ; `market` : "primaire" / "secondaire"."""
        now = _now()
        days = _number(term_days, 0)
        self._rows.append([
            now.date().isoformat(), now.strftime("%H:%M"), loan, market,
            _number(amount, 2), _number(amount if principal is None else principal, 2), _number(rate, 2),
            "" if days == "" else int(days), _number(premium, 2), "" if ref is None else str(ref), note,
        ])

    def flush(self, platform: str) -> None:
        """Écrit les achats enregistrés ; ne lève jamais d'exception."""
        rows, self._rows = self._rows, []
        if not rows:
            return
        try:
            _write(platform, rows)
            log.info("%s: %d investment(s) added to the '%s' sheet.", platform, len(rows), HISTORY_SHEET_NAME)
        except Exception:
            log.exception("%s: could not write the investment history, rows not saved: %s", platform, rows)


invest_history = InvestHistory()


def _column(index: int) -> str:
    return gspread.utils.rowcol_to_a1(1, index + 1).rstrip("1")


def _worksheet():
    try:
        return get_worksheet_by_name(HISTORY_SHEET_NAME)
    except gspread.exceptions.WorksheetNotFound:
        pass
    spreadsheet = get_worksheet_by_name(CONFIG_SHEET_NAME).spreadsheet
    columns = len(PLATFORMS) * BLOCK_STRIDE
    try:
        worksheet = _call_with_retry(spreadsheet.add_worksheet, title=HISTORY_SHEET_NAME, rows=1000, cols=columns)
    except gspread.exceptions.APIError:
        return get_worksheet_by_name(HISTORY_SHEET_NAME)  # créé entre-temps par un autre robot
    platform_row, header_row = [""] * columns, [""] * columns
    for index, platform in enumerate(PLATFORMS):
        start = index * BLOCK_STRIDE
        platform_row[start] = platform
        header_row[start:start + BLOCK_STRIDE] = HEADERS
    values = [["Historique (jours)", DEFAULT_HISTORY_DAYS], platform_row, header_row]
    _call_with_retry(worksheet.update, range_name="A1", values=values, value_input_option="RAW")
    _call_with_retry(worksheet.freeze, rows=FIRST_DATA_ROW - 1)
    _call_with_retry(worksheet.format, "1:3", {"textFormat": {"bold": True}})
    formats = []
    for header, pattern in (
        ("Montant €", "#,##0.00 €"), ("Capital €", "#,##0.00 €"), ("Taux %", "0.00"),
        ("Décote / prime %", "+0.00;-0.00;0.00"),
    ):
        for index in range(len(PLATFORMS)):
            column = _column(index * BLOCK_STRIDE + HEADERS.index(header))
            formats.append({
                "range": f"{column}{FIRST_DATA_ROW}:{column}",
                "format": {"numberFormat": {"type": "NUMBER", "pattern": pattern}},
            })
    _call_with_retry(worksheet.batch_format, formats)
    return worksheet


def merge_history(existing: list, rows: list, history_days: int, today: date) -> list:
    """Lignes du bloc après ajout des achats `rows` : retire les jours plus
    anciens que l'historique, le plus récent d'abord. Deux achats identiques
    sont deux investissements : aucune déduplication."""
    cutoff = (today - timedelta(days=history_days - 1)).isoformat()
    kept = [
        [*row, *[""] * (BLOCK_STRIDE - len(row))]
        for row in [*rows[::-1], *existing]
        if row and row[0] and str(row[0]) >= cutoff
    ]
    kept.sort(key=lambda row: (str(row[0]), str(row[1])), reverse=True)
    return kept


def _write(platform: str, rows: list) -> None:
    worksheet = _worksheet()
    start = PLATFORMS.index(platform) * BLOCK_STRIDE
    first = f"{_column(start)}{FIRST_DATA_ROW}"
    last_column = _column(start + BLOCK_STRIDE - 1)
    history, existing = _call_with_retry(
        worksheet.batch_get, ["B1", f"{first}:{last_column}"], value_render_option="UNFORMATTED_VALUE",
    )
    try:
        history_days = max(1, int(history[0][0]))
    except (IndexError, TypeError, ValueError):
        history_days = DEFAULT_HISTORY_DAYS
    block = merge_history(list(existing), rows, history_days, _now().date())
    block += [[""] * BLOCK_STRIDE] * (len(existing) - len(block))
    if not block:
        return
    last_row = FIRST_DATA_ROW + len(block) - 1
    if last_row > worksheet.row_count:
        _call_with_retry(worksheet.add_rows, last_row - worksheet.row_count + 500)
    _call_with_retry(
        worksheet.update, range_name=f"{first}:{last_column}{last_row}", values=block, value_input_option="RAW",
    )
