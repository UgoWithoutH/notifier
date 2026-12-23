import os
import re
import json
import logging
import time
import unicodedata

import gspread
import requests
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials
from gspread.utils import ValueRenderOption, rowcol_to_a1

from shared import duration_status_history as status_history
from shared import remaining_duration
from shared.amount_rounding import round_to_total
from shared.remaining_duration import weighted_rate
from shared.report_date import get_report_date


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)

logger = logging.getLogger(__name__)


load_dotenv()

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

SPREADSHEET_ID = os.environ["GOOGLE_SHEET_ID"]
GOOGLE_CREDENTIALS = os.environ["GOOGLE_CREDENTIALS"]

# Retry tuning for transient Google Sheets API quota errors (HTTP 429,
# e.g. "Quota exceeded for quota metric 'Read requests' ... per minute").
# Rather than letting the whole diversification run fail/exit(1) on a
# transient rate limit, every gspread network call in this module goes
# through _call_with_retry(), which waits (exponential backoff) and
# retries instead of raising immediately.
API_RATE_LIMIT_MAX_RETRIES = 5
API_RATE_LIMIT_INITIAL_WAIT_SECONDS = 30


def _is_rate_limit_error(exc: Exception) -> bool:
    """True if `exc` looks like a Google Sheets API 429 quota-exceeded error."""
    if isinstance(exc, gspread.exceptions.APIError):
        try:
            status_code = exc.response.status_code
        except AttributeError:
            status_code = None
        if status_code == 429:
            return True
        # Belt-and-braces: also match on the error body text, in case a
        # future gspread version doesn't set .response the same way.
        if "429" in str(exc) or "Quota exceeded" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc):
            return True
    return False


def _is_transient_network_error(exc: Exception) -> bool:
    """True if `exc` looks like a transient (non-HTTP-status) network glitch
    - e.g. a connection reset / aborted TLS handshake while calling Google's
    API - rather than a real application-level error. gspread's requests-
    based transport raises these as requests.exceptions.ConnectionError
    (which wraps urllib3's ProtocolError/ConnectionResetError). Seen in a
    real GitHub Actions run: 'Connection aborted.',
    ConnectionResetError(104, 'Connection reset by peer').
    """
    if isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
        return True
    return False


def _is_service_unavailable_error(exc: Exception) -> bool:
    """True if `exc` looks like a transient Google Sheets API 503 "The
    service is currently unavailable" error - a temporary server-side
    outage/overload, unrelated to our own request rate (unlike the 429
    quota case above). Seen in a real GitHub Actions run:
    `gspread.exceptions.APIError: [503]: The service is currently
    unavailable.` from `client.open_by_key()`.
    """
    if isinstance(exc, gspread.exceptions.APIError):
        try:
            status_code = exc.response.status_code
        except AttributeError:
            status_code = None
        if status_code == 503:
            return True
        if "503" in str(exc) or "currently unavailable" in str(exc):
            return True
    return False


def _call_with_retry(func, *args, **kwargs):
    """Calls func(*args, **kwargs), retrying with exponential backoff
    (30s, 60s, 120s, 240s, 480s by default) whenever it fails with a
    Google Sheets API 429 "quota exceeded" error, a 503 "service
    currently unavailable" error, OR a transient network error
    (connection reset/aborted, timeout), instead of letting it propagate
    and fail the whole run. Any other exception (or a retryable error
    that persists after all retries) is re-raised as-is.
    """
    wait_seconds = API_RATE_LIMIT_INITIAL_WAIT_SECONDS

    for attempt in range(1, API_RATE_LIMIT_MAX_RETRIES + 2):
        try:
            return func(*args, **kwargs)
        except Exception as exc:
            retryable = (
                _is_rate_limit_error(exc)
                or _is_transient_network_error(exc)
                or _is_service_unavailable_error(exc)
            )
            if not retryable or attempt > API_RATE_LIMIT_MAX_RETRIES:
                raise
            logger.warning(
                "Erreur Google Sheets API transitoire (tentative %s/%s) : %s. "
                "Attente de %ss avant nouvelle tentative...",
                attempt, API_RATE_LIMIT_MAX_RETRIES, exc, wait_seconds
            )
            time.sleep(wait_seconds)
            wait_seconds *= 2


def get_google_credentials():
    logger.info("Chargement des credentials Google...")
    return Credentials.from_service_account_info(
        json.loads(GOOGLE_CREDENTIALS),
        scopes=SCOPES,
    )
    
# Per-process cache of resolved worksheets, keyed by the name passed to
# get_worksheet_by_name() - some tabs (e.g. "Répartition géographique") are
# looked up repeatedly within a single run (once per read/write function),
# and their real title never changes mid-run, so re-resolving (and
# re-logging the same case-insensitive-fallback message) every single time
# is pure waste. Cleared automatically on each new process invocation.
_worksheet_cache: dict = {}


def get_worksheet_by_name(sheet_name: str):
    """
    Retourne la feuille Google Sheets dont le nom correspond à `sheet_name`.

    Utilise SPREADSHEET_ID et les credentials configurés dans les variables
    d'environnement. Essaie d'abord une correspondance EXACTE (rapide, un
    seul appel API) ; si aucune feuille ne porte exactement ce nom, retente
    en comparant chaque feuille existante de façon insensible à la
    casse/aux espaces (ex. "répartition géographique" ou "Répartition
    Géographique" matchent aussi "Répartition géographique") - le nom réel
    d'un onglet peut différer légèrement de la constante utilisée dans le
    code (casse, espaces superflus).

    Le résultat est mis en cache (par nom de feuille) pour le reste du
    processus courant, pour éviter de refaire cette recherche (et de
    réafficher le même message de repli insensible à la casse) à chaque
    appel quand plusieurs fonctions lisent/écrivent la même feuille au
    cours d'un même run.

    Lève `gspread.exceptions.WorksheetNotFound` si aucune feuille ne
    correspond, même après ce fallback insensible à la casse.
    """
    if sheet_name in _worksheet_cache:
        return _worksheet_cache[sheet_name]

    logger.info("Recherche de la feuille Google Sheets : '%s'", sheet_name)

    credentials = get_google_credentials()
    client = gspread.authorize(credentials)

    spreadsheet = _call_with_retry(
        client.open_by_key,
        SPREADSHEET_ID
    )

    try:
        worksheet = _call_with_retry(
            spreadsheet.worksheet,
            sheet_name
        )
    except gspread.exceptions.WorksheetNotFound:
        target = sheet_name.strip().casefold()
        worksheets = _call_with_retry(spreadsheet.worksheets)
        worksheet = next(
            (ws for ws in worksheets if ws.title.strip().casefold() == target),
            None,
        )
        if worksheet is None:
            raise
        logger.info(
            "Aucune feuille nommée exactement '%s' - correspondance insensible "
            "à la casse trouvée : '%s'.", sheet_name, worksheet.title,
        )

    logger.info("Feuille sélectionnée : '%s'", worksheet.title)

    _worksheet_cache[sheet_name] = worksheet
    return worksheet


def get_latest_dashboard_worksheet(spreadsheet_id: str, exact_year_only: bool = False):
    """Picks the "Dashboard <année>" worksheet matching get_report_date()'s
    year (REPORT_DATE env var override, falls back to the real current
    date) - e.g. a backfill run with a 2025 REPORT_DATE targets "Dashboard
    2025", not whichever "Dashboard <year>" sheet happens to be newest. If
    no sheet matches that exact year (e.g. the user hasn't created it yet),
    falls back to the single most recent "Dashboard <year>" sheet found,
    with a warning - same behavior as before this function became
    year-aware. With `exact_year_only=True`, returns None instead of
    falling back."""
    target_year = get_report_date().year
    logger.info("Recherche de la feuille Dashboard pour l'année %s...", target_year)

    credentials = get_google_credentials()
    client = gspread.authorize(credentials)
    spreadsheet = _call_with_retry(client.open_by_key, spreadsheet_id)

    dashboards = []

    # 1 seul appel API : spreadsheet.worksheets()
    for worksheet in _call_with_retry(spreadsheet.worksheets):
        title = worksheet.title.strip()
        match = re.match(r"(?i)^dashboard\s*(\d{4})$", title)

        if match:
            year = int(match.group(1))
            logger.info("Feuille Dashboard trouvée : %s", title)
            dashboards.append((year, worksheet))

    if not dashboards and not exact_year_only:
        logger.error("Aucune feuille Dashboard trouvée.")
        raise RuntimeError("Aucune feuille Dashboard trouvée.")

    dashboards.sort(key=lambda x: x[0], reverse=True)

    for year, worksheet in dashboards:
        if year == target_year:
            logger.info("Feuille Dashboard sélectionnée : %s", worksheet.title)
            return worksheet

    if exact_year_only:
        logger.warning("Aucune feuille 'Dashboard %s' trouvée - rien à faire.", target_year)
        return None

    worksheet = dashboards[0][1]
    logger.warning(
        "Aucune feuille 'Dashboard %s' trouvée - utilisation de la plus récente à la place : %s",
        target_year, worksheet.title
    )
    return worksheet


def find_cell_by_value(grid, value: str):
    """Recherche en mémoire (pas d'appel API). Retourne (row, col) 1-based ou None."""
    logger.info("Recherche de la cellule exacte : '%s'", value)

    for row_idx, row in enumerate(grid, start=1):
        for col_idx, cell_value in enumerate(row, start=1):
            if cell_value == value:
                logger.info("Cellule trouvée : %s", rowcol_to_a1(row_idx, col_idx))
                return row_idx, col_idx

    logger.warning("Cellule non trouvée : '%s'", value)
    return None


def _parse_french_amount(raw: str):
    """Parse un montant/pourcentage au format français d'une cellule
    (ex. '4 719,62 €', '0,00 €', '10,5', avec U+202F comme séparateur de
    milliers) en float. Retourne None si `raw` est vide/non-parsable -
    utilisé par get_peerberry_country_allocations() pour lire à la fois le
    pourcentage de seuil par pays et les montants déjà investis par pays."""
    if not raw:
        return None
    cleaned = raw.replace("\u202f", "").replace(" ", "").replace("€", "").replace(",", ".").strip()
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def find_current_month_cell(grid, row):
    """Recherche en mémoire dans la ligne `row` (1-based). Uses
    get_report_date() (REPORT_DATE env var override, falls back to the
    real current date) instead of a hardcoded date.today() so a manual
    workflow run can target a specific month's column."""
    today = get_report_date()

    month_names = {
        1: "janv.", 2: "févr.", 3: "mars", 4: "avr.",
        5: "mai", 6: "juin", 7: "juil.", 8: "août",
        9: "sept.", 10: "oct.", 11: "nov.", 12: "déc.",
    }

    expected_month = month_names[today.month]
    expected_year = str(today.year)[-2:]

    logger.info("Recherche du mois courant : %s %s", expected_month, expected_year)

    if row - 1 >= len(grid):
        logger.warning("Mois courant introuvable (ligne hors grille).")
        return None

    values = grid[row - 1]
    logger.info("Valeurs de la ligne %s : %s", row, values)

    for col_idx, value in enumerate(values, start=1):
        if not value:
            continue
        value = value.lower().strip()
        if expected_month in value and expected_year in value:
            address = rowcol_to_a1(row, col_idx)
            logger.info("Mois courant trouvé : %s (%s)", address, value)
            return {"row": row, "col": col_idx, "address": address}

    logger.warning("Mois courant introuvable.")
    return None


def find_first_cell_containing_below(grid, start_row, start_col, search_text: str):
    """Recherche en mémoire, colonne `start_col` (1-based), sous `start_row`."""
    logger.info(
        "Recherche de '%s' sous la ligne %s, colonne %s",
        search_text, start_row, start_col
    )

    for row_idx in range(start_row + 1, len(grid) + 1):
        row = grid[row_idx - 1]

        if start_col - 1 >= len(row):
            continue

        value = row[start_col - 1]

        if value and search_text.lower() in value.lower():
            logger.info("Texte trouvé : %s (%s)", rowcol_to_a1(row_idx, start_col), value)
            return row_idx

    logger.warning("Texte '%s' non trouvé.", search_text)
    return None


_structure_alerts_sent: set = set()


def _structure_email(message: str, alert: bool = True) -> None:
    """Prévient par mail d'un problème (alert=True) ou d'une modification automatique (alert=False) de la structure du
    Sheet, une seule fois par message et par exécution. N'échoue jamais."""
    if (message, alert) in _structure_alerts_sent:
        return
    _structure_alerts_sent.add((message, alert))
    try:
        from shared.notifier import send_sheet_structure_email
        send_sheet_structure_email([message], alert=alert)
    except Exception:
        logger.exception("Envoi du mail sur la structure du Sheet impossible.")


class _StyledGrid(list):
    """Grille de valeurs (get_all_values) qui sait aussi quelles lignes sont des plateformes ou des secteurs d'après la
    MISE EN FORME de leur libellé, voir row_kinds(). Une liste ordinaire en tout point par ailleurs."""

    def __init__(self, rows, worksheet=None):
        super().__init__(rows)
        self._worksheet = worksheet
        self._kinds_by_col = {}

    def row_kinds(self, col: int = 1):
        """{ligne 1-based: "platform" | "section"} pour la colonne `col` (1-based), ou None si la mise en forme est
        illisible ou ne contient aucune plateforme (l'appelant se rabat alors sur les listes de libellés).

        Une ligne de secteur ("Crowdlending", "Crowdlending savings"...) est en gras, police >= 11. Une ligne de
        plateforme est en gras, alignée à gauche, police <= 10, ni italique ni "Total ..." : les sociétés de prêt, les
        statuts et les lignes de données ne sont jamais en gras (ou alors alignés à droite, comme les "Total ...")."""
        if col in self._kinds_by_col:
            return self._kinds_by_col[col]
        kinds = None
        if self._worksheet is not None and len(self):
            try:
                letter = _col_letter(col)
                meta = _call_with_retry(
                    self._worksheet.spreadsheet.fetch_sheet_metadata,
                    {
                        "includeGridData": True,
                        "ranges": [f"'{self._worksheet.title}'!{letter}1:{letter}{len(self)}"],
                        "fields": "sheets(data(rowData(values(formattedValue,effectiveFormat(textFormat(bold,fontSize,italic),horizontalAlignment)))))",
                    },
                )
                row_data = meta["sheets"][0]["data"][0].get("rowData", [])
                kinds = {}
                for row_idx, row in enumerate(row_data, 1):
                    cells = row.get("values", [])
                    cell = cells[0] if cells else {}
                    text = (cell.get("formattedValue") or "").strip()
                    fmt = cell.get("effectiveFormat", {})
                    text_format = fmt.get("textFormat", {})
                    if not text or not text_format.get("bold"):
                        continue
                    if (text_format.get("fontSize") or 10) >= 11:
                        kinds[row_idx] = "section"
                    elif (
                        fmt.get("horizontalAlignment") == "LEFT"
                        and not text_format.get("italic")
                        and not text.casefold().startswith("total")
                    ):
                        kinds[row_idx] = "platform"
                if "platform" not in kinds.values():
                    _structure_email(f"Aucune plateforme reconnue d'après la mise en forme de l'onglet '{self._worksheet.title}' (colonne {letter}) - repli sur les listes de libellés du code.")
                    kinds = None
            except Exception as exc:
                logger.warning("Mise en forme de '%s' illisible (%s) - repli sur les listes de libellés.", self._worksheet.title, exc)
                _structure_email(f"Mise en forme de l'onglet '{self._worksheet.title}' illisible ({exc}) - repli sur les listes de libellés du code.")
                kinds = None
        self._kinds_by_col[col] = kinds
        return kinds


def _load_grid(worksheet):
    """worksheet.get_all_values() en une _StyledGrid (la mise en forme n'est lue qu'à la demande, voir row_kinds())."""
    return _StyledGrid(_call_with_retry(worksheet.get_all_values), worksheet)


def _label_kinds(grid, col: int = 1):
    """(noms de plateformes, noms de secteurs) de la colonne `col` (1-based) de `grid`, en minuscules : détectés par la
    mise en forme des libellés (aucune plateforme n'est à déclarer) ; à défaut, d'après les listes
    GEO_SECTION_BOUNDARY_LABELS / _DURATION_SECTION_LABELS."""
    kinds = grid.row_kinds(col) if isinstance(grid, _StyledGrid) else None
    if kinds:
        def label(row_idx):
            row = grid[row_idx - 1]
            text = row[col - 1].strip() if len(row) >= col else ""
            return re.sub(r"\s*\(.*?\)\s*$", "", text).strip().casefold()
        return (
            {label(i) for i, kind in kinds.items() if kind == "platform"},
            {label(i) for i, kind in kinds.items() if kind == "section"},
        )
    sections = set(_DURATION_SECTION_LABELS) | {"bourse"}
    return {label.casefold() for label in GEO_SECTION_BOUNDARY_LABELS} - sections, sections


def fill_current_month_amounts(
    platform: str, amounts: dict, section: str = "Crowdlending", skip_total: bool = False
):
    """
    `section` : libellé de la cellule sous laquelle chercher `platform`
    (ex. "Crowdlending" pour la plupart des plateformes, "Crowdlending
    savings" pour Monefit).

    `skip_total` : si True, n'écrit PAS `amounts["total"]` sur la ligne de
    la plateforme - utilisé pour un backfill d'un mois passé (via
    REPORT_DATE) : `total` reflète le solde/montant investi ACTUEL de la
    plateforme, pas une vraie donnée historique de ce mois-là (seul
    `gross_interest_received`, calculé sur une vraie plage de dates, a un
    sens pour un mois passé).
    """
    logger.info("Début mise à jour Google Sheet pour %s (section '%s')", platform, section)

    worksheet = get_latest_dashboard_worksheet(SPREADSHEET_ID, exact_year_only=True)
    if worksheet is None:
        logger.warning("Aucune feuille Dashboard de l'année - rien écrit pour %s.", platform)
        return

    # 1 seul appel API pour charger toute la feuille
    grid = _load_grid(worksheet)

    section_pos = find_cell_by_value(grid, section)
    if not section_pos:
        logger.warning("La section '%s' n'a pas été trouvée (feuille sans doute plus ancienne) - rien écrit pour %s.", section, platform)
        return

    section_row, section_col = section_pos

    current_month_cell = find_current_month_cell(grid, section_row)
    if not current_month_cell:
        logger.warning("La colonne du mois courant n'a pas été trouvée - rien écrit pour %s.", platform)
        return

    current_month_col = current_month_cell["col"]

    platform_row = find_first_cell_containing_below(
        grid, section_row, section_col, platform
    )
    if not platform_row:
        logger.warning("La plateforme '%s' n'a pas été trouvée sous '%s' - rien écrit.", platform, section)
        return

    total_amount = amounts.get("total", 0)
    gross_interest_received = amounts.get("gross_interest_received", 0)

    # "intérêts brut" used to always sit right below the platform's own
    # row (platform_row + 1) - BUG FIXÉ 2026-09-08: since 2 new rows
    # ("solde moyen pondéré investi"/"non investi") were inserted between
    # the platform's row and "intérêts brut" on the live Sheet, that fixed
    # offset now silently writes the interest figure into the wrong row.
    # Find it by label instead (falls back to the old fixed offset with a
    # warning if not found, e.g. an older Dashboard sheet without the new
    # rows). Bounded dynamically (stops at the next platform's own row,
    # see _platform_block_max_rows()) rather than a hardcoded row count.
    interest_row = find_rows_by_texts_below(
        grid, platform_row, section_col, ["intérêts brut"],
        max_rows=_platform_block_max_rows(grid, section_col, platform_row, platform),
    ).get("intérêts brut")
    if interest_row is None:
        logger.warning(
            "Ligne 'intérêts brut' non trouvée sous '%s' par recherche de libellé - "
            "utilisation de l'ancien comportement (ligne juste sous la plateforme).",
            platform,
        )
        interest_row = platform_row + 1

    if skip_total:
        if gross_interest_received is None:
            logger.warning("Intérêts indisponibles et total ignoré : rien écrit pour %s.", platform)
            return
        address = rowcol_to_a1(interest_row, current_month_col)
        logger.info(
            "skip_total=True (mois non courant) : écriture uniquement des intérêts = %s (%s), total ignoré",
            gross_interest_received, address,
        )
        _call_with_retry(
            worksheet.update,
            address,
            [[gross_interest_received]],
            value_input_option="USER_ENTERED"
        )
        logger.info("Mise à jour terminée pour %s (%s écrit, total ignoré)", platform, address)
        return

    total_a1 = rowcol_to_a1(platform_row, current_month_col)
    interest_a1 = rowcol_to_a1(interest_row, current_month_col)

    logger.info(
        "Préparation écriture : %s / total = %s (%s), intérêts = %s (%s)",
        platform, total_amount, total_a1, gross_interest_received, interest_a1,
    )

    updates = [{"range": total_a1, "values": [[total_amount]]}]
    if gross_interest_received is None:
        logger.warning("Intérêts indisponibles pour %s : cellule %s laissée intacte.", platform, interest_a1)
    else:
        updates.append({"range": interest_a1, "values": [[gross_interest_received]]})

    _call_with_retry(worksheet.batch_update, updates, value_input_option="USER_ENTERED")

    logger.info("Mise à jour terminée pour %s (total %s, intérêts %s)", platform, total_a1, interest_a1)


def fill_current_month_amounts_with_labels(
    platform: str, total, labeled_amounts: dict, section: str = "Crowdlending",
    skip_total: bool = False,
):
    """Like fill_current_month_amounts(), but for a platform whose block has
    been split into several individually-labeled sub-rows instead of a
    single merged row directly below the platform (fill_current_month_amounts()
    always assumes THAT shape - it would silently write into the wrong row
    otherwise). Writes `total` directly onto the platform's own row, then
    writes each `labeled_amounts` entry (label -> amount) to its own
    dedicated sub-row found below the platform's row, using the same
    label-matching mechanism as fill_current_month_bonus_breakdown()/
    find_rows_by_texts_below() (case-insensitive substring, bounded
    dynamically via _platform_block_max_rows() so it stops at whichever
    comes first: the label being found, or the next platform's own row -
    no more hardcoded `max_rows` to keep in sync by hand).

    Added for Mintos (2026-07-29): its block was split from a single
    "intérêts brut" row into "en cours prêts" / "en cours obligations" /
    "intérêts brut prêts" / "intérêts brut obligations".
    """
    logger.info("Début mise à jour Google Sheet (par labels) pour %s (section '%s')", platform, section)

    worksheet = get_latest_dashboard_worksheet(SPREADSHEET_ID, exact_year_only=True)
    if worksheet is None:
        logger.warning("Aucune feuille Dashboard de l'année - rien écrit pour %s.", platform)
        return

    grid = _load_grid(worksheet)

    section_pos = find_cell_by_value(grid, section)
    if not section_pos:
        logger.warning("La section '%s' n'a pas été trouvée (feuille sans doute plus ancienne) - rien écrit pour %s.", section, platform)
        return

    section_row, section_col = section_pos

    current_month_cell = find_current_month_cell(grid, section_row)
    if not current_month_cell:
        logger.warning("La colonne du mois courant n'a pas été trouvée - rien écrit pour %s.", platform)
        return

    current_month_col = current_month_cell["col"]

    platform_row = find_first_cell_containing_below(
        grid, section_row, section_col, platform
    )
    if not platform_row:
        logger.warning("La plateforme '%s' n'a pas été trouvée sous '%s' - rien écrit.", platform, section)
        return

    if skip_total:
        updates = []
        logger.info("skip_total=True (mois non courant) : total non écrit pour %s", platform)
    else:
        updates = [{"range": rowcol_to_a1(platform_row, current_month_col), "values": [[total]]}]
        logger.info("Préparation écriture : %s / total = %s", platform, total)

    labels = list(labeled_amounts.keys())
    rows_by_label = find_rows_by_texts_below(
        grid, platform_row, section_col, labels,
        max_rows=_platform_block_max_rows(grid, section_col, platform_row, platform),
    )

    missing = [label for label in labels if label not in rows_by_label]
    if missing:
        logger.warning(
            "Ligne(s) non trouvée(s) pour %s (ignorée(s), pas de valeur écrite) : %s",
            platform, missing
        )

    for label, row in rows_by_label.items():
        amount = labeled_amounts[label]
        address = rowcol_to_a1(row, current_month_col)
        updates.append({"range": address, "values": [[amount]]})
        logger.info("Préparation écriture : %s / %s = %s (%s)", platform, label, amount, address)

    if not updates:
        logger.info("Rien à écrire pour %s (par labels) - aucune mise à jour envoyée", platform)
        return

    _call_with_retry(worksheet.batch_update, updates, value_input_option="USER_ENTERED")

    logger.info("Mise à jour terminée pour %s (par labels)", platform)


def fill_current_month_bonus_breakdown(platform: str, breakdown: dict, section: str = "Crowdlending"):
    """Write this month's bonus/cashback/contest figures (now a single
    "Bonus" row per platform) and the other labelled sub-rows (XIRR, Cash
    drag, ...) under a platform's block.

    `breakdown` : dict mapping the exact sub-row label (case-insensitive,
    substring-matched, same convention as find_rows_by_texts_below) to the
    amount to write, e.g. {"Bonus": 12.3}. The "Bonus" label is only
    accepted on a row whose text is exactly "Bonus" (never "XIRR Bonus"
    or similar). Only the labels present in `breakdown` are looked up/
    written.

    No more hardcoded `max_rows`: the search below the platform's own row
    is bounded dynamically via _platform_block_max_rows(), so it stops at
    whichever comes first - the label being found, or the next platform's
    own row (GEO_SECTION_BOUNDARY_LABELS) - instead of a per-platform
    magic number that needed bumping by hand every time a row was
    inserted (a recurring source of bugs, see the block layout comments
    this replaced in each *_diversification.py caller).
    """
    logger.info("Début mise à jour de la répartition bonus/cashback/concours pour %s (section '%s')", platform, section)

    worksheet = get_latest_dashboard_worksheet(SPREADSHEET_ID, exact_year_only=True)
    if worksheet is None:
        logger.warning("Aucune feuille Dashboard de l'année - rien écrit pour %s.", platform)
        return

    # 1 seul appel API pour charger toute la feuille
    grid = _load_grid(worksheet)

    section_pos = find_cell_by_value(grid, section)
    if not section_pos:
        logger.warning("La section '%s' n'a pas été trouvée (feuille sans doute plus ancienne) - rien écrit pour %s.", section, platform)
        return

    section_row, section_col = section_pos

    current_month_cell = find_current_month_cell(grid, section_row)
    if not current_month_cell:
        logger.warning("La colonne du mois courant n'a pas été trouvée - rien écrit pour %s.", platform)
        return

    current_month_col = current_month_cell["col"]

    platform_row = find_first_cell_containing_below(
        grid, section_row, section_col, platform
    )
    if not platform_row:
        logger.warning("La plateforme '%s' n'a pas été trouvée sous '%s' - rien écrit.", platform, section)
        return

    labels = list(breakdown.keys())
    rows_by_label = find_rows_by_texts_below(
        grid, platform_row, section_col, labels,
        max_rows=_platform_block_max_rows(grid, section_col, platform_row, platform),
    )

    missing = [label for label in labels if label not in rows_by_label]
    for label in list(rows_by_label):
        cell_text = (grid[rows_by_label[label] - 1][section_col - 1] or "").strip().lower()
        if label.strip().lower() == "bonus" and cell_text != "bonus":
            logger.warning("Ligne 'Bonus' exacte non trouvée pour %s (trouvé '%s') - ignorée.", platform, cell_text)
            del rows_by_label[label]
            missing.append(label)
    if missing:
        logger.warning(
            "Ligne(s) non trouvée(s) pour %s (ignorée(s), pas de valeur écrite) : %s",
            platform, missing
        )

    updates = []
    for label, row in rows_by_label.items():
        amount = breakdown.get(label, 0)
        address = rowcol_to_a1(row, current_month_col)
        updates.append({"range": address, "values": [[amount]]})
        logger.info("Préparation écriture : %s / %s = %s (%s)", platform, label, amount, address)

    if not updates:
        logger.warning("Aucune ligne trouvée pour %s, rien à écrire.", platform)
        return

    _call_with_retry(worksheet.batch_update, updates, value_input_option="USER_ENTERED")

    logger.info("Mise à jour de la répartition bonus/cashback/concours terminée pour %s.", platform)


def find_rows_by_texts_below(grid, start_row, start_col, texts: list, max_rows: int = None):
    """
    Cherche plusieurs textes en une seule passe (en mémoire) sous `start_row`,
    dans la colonne `start_col` (1-based). Recherche insensible à la casse,
    par sous-chaîne (comme find_first_cell_containing_below).
    Retourne un dict {texte_original: row_idx} pour les textes trouvés.

    `max_rows` : si fourni, borne la recherche aux `max_rows` lignes situées
    juste sous `start_row` (pour ne jamais déborder sur un bloc suivant qui
    contiendrait par coïncidence un texte similaire plus bas dans la
    feuille). Sans borne (comportement historique), la recherche continue
    jusqu'à la fin de la feuille.
    """
    remaining = {t.lower().strip(): t for t in texts}
    found = {}

    last_row = len(grid) if max_rows is None else min(len(grid), start_row + max_rows)

    for row_idx in range(start_row + 1, last_row + 1):
        if not remaining:
            break

        row = grid[row_idx - 1]

        if start_col - 1 >= len(row):
            continue

        value = row[start_col - 1]

        if not value:
            continue

        value_lower = value.lower().strip()

        # Une ligne n'est attribuée qu'à UNE clé : l'égalité exacte d'abord, sinon la clé
        # la plus longue (ex. "cash drag brut %" ne doit pas aussi capter "cash drag brut").
        # "bonus" ne doit jamais capter une ligne comme "intérêts brut avec bonus" (la vraie ligne vient plus bas).
        candidates = [key for key in remaining if key in value_lower and (key != "bonus" or value_lower == "bonus")]
        if not candidates:
            continue
        key = value_lower if value_lower in candidates else max(candidates, key=len)
        original_text = remaining.pop(key)
        found[original_text] = row_idx
        logger.info(
            "Loan originator trouvé : '%s' -> ligne %s",
            original_text,
            row_idx
        )

    if remaining:
        logger.warning(
            "Loan originators non trouvés : %s",
            list(remaining.values())
        )

    return found

# REPLI uniquement : la fin du bloc d'une plateforme est détectée par la mise en forme des libellés (gras = plateforme
# ou secteur, voir _StyledGrid.row_kinds / _label_kinds) ; cette liste ne sert que si la mise en forme est illisible.
# Historique : "Bienprêter" manquait de la liste (2026-08-01) et le zero-fill d'Afranga avalait tout son bloc - un
# nouvel oubli de ce genre n'est plus possible avec la détection par mise en forme.
GEO_SECTION_BOUNDARY_LABELS = [
    "Afranga", "Bienprêter", "Iuvo", "Lendermarket", "Loanch", "Mintos", "Peerberry",
    "Swaper", "Monefit", "Go & Grow", "Lande", "Bricks", "Nectaro", "Debitum",
    "Income Marketplace", "Twino", "Crowdlending agricole", "Crowdfunding immobilier", "Bourse",
]


def _section_reference_updates(grid, geo_col: int, geo_row: int, platform_row: int, platform: str, country_cols) -> list:
    """Si la ligne juste au-dessus de la plateforme est une ligne de section ("Crowdlending savings", "Crowdlending
    agricole"...), renvoi vers la ligne de la plateforme (=D124) dans chaque colonne de `country_cols` encore vide
    de cette ligne de section : sans lui, le "Total" du pays omettrait la plateforme."""
    section_row = platform_row - 1
    section_cells = grid[section_row - 1] if section_row > geo_row else []
    section_name = section_cells[geo_col - 1].strip().casefold() if geo_col - 1 < len(section_cells) else ""
    _, section_names = _label_kinds(grid, geo_col)
    # Les sections "Crowdlending" (total général) et "Crowdlending savings" ont toujours été laissées telles quelles.
    if not (section_name.startswith("crowd") and section_name in section_names - {"crowdlending", "crowdlending savings"}):
        return []
    updates = []
    for country_col in sorted(country_cols):
        if country_col > len(section_cells) or not section_cells[country_col - 1].strip():
            updates.append({
                "range": rowcol_to_a1(section_row, country_col),
                "values": [[f"={_col_letter(country_col)}{platform_row}"]],
            })
            logger.info("Ligne de section '%s' : renvoi vers '%s' ajouté en colonne %s.", section_name, platform, _col_letter(country_col))
    return updates


def _find_geo_block_end_row(grid, geo_row: int, geo_col: int, platform_row: int, platform: str) -> int:
    """Retourne la ligne (1-based) qui marque la fin du bloc de sociétés de
    prêt du `platform` donné (première ligne strictement en dessous de
    `platform_row` qui n'en fait plus partie) : soit la première ligne
    correspondant à une autre étiquette de GEO_SECTION_BOUNDARY_LABELS,
    soit la 2e ligne vide consécutive (nom vide dans la colonne géo), soit
    la fin de la feuille si rien de tout ça n'est trouvé.
    """
    candidate_rows = []

    kinds = grid.row_kinds(geo_col) if isinstance(grid, _StyledGrid) else None
    if kinds:
        # Mise en forme : la fin du bloc est la ligne de plateforme ou de secteur suivante (gras), sans liste de noms.
        next_row = next((row for row in sorted(kinds) if row > platform_row), None)
        if next_row:
            candidate_rows.append(next_row)
    else:
        for label in GEO_SECTION_BOUNDARY_LABELS:
            if label == platform:
                continue
            row = find_first_cell_containing_below(grid, platform_row, geo_col, label)
            if row and row > platform_row:
                candidate_rows.append(row)

    blank_streak = 0
    for row_idx in range(platform_row + 1, len(grid) + 1):
        row = grid[row_idx - 1]
        name = row[geo_col - 1].strip() if geo_col - 1 < len(row) else ""
        if name:
            blank_streak = 0
            continue
        blank_streak += 1
        if blank_streak >= 2:
            candidate_rows.append(row_idx - 1)
            break

    if not candidate_rows:
        return len(grid) + 1

    return min(candidate_rows)


def _platform_block_max_rows(grid, col: int, platform_row: int, platform: str) -> int:
    """Dynamic replacement for a hardcoded `max_rows` value passed to
    find_rows_by_texts_below(): reuses _find_geo_block_end_row()'s boundary
    detection (stop at the next platform's own row, per
    GEO_SECTION_BOUNDARY_LABELS, or 2 consecutive blank cells, or end of
    sheet) so a label search below a platform's row in the "Crowdlending"
    section can never bleed into the next platform's block, without a
    per-platform magic number that needed bumping by hand every time a row
    was inserted."""
    end_row = _find_geo_block_end_row(grid, platform_row, col, platform_row, platform)
    return end_row - platform_row - 1


def _zero_fill_missing_geo_rows(grid, geo_row: int, geo_col: int, target_col: int, platform: str, written_names) -> list:
    """Pour le bloc de sociétés de prêt du `platform` donné sous
    'Répartition géographique', prépare une écriture de 0 pour chaque
    ligne ayant un nom non vide qui n'est PAS dans `written_names` (une
    société de prêt déjà listée dans le tableau mais sans investissement
    actuel ce mois-ci) - pour éviter de laisser une ancienne valeur
    périmée d'un mois précédent au lieu d'un 0 explicite.
    """
    platform_row = find_first_cell_containing_below(grid, geo_row, geo_col, platform)
    if not platform_row:
        logger.warning(
            "Zero-fill 'Répartition géographique' ignoré : la plateforme "
            "'%s' n'a pas été trouvée sous 'Répartition géographique'.",
            platform,
        )
        return []

    end_row = _find_geo_block_end_row(grid, geo_row, geo_col, platform_row, platform)

    updates = []
    for row_idx in range(platform_row + 1, end_row):
        row = grid[row_idx - 1]
        name = row[geo_col - 1].strip() if geo_col - 1 < len(row) else ""
        # La ligne "non investi" (ajoutée 2026-08-10) n'est pas une société
        # de prêt - elle est alimentée séparément par
        # fill_geographic_repartition_uninvested_amount(), jamais mise à 0
        # ici (elle ne fait pas partie de `written_names` puisque ce n'est
        # pas un loan originator).
        if not name or name in written_names or name.lower() == "non investi":
            continue

        address = rowcol_to_a1(row_idx, target_col)
        updates.append({
            "range": address,
            "values": [[0]],
        })
        logger.info(
            "Zero-fill '%s' : '%s' n'a pas d'investissement actuel -> %s = 0",
            platform, name, address
        )

    return updates


def fill_geographic_repartition_uninvested_amount(platform: str, amount):
    """Écrit `amount` (le solde non investi/disponible de `platform`,
    c'est-à-dire l'argent déposé mais pas encore prêté) sur la ligne
    "non investi" trouvée juste sous la ligne de `platform`, dans la
    section "Répartition géographique" (colonne total, geo_col + 1 - même
    colonne que fill_geographic_repartition_amounts()).

    Ajoutée 2026-08-10 : l'utilisateur a inséré une ligne "non investi"
    sous chaque plateforme de cette section (sauf Monefit et Go & Grow,
    qui n'ont pas de bloc de sociétés de prêt/pays et ne sont donc jamais
    passées à cette fonction). Recherche bornée à 3 lignes sous la ligne
    de la plateforme (le layout réel a toujours "non investi" en tout
    premier, juste en dessous) pour ne jamais confondre avec une société
    de prêt qui porterait un nom similaire plus bas dans le bloc.
    """
    logger.info("Début mise à jour 'non investi' pour %s (%s)", platform, amount)

    worksheet = get_worksheet_by_name("Répartition géographique")
    grid = _load_grid(worksheet)

    geo_pos = find_cell_by_value(grid, "Répartition géographique")
    if not geo_pos:
        logger.warning("Section 'Répartition géographique' non trouvée - 'non investi' non écrit pour %s.", platform)
        return
    geo_row, geo_col = geo_pos

    platform_row = find_first_cell_containing_below(grid, geo_row, geo_col, platform)
    if not platform_row:
        logger.warning("Plateforme '%s' non trouvée sous 'Répartition géographique' - 'non investi' non écrit.", platform)
        return

    uninvested_row = find_rows_by_texts_below(
        grid, platform_row, geo_col, ["non investi"],
        max_rows=_platform_block_max_rows(grid, geo_col, platform_row, platform),
    ).get("non investi")
    if not uninvested_row:
        logger.warning(
            "Ligne 'non investi' non trouvée sous '%s' - rien n'a été écrit.", platform
        )
        return

    address = rowcol_to_a1(uninvested_row, geo_col + 1)
    _call_with_retry(worksheet.update, address, [[amount]], value_input_option="USER_ENTERED")
    logger.info("Mise à jour 'non investi' terminée pour %s : %s = %s", platform, address, amount)


def get_geographic_repartition_uninvested_amounts(platforms: list) -> dict:
    """Relit (une seule lecture de la feuille) la ligne "non investi" déjà
    écrite par fill_geographic_repartition_uninvested_amount() pour chaque
    plateforme de `platforms`, sous "Répartition géographique" - utilisé par
    le mail récapitulatif de fin de workflow GitHub (send_diversification_
    recap_email.py) pour lister les montants non investis de toutes les
    plateformes déjà passées ce run.

    Retourne {platform: float} pour chaque plateforme dont la ligne "non
    investi" a été trouvée et parsée avec succès ; les plateformes absentes
    (ligne non trouvée, ou cellule vide/non-parsable) sont simplement omises
    du dict.
    """
    worksheet = get_worksheet_by_name("Répartition géographique")
    grid = _load_grid(worksheet)

    geo_pos = find_cell_by_value(grid, "Répartition géographique")
    if not geo_pos:
        raise RuntimeError("La section 'Répartition géographique' n'a pas été trouvée.")
    geo_row, geo_col = geo_pos

    amounts = {}
    for platform in platforms:
        platform_row = find_first_cell_containing_below(grid, geo_row, geo_col, platform)
        if not platform_row:
            logger.warning("Plateforme '%s' non trouvée sous 'Répartition géographique'.", platform)
            continue

        uninvested_row = find_rows_by_texts_below(
            grid, platform_row, geo_col, ["non investi"],
            max_rows=_platform_block_max_rows(grid, geo_col, platform_row, platform),
        ).get("non investi")
        if not uninvested_row:
            logger.warning("Ligne 'non investi' non trouvée sous '%s'.", platform)
            continue

        row = grid[uninvested_row - 1]
        raw = row[geo_col] if geo_col < len(row) else ""
        amount = _parse_french_amount(raw)
        if amount is None:
            logger.warning("Montant 'non investi' de '%s' vide/non-parsable (%r).", platform, raw)
            continue

        amounts[platform] = amount

    return amounts


# Code ISO2 -> nom de pays tel qu'écrit dans les en-têtes de colonnes pays de
# "Répartition géographique".
ISO2_TO_FRENCH_COUNTRY = {
    "ZA": "Afrique du Sud", "DE": "Allemagne", "AR": "Argentine",
    "AU": "Australie", "BR": "Brésil", "BG": "Bulgarie", "CA": "Canada",
    "CN": "Chine", "CY": "Chypre", "CO": "Colombie", "KR": "Corée du Sud",
    "HR": "Croatie", "DK": "Danemark", "ES": "Espagne", "EE": "Estonie",
    "US": "États-Unis", "FI": "Finlande", "FR": "France", "IN": "Inde",
    "ID": "Indonésie", "IT": "Italie", "JP": "Japon", "KZ": "Kazakhstan",
    "LV": "Lettonie", "LT": "Lituanie", "MY": "Malaisie", "MX": "Mexique",
    "NL": "Pays Bas", "PL": "Pologne", "PE": "Pérou", "CZ": "République tchèque",
    "RO": "Roumanie", "GB": "Royaume-Uni", "SE": "Suède", "TW": "Taïwan",
    "TH": "Thaïlande",
    "AL": "Albanie", "AM": "Arménie", "AT": "Autriche", "AZ": "Azerbaïdjan",
    "BA": "Bosnie-Herzégovine", "BD": "Bangladesh", "BE": "Belgique",
    "BY": "Biélorussie", "CH": "Suisse", "CL": "Chili", "CR": "Costa Rica",
    "EG": "Égypte", "GE": "Géorgie", "GH": "Ghana", "GR": "Grèce",
    "HK": "Hong Kong", "HU": "Hongrie", "IE": "Irlande", "IL": "Israël",
    "IS": "Islande", "KE": "Kenya", "LK": "Sri Lanka", "LU": "Luxembourg",
    "MA": "Maroc", "MD": "Moldavie", "ME": "Monténégro", "MK": "Macédoine du Nord",
    "MT": "Malte", "NG": "Nigeria", "NO": "Norvège", "NZ": "Nouvelle-Zélande",
    "PH": "Philippines", "PK": "Pakistan", "PT": "Portugal", "RS": "Serbie",
    "RU": "Russie", "SA": "Arabie saoudite", "SG": "Singapour", "SI": "Slovénie",
    "SK": "Slovaquie", "TN": "Tunisie", "TR": "Turquie", "UA": "Ukraine",
    "UY": "Uruguay", "UZ": "Ouzbékistan", "VN": "Vietnam", "XK": "Kosovo",
}

# Noms de pays anglais (pages et API des plateformes) -> code ISO2 ; voir french_country_name().
ENGLISH_COUNTRY_TO_ISO2 = {
    "south africa": "ZA", "germany": "DE", "argentina": "AR", "australia": "AU", "brazil": "BR", "bulgaria": "BG",
    "canada": "CA", "china": "CN", "cyprus": "CY", "colombia": "CO", "south korea": "KR", "croatia": "HR",
    "denmark": "DK", "spain": "ES", "estonia": "EE", "united states": "US", "usa": "US", "finland": "FI",
    "france": "FR", "india": "IN", "indonesia": "ID", "italy": "IT", "japan": "JP", "kazakhstan": "KZ",
    "latvia": "LV", "lithuania": "LT", "malaysia": "MY", "mexico": "MX", "netherlands": "NL", "poland": "PL",
    "peru": "PE", "czech republic": "CZ", "czechia": "CZ", "romania": "RO", "united kingdom": "GB", "uk": "GB", "great britain": "GB",
    "sweden": "SE", "taiwan": "TW", "thailand": "TH", "albania": "AL", "armenia": "AM", "austria": "AT",
    "azerbaijan": "AZ", "bosnia and herzegovina": "BA", "bangladesh": "BD", "belgium": "BE", "belarus": "BY",
    "switzerland": "CH", "chile": "CL", "costa rica": "CR", "egypt": "EG", "georgia": "GE", "ghana": "GH",
    "greece": "GR", "hong kong": "HK", "hungary": "HU", "ireland": "IE", "israel": "IL", "iceland": "IS",
    "kenya": "KE", "sri lanka": "LK", "luxembourg": "LU", "morocco": "MA", "moldova": "MD", "montenegro": "ME",
    "north macedonia": "MK", "malta": "MT", "nigeria": "NG", "norway": "NO", "new zealand": "NZ",
    "philippines": "PH", "pakistan": "PK", "portugal": "PT", "serbia": "RS", "russia": "RU",
    "saudi arabia": "SA", "singapore": "SG", "slovenia": "SI", "slovakia": "SK", "tunisia": "TN",
    "turkey": "TR", "ukraine": "UA", "uruguay": "UY", "uzbekistan": "UZ", "vietnam": "VN", "kosovo": "XK",
    "united arab emirates": "AE", "uae": "AE", "holland": "NL", "the netherlands": "NL", "macedonia": "MK",
    "republic of north macedonia": "MK", "bosnia & herzegovina": "BA", "bosnia": "BA", "turkiye": "TR",
    "russian federation": "RU", "korea": "KR", "republic of korea": "KR", "united states of america": "US",
    "the united states": "US", "hong kong sar": "HK",
}


def french_country_name(raw) -> str | None:
    """Nom français (tel qu'écrit dans les en-têtes de 'Répartition géographique') d'un pays donné par une plateforme :
    code ISO2 ("PL"), nom anglais ("Poland") ou nom français. None si inconnu - jamais deviné."""
    value = str(raw or "").strip()
    if not value:
        return None
    if len(value) == 2 and value.upper() in ISO2_TO_FRENCH_COUNTRY:
        return ISO2_TO_FRENCH_COUNTRY[value.upper()]
    iso2 = ENGLISH_COUNTRY_TO_ISO2.get(value.casefold())
    if iso2:
        return ISO2_TO_FRENCH_COUNTRY[iso2]
    key = _country_sort_key(value)
    return next((french for french in ISO2_TO_FRENCH_COUNTRY.values() if _country_sort_key(french) == key), None)


def country_name_key(name) -> str:
    """Clé de rapprochement tolérante (casse, accents, ponctuation, espaces) entre le nom d'une société et celui
    publié par une plateforme."""
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode().lower())


def with_countries(companies: list, countries_by_name: dict) -> list:
    """`companies` ([{"name", "amount"}]) avec le "country" (nom français) trouvé dans `countries_by_name`
    ({country_name_key(société): pays}); les sociétés sans correspondance sont laissées telles quelles."""
    result = []
    for company in companies:
        country = countries_by_name.get(country_name_key(company.get("name")))
        result.append({**company, "country": country} if country and not company.get("country") else company)
    return result


def _geo_country_column_of(grid, geo_row: int, geo_col: int, country):
    """Colonne (1-based) du pays `country` dans la ligne d'en-tête de
    'Répartition géographique' (colonnes après la colonne total), ou None."""
    country = _country_sort_key(country or "")
    if not country:
        return None
    header_row = grid[geo_row - 1]
    for col_idx in range(geo_col + 2, len(header_row) + 1):
        if _country_sort_key(header_row[col_idx - 1]) == country:
            return col_idx
    return None


_COUNTRY_ALIASES = {
    "tchequie": "republique tcheque", "macedoine": "macedoine du nord", "bosnie": "bosnie herzegovine",
    "usa": "etats unis", "holland": "pays bas", "hollande": "pays bas",
}


def _country_sort_key(name: str) -> str:
    """Clé de comparaison/tri d'un pays : sans accents, casse, ni différence tiret/espace/apostrophe
    (ex. 'États-Unis' se range après 'Estonie' ; 'Pays-Bas', 'Pays Bas' et 'Hollande' sont le même pays)."""
    decomposed = unicodedata.normalize("NFD", name.strip().casefold())
    stripped = "".join(char for char in decomposed if not unicodedata.combining(char))
    key = " ".join(re.split(r"[\s\-'’]+", stripped)).strip()
    return _COUNTRY_ALIASES.get(key, key)


# En-têtes à droite des pays qui ne sont pas des pays : ils bornent le bloc trié.
_GEO_NON_COUNTRY_HEADERS = {"total", "totaux"}
_SAME_ROW_RANGE = re.compile(r"(\$?)([A-Z]{1,3})(\$?)(\d+):(\$?)([A-Z]{1,3})(\$?)(\d+)")
_SINGLE_CELL_REFERENCE = re.compile(r"^=\$?[A-Z]{1,3}\$?\d+$")


def _ensure_geo_country_columns(worksheet, grid, geo_row: int, geo_col: int, countries, context: str = "", issues: list | None = None) -> list:
    """Crée les colonnes pays manquantes (voir _create_geo_country_columns) et prévient par mail de chaque colonne
    créée (`context` = plateforme à l'origine de l'ajout). Un échec en cours de route n'est pas fatal : il est
    ajouté à `issues` (le pays concerné est alors signalé comme introuvable par la suite) et la grille est relue."""
    added_columns = []
    issues = issues if issues is not None else []
    try:
        return _create_geo_country_columns(worksheet, grid, geo_row, geo_col, countries, added_columns, issues)
    except Exception as exc:
        logger.exception("Création de colonne pays dans 'Répartition géographique' interrompue.")
        issues.append(f"Création d'une colonne pays interrompue ({exc}) - vérifier l'onglet 'répartition géographique'.")
        return _load_grid(worksheet)
    finally:
        if added_columns:
            _notify_geo_columns_added(added_columns, context)


def _create_geo_country_columns(worksheet, grid, geo_row: int, geo_col: int, countries, added_columns: list, issues: list) -> list:
    """Crée dans 'Répartition géographique' une colonne pour chaque pays de `countries` absent des en-têtes
    (ligne `geo_row`, à partir de geo_col + 2), à la bonne place pour garder l'ordre alphabétique croissant de
    gauche à droite. La colonne est insérée (elle hérite du format de sa voisine) et reçoit, sur chaque ligne
    où la colonne voisine porte une formule d'agrégat (sommes de plateforme, total "Crowdlending", total général...),
    cette même formule recopiée en références relatives. Ne sont pas recopiés : les formules "=$C<ligne>" (pays
    d'une société, qui renvoient au total de sa propre ligne), les montants saisis, et les renvois vers une seule
    cellule posés seulement là où la ligne du dessous a un montant (voir is_copyable) - ils sont écrits ensuite par
    le bot, ou à la main pour les répartitions en pourcentage.

    Remplit `added_columns` avec (pays, lettre de colonne) pour chaque colonne créée.
    Retourne la grille relue si au moins une colonne a été créée, sinon `grid` inchangée."""
    existing = {_country_sort_key(name) for name in grid[geo_row - 1][geo_col + 1:] if name.strip()}
    missing = {}
    for country in countries:
        country = (country or "").strip()
        if country and _country_sort_key(country) not in existing:
            missing.setdefault(_country_sort_key(country), country)

    own_total_reference = re.compile(rf"^=\$?{_col_letter(geo_col + 1)}\$?\d+$", re.IGNORECASE)
    for country in sorted(missing.values(), key=_country_sort_key):
        block = []  # (colonne 1-based, nom) des pays contigus à droite du total
        for col_idx in range(geo_col + 2, len(grid[geo_row - 1]) + 1):
            name = grid[geo_row - 1][col_idx - 1].strip()
            if not name or name.casefold() in _GEO_NON_COUNTRY_HEADERS:
                break
            block.append((col_idx, name))
        if not block:
            logger.warning("Aucune colonne pays trouvée : colonne '%s' non ajoutée.", country)
            issues.append(f"Aucune colonne pays trouvée : colonne '{country}' non ajoutée.")
            break

        key = _country_sort_key(country)
        insert_col = next((col_idx for col_idx, name in block if _country_sort_key(name) > key), block[-1][0] + 1)
        has_left_country = insert_col > block[0][0]
        dest = insert_col - 1
        source_before = insert_col - 2 if has_left_country else insert_col - 1
        source_after = source_before if has_left_country else source_before + 1

        formulas = _call_with_retry(worksheet.get_all_values, value_render_option=ValueRenderOption.formula)

        def is_copyable(row_idx: int, row: list) -> bool:
            if row_idx == geo_row or source_before >= len(row) or not isinstance(row[source_before], str):
                return False
            formula = row[source_before].replace(" ", "")
            if not formula.startswith("=") or own_total_reference.match(formula):
                return False
            if not _SINGLE_CELL_REFERENCE.match(formula):
                return True  # somme / total : présent dans toutes les colonnes pays
            # Renvoi vers une seule cellule (ex. "=D136" d'une ligne de section) : posé seulement dans les pays où
            # la ligne du dessous a un montant. Les lignes quasi toutes renseignées ("Crowdfunding immobilier") sont
            # recopiées, les lignes éparses ("Crowdlending savings", "Crowdlending agricole") sont laissées vides.
            filled = sum(1 for col_idx, _ in block if col_idx - 1 < len(row) and row[col_idx - 1] not in ("", None))
            return filled * 2 >= len(block)

        formula_rows = [row_idx for row_idx, row in enumerate(formulas, start=1) if is_copyable(row_idx, row)]
        ranges = []
        for row_idx in formula_rows:
            if ranges and ranges[-1][1] == row_idx - 1:
                ranges[-1][1] = row_idx
            else:
                ranges.append([row_idx, row_idx])

        # Les totaux de la colonne total qui couvrent tous les pays d'une ligne (ex. "=SUM(D2:AM2)") ne s'étendent
        # pas d'eux-mêmes quand la colonne est insérée juste avant leur 1re ou juste après leur dernière colonne.
        first_letter, new_last_letter = _col_letter(block[0][0]), _col_letter(block[-1][0] + 1)
        old_last_letter = _col_letter(block[-1][0])

        def widen_country_span(match):
            if (match.group(2), match.group(6)) != (first_letter, old_last_letter) or match.group(4) != match.group(8):
                return match.group(0)
            return f"{match.group(1)}{first_letter}{match.group(3)}{match.group(4)}:{match.group(5)}{new_last_letter}{match.group(7)}{match.group(8)}"

        widened_totals = []
        for row_idx, row in enumerate(formulas, start=1):
            cell = row[geo_col] if geo_col < len(row) else None
            if isinstance(cell, str) and cell.startswith("="):
                widened = _SAME_ROW_RANGE.sub(widen_country_span, cell)
                if widened != cell:
                    widened_totals.append({"range": rowcol_to_a1(row_idx, geo_col + 1), "values": [[widened]]})

        def column_range(first_row: int, last_row: int, column: int) -> dict:
            return {
                "sheetId": worksheet.id, "startRowIndex": first_row - 1, "endRowIndex": last_row,
                "startColumnIndex": column, "endColumnIndex": column + 1,
            }

        requests = [{"insertDimension": {
            "range": {"sheetId": worksheet.id, "dimension": "COLUMNS", "startIndex": dest, "endIndex": dest + 1},
            "inheritFromBefore": has_left_country,  # Google exige l'héritage pour une insertion après la dernière colonne
        }}]
        for first_row, last_row in ranges:
            requests.append({"copyPaste": {
                "source": column_range(first_row, last_row, source_after),
                "destination": column_range(first_row, last_row, dest),
                "pasteType": "PASTE_FORMULA",
            }})
        requests.append({"updateCells": {
            "range": column_range(geo_row, geo_row, dest),
            "rows": [{"values": [{"userEnteredValue": {"stringValue": country}}]}],
            "fields": "userEnteredValue",
        }})
        logger.info(
            "Ajout de la colonne pays '%s' en %s dans 'Répartition géographique' (%d formule(s) recopiée(s)).",
            country, _col_letter(insert_col), len(formula_rows),
        )
        _call_with_retry(worksheet.client.batch_update, worksheet.spreadsheet_id, {"requests": requests})
        if widened_totals:
            _call_with_retry(worksheet.batch_update, widened_totals, value_input_option="USER_ENTERED")
        _extend_edge_banded_ranges(worksheet, dest, issues)
        added_columns.append((country, _col_letter(insert_col)))
        grid = _load_grid(worksheet)

    return grid


def _extend_edge_banded_ranges(worksheet, dest: int, issues: list) -> None:
    """Les alternances de couleurs ('bandedRanges') ne s'étendent pas quand la colonne est insérée juste après
    leur dernière colonne (pays ajouté en fin de liste) : on les élargit à la nouvelle colonne."""
    try:
        metadata = _call_with_retry(worksheet.spreadsheet.fetch_sheet_metadata)
        requests = []
        for sheet in metadata.get("sheets", []):
            if sheet["properties"]["sheetId"] != worksheet.id:
                continue
            for banded in sheet.get("bandedRanges", []):
                banded_range = banded.get("range", {})
                if banded_range.get("endColumnIndex") == dest and banded_range.get("startColumnIndex", 0) < dest:
                    requests.append({"updateBanding": {
                        "bandedRange": {"bandedRangeId": banded["bandedRangeId"],
                                        "range": {**banded_range, "endColumnIndex": dest + 1}},
                        "fields": "range",
                    }})
        if requests:
            _call_with_retry(worksheet.client.batch_update, worksheet.spreadsheet_id, {"requests": requests})
    except Exception:
        logger.exception("Extension des alternances de couleurs impossible (colonne pays ajoutée quand même).")
        issues.append("Les couleurs alternées de l'onglet n'ont pas pu être étendues à la nouvelle colonne pays.")


def _extend_row_banding(worksheet, inserted_at: int, count: int) -> None:
    """Les alternances de couleurs ne s'étendent pas aux lignes insérées juste après leur dernière ligne : on élargit
    celles qui finissent à `inserted_at` (index 0-based de la 1re ligne insérée) aux `count` nouvelles lignes."""
    try:
        metadata = _call_with_retry(worksheet.spreadsheet.fetch_sheet_metadata)
        requests = []
        for sheet in metadata.get("sheets", []):
            if sheet["properties"]["sheetId"] != worksheet.id:
                continue
            for banded in sheet.get("bandedRanges", []):
                banded_range = banded.get("range", {})
                if banded_range.get("endRowIndex") == inserted_at and banded_range.get("startRowIndex", 0) < inserted_at:
                    requests.append({"updateBanding": {
                        "bandedRange": {"bandedRangeId": banded["bandedRangeId"],
                                        "range": {**banded_range, "endRowIndex": inserted_at + count}},
                        "fields": "range",
                    }})
        if requests:
            _call_with_retry(worksheet.client.batch_update, worksheet.spreadsheet_id, {"requests": requests})
    except Exception:
        logger.exception("Extension des alternances de couleurs aux lignes ajoutées impossible.")


_SUM_OF_CELLS = re.compile(r"^=SUM\(([A-Z]{1,3}\d+(?:[;,][A-Z]{1,3}\d+)*)\)$")


def _ensure_geo_platform_block(worksheet, grid, geo_row: int, geo_col: int, platform: str, issues: list, notices: list) -> tuple:
    """Crée le bloc de `platform` (ligne de plateforme + ligne "non investi") s'il manque dans 'Répartition
    géographique', dans son secteur (voir PLATFORM_SECTIONS) et à sa place alphabétique, avec la mise en forme d'une
    plateforme voisine. La ligne de plateforme somme ses sous-lignes et est ajoutée au total du secteur. Les sociétés
    sont ensuite insérées par l'appelant. Retourne (grille à jour, True si le bloc vient d'être créé)."""
    if find_first_cell_containing_below(grid, geo_row, geo_col, platform):
        return grid, False

    def name(row_idx: int) -> str:
        row = grid[row_idx - 1]
        return row[geo_col - 1].strip().casefold() if geo_col - 1 < len(row) else ""

    platform_labels, section_labels = _label_kinds(grid, geo_col)
    section_label = PLATFORM_SECTIONS.get(platform.strip().casefold(), "crowdlending")
    rows = range(geo_row + 1, len(grid) + 1)
    section_row = next((i for i in rows if name(i) == section_label), None)
    section_end = next((i for i in rows if section_row and i > section_row and name(i) in section_labels), len(grid) + 1)
    platform_rows = [i for i in range((section_row or section_end) + 1, section_end) if name(i) in platform_labels]
    if not platform_rows:
        issues.append(f"Secteur '{section_label}' sans plateforme reconnue : le bloc de '{platform}' n'a pas été créé (à ajouter à la main).")
        return grid, False

    new_key = _alphabetical_key(platform)
    insert_row = next((i for i in platform_rows if _alphabetical_key(name(i)) > new_key), section_end)
    previous_row = next((i for i in reversed(platform_rows) if i < insert_row), None)
    template_row = previous_row or platform_rows[0]
    template_uninvested_row = next(
        (i for i in range(template_row + 1, len(grid) + 1) if name(i) == "non investi"), template_row + 1,
    )

    country_cols = []
    for col_idx in range(geo_col + 2, len(grid[geo_row - 1]) + 1):
        header = grid[geo_row - 1][col_idx - 1].strip()
        if not header or header.casefold() in _GEO_NON_COUNTRY_HEADERS:
            break
        country_cols.append(col_idx)
    platform_values = [""] * max([geo_col + 1, *country_cols])
    platform_values[geo_col - 1] = platform
    for col_idx in [geo_col + 1, *country_cols]:
        letter = _col_letter(col_idx)
        platform_values[col_idx - 1] = f"=SUM({letter}{insert_row + 1}:INDEX({letter}:{letter};ROW({letter}{insert_row + 2})-1))"
    uninvested_values = [""] * (geo_col + 1)
    uninvested_values[geo_col - 1] = "non investi"
    uninvested_values[geo_col] = 0

    logger.info("Plateforme '%s' absente de 'Répartition géographique' - création de son bloc en ligne %s.", platform, insert_row)
    _call_with_retry(worksheet.insert_rows, [platform_values, uninvested_values], insert_row, value_input_option="USER_ENTERED")
    _extend_row_banding(worksheet, insert_row - 1, 2)

    width = len(grid[geo_row - 1])

    def shifted(row_idx: int) -> int:
        return row_idx + 2 if row_idx >= insert_row else row_idx

    def row_range(row_idx: int) -> dict:
        return {
            "sheetId": worksheet.id, "startRowIndex": row_idx - 1, "endRowIndex": row_idx,
            "startColumnIndex": 0, "endColumnIndex": width,
        }

    _call_with_retry(worksheet.client.batch_update, worksheet.spreadsheet_id, {"requests": [
        {"copyPaste": {"source": row_range(shifted(source)), "destination": row_range(destination), "pasteType": "PASTE_FORMAT"}}
        for source, destination in ((template_row, insert_row), (template_uninvested_row, insert_row + 1))
    ]})

    updates = []

    def formulas_of(row_idx: int) -> list:
        row = _call_with_retry(worksheet.get, f"{row_idx}:{row_idx}", value_render_option=ValueRenderOption.formula)
        return row[0] if row else []

    # La plateforme précédente somme "jusqu'à la ligne suivante" : sa borne a glissé après le nouveau bloc, on la recale.
    if previous_row:
        next_bound = re.compile(rf"ROW\((\$?[A-Z]{{1,3}}\$?){insert_row + 2}\)")
        for col_idx, cell in enumerate(formulas_of(previous_row), start=1):
            if isinstance(cell, str) and next_bound.search(cell):
                updates.append({
                    "range": rowcol_to_a1(previous_row, col_idx),
                    "values": [[next_bound.sub(rf"ROW(\g<1>{insert_row})", cell)]],
                })

    # Total du secteur écrit comme liste de lignes de plateformes (ex. "=SUM(C4;C8)") : on y ajoute la nouvelle.
    section_formulas = formulas_of(section_row)
    for col_idx, cell in enumerate(section_formulas, start=1):
        match = _SUM_OF_CELLS.match(cell.replace(" ", "")) if isinstance(cell, str) else None
        letter = _col_letter(col_idx)
        if match and all(ref.rstrip("0123456789") == letter for ref in re.split("[;,]", match.group(1))):
            separator = "," if "," in match.group(1) else ";"
            updates.append({
                "range": rowcol_to_a1(section_row, col_idx),
                "values": [[f"=SUM({match.group(1)}{separator}{letter}{insert_row})"]],
            })
    section_total = str(section_formulas[geo_col]) if geo_col < len(section_formulas) else ""
    if not _SUM_OF_CELLS.match(section_total.replace(" ", "")) and "INDEX(" not in section_total:
        issues.append(f"Total du secteur '{section_label}' non reconnu : vérifier qu'il compte bien la plateforme '{platform}'.")

    if updates:
        _call_with_retry(worksheet.batch_update, updates, value_input_option="USER_ENTERED")

    notices.append(f"Plateforme '{platform}' absente de l'onglet : bloc créé en ligne {insert_row}.")
    return _load_grid(worksheet), True


def _notify_geo_columns_added(added_columns: list, context: str) -> None:
    """Prévient par mail qu'une ou plusieurs colonnes pays ont été créées automatiquement ; n'échoue jamais."""
    try:
        from shared.notifier import send_geo_country_columns_added_email

        send_geo_country_columns_added_email(added_columns, context)
    except Exception:
        logger.exception("Email d'ajout de colonne pays non envoyé.")


def _notify_geo_issues(issues: list, platform: str, error: str | None = None, notices: list | None = None) -> None:
    """Prévient par mail des anomalies / erreurs / nouveautés de la mise à jour de 'Répartition géographique' ; n'échoue jamais."""
    if not (issues or error or notices):
        return
    try:
        from shared.notifier import send_geo_issues_email

        send_geo_issues_email(issues, platform, error=error, notices=notices)
    except Exception:
        logger.exception("Email d'anomalie de la répartition géographique non envoyé.")


def _insert_missing_geo_rows(worksheet, grid, geo_row, geo_col, target_col, platform: str, missing_loan_originators: list, issues: list | None = None, notices: list | None = None) -> int:
    """Pour le bloc de sociétés de prêt du `platform` donné sous
    'Répartition géographique', INSÈRE une nouvelle ligne (nom + montant, à
    la toute fin du bloc de cette plateforme, juste avant la ligne de la
    plateforme suivante) pour chaque loan originator de
    `missing_loan_originators` (des dicts {"name", "amount"}) qui n'a pas de
    ligne existante dans le bloc - ajoutée 2026-09-08, même principe que
    l'insertion de nouvel emprunteur de fill_bienpreter_borrower_geo_amounts()
    mais pour le cas générique (une seule colonne total, pas de matrice
    pays x emprunteur). Le nom de la ligne insérée est explicitement
    formaté (aligné à droite, police taille 9, non gras) pour matcher le
    style des lignes voisines, une ligne insérée via insert_rows() hérite
    sinon par défaut du style de la ligne de plateforme suivante (gras,
    aligné à gauche).

    Retourne le nombre de lignes réellement insérées (0 si
    `missing_loan_originators` est vide ou si la ligne de `platform` elle-même
    est introuvable).
    """
    if not missing_loan_originators:
        return 0

    platform_row = find_first_cell_containing_below(grid, geo_row, geo_col, platform)
    if not platform_row:
        logger.warning(
            "Insertion de ligne(s) manquante(s) ignorée : la plateforme '%s' n'a pas été trouvée sous 'Répartition géographique'.",
            platform,
        )
        return 0

    end_row = _find_geo_block_end_row(grid, geo_row, geo_col, platform_row, platform)

    name_format = {
        "horizontalAlignment": "RIGHT",
        "textFormat": {"fontSize": 9, "bold": False},
    }
    name_cells_to_restyle = []

    template_row = next(
        (
            row_idx for row_idx in range(end_row - 1, platform_row, -1)
            if geo_col - 1 < len(grid[row_idx - 1])
            and grid[row_idx - 1][geo_col - 1].strip()
            and grid[row_idx - 1][geo_col - 1].strip().casefold() != "non investi"
        ),
        None,
    )
    # Bloc encore sans société : la ligne "non investi" donne la mise en forme.
    format_row = template_row or next(
        (
            row_idx for row_idx in range(platform_row + 1, end_row)
            if geo_col - 1 < len(grid[row_idx - 1]) and grid[row_idx - 1][geo_col - 1].strip().casefold() == "non investi"
        ),
        None,
    )
    template_formula_cols = []
    template_width = max(len(grid[format_row - 1]), len(grid[geo_row - 1])) if format_row else 0
    if template_row:
        template_cells = _call_with_retry(
            worksheet.get, f"{template_row}:{template_row}", value_render_option=ValueRenderOption.formula,
        )
        country_block_cols = set()
        for col_idx in range(geo_col + 2, len(grid[geo_row - 1]) + 1):
            header = grid[geo_row - 1][col_idx - 1].strip()
            if not header or header.casefold() in _GEO_NON_COUNTRY_HEADERS:
                break
            country_block_cols.add(col_idx)
        # Formules propres à la ligne (hors nom, total et pays, écrits ci-dessous) à reproduire sur la nouvelle ligne.
        template_formula_cols = [
            col_idx for col_idx, cell in enumerate(template_cells[0] if template_cells else [], start=1)
            if isinstance(cell, str) and cell.startswith("=")
            and col_idx not in country_block_cols and col_idx not in (geo_col, target_col)
        ]

    insert_row = end_row
    for lo in missing_loan_originators:
        name = lo["name"]
        amount = lo.get("amount", 0)
        country_col = _geo_country_column_of(grid, geo_row, geo_col, lo.get("country"))
        row_length = max(geo_col, target_col, country_col or 0)
        row_values = [""] * row_length
        row_values[geo_col - 1] = name
        row_values[target_col - 1] = amount
        if country_col:
            row_values[country_col - 1] = f"=${_col_letter(target_col)}{insert_row}"
        elif lo.get("country"):
            logger.warning("Pays '%s' de '%s' introuvable dans les colonnes pays - montant non reporté par pays.", lo["country"], name)
            if issues is not None:
                issues.append(f"Pays '{lo['country']}' de la nouvelle société '{name}' introuvable dans les colonnes pays : montant non reporté par pays.")
        elif issues is not None:
            issues.append(f"Pays inconnu pour la nouvelle société '{name}' : montant non reporté par pays (à compléter à la main).")

        logger.info(
            "Insertion d'une nouvelle ligne '%s' (plateforme '%s') à la ligne %s, montant=%s",
            name, platform, insert_row, amount,
        )
        _call_with_retry(worksheet.insert_rows, [row_values], insert_row, value_input_option="USER_ENTERED")
        # Avant la copie du format, qui créerait sinon une alternance de couleurs isolée sur la ligne.
        _extend_row_banding(worksheet, insert_row - 1, 1)
        if format_row:
            # Même format (nombres, bordures, couleurs) et mêmes formules annexes que la dernière société du bloc.
            def row_range(first_col: int, last_col: int, row_idx: int) -> dict:
                return {
                    "sheetId": worksheet.id, "startRowIndex": row_idx - 1, "endRowIndex": row_idx,
                    "startColumnIndex": first_col - 1, "endColumnIndex": last_col,
                }

            copy_requests = [{"copyPaste": {
                "source": row_range(1, template_width, format_row),
                "destination": row_range(1, template_width, insert_row),
                "pasteType": "PASTE_FORMAT",
            }}]
            for col_idx in template_formula_cols:
                copy_requests.append({"copyPaste": {
                    "source": row_range(col_idx, col_idx, template_row),
                    "destination": row_range(col_idx, col_idx, insert_row),
                    "pasteType": "PASTE_FORMULA",
                }})
            _call_with_retry(worksheet.client.batch_update, worksheet.spreadsheet_id, {"requests": copy_requests})
        else:
            # Bloc sans société à copier : la ligne insérée a hérité du gras de la plateforme suivante.
            _call_with_retry(
                worksheet.format,
                f"{rowcol_to_a1(insert_row, geo_col + 1)}:{rowcol_to_a1(insert_row, max(len(grid[geo_row - 1]), geo_col + 1))}",
                {"textFormat": {"bold": False}},
            )
        if notices is not None:
            notices.append(f"Nouvelle société '{name}' ({platform}) ajoutée en ligne {insert_row}, montant {amount}.")
        name_cells_to_restyle.append(rowcol_to_a1(insert_row, geo_col))
        insert_row += 1

    if name_cells_to_restyle:
        _call_with_retry(worksheet.format, name_cells_to_restyle, name_format)

    _extend_platform_fixed_sums(worksheet, platform_row, end_row - 1, len(missing_loan_originators))

    return len(missing_loan_originators)


_COLUMN_SUM = re.compile(r"^=SUM\((\$?[A-Z]{1,3}\$?)(\d+):(\$?[A-Z]{1,3}\$?)(\d+)\)$")


def _extend_platform_fixed_sums(worksheet, platform_row: int, old_last_row: int, inserted: int) -> None:
    """Les sommes à bornes fixes de la ligne de plateforme (ex. "=SUM(D6:D7)") ne s'étendent pas quand une ligne est
    insérée juste après leur dernière ligne `old_last_row` : on les élargit aux `inserted` lignes ajoutées.
    Les sommes dynamiques (INDEX/ROW) suivent d'elles-mêmes et ne sont pas touchées."""
    row = _call_with_retry(
        worksheet.get, f"{platform_row}:{platform_row}", value_render_option=ValueRenderOption.formula,
    )
    updates = []
    for col_idx, cell in enumerate(row[0] if row else [], start=1):
        match = _COLUMN_SUM.match(cell.replace(" ", "")) if isinstance(cell, str) else None
        if match and match.group(1).strip("$") == match.group(3).strip("$") and int(match.group(4)) == old_last_row:
            updates.append({
                "range": rowcol_to_a1(platform_row, col_idx),
                "values": [[f"=SUM({match.group(1)}{match.group(2)}:{match.group(3)}{old_last_row + inserted})"]],
            })
    if updates:
        logger.info("Extension de %d somme(s) à bornes fixes de la ligne %d sur %d ligne(s) insérée(s).", len(updates), platform_row, inserted)
        _call_with_retry(worksheet.batch_update, updates, value_input_option="USER_ENTERED")


def _countries_from_robot_config(loan_originators: list, platform: str | None) -> list:
    """Complète le "country" des sociétés sans pays (plateforme qui ne l'expose pas) avec la colonne "Pays" de
    l'onglet "config robots", quand la plateforme y a un bloc et que la société y est listée (même nom, exact)."""
    if not platform or not any(not lo.get("country") and float(lo.get("amount") or 0) > 0 for lo in loan_originators):
        return loan_originators
    try:
        from shared.robot_config import get_platform_config, match_name

        loans = get_platform_config(platform).loans
    except Exception as exc:
        logger.info("Pays par 'config robots' indisponible pour %s (%s).", platform, exc)
        return loan_originators
    completed = []
    for lo in loan_originators:
        config_name = None if lo.get("country") else match_name(lo["name"], loans, partial=False)
        raw_country = loans[config_name].country if config_name else None
        country = (french_country_name(raw_country) or raw_country) if raw_country else None
        completed.append({**lo, "country": country} if country else lo)
    return completed


def fill_geographic_repartition_amounts(loan_originators: list, platform: str | None = None):
    """Voir _fill_geographic_repartition_amounts. Prévient par mail des anomalies rencontrées, des erreurs bloquantes
    (relancées ensuite) et des sociétés ajoutées en nouvelle ligne ; les colonnes pays créées sont signalées à part."""
    issues, notices, error = [], [], None
    try:
        loan_originators = _countries_from_robot_config(loan_originators, platform)
        _fill_geographic_repartition_amounts(loan_originators, platform, issues, notices)
    except Exception as exc:
        error = str(exc) or type(exc).__name__
        raise
    finally:
        _notify_geo_issues(issues, platform or "", error=error, notices=notices)


def _cell_follows_total(worksheet, row: int, col: int, total_col: int) -> bool:
    """Vrai si la cellule (row, col) est déjà la formule "=$<total_col><row>" : sa valeur affichée lue dans la grille
    est celle d'avant l'écriture du nouveau total (donc en retard d'un run), ce n'est pas une anomalie."""
    try:
        cell = _call_with_retry(
            worksheet.get, rowcol_to_a1(row, col), value_render_option=ValueRenderOption.formula,
        )
    except Exception as exc:
        logger.info("Formule de %s illisible (%s) : cellule considérée comme saisie à la main.", rowcol_to_a1(row, col), exc)
        return False
    formula = str(cell[0][0]).replace(" ", "").upper() if cell and cell[0] else ""
    return re.fullmatch(rf"=\$?{_col_letter(total_col)}\$?{row}", formula) is not None


def _fill_geographic_repartition_amounts(loan_originators: list, platform: str | None, issues: list, notices: list):
    """
    loan_originators : liste de dicts, ex.
        [{"name": "Bienprêter", "amount": 1000}, {"name": "Lendix", "amount": 500}]

    Cherche la cellule "Répartition géographique", puis pour chaque loan
    originator cherche son nom sous cette cellule, dans la même colonne,
    et écrit le montant dans la cellule juste à droite (colonne + 1).

    `platform` (optionnel) : nom de la plateforme (tel qu'écrit dans la
    feuille, ex. "Peerberry") dont `loan_originators` est le relevé complet
    des sociétés de prêt actuellement investies. Si fourni, son bloc est
    créé s'il manque (voir _ensure_geo_platform_block), les sociétés ne sont
    cherchées que dans ce bloc (un même nom peut exister sur une autre
    plateforme), et toute société
    de prêt déjà listée dans le bloc de cette plateforme mais absente de
    `loan_originators` (= plus aucun investissement actuel dessus) reçoit
    un 0 explicite, au lieu de garder sa dernière valeur écrite (qui
    pourrait dater d'un mois précédent où il y avait encore un
    investissement). Réciproquement (ajouté 2026-09-08), toute société de
    prêt de `loan_originators` qui n'a AUCUNE ligne existante dans ce bloc
    (nouveau loan originator jamais vu) est INSÉRÉE en nouvelle ligne, tout
    à la fin du bloc de cette plateforme (juste avant la ligne de la
    plateforme suivante) - voir _insert_missing_geo_rows().
    """
    logger.info(
        "Début mise à jour Répartition géographique (%s loan originators)",
        len(loan_originators)
    )

    worksheet = get_worksheet_by_name("Répartition géographique")

    # 1 seul appel API pour charger toute la feuille
    grid = _load_grid(worksheet)

    geo_pos = find_cell_by_value(grid, "Répartition géographique")

    if not geo_pos:
        logger.warning(
            "La section 'Répartition géographique' n'a pas été trouvée (feuille sans doute plus ancienne) - rien écrit."
        )
        issues.append("La section 'Répartition géographique' n'a pas été trouvée - rien écrit.")
        return

    geo_row, geo_col = geo_pos

    block_created = False
    if platform:
        grid, block_created = _ensure_geo_platform_block(worksheet, grid, geo_row, geo_col, platform, issues, notices)

    grid = _ensure_geo_country_columns(
        worksheet, grid, geo_row, geo_col, [lo.get("country") for lo in loan_originators], platform or "", issues,
    )

    names = [lo["name"] for lo in loan_originators]

    search_row, max_rows = geo_row, None
    if platform:
        search_row = find_first_cell_containing_below(grid, geo_row, geo_col, platform)
        if not search_row:
            issues.append(f"Ligne '{platform}' introuvable sous 'Répartition géographique' : aucun montant par société écrit.")
            return
        max_rows = _platform_block_max_rows(grid, geo_col, search_row, platform)

    # 1 seule passe en mémoire pour trouver toutes les lignes
    rows_by_name = find_rows_by_texts_below(grid, search_row, geo_col, names, max_rows=max_rows)

    missing = [name for name in names if name not in rows_by_name]

    if missing:
        # On ne bloque plus les autres écritures pour autant : on log les
        # loan originators manquants et on continue avec ceux qui ont été
        # trouvés, plutôt que de tout annuler.
        logger.warning(
            "Loan originator(s) non trouvé(s), ignoré(s) : %s", missing
        )
        if not platform:
            issues.append(f"Société(s) introuvable(s) sous 'Répartition géographique', montant non écrit : {', '.join(missing)}.")

    target_col = geo_col + 1

    updates = []

    for lo in loan_originators:
        row = rows_by_name.get(lo["name"])
        if row is None:
            continue

        amount = lo.get("amount", 0)
        address = rowcol_to_a1(row, target_col)

        updates.append({
            "range": address,
            "values": [[amount]],
        })

        logger.info(
            "Préparation écriture : %s = %s (%s)",
            lo["name"],
            amount,
            address
        )

        # Ligne existante sans aucun montant par pays (ex. société ajoutée
        # automatiquement avant que le pays soit géré) : on le renseigne.
        country_col = _geo_country_column_of(grid, geo_row, geo_col, lo.get("country"))
        current_row = grid[row - 1]
        filled_country_cells = [
            (col_idx, _parse_french_amount(cell))
            for col_idx, cell in enumerate(current_row, start=1)
            if col_idx > geo_col + 1 and cell.strip()
        ]
        if country_col and not filled_country_cells:
            updates.append({
                "range": rowcol_to_a1(row, country_col),
                "values": [[f"=${_col_letter(target_col)}{row}"]],
            })
        elif lo.get("country") and not country_col:
            issues.append(f"Pays '{lo['country']}' de '{lo['name']}' introuvable dans les colonnes pays : montant non reporté par pays.")
        elif not lo.get("country") and not filled_country_cells and float(amount or 0) > 0:
            issues.append(f"Pays non détecté pour '{lo['name']}' (non fourni par la plateforme) : aucun montant par pays, à compléter à la main.")
        if len(filled_country_cells) == 1:
            # Un montant pays saisi à la main qui n'a pas suivi le total de la société fausse la somme par plateforme.
            filled_col, filled_amount = filled_country_cells[0]
            if (
                filled_amount is not None
                and abs(filled_amount - float(amount)) > 0.005
                and not _cell_follows_total(worksheet, row, filled_col, target_col)
            ):
                logger.warning(
                    "'%s' : montant pays (%s) != total (%s) - recalé sur le total.",
                    lo["name"], filled_amount, amount,
                )
                issues.append(f"'{lo['name']}' : montant pays ({filled_amount}) différent du total ({amount}) - recalé sur le total.")
                updates.append({
                    "range": rowcol_to_a1(row, filled_col),
                    "values": [[f"=${_col_letter(target_col)}{row}"]],
                })

    zero_fill_count = 0
    if platform:
        zero_updates = _zero_fill_missing_geo_rows(grid, geo_row, geo_col, target_col, platform, set(names))
        zero_fill_count = len(zero_updates)
        updates.extend(zero_updates)

        platform_row = find_first_cell_containing_below(grid, geo_row, geo_col, platform)
        if platform_row:
            countries_with_amount = {
                col_idx for lo in loan_originators
                if float(lo.get("amount") or 0) > 0
                and (col_idx := _geo_country_column_of(grid, geo_row, geo_col, lo.get("country")))
            }
            updates.extend(_section_reference_updates(grid, geo_col, geo_row, platform_row, platform, countries_with_amount))

    if updates:
        _call_with_retry(worksheet.batch_update, updates, value_input_option="USER_ENTERED")

    inserted_count = 0
    if platform and missing:
        missing_loan_originators = [lo for lo in loan_originators if lo["name"] in missing]
        inserted_count = _insert_missing_geo_rows(
            worksheet, grid, geo_row, geo_col, target_col, platform, missing_loan_originators, issues, notices
        )
        if block_created and inserted_count:
            # Sociétés repliables sous la plateforme, comme dans les autres blocs.
            _call_with_retry(worksheet.client.batch_update, worksheet.spreadsheet_id, {"requests": [{"addDimensionGroup": {"range": {
                "sheetId": worksheet.id, "dimension": "ROWS",
                "startIndex": search_row + 1, "endIndex": search_row + 1 + inserted_count,
            }}}]})

    if not updates and not inserted_count:
        logger.warning("Aucun loan originator trouvé, rien à écrire.")
        if names and not missing:
            issues.append("Aucun loan originator trouvé sous 'Répartition géographique' : rien n'a été écrit.")
        return

    logger.info(
        "Mise à jour Répartition géographique terminée (%d trouvé(s), %d manquant(s), %d mis à 0, %d ajouté(s) en nouvelle ligne).",
        len(updates) - zero_fill_count,
        len(missing),
        zero_fill_count,
        inserted_count,
    )


DURATION_SHEET_NAME = "durée"
_DURATION_LABEL_RE = re.compile(
    r"^(?:(\d+)\s*ans?)?\s*(?:(\d+)\s*mois)?\s*(?:(\d+)\s*jours?)?\s*(de\s+retard|de\s+d[ée]faut|de\s+buyback)?$", re.IGNORECASE
)


def _duration_label(term: tuple) -> str:
    """(mois, jours) -> "2 ans 8 mois 29 jours" / "1 an" / "5 jours" / "0 jour".
    Un terme négatif (prêt en retard) donne "2 mois 5 jours de retard" ;
    (mois, jours, "buyback") (prêt en retard depuis au moins le délai de buyback de sa société) donne
    "2 mois 5 jours de buyback" ; (mois, jours, "default") (prêt en défaut) donne "2 mois 5 jours de défaut"."""
    months, days = term[0], term[1]
    marker = term[2] if len(term) > 2 else None
    late = months < 0 or days < 0
    months, days = abs(months), abs(days)
    years, months = divmod(months, 12)
    parts = []
    if years:
        parts.append(f"{years} an" + ("s" if years > 1 else ""))
    if months:
        parts.append(f"{months} mois")
    if days or not (years or months):
        parts.append(f"{days} jour" + ("s" if days > 1 else ""))
    if marker == "buyback":
        parts.append("de buyback")
    elif marker:
        parts.append("de défaut")
    elif late:
        parts.append("de retard")
    return " ".join(parts)


def _buyback_term_label(term: tuple) -> str:
    """Libellé de la colonne "Durée avant buyback" : "2 mois 5 jours", ou "-1 jour" quand la date de buyback est dépassée."""
    if term[0] < 0 or term[1] < 0:
        return "-" + _duration_label((-term[0], -term[1]))
    return _duration_label(term)


def _parse_duration_label(label: str):
    """Inverse of _duration_label(); None if `label` isn't a duration."""
    match = _DURATION_LABEL_RE.match(label.strip())
    if not label.strip() or not match or all(match.group(i) is None for i in (1, 2, 3)):
        return None
    suffix = (match.group(4) or "").casefold()
    months = int(match.group(1) or 0) * 12 + int(match.group(2) or 0)
    days = int(match.group(3) or 0)
    if "buyback" in suffix:
        return (months, days, "buyback")
    if "faut" in suffix:
        return (months, days, "default")
    sign = -1 if suffix else 1
    return (sign * months, sign * days)


def _duration_sort_key(term: tuple):
    """Défauts d'abord (le plus ancien en premier), puis buybacks (idem), puis retards, puis durées restantes croissantes."""
    if len(term) > 2:
        return (1 if term[2] == "buyback" else 0, -term[0], -term[1])
    return (2, term[0], term[1])


def _problem_priority(durations: dict):
    """Clé de tri d'une société ayant au moins un prêt en défaut, en buyback ou en retard (None sinon) : défauts
    avant buybacks avant retards, la plus grosse durée de défaut/buyback/retard en premier."""
    keys = [_duration_sort_key(term) for term in durations if len(term) > 2 or term[0] < 0 or term[1] < 0]
    return min(keys) if keys else None


_DURATION_ORIGINATOR_FORMAT = {
    "backgroundColor": {"red": 1, "green": 1, "blue": 1},
    "horizontalAlignment": "RIGHT",
    "textFormat": {"fontSize": 9, "bold": False, "italic": False},
    "borders": {"top": {"style": "NONE"}, "bottom": {"style": "NONE"}},
}
_DURATION_ROW_FORMAT = {**_DURATION_ORIGINATOR_FORMAT, "textFormat": {"fontSize": 9, "bold": False, "italic": True}}
_DURATION_AMOUNT_FORMAT = {
    "backgroundColor": {"red": 1, "green": 1, "blue": 1},
    "numberFormat": {"type": "CURRENCY", "pattern": "#,##0.00\\ [$€-1]"},
    "borders": {"top": {"style": "NONE"}, "bottom": {"style": "NONE"}},
}


_DURATION_STATUS_LABELS = ("normaux", "retards", "défauts", "buyback")  # même ordre que les parts moyennes (normal, retard, défaut, buyback)
_DURATION_STATUS_DISPLAY_ORDER = ("défauts", "buyback", "retards", "normaux")
_DURATION_STATUS_BY_CLASS = {"default": "défauts", "buyback": "buyback", "late": "retards", "normal": "normaux"}
_DURATION_SECTION_LABELS = ("crowdlending", "crowdlending savings", "crowdlending agricole", "crowdfunding immobilier")
# Colonnes (index 0-based) de l'onglet "durée" : A = société de prêt / statut / projet, B = durée restante,
# C = durée restante avant le buyback anticipé (early buyback, vide si la plateforme ne l'indique pas), D = rendement (%),
# E = montant, F... = mois (mois courant à gauche, les mois passés sont à droite).
# L'onglet "taux" (shared.rate_sheet) n'a pas la colonne C : il garde ses propres index (voir _TAUX_*).
_DURATION_LABEL_COL = 1
_DURATION_BUYBACK_TERM_COL = 2
_DURATION_RATE_COL = 3
_DURATION_AMOUNT_COL = 4
_DURATION_FIRST_MONTH_COL = 5
_TAUX_RATE_COL = 2
_TAUX_AMOUNT_COL = 3
_TAUX_FIRST_MONTH_COL = 4
_DURATION_RATE_HEADER = "Rendement"
_DURATION_BUYBACK_TERM_HEADER = "Durée avant buyback"
_DURATION_PERCENT_FORMAT = {"numberFormat": {"type": "PERCENT", "pattern": "0.0%"}}
_DURATION_RATE_FORMAT = {
    **_DURATION_ROW_FORMAT,
    "numberFormat": {"type": "PERCENT", "pattern": "0.00%"},
}
_DURATION_MONTH_CELL_FORMAT = {
    "backgroundColor": {"red": 1, "green": 1, "blue": 1},
    "borders": {"top": {"style": "NONE"}, "bottom": {"style": "NONE"}},
}
_DURATION_HEADER_FORMAT = {
    "horizontalAlignment": "RIGHT",
    "textFormat": {"fontSize": 9, "bold": True},
}


def _duration_sections(grid: list, amount_col: int = _DURATION_AMOUNT_COL) -> list:
    """Secteurs de l'onglet (lignes "Crowdlending", "Crowdlending savings", "Crowdlending agricole",
    "Crowdfunding immobilier") : [(ligne 1-based, texte de l'horizon en colonne des montants, horizon en mois ou None)]."""
    sections = []
    _, section_names = _label_kinds(grid)
    for row_idx, row in enumerate(grid, 1):
        if row and row[0].strip().casefold() in section_names:
            text = row[amount_col].strip() if len(row) > amount_col else ""
            sections.append((row_idx, text, status_history.parse_horizon_months(text)))
    return sections


def _duration_layout_is_legacy(grid: list) -> bool:
    """True si l'onglet a encore l'ancien format (durées en colonne A, montant en B, horizon des secteurs en B,
    mois à partir de C), c'est-à-dire avant l'insertion de la colonne B des durées."""
    for row in grid:
        if row and row[0].strip().casefold() in _DURATION_SECTION_LABELS:
            if len(row) > 1 and status_history.parse_horizon_months(row[1]):
                return True
            if len(row) > 2 and status_history.parse_month_label(row[2]):
                return True
    return False


def _duration_layout_lacks_rate_column(grid: list) -> bool:
    """True si l'onglet n'a pas encore la colonne des rendements (horizon des secteurs en C, mois à partir de D),
    c'est-à-dire avant son insertion entre les durées et les montants."""
    for row in grid:
        if row and row[0].strip().casefold() in _DURATION_SECTION_LABELS:
            if len(row) > _TAUX_RATE_COL and status_history.parse_horizon_months(row[_TAUX_RATE_COL]):
                return True
            if len(row) > _TAUX_AMOUNT_COL and status_history.parse_month_label(row[_TAUX_AMOUNT_COL]):
                return True
    return False


def _duration_layout_lacks_buyback_term_column(grid: list) -> bool:
    """True si l'onglet n'a pas encore la colonne C des durées avant buyback (l'en-tête "Rendement" des secteurs est
    encore en colonne C), c'est-à-dire avant son insertion entre les durées et les rendements."""
    for row in grid:
        if row and row[0].strip().casefold() in _DURATION_SECTION_LABELS:
            if len(row) > _TAUX_RATE_COL and row[_TAUX_RATE_COL].strip().casefold() == _DURATION_RATE_HEADER.casefold():
                return True
    return False


def _duration_month_columns(grid: list, sections: list, first_month_col: int = _DURATION_FIRST_MONTH_COL) -> list:
    """Mois (année, mois) des colonnes existantes à partir de la première colonne de mois, lus dans les lignes de secteur
    (mois courant à gauche) ; s'arrête à la première colonne sans en-tête de mois."""
    months = []
    col = first_month_col
    while True:
        month = next((
            parsed for row_idx, _, _ in sections
            if col < len(grid[row_idx - 1]) and (parsed := status_history.parse_month_label(grid[row_idx - 1][col]))
        ), None)
        if month is None:
            return months
        months.append(month)
        col += 1


def _duration_own_section(sections: list, platform_row: int):
    """Secteur (ligne, texte, horizon) auquel appartient la ligne de plateforme : le dernier au-dessus d'elle."""
    return next((section for section in reversed(sections) if section[0] < platform_row), None)


def _duration_horizon_months(sections: list, platform_row: int, log_problem: bool = False) -> int:
    """Horizon (en mois) du secteur de la plateforme, lu dans la colonne des montants de la ligne du secteur ("1 an",
    "1 an 6 mois", "18 mois"...) ; 12 mois par défaut quand il est vide ou illisible."""
    section = _duration_own_section(sections, platform_row)
    if section and section[2]:
        return section[2]
    if log_problem and section and section[1]:
        logger.warning(
            "Horizon illisible dans '%s'!%s%s (%r) - %s mois utilisés. Attendu : '1 an', '1 an 6 mois', '18 mois'...",
            DURATION_SHEET_NAME, _col_letter(_DURATION_AMOUNT_COL + 1), section[0], section[1], status_history.DEFAULT_HORIZON_MONTHS,
        )
    return status_history.DEFAULT_HORIZON_MONTHS


# Délai de buyback d'une société de prêt = nombre de jours de retard à partir duquel un de ses prêts passe de
# "retard" à "buyback" (le prêteur ou la plateforme rachète alors le prêt). Il est saisi dans la colonne "Durée avant buyback" (C) de la ligne de
# la société dans l'onglet "durée" ("2 mois", "8 mois", "2 mois 15 jours" ; vide = pas de buyback) et modifiable depuis la vue "Durées" de la
# page CarteDetailPage. Aucune valeur par défaut dans le code : sans délai dans l'onglet (cellule vide, société ou
# onglet absents/illisibles), il n'y a pas de buyback.
# Ancien emplacement : la colonne des montants (E) ; elle est encore lue si C est vide, puis vidée au prochain calcul.
_DURATION_BUYBACK_COL = _DURATION_BUYBACK_TERM_COL
_DURATION_LEGACY_BUYBACK_COL = _DURATION_AMOUNT_COL
# Plateformes dont l'API indique elle-même le buyback : pas de délai configurable (colonne C laissée vide, ignorée si remplie).
# Income Marketplace : statut de prêt "Buyback initiated" (prêt toujours en encours). Nectaro : statut "BUYBACK" de chaque prêt
# Income Marketplace : statut de prêt "Buyback initiated" (prêt toujours en encours). Nectaro : statut "BUYBACK" de chaque prêt
# sous-jacent, qui sort alors de l'encours (jamais de montant en buyback à afficher).
API_BUYBACK_PLATFORMS = frozenset({"income marketplace", "nectaro"})


def _duration_block_bounds(grid: list, platform: str):
    """(ligne 1-based de la plateforme, 1re ligne 1-based après son bloc) ; None si la plateforme n'est pas dans l'onglet."""
    def name(row_idx: int) -> str:
        row = grid[row_idx - 1]
        return row[0].strip().casefold() if row else ""

    platform_row = next((i for i in range(1, len(grid) + 1) if name(i) == platform.strip().casefold()), None)
    if platform_row is None:
        return None
    boundaries = set().union(*_label_kinds(grid))
    boundaries.discard(platform.strip().casefold())
    end_row = platform_row + 1
    while end_row <= len(grid) and name(end_row) not in boundaries:
        end_row += 1
    return platform_row, end_row


# Secteur ("durée" / "taux") sous lequel une plateforme absente de l'onglet est créée ; "Crowdlending" par défaut.
PLATFORM_SECTIONS = {
    "monefit": "crowdlending savings", "go & grow": "crowdlending savings",
    "lande": "crowdlending agricole", "bricks": "crowdfunding immobilier",
}


def _alphabetical_key(name: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", name.strip().casefold()) if not unicodedata.combining(c))


def _ensure_platform_row(worksheet, grid: list, platform: str):
    """Crée la ligne de `platform` (colonne A) dans l'onglet `worksheet` ("durée" ou "taux") si elle y est absente,
    dans l'ordre alphabétique des plateformes de son secteur (voir PLATFORM_SECTIONS), avec la mise en forme d'une
    plateforme voisine. Le contenu du bloc (sociétés, statuts, durées, total) est ensuite écrit par l'appelant.
    Retourne (grille à jour, True si la ligne vient d'être créée). Ne fait rien (False) si le secteur de la plateforme est
    introuvable. Les plateformes et secteurs de l'onglet sont reconnus à leur mise en forme (voir _StyledGrid.row_kinds)."""
    def name(row_idx: int) -> str:
        row = grid[row_idx - 1]
        return row[0].strip().casefold() if row else ""

    platform_key = platform.strip().casefold()
    if any(name(i) == platform_key for i in range(1, len(grid) + 1)):
        return grid, False
    platform_labels, section_labels = _label_kinds(grid)
    section_label = PLATFORM_SECTIONS.get(platform_key, "crowdlending")
    section_row = next((i for i in range(1, len(grid) + 1) if name(i) == section_label), None)
    if section_row is None:
        logger.warning("Secteur '%s' introuvable dans l'onglet '%s' - plateforme '%s' non créée.", section_label, worksheet.title, platform)
        _structure_email(f"Secteur '{section_label}' introuvable dans l'onglet '{worksheet.title}' : la ligne de la plateforme '{platform}' n'a pas été créée (à ajouter à la main).")
        return grid, False

    stop_labels = platform_labels | section_labels
    section_end = next((i for i in range(section_row + 1, len(grid) + 1) if name(i) in section_labels), len(grid) + 1)
    platform_rows = [i for i in range(section_row + 1, section_end) if name(i) in platform_labels]

    # Plateformes triées du début du secteur : une rupture d'ordre (ex. un sous-groupe posé à la suite) arrête la série.
    ordered = []
    for row_idx in platform_rows:
        if ordered and _alphabetical_key(name(row_idx)) < _alphabetical_key(name(ordered[-1])):
            break
        ordered.append(row_idx)
    new_key = _alphabetical_key(platform)
    insert_row = next((i for i in ordered if _alphabetical_key(name(i)) > new_key), None)
    if insert_row is None:
        if ordered:
            last = ordered[-1]
            insert_row = next((i for i in range(last + 1, section_end) if name(i) in stop_labels), section_end)
        else:
            insert_row = section_row + 1
    neighbours = [i for i in ordered if i < insert_row][-1:] + [i for i in platform_rows if i >= insert_row][:1] + platform_rows[:1]
    if not neighbours:  # secteur sans autre plateforme : mise en forme d'une plateforme de l'onglet
        neighbours = [i for i in range(1, len(grid) + 1) if name(i) in platform_labels][:1]
    template_row = neighbours[0] if neighbours else None

    requests = [{"insertDimension": {
        "range": {"sheetId": worksheet.id, "dimension": "ROWS", "startIndex": insert_row - 1, "endIndex": insert_row},
        "inheritFromBefore": True,
    }}]
    if template_row is not None:
        shifted_template = template_row + 1 if template_row >= insert_row else template_row
        requests.append({"copyPaste": {
            "source": {"sheetId": worksheet.id, "startRowIndex": shifted_template - 1, "endRowIndex": shifted_template},
            "destination": {"sheetId": worksheet.id, "startRowIndex": insert_row - 1, "endRowIndex": insert_row},
            "pasteType": "PASTE_FORMAT",
        }})
    requests.append({"updateCells": {
        "range": {
            "sheetId": worksheet.id, "startRowIndex": insert_row - 1, "endRowIndex": insert_row,
            "startColumnIndex": 0, "endColumnIndex": 1,
        },
        "rows": [{"values": [{"userEnteredValue": {"stringValue": platform}}]}],
        "fields": "userEnteredValue",
    }})
    logger.info("Plateforme '%s' absente de l'onglet '%s' - création de sa ligne en %s (ordre alphabétique du secteur).", platform, worksheet.title, insert_row)
    _call_with_retry(worksheet.client.batch_update, worksheet.spreadsheet_id, {"requests": requests})
    _structure_email(f"Plateforme '{platform}' absente de l'onglet '{worksheet.title}' : ligne créée en {insert_row} (ordre alphabétique du secteur '{section_label}').", alert=False)
    return _load_grid(worksheet), True


def _duration_originator_buyback_texts(grid: list, platform_row: int, end_row: int) -> dict:
    """{société (casse ignorée): texte de la colonne "Durée avant buyback" (C) de sa ligne, à défaut de l'ancienne colonne E}
    des lignes de société du bloc de la plateforme (les lignes de statut et de durée sont ignorées)."""
    texts = {}
    for row in grid[platform_row:end_row - 1]:
        name = row[0].strip() if row else ""
        label = row[_DURATION_LABEL_COL].strip() if len(row) > _DURATION_LABEL_COL else ""
        if not name or name.casefold() in _DURATION_STATUS_LABELS:
            continue
        if _parse_duration_label(label) is not None or _parse_duration_label(name) is not None:
            continue
        text = row[_DURATION_BUYBACK_COL].strip() if len(row) > _DURATION_BUYBACK_COL else ""
        if not text and len(row) > _DURATION_LEGACY_BUYBACK_COL:
            text = row[_DURATION_LEGACY_BUYBACK_COL].strip()
        texts[name.casefold()] = text
    return texts


def _duration_platform_buyback_days(grid: list, platform_row: int) -> int | None:
    """Délai de buyback commun à toutes les sociétés de la plateforme, lu dans la colonne "Durée avant buyback" (C) de
    sa ligne ("2 mois"). S'il est renseigné, il remplace les délais de chaque société (colonne C de leur ligne) ;
    None si la cellule est vide ou illisible."""
    row = grid[platform_row - 1]
    text = row[_DURATION_BUYBACK_TERM_COL].strip() if len(row) > _DURATION_BUYBACK_TERM_COL else ""
    days = status_history.parse_buyback_days(text)
    if text and days is None:
        logger.warning(
            "Délai de buyback de la plateforme illisible dans '%s'!%s%s (%r) - ignoré. Attendu : '60 jours', '2 mois'...",
            DURATION_SHEET_NAME, _col_letter(_DURATION_BUYBACK_TERM_COL + 1), platform_row, text,
        )
    return days


_buyback_days_cache: dict = {}  # plateforme (casse ignorée) -> (délai de la plateforme, {société: jours ou None}), None si l'onglet était illisible


def buyback_days_for(platform: str, originator: str):
    """Délai de buyback (jours) de la société `originator` de `platform`, lu dans l'onglet "durée" (une seule lecture
    par plateforme et par processus) : celui de la ligne de la plateforme s'il y est renseigné (pour toutes ses sociétés,
    même sans ligne), sinon celui de la ligne de la société ; None si elle n'en a pas (cellule vide, société sans ligne
    ou onglet illisible)."""
    cache_key = platform.strip().casefold()
    if cache_key in API_BUYBACK_PLATFORMS:
        return None
    if cache_key not in _buyback_days_cache:
        try:
            grid = _load_grid(get_worksheet_by_name(DURATION_SHEET_NAME))
            bounds = _duration_block_bounds(grid, platform)
            texts = _duration_originator_buyback_texts(grid, *bounds) if bounds else {}
            _buyback_days_cache[cache_key] = (
                _duration_platform_buyback_days(grid, bounds[0]) if bounds else None,
                {key: status_history.parse_buyback_days(text) for key, text in texts.items()},
            )
        except Exception as exc:
            logger.warning("Délais de buyback de %s illisibles dans '%s' (%s) - aucun buyback appliqué.", platform, DURATION_SHEET_NAME, exc)
            _buyback_days_cache[cache_key] = None
    if _buyback_days_cache[cache_key] is None:
        return None
    platform_days, days_by_originator = _buyback_days_cache[cache_key]
    if platform_days:
        return platform_days
    key = str(originator or "").strip().casefold()
    if days_by_originator is not None and key in days_by_originator:
        return days_by_originator[key]
    return None


def default_after_late_days(platform: str, originator: str) -> int:
    """Jours de retard au-delà desquels un prêt encore impayé est supposé en défaut : le délai de buyback de la société
    (60 jours sans délai configuré) + 30 jours (voir shared.remaining_duration.default_after_late_days)."""
    return remaining_duration.default_after_late_days(buyback_days_for(platform, originator))


def _duration_status_requests(worksheet, grid, platform, platform_row, end_row, desired, new_data, platform_level, row_range, bought_back=None) -> list:
    """Requêtes batchUpdate gérant les colonnes de mois (partagées par tous les secteurs, mois courant à gauche)
    et, sur les lignes "normaux"/"retards"/"défauts" de `desired`, la moyenne mensuelle des parts (%), pondérée
    par l'encours de chaque jour,
    enregistrées dans le cache d'historique de la plateforme, sur l'horizon de SON secteur.

    - une colonne n'est créée que si la plateforme a des données pour ce mois ;
    - une colonne n'est supprimée que si son mois est hors de l'horizon de tous les secteurs ;
    - les valeurs de la plateforme hors de l'horizon de son secteur sont effacées ;
    - les en-têtes de mois sont écrits sur la ligne de chaque secteur.
    Enregistre aussi les parts du jour dans le cache."""
    today = get_report_date()
    sections = _duration_sections(grid)
    own_section = _duration_own_section(sections, platform_row)
    horizon_months = _duration_horizon_months(sections, platform_row, log_problem=True)

    if platform_level:
        merged = status_history.merge_durations({key: durations for key, (_, durations) in new_data.items()})
        shares_by_key = {status_history.PLATFORM_KEY: status_history.status_shares(merged)}
    else:
        shares_by_key = {
            key: status_history.with_bought_back(status_history.status_shares(durations), (bought_back or {}).get(key, 0.0))
            for key, (_, durations) in new_data.items()
        }
    shares_by_key = {key: shares for key, shares in shares_by_key.items() if shares}

    def display(history_key: str) -> str:
        return "ensemble de la plateforme" if history_key == status_history.PLATFORM_KEY else names.get(history_key, history_key)

    def percents(normal, late, default, buyback) -> str:
        return "défauts %.2f%% | buyback %.2f%% | retards %.2f%% | normaux %.2f%%" % (default * 100, buyback * 100, late * 100, normal * 100)

    path = status_history.state_path(platform)
    days, names, runs = status_history.load_history(path)
    names_by_key = {status_history.PLATFORM_KEY if key is None else key: name for key, (name, _) in new_data.items()}
    status_history.record_day(days, names, runs, today, shares_by_key, names_by_key, today, horizon_months)
    status_history.save_history(path, days, names, runs)
    for history_key, shares in shares_by_key.items():
        logger.info("[%s] %s - parts du jour %s enregistrées dans %s : %s", platform, display(history_key), today, path.name, percents(*shares[:3], status_history.buyback_share(shares)))
    if not shares_by_key:
        logger.info("[%s] aucun prêt en cours le %s : rien d'enregistré pour ce jour dans %s.", platform, today, path.name)

    own_window = status_history.window_months(today, horizon_months)
    history_keys = {status_history.PLATFORM_KEY if key is None else key for kind, key, _ in desired if kind == "status"}
    averages = {
        (history_key, month): status_history.monthly_average(days, history_key, *month)
        for history_key in history_keys for month in own_window
    }
    for (history_key, month), average in sorted(averages.items(), key=lambda item: (display(item[0][0]), item[0][1])):
        if average is None:
            continue
        samples = status_history.monthly_samples(days, history_key, *month)
        logger.info(
            "[%s] %s - moyenne de %s sur %s jour(s) : %s. Jours utilisés : %s",
            platform, display(history_key), status_history.month_label(*month), len(samples), percents(*average),
            "; ".join(f"{day} ({percents(*shares[:3], status_history.buyback_share(shares))})" for day, shares in samples),
        )
    needed = {month for (_, month), average in averages.items() if average is not None}

    in_any_window = set(own_window)
    for _, _, section_months in sections:
        in_any_window.update(status_history.window_months(
            today, section_months or status_history.DEFAULT_HORIZON_MONTHS,
        ))
    existing_months = _duration_month_columns(grid, sections)
    final_months = sorted({month for month in existing_months if month in in_any_window} | needed, reverse=True)

    requests = []
    grid_columns = worksheet.col_count
    for index in range(len(existing_months) - 1, -1, -1):
        if existing_months[index] not in final_months:
            col = _DURATION_FIRST_MONTH_COL + index
            logger.info("Suppression de la colonne %s de '%s' (mois hors de l'horizon de tous les secteurs).", _col_letter(col + 1), DURATION_SHEET_NAME)
            requests.append({"deleteDimension": {"range": {
                "sheetId": worksheet.id, "dimension": "COLUMNS", "startIndex": col, "endIndex": col + 1,
            }}})
            grid_columns -= 1
    kept_months = set(existing_months) & set(final_months)
    for index, month in enumerate(final_months):
        if month not in kept_months:
            col = _DURATION_FIRST_MONTH_COL + index
            logger.info("Création de la colonne %s ('%s') dans '%s'.", _col_letter(col + 1), status_history.month_label(*month), DURATION_SHEET_NAME)
            requests.append({"insertDimension": {
                "range": {"sheetId": worksheet.id, "dimension": "COLUMNS", "startIndex": col, "endIndex": col + 1},
                "inheritFromBefore": col >= grid_columns,  # Google exige l'héritage pour une insertion après la dernière colonne
            }})
            grid_columns += 1

    end_column = _DURATION_FIRST_MONTH_COL + len(final_months)
    row_shift = len(desired) - (end_row - platform_row - 1)  # décalage des lignes situées sous le bloc
    for row_idx, text, _ in sections:
        final_row = row_idx + row_shift if row_idx > platform_row else row_idx
        if own_section and row_idx == own_section[0] and not text:
            logger.info("Horizon absent de '%s'!%s%s - '1 an' par défaut écrit.", DURATION_SHEET_NAME, _col_letter(_DURATION_AMOUNT_COL + 1), row_idx)
            requests.append({"updateCells": {
                "range": row_range(final_row, final_row, _DURATION_AMOUNT_COL, _DURATION_AMOUNT_COL + 1),
                "rows": [{"values": [{"userEnteredValue": {"stringValue": "1 an"}}]}],
                "fields": "userEnteredValue",
            }})
        if final_months:
            header_cells = [
                {"userEnteredValue": {"stringValue": status_history.month_label(*month)}, "userEnteredFormat": _DURATION_HEADER_FORMAT}
                for month in final_months
            ]
            requests.append({"updateCells": {
                "range": row_range(final_row, final_row, _DURATION_FIRST_MONTH_COL, end_column),
                "rows": [{"values": header_cells}],
                "fields": "userEnteredValue,userEnteredFormat(horizontalAlignment,textFormat)",
            }})

    status_index = {label: index for index, label in enumerate(_DURATION_STATUS_LABELS)}
    rows = []
    for kind, key, label in desired:
        if kind != "status":
            rows.append({"values": [{}] * len(final_months)})
            continue
        history_key = status_history.PLATFORM_KEY if key is None else key
        cells = []
        for month in final_months:
            average = averages.get((history_key, month))
            cell_value = {"userEnteredFormat": _DURATION_PERCENT_FORMAT}
            if average is not None:
                cell_value["userEnteredValue"] = {"numberValue": round(average[status_index[label]], 6)}
            cells.append(cell_value)
        rows.append({"values": cells})
    if rows and final_months:
        requests.append({"updateCells": {
            "range": row_range(platform_row + 1, platform_row + len(desired), _DURATION_FIRST_MONTH_COL, end_column),
            "rows": rows,
            "fields": "userEnteredValue,userEnteredFormat(numberFormat)",
        }})
    return requests


def fill_remaining_duration_amounts(
    platform: str, durations_by_originator: dict, platform_level: bool = False, projects: bool = False, rates=None,
    target_totals: dict | None = None, reclassify_buyback: bool = True, bought_back: dict | None = None,
    buyback_terms: dict | None = None,
):
    """Synchronise le bloc de la plateforme `platform` (ligne dont la
    colonne A vaut exactement son nom) dans l'onglet "durée" :

    - une ligne par société de prêt (nom en colonne A, délai de buyback en colonne C - "2 mois", vide = pas de buyback,
      conservé tel quel, repris de l'ancienne colonne E s'il y est encore ; vide à la création ; ignoré si la ligne de la
      plateforme porte un délai en colonne C, qui
      vaut alors pour toutes ses sociétés, y compris les nouvelles), créée
      si absente et supprimée seulement quand elle n'a plus de prêt ET plus aucune donnée
      dans l'historique de l'horizon (une société sans prêt en cours garde sa ligne et ses lignes de statut) ;
    - sous chacune, les lignes "défauts", "buyback", "retards", "normaux" (dans cet ordre ; "buyback" seulement pour une
      société ayant un délai de buyback, voir ci-dessous) portant, à
      partir de la colonne F, la moyenne mensuelle (un mois par colonne, le mois
      courant à gauche, sur l'horizon du secteur de la plateforme lu en colonne E de la ligne du
      secteur, voir shared.duration_status_history) de la part de chaque statut dans
      l'encours de la société ;
    - sous chacune de ces lignes de statut, ses lignes de durée restante ("32 mois 29 jours", "5
      jours"...) par durée (triées par durée croissante, créée/supprimée de
      la même façon), la durée en colonne B, la durée avant buyback anticipé en colonne C (voir `buyback_terms`),
      le rendement (%) en colonne D et le montant correspondant en
      colonne E. La colonne A de ces lignes reste vide pour une société de prêt, et porte le nom du projet pour
      une plateforme de projets (`platform_level`).

    `rates` : `shared.remaining_duration.RateWeights` des taux de rendement (%) des prêts, rangés sous les
    mêmes clés/termes que `durations_by_originator` ; une ligne regroupant plusieurs prêts reçoit la moyenne
    pondérée par montant de leurs taux. Sans taux connu, la cellule reste vide.

    `durations_by_originator` : {société de prêt: {(mois, jours): montant}},
    ex. {"Société A": {(24, 0): 1000.0, (5, 12): 500.0}}. Un terme négatif
    (mois, jours) = prêt en retard, libellé "2 mois 5 jours de retard" ; un terme
    (mois, jours, "buyback") = prêt en retard depuis au moins le délai de buyback de sa société, libellé
    "2 mois 5 jours de buyback" (les termes en retard sont reclassés ainsi ici, selon ce délai) ; un terme
    (mois, jours, "default") = prêt en défaut, libellé "2 mois 5 jours de défaut". Les lignes déjà présentes et
    toujours valides sont conservées (leur ordre aussi), seules les lignes
    manquantes/périmées (y compris les lignes à nom vide) sont insérées/supprimées.
    `platform_level` : plateforme sans société de prêt (projets, compte unique...) ; il n'y a pas de ligne de
    société : les trois lignes de statut sont posées directement sous la ligne de la plateforme, avec la part
    calculée sur tout son encours, et `durations_by_originator` regroupe ses prêts par clé quelconque.
    `projects` (avec `platform_level`) : ces clés sont des noms de projets, écrits en colonne A de chaque ligne
    de durée (sinon la colonne A de ces lignes reste vide).
    `target_totals` : {société de prêt (casse et espaces ignorés) : montant total} - (None pour une plateforme
    `platform_level`) ; les montants arrondis au centime de ses lignes somment alors exactement à ce total (le
    montant affiché dans l'onglet "répartition géographique"). Sans total connu, la somme des prêts fait foi.
    `reclassify_buyback` : False quand la plateforme pose elle-même les termes (mois, jours, "buyback") (délai de
    buyback compté depuis autre chose que le retard du terme, ex. Lendermarket) ; les termes en retard restent alors tels quels.
    `bought_back` : {société de prêt (casse et espaces ignorés) : montant} de prêts déjà rachetés, donc plus dans
    l'encours (ex. Loanch rachète et clôture le prêt dès le délai atteint) ; ils comptent comme "buyback" dans les
    parts (%) du jour enregistrées dans l'historique, sans ajouter de ligne de durée (voir
    shared.duration_status_history.with_bought_back).
    `buyback_terms` : {société de prêt: {terme: {terme avant buyback: montant}}} pour les plateformes dont l'API
    donne la date du buyback anticipé (early buyback), les montants d'un terme sommant au plus à son montant
    dans `durations_by_originator`. Le terme avant buyback ((mois, jours), calculé comme la durée restante) est écrit
    en colonne C ; une ligne de durée existe alors par couple (durée restante, durée avant buyback), la part sans
    durée avant buyback connue gardant la colonne C vide. Sans `buyback_terms`, la colonne C reste vide.
        Le bloc s'arrête à la prochaine plateforme/section ou à la fin de la feuille.
    """
    bought_back = {name.strip().casefold(): float(amount) for name, amount in (bought_back or {}).items()}
    worksheet = get_worksheet_by_name(DURATION_SHEET_NAME)
    grid = _load_grid(worksheet)
    if _duration_layout_is_legacy(grid):
        # Ancien format : on insère la colonne B (les références des formules suivent automatiquement).
        logger.info("Ancien format de '%s' détecté - insertion de la colonne B des durées.", DURATION_SHEET_NAME)
        _call_with_retry(worksheet.client.batch_update, worksheet.spreadsheet_id, {"requests": [{"insertDimension": {
            "range": {"sheetId": worksheet.id, "dimension": "COLUMNS", "startIndex": 1, "endIndex": 2},
            "inheritFromBefore": True,
        }}]})
        grid = _load_grid(worksheet)
    if _duration_layout_lacks_rate_column(grid):
        # Colonne des rendements à insérer avant les montants (les références des formules suivent automatiquement).
        logger.info("Colonne des rendements absente de '%s' - insertion.", DURATION_SHEET_NAME)
        section_rows = [row_idx for row_idx, _, _ in _duration_sections(grid, _TAUX_AMOUNT_COL)]
        rate_column_requests = [{"insertDimension": {
            "range": {"sheetId": worksheet.id, "dimension": "COLUMNS", "startIndex": _TAUX_RATE_COL, "endIndex": _TAUX_RATE_COL + 1},
            "inheritFromBefore": True,
        }}]
        for row_idx in section_rows:
            rate_column_requests.append({"updateCells": {
                "range": {
                    "sheetId": worksheet.id, "startRowIndex": row_idx - 1, "endRowIndex": row_idx,
                    "startColumnIndex": _TAUX_RATE_COL, "endColumnIndex": _TAUX_RATE_COL + 1,
                },
                "rows": [{"values": [{
                    "userEnteredValue": {"stringValue": _DURATION_RATE_HEADER}, "userEnteredFormat": _DURATION_HEADER_FORMAT,
                }]}],
                "fields": "userEnteredValue,userEnteredFormat(horizontalAlignment,textFormat)",
            }})
        _call_with_retry(worksheet.client.batch_update, worksheet.spreadsheet_id, {"requests": rate_column_requests})
        grid = _load_grid(worksheet)
    if _duration_layout_lacks_buyback_term_column(grid):
        # Colonne C des durées avant buyback à insérer avant les rendements (les références des formules suivent automatiquement).
        logger.info("Colonne C des durées avant buyback absente de '%s' - insertion.", DURATION_SHEET_NAME)
        buyback_column_requests = [{"insertDimension": {
            "range": {
                "sheetId": worksheet.id, "dimension": "COLUMNS",
                "startIndex": _DURATION_BUYBACK_TERM_COL, "endIndex": _DURATION_BUYBACK_TERM_COL + 1,
            },
            "inheritFromBefore": True,
        }}]
        for row_idx, _, _ in _duration_sections(grid, _TAUX_AMOUNT_COL):
            buyback_column_requests.append({"updateCells": {
                "range": {
                    "sheetId": worksheet.id, "startRowIndex": row_idx - 1, "endRowIndex": row_idx,
                    "startColumnIndex": _DURATION_BUYBACK_TERM_COL, "endColumnIndex": _DURATION_BUYBACK_TERM_COL + 1,
                },
                "rows": [{"values": [{
                    "userEnteredValue": {"stringValue": _DURATION_BUYBACK_TERM_HEADER}, "userEnteredFormat": _DURATION_HEADER_FORMAT,
                }]}],
                "fields": "userEnteredValue,userEnteredFormat(horizontalAlignment,textFormat)",
            }})
        _call_with_retry(worksheet.client.batch_update, worksheet.spreadsheet_id, {"requests": buyback_column_requests})
        grid = _load_grid(worksheet)

    def cell(row_idx: int, col: int = 0) -> str:
        row = grid[row_idx - 1]
        return row[col].strip() if len(row) > col else ""

    platform_row = next(
        (i for i in range(1, len(grid) + 1) if cell(i).casefold() == platform.casefold()), None
    )
    created_platform_row = False
    if platform_row is None:
        grid, created_platform_row = _ensure_platform_row(worksheet, grid, platform)
        platform_row = next(
            (i for i in range(1, len(grid) + 1) if cell(i).casefold() == platform.casefold()), None
        )
    if platform_row is None:
        logger.warning("Plateforme '%s' non trouvée dans l'onglet '%s' - rien écrit.", platform, DURATION_SHEET_NAME)
        return

    amount_letter = _col_letter(_DURATION_AMOUNT_COL + 1)
    total_cell = _call_with_retry(worksheet.get, f"{amount_letter}{platform_row}", value_render_option="FORMULA")
    # Une ligne tout juste créée n'a pas encore de total : il est posé avec le bloc.
    has_total_formula = created_platform_row or bool(
        total_cell and total_cell[0] and f"INDEX('{DURATION_SHEET_NAME}'!{amount_letter}:{amount_letter}" in str(total_cell[0][0])
    )

    platform_names, section_names = _label_kinds(grid)
    boundaries = platform_names | section_names
    boundaries.discard(platform.casefold())
    # Le bloc va jusqu'à la prochaine plateforme/section (ou la fin de la feuille), SANS s'arrêter aux
    # cellules vides : des lignes orphelines (nom vide, durées d'anciens runs) y traînaient sinon
    # indéfiniment, hors du bloc, et n'étaient jamais supprimées (montants en double).
    end_row = platform_row + 1
    while end_row <= len(grid) and cell(end_row).casefold() not in boundaries:
        end_row += 1

    def originator_key(name: str) -> str:
        return name.strip().casefold()

    def buyback_row_key(label: str) -> str:
        """Clé "projet" des lignes d'une société de prêt réparties par durée avant buyback (la colonne A reste vide)."""
        return "buyback|" + label.strip().casefold()

    # Chaque ligne du bloc = (type, clé société, libellé) ; "dur" a pour libellé (clé projet, durée) - clé projet
    # vide pour une société de prêt sans durée avant buyback, "buyback|<durée>" sinon. Une durée encore en colonne A
    # (ancien format) donne une ligne périmée.
    existing = []
    current_originator = None
    for row_idx in range(platform_row + 1, end_row):
        name = cell(row_idx)
        term = _parse_duration_label(cell(row_idx, _DURATION_LABEL_COL))
        if term is not None:
            # Libellé brut de la cellule : un ancien format ("33 mois 18 jours") devient périmé et est réécrit.
            buyback_label = cell(row_idx, _DURATION_BUYBACK_TERM_COL)
            project_key = originator_key(name) or (buyback_row_key(buyback_label) if buyback_label else "")
            existing.append(("dur", current_originator, (project_key, cell(row_idx, _DURATION_LABEL_COL).strip()), name))
        elif name.casefold() in _DURATION_STATUS_LABELS:
            existing.append(("status", current_originator, name.casefold(), name))
        elif _parse_duration_label(name) is not None:
            existing.append(("dur", current_originator, ("", "ancien format : " + name), name))
        else:
            current_originator = originator_key(name)
            existing.append(("orig", current_originator, current_originator, name))

    # {clé société: {terme: {clé projet: montant}}} ; la clé projet est vide pour une société de prêt (ou la part de ses
    # prêts sans durée avant buyback) et "buyback|<durée avant buyback>" pour une ligne répartie par durée avant buyback.
    project_names = {"": ""}
    buyback_labels = {}  # clé projet "buyback|..." -> (libellé de la colonne C, terme avant buyback)
    amounts_by_term = {}
    rate_entries = {}  # (clé société, terme, clé projet) -> [RateWeights.entry(), ...]
    buyback_days_by_key = {}  # clé société -> délai de buyback en jours (None = pas de buyback)
    buyback_texts = {}  # clé société -> texte écrit en colonne C de sa ligne
    rate_terms = {}  # (clé société, terme reclassé en buyback) -> terme d'origine, sous lequel `rates` a rangé son taux
    history_days = {}  # historique des parts journalières (voir shared.duration_status_history.load_history)
    buyback_source = {originator_key(name): terms for name, terms in (buyback_terms or {}).items()}
    if platform_level:
        # Plateforme sans société de prêt : un seul bloc (clé None) regroupant tous les prêts, sans ligne de société.
        merged = {}
        by_term = {}
        for project, durations in durations_by_originator.items():
            project_key = originator_key(project) if projects else ""
            project_names.setdefault(project_key, project.strip())
            for term, amount in durations.items():
                project_amounts = by_term.setdefault(term, {})
                project_amounts[project_key] = project_amounts.get(project_key, 0.0) + float(amount)
                merged[term] = round(merged.get(term, 0.0) + float(amount), 2)
        new_data = {None: (platform, merged)}
        amounts_by_term[None] = by_term
        if rates is not None:
            for project, durations in durations_by_originator.items():
                project_key = originator_key(project) if projects else ""
                for term in durations:
                    rate_entries.setdefault((None, term, project_key), []).append(rates.entry(project, term))
    else:
        # Une société sans prêt en cours garde sa ligne (et ses lignes de statut) tant que l'historique
        # de l'horizon contient des données pour elle.
        horizon_months = _duration_horizon_months(_duration_sections(grid), platform_row)
        tracked = status_history.tracked_originators(status_history.state_path(platform), get_report_date(), horizon_months)
        history_days = status_history.load_history(status_history.state_path(platform))[0]
        new_data = {}
        for name, durations in durations_by_originator.items():
            key = originator_key(name)
            if durations or key in tracked:
                new_data[key] = (name.strip(), durations or {})
        for key, name in tracked.items():
            new_data.setdefault(key, (name, {}))
        # Délai de buyback de chaque société : celui de sa ligne (modifiable dans l'onglet ou la page CarteDetailPage),
        # sinon la valeur par défaut pour une nouvelle société. Un prêt en retard depuis au moins ce délai passe de
        # "retard" à "buyback".
        existing_buyback_texts = _duration_originator_buyback_texts(grid, platform_row, end_row)
        platform_buyback_days = (
            None if platform.strip().casefold() in API_BUYBACK_PLATFORMS else _duration_platform_buyback_days(grid, platform_row)
        )
        report_date = get_report_date()
        for key, (name, durations) in list(new_data.items()):
            if platform.strip().casefold() in API_BUYBACK_PLATFORMS:
                buyback_texts[key] = ""
                days = None
            elif key in existing_buyback_texts:
                buyback_texts[key] = existing_buyback_texts[key]
                days = status_history.parse_buyback_days(buyback_texts[key])
                if buyback_texts[key] and days is None and not platform_buyback_days:
                    logger.warning(
                        "Délai de buyback illisible dans '%s'!%s%s (%r) - ignoré. Attendu : '60 jours', '2 mois'...",
                        DURATION_SHEET_NAME, _col_letter(_DURATION_BUYBACK_COL + 1), platform_row, buyback_texts[key],
                    )
            else:
                days = None
                buyback_texts[key] = ""
            if platform_buyback_days:
                days = platform_buyback_days
            buyback_days_by_key[key] = days
            if not days or not reclassify_buyback:
                continue
            converted = {}
            remapped = {}
            for term, amount in durations.items():
                new_term = remaining_duration.to_buyback_term(report_date, term, days)
                converted[new_term] = converted.get(new_term, 0.0) + float(amount)
                if new_term != term:
                    rate_terms[(key, new_term)] = term
            for term, parts in buyback_source.get(key, {}).items():
                target = remapped.setdefault(remaining_duration.to_buyback_term(report_date, term, days), {})
                for left, part in parts.items():
                    target[left] = target.get(left, 0.0) + part
            if key in buyback_source:
                buyback_source[key] = remapped
            new_data[key] = (name, converted)
        # Durées avant buyback (early buyback) : un terme réparti sur plusieurs durées avant buyback donne une ligne par
        # durée (colonne C) ; la part sans durée avant buyback connue garde la clé projet vide (colonne C vide).
        buyback_by_key = buyback_source
        for key, (_, durations) in new_data.items():
            amounts_by_term[key] = {}
            for term, amount in durations.items():
                parts = buyback_by_key.get(key, {}).get(term) or {}
                if not parts:
                    # Prêt en retard, en buyback ou en défaut : durée avant buyback = délai de la société - retard (négative si dépassé).
                    left = remaining_duration.buyback_countdown_term(report_date, term, buyback_days_by_key.get(key))
                    if left is not None:
                        parts = {left: float(amount)}
                by_project = {}
                for buyback_term, part in parts.items():
                    label = _buyback_term_label(buyback_term)
                    project_key = buyback_row_key(label)
                    project_names.setdefault(project_key, "")
                    buyback_labels[project_key] = (label, buyback_term)
                    by_project[project_key] = by_project.get(project_key, 0.0) + float(part)
                rest = float(amount) - sum(by_project.values())
                if rest > 0.005 or not by_project:
                    by_project[""] = max(rest, 0.0) if by_project else float(amount)
                amounts_by_term[key][term] = by_project
            if rates is not None:
                for term, by_project in amounts_by_term[key].items():
                    for project_key in by_project:
                        rate_entries[(key, term, project_key)] = [rates.entry(key, rate_terms.get((key, term), term))]
    # Trace des durées non normales (retard / buyback / défaut) telles qu'écrites dans l'onglet : la date de départ
    # du compteur se déduit de la date du rapport moins la durée.
    log_date = get_report_date()
    for key, (name, durations) in new_data.items():
        abnormal = [
            (term, amount) for term, amount in sorted(durations.items(), key=lambda item: _duration_sort_key(item[0]))
            if status_history.classify_term(term) != "normal"
        ]
        if abnormal:
            logger.info(
                "[%s] %s - durées non normales au %s (délai de buyback : %s jours) : %s", platform, name or platform, log_date,
                buyback_days_by_key.get(key), "; ".join(f"{status_history.classify_term(term)} '{_duration_label(term)}' = {amount:.2f}" for term, amount in abnormal),
            )
    # Arrondi au centime des montants de chaque société, sans que la somme de ses lignes dérive du total voulu.
    targets = {None if key is None else originator_key(key): total for key, total in (target_totals or {}).items()}
    for key, by_term in amounts_by_term.items():
        leaves = {(term, project_key): amount for term, projects_ in by_term.items() for project_key, amount in projects_.items()}
        rounded = {}
        for (term, project_key), amount in round_to_total(leaves, targets.get(key)).items():
            rounded.setdefault(term, {})[project_key] = amount
        amounts_by_term[key] = rounded
    existing_order = [key for kind, key, _, _ in existing if kind == "orig" and key in new_data]
    existing_order = list(dict.fromkeys(existing_order))
    new_keys = sorted(
        (key for key in new_data if key not in existing_order),
        key=lambda key: -sum(new_data[key][1].values()),
    )
    # Sociétés en défaut puis en retard d'abord (la plus grosse durée en premier), les autres gardent leur ordre.
    problem_keys = sorted(
        (key for key in new_data if _problem_priority(new_data[key][1]) is not None),
        key=lambda key: _problem_priority(new_data[key][1]),
    )
    ordered_keys = problem_keys + [key for key in existing_order + new_keys if key not in problem_keys]

    desired = []
    desired_texts = {}  # item -> (texte colonne A, texte colonne B, texte colonne C)
    amounts_by_item = {}
    rates_by_item = {}
    for key in ordered_keys:
        name, durations = new_data[key]
        if not platform_level:
            desired.append(("orig", key, key))
            desired_texts[("orig", key, key)] = (name, "", "")
        # Pour chaque statut (défauts, buyback, retards, normaux) : sa ligne de part (%) puis ses lignes de durée.
        # La ligne "buyback" n'existe que pour une société ayant un délai de buyback, un prêt en buyback ou du buyback
        # dans son historique (pour que son % des mois passés ne disparaisse pas dès que ses prêts en buyback sont remboursés).
        has_buyback = (
            bool(buyback_days_by_key.get(key))
            or bought_back.get(key, 0.0) > 0
            or any(status_history.classify_term(term) == "buyback" for term in durations)
            or any(key in shares and status_history.buyback_share(shares[key]) > 0 for shares in history_days.values())
        )
        for status_label in _DURATION_STATUS_DISPLAY_ORDER:
            if status_label == "buyback" and not has_buyback:
                continue
            desired.append(("status", key, status_label))
            desired_texts[("status", key, status_label)] = (status_label, "", "")
            for term in sorted(durations, key=_duration_sort_key):
                if _DURATION_STATUS_BY_CLASS[status_history.classify_term(term)] != status_label:
                    continue
                label = _duration_label(term)
                for project_key in sorted(amounts_by_term[key][term], key=lambda project_key: (
                    project_names[project_key].casefold(), buyback_labels.get(project_key, ("", (-1, -1)))[1][:2],
                )):
                    item = ("dur", key, (project_key, label))
                    desired.append(item)
                    desired_texts[item] = (project_names[project_key], label, buyback_labels.get(project_key, ("",))[0])
                    amounts_by_item[item] = amounts_by_term[key][term][project_key]
                    rate_percent = weighted_rate(rate_entries.get((key, term, project_key), []))
                    if rate_percent is not None:
                        rates_by_item[item] = round(rate_percent / 100, 6)
    desired_keys = set(desired)

    # 1) Suppression (de bas en haut, par plages contiguës) des lignes périmées.
    stale_rows = [
        platform_row + 1 + i
        for i, (kind, key, label, _) in enumerate(existing)
        if (kind, key, label) not in desired_keys
    ]
    deleted_ranges = []
    for row_idx in reversed(stale_rows):
        if deleted_ranges and deleted_ranges[-1][0] == row_idx + 1:
            deleted_ranges[-1][0] = row_idx
        else:
            deleted_ranges.append([row_idx, row_idx])
    # Toutes les modifications sont regroupées dans UN SEUL appel batchUpdate (exécuté séquentiellement,
    # de façon atomique) : un appel par suppression/insertion épuisait le quota "Write requests per minute".
    requests = []

    def row_range(first_row: int, last_row: int, first_col: int = 0, last_col: int = None) -> dict:
        grid_range = {
            "sheetId": worksheet.id,
            "startRowIndex": first_row - 1,
            "endRowIndex": last_row,
            "startColumnIndex": first_col,
        }
        if last_col is not None:
            grid_range["endColumnIndex"] = last_col
        return grid_range

    def delete_rows_request(first_row: int, last_row: int) -> dict:
        return {"deleteDimension": {"range": {
            "sheetId": worksheet.id, "dimension": "ROWS", "startIndex": first_row - 1, "endIndex": last_row,
        }}}

    for start, stop in deleted_ranges:
        logger.info("Suppression des lignes périmées %s-%s de '%s' (plateforme '%s').", start, stop, DURATION_SHEET_NAME, platform)
        requests.append(delete_rows_request(start, stop))
    kept = [(kind, key, label) for kind, key, label, _ in existing if (kind, key, label) in desired_keys]

    # 2) Insertion des lignes manquantes, par plages contiguës.
    inserted_rows = {}
    pending = []
    pointer = 0

    def flush(first_index: int):
        if not pending:
            return
        insert_at = platform_row + 1 + first_index
        logger.info("Insertion de %s ligne(s) à la ligne %s de '%s' (plateforme '%s').", len(pending), insert_at, DURATION_SHEET_NAME, platform)
        requests.append({"insertDimension": {
            "range": {"sheetId": worksheet.id, "dimension": "ROWS", "startIndex": insert_at - 1, "endIndex": insert_at - 1 + len(pending)},
            "inheritFromBefore": False,
        }})
        requests.append({"updateCells": {
            "range": row_range(insert_at, insert_at + len(pending) - 1, 0, 3),
            "rows": [
                {"values": [{"userEnteredValue": {"stringValue": text}} if text else {} for text in desired_texts[item]]}
                for item in pending
            ],
            "fields": "userEnteredValue",
        }})
        for offset, item in enumerate(pending):
            inserted_rows[insert_at + offset] = item[0]
        pending.clear()

    first_pending_index = 0
    for index, item in enumerate(desired):
        if pointer < len(kept) and kept[pointer] == item:
            flush(first_pending_index)
            pointer += 1
        else:
            if not pending:
                first_pending_index = index
            pending.append(item)
    flush(first_pending_index)

    # Lignes restantes en trop (ordre incohérent avec l'ordre voulu), repoussées sous le bloc par les insertions.
    leftover = len(kept) - pointer
    if leftover:
        first_leftover = platform_row + 1 + len(desired)
        requests.append(delete_rows_request(first_leftover, first_leftover + leftover - 1))

    # 3) Mise en forme des nouvelles lignes + écriture des montants.
    for row_idx, kind in inserted_rows.items():
        for col, cell_format in (
            (0, _DURATION_ORIGINATOR_FORMAT if kind == "orig" else _DURATION_ROW_FORMAT),
            (_DURATION_LABEL_COL, _DURATION_ROW_FORMAT),
            (_DURATION_BUYBACK_TERM_COL, _DURATION_ROW_FORMAT),
            (_DURATION_RATE_COL, _DURATION_RATE_FORMAT),
            (_DURATION_AMOUNT_COL, _DURATION_AMOUNT_FORMAT),
        ):
            requests.append({"repeatCell": {
                "range": row_range(row_idx, row_idx, col, col + 1),
                "cell": {"userEnteredFormat": cell_format},
                "fields": "userEnteredFormat(%s)" % ",".join(cell_format.keys()),
            }})
        # Une ligne ajoutée en fin de bloc hérite du fond de la ligne de secteur située dessous, dans toutes les colonnes de mois.
        requests.append({"repeatCell": {
            "range": row_range(row_idx, row_idx, _DURATION_FIRST_MONTH_COL),
            "cell": {"userEnteredFormat": _DURATION_MONTH_CELL_FORMAT},
            "fields": "userEnteredFormat(backgroundColor,borders)",
        }})

    amount_rows = []
    for item in desired:
        if item[0] == "dur":
            rate_cell = {"userEnteredFormat": {"numberFormat": _DURATION_RATE_FORMAT["numberFormat"]}}
            if item in rates_by_item:
                rate_cell["userEnteredValue"] = {"numberValue": rates_by_item[item]}
            amount_cell = {
                "userEnteredFormat": {"numberFormat": _DURATION_AMOUNT_FORMAT["numberFormat"]},
                "userEnteredValue": {"numberValue": float(amounts_by_item[item])},
            }
            amount_rows.append({"values": [rate_cell, amount_cell]})
        else:
            # Lignes de société et de statut : pas de montant (le délai de buyback d'une société est écrit en colonne C ci-dessous ;
            # l'ancienne colonne E est vidée).
            amount_rows.append({"values": [{}, {}]})
    if amount_rows:
        requests.append({"updateCells": {
            "range": row_range(platform_row + 1, platform_row + len(desired), _DURATION_RATE_COL, _DURATION_AMOUNT_COL + 1),
            "rows": amount_rows,
            "fields": "userEnteredValue,userEnteredFormat(numberFormat)",
        }})
    for index, item in enumerate(desired):
        if item[0] == "orig":
            text = buyback_texts.get(item[1], "")
            row_idx = platform_row + 1 + index
            requests.append({"updateCells": {
                "range": row_range(row_idx, row_idx, _DURATION_BUYBACK_COL, _DURATION_BUYBACK_COL + 1),
                "rows": [{"values": [{"userEnteredValue": {"stringValue": text}} if text else {}]}],
                "fields": "userEnteredValue",
            }})

    # La cellule du total de la ligne plateforme (colonne des montants) porte la somme du bloc
    # (=SUM(D<1re ligne>:INDEX(D:D;ROW(<ligne suivante>)-1))) : supprimer la 1re ligne du bloc (ordre changé) la
    # casse en #REF!, on la réécrit donc avec les lignes finales.
    if desired and has_total_formula:
        requests.append({"updateCells": {
            "range": row_range(platform_row, platform_row, _DURATION_AMOUNT_COL, _DURATION_AMOUNT_COL + 1),
            "rows": [{"values": [{"userEnteredValue": {"formulaValue": (
                f"=SUM({amount_letter}{platform_row + 1}:INDEX('{DURATION_SHEET_NAME}'!{amount_letter}:{amount_letter};"
                f"ROW({amount_letter}{platform_row + len(desired) + 1})-1))"
            )}}]}],
            "fields": "userEnteredValue",
        }})

    requests.extend(_duration_status_requests(
        worksheet, grid, platform, platform_row, end_row, desired, new_data, platform_level, row_range, bought_back,
    ))

    if requests:
        _call_with_retry(worksheet.client.batch_update, worksheet.spreadsheet_id, {"requests": requests})

    _stamp_duration_report_date(worksheet, platform, get_report_date())

    logger.info(
        "Mise à jour de '%s' terminée pour %s : %s société(s) de prêt, %s ligne(s) de durée.",
        DURATION_SHEET_NAME, platform, len(new_data), sum(1 for kind, _, _ in desired if kind == "dur"),
    )


# Date (ISO) à laquelle les durées d'une plateforme ont été calculées, mémorisée en métadonnée de développeur de l'onglet "durée"
# (clé "duree_date|<plateforme en minuscules>") : invisible, hors de la grille, sans effet sur la mise en page. La page CarteDetailPage
# s'en sert comme date de référence pour recalculer les durées avant buyback quand un délai est modifié.
_DURATION_REPORT_DATE_KEY_PREFIX = "duree_date|"


def _stamp_duration_report_date(worksheet, platform: str, report_date) -> None:
    """Enregistre `report_date` comme date de calcul des durées de `platform`. N'interrompt jamais le calcul : un échec est seulement journalisé."""
    key = _DURATION_REPORT_DATE_KEY_PREFIX + platform.strip().casefold()
    try:
        _call_with_retry(worksheet.client.batch_update, worksheet.spreadsheet_id, {"requests": [
            {"deleteDeveloperMetadata": {"dataFilter": {"developerMetadataLookup": {"metadataKey": key}}}},
            {"createDeveloperMetadata": {"developerMetadata": {
                "metadataKey": key, "metadataValue": report_date.isoformat(),
                "location": {"sheetId": worksheet.id}, "visibility": "DOCUMENT",
            }}},
        ]})
    except Exception as exc:
        logger.warning("Date de calcul des durées de %s non enregistrée dans '%s' (%s).", platform, DURATION_SHEET_NAME, exc)


def _col_letter(col_idx: int) -> str:
    """Retourne juste la partie lettre(s) d'une colonne 1-based (ex. 5 -> 'E')."""
    return re.sub(r"\d+", "", rowcol_to_a1(1, col_idx))


def _normalize_borrower_name(name: str) -> str:
    return " ".join(name.strip().lower().split())


LANDE_STATUS_ORDER = ("current", "5-30", "31-60", "60", "default")
LANDE_STATUS_HEADER_LABELS = {
    "5-30": "5-30 jours de retard",
    "31-60": "31-60 jours de retard",
    "60": "60+ jours de retard",
    "default": "en défaut",
}
# Style relevé sur les lignes d'en-tête existantes de la feuille (identique à la ligne "non investi").
STATUS_HEADER_STYLE = {
    "horizontalAlignment": "LEFT",
    "textFormat": {"fontFamily": "Arial", "fontSize": 9, "italic": True, "bold": False},
    "backgroundColor": {"red": 0.9372549, "green": 0.9372549, "blue": 0.9372549},
}


def _lande_status_of_header(name: str):
    """Statut Lande correspondant à une ligne d'en-tête de section, ou None."""
    n = name.strip().casefold()
    if "défaut" in n or "defaut" in n:
        return "default"
    if "60+" in n or "+60" in n:
        return "60"
    if "31-60" in n:
        return "31-60"
    if "5-30" in n:
        return "5-30"
    return None


def fill_platform_loan_geo_amounts(
    platform: str, loan_amounts: dict, loan_statuses, status_order: tuple,
    status_header_labels: dict, header_status_of,
) -> list:
    """Met à jour les lignes de prêts/projets d'une plateforme (Lande, Bricks...)
    dans la matrice pays de "Répartition géographique". ``loan_amounts`` est
    indexé par identifiant de prêt, puis par pays : ``{loan_id: {country: remaining_amount}}``.
    ``status_order`` (le 1er = statut sain, sans en-tête), ``status_header_labels`` et
    ``header_status_of(nom_ligne)`` décrivent les lignes d'en-tête de statut propres à la plateforme.
    Les prêts absents du relevé actif sont supprimés; la ligne plateforme est
    réécrite en formules de somme de ses sous-lignes (comme Bienprêter) et la
    ligne ``non investi`` reste gérée par sa fonction dédiée.
    ``loan_statuses`` (``{loan_id: "current"|"5-30"|"31-60"|"60"|"default"}``)
    range chaque prêt sous la ligne d'en-tête de son statut ("5-30 jours de
    retard", "31-60 jours de retard", "60+ jours de retard", "en défaut", dans
    cet ordre sous "non investi") ; les prêts sains restent au-dessus du premier
    en-tête. Un en-tête est créé s'il a au moins un prêt, supprimé sinon.
    """
    logger.info("Début mise à jour Répartition géographique / %s (%d prêt(s))", platform, len(loan_amounts))
    issues = []
    worksheet = get_worksheet_by_name("Répartition géographique")
    grid = _load_grid(worksheet)

    geo_pos = find_cell_by_value(grid, "Répartition géographique")
    if not geo_pos:
        message = f"Section 'Répartition géographique' non trouvée - lignes de prêts {platform} non mises à jour."
        logger.warning(message)
        return [message]
    geo_row, geo_col = geo_pos

    platform_row = find_first_cell_containing_below(grid, geo_row, geo_col, platform)
    if not platform_row:
        message = f"Ligne '{platform}' non trouvée sous 'Répartition géographique'."
        logger.warning(message)
        return [message]

    grid = _ensure_geo_country_columns(
        worksheet, grid, geo_row, geo_col,
        [country for countries in loan_amounts.values() for country in countries], platform, issues,
    )
    end_row = _find_geo_block_end_row(grid, geo_row, geo_col, platform_row, platform)
    header_row = grid[geo_row - 1]
    country_columns = {
        _country_sort_key(header_row[col_idx - 1]): col_idx
        for col_idx in range(geo_col + 2, len(header_row) + 1)
        if header_row[col_idx - 1].strip()
    }
    if not country_columns:
        raise RuntimeError(f"Aucune colonne pays trouvée pour la répartition géographique {platform}.")

    first_country_letter = _col_letter(min(country_columns.values()))
    target_col = geo_col + 1
    normalized_amounts = {
        _normalize_borrower_name(str(loan_id)): countries
        for loan_id, countries in loan_amounts.items()
    }

    # Ligne plateforme = sommes de ses sous-lignes (comme Bienprêter) ; la borne basse suit les insertions/suppressions.
    platform_updates = []
    for col_idx in [target_col, *country_columns.values()]:
        letter = _col_letter(col_idx)
        platform_updates.append({
            "range": rowcol_to_a1(platform_row, col_idx),
            "values": [[f"=SOMME({letter}{platform_row + 1}:INDEX({letter}:{letter};ROW({letter}{end_row})-1))"]],
        })
    statuses = {_normalize_borrower_name(str(loan_id)): status for loan_id, status in (loan_statuses or {}).items()}
    status_headers = {}  # statut -> numéro de ligne de l'en-tête de section
    for row_idx in range(platform_row + 1, end_row):
        row = grid[row_idx - 1]
        name = row[geo_col - 1].strip() if geo_col - 1 < len(row) else ""
        header_status = header_status_of(name) if name else None
        if header_status and header_status not in status_headers:
            status_headers[header_status] = row_idx
    header_status_by_row = {row_idx: status for status, row_idx in status_headers.items()}

    def section_of(normalized_id: str):
        """Statut de l'en-tête sous lequel ranger le prêt (None = prêt sain, avant le premier en-tête)."""
        status = statuses.get(normalized_id)
        return status if status in status_header_labels else None

    needed_headers = {section_of(normalized) for normalized in normalized_amounts} - {None}

    rows_to_delete = []
    existing_rows = {}
    current_section = None
    for row_idx in range(platform_row + 1, end_row):
        row = grid[row_idx - 1]
        name = row[geo_col - 1].strip() if geo_col - 1 < len(row) else ""
        if row_idx in header_status_by_row:
            current_section = header_status_by_row[row_idx]
            if current_section not in needed_headers:
                rows_to_delete.append(row_idx)
            continue
        if not name or name.casefold() == "non investi":
            continue
        normalized = _normalize_borrower_name(name)
        if normalized not in normalized_amounts or section_of(normalized) != current_section:
            rows_to_delete.append(row_idx)
            continue
        existing_rows.setdefault(normalized, row_idx)

    updates = list(platform_updates)
    rows_to_restyle = []
    pending_new_loans = []
    countries_with_amount = set()
    for loan_id, country_amounts in loan_amounts.items():
        normalized_id = _normalize_borrower_name(str(loan_id))
        resolved_amounts = {}
        for country, amount in country_amounts.items():
            country = (country or "").strip()
            country_col = country_columns.get(_country_sort_key(country)) if country else None
            if country_col is None:
                message = f"Pays {platform} '{country or 'inconnu'}' introuvable pour le prêt {loan_id}; montant non écrit."
                logger.warning(message)
                issues.append(message)
                continue
            resolved_amounts[country_col] = resolved_amounts.get(country_col, 0.0) + amount

        countries_with_amount.update(col_idx for col_idx, amount in resolved_amounts.items() if amount)
        row_idx = existing_rows.get(normalized_id)
        if row_idx is None:
            pending_new_loans.append((str(loan_id), resolved_amounts, section_of(normalized_id)))
            continue

        rows_to_restyle.append(rowcol_to_a1(row_idx, geo_col))
        row = grid[row_idx - 1]
        filled_country_cols = {
            col_idx for col_idx in country_columns.values()
            if col_idx - 1 < len(row) and row[col_idx - 1].strip()
        }
        for country_col in filled_country_cols | set(resolved_amounts):
            address = rowcol_to_a1(row_idx, country_col)
            updates.append({"range": address, "values": [[resolved_amounts.get(country_col, 0.0)]]})
        formula = f"=SOMME({first_country_letter}{row_idx}:{row_idx})"
        updates.append({"range": rowcol_to_a1(row_idx, target_col), "values": [[formula]]})

    # La ligne de section juste au-dessus de la plateforme ("Crowdlending agricole" pour Lande) reprend la ligne de la
    # plateforme (=D124) seulement dans les pays où elle a un montant : sans ce renvoi, le "Total" du pays l'omettrait.
    updates.extend(_section_reference_updates(grid, geo_col, geo_row, platform_row, platform, countries_with_amount))
    if updates:
        _call_with_retry(worksheet.batch_update, updates, value_input_option="USER_ENTERED")

    name_style = {"horizontalAlignment": "RIGHT", "textFormat": {"fontSize": 9, "bold": False, "italic": False}}
    if rows_to_restyle:
        _call_with_retry(worksheet.format, rows_to_restyle, name_style)

    # Suppressions avant insertions : les index des lignes à supprimer sont ceux de la grille lue.
    for row_idx in sorted(rows_to_delete, reverse=True):
        logger.info("Suppression de la ligne %s obsolète %s.", platform, row_idx)
        _call_with_retry(worksheet.delete_rows, row_idx, row_idx)
        for status, header_row_idx in list(status_headers.items()):
            if header_row_idx == row_idx:
                del status_headers[status]
            elif header_row_idx > row_idx:
                status_headers[status] = header_row_idx - 1
        end_row -= 1

    # En-têtes manquants créés dans l'ordre canonique, chacun juste avant l'en-tête suivant existant (ou en fin de bloc).
    created_headers = 0
    for status in status_order[1:]:
        if status not in needed_headers or status in status_headers:
            continue
        rank = status_order.index(status)
        later_headers = [r for s, r in status_headers.items() if status_order.index(s) > rank]
        insert_row = min(later_headers) if later_headers else end_row
        row_values = [""] * geo_col
        row_values[geo_col - 1] = status_header_labels[status]
        _call_with_retry(
            worksheet.insert_rows, [row_values], insert_row,
            value_input_option="USER_ENTERED", inherit_from_before=True,
        )
        _call_with_retry(worksheet.format, rowcol_to_a1(insert_row, geo_col), STATUS_HEADER_STYLE)
        for other_status, header_row_idx in status_headers.items():
            if header_row_idx >= insert_row:
                status_headers[other_status] = header_row_idx + 1
        status_headers[status] = insert_row
        end_row += 1
        created_headers += 1
        logger.info("Ajout de la ligne %s '%s' en %s.", platform, status_header_labels[status], insert_row)

    def section_rank(section):
        return -1 if section is None else status_order.index(section)

    new_rows_to_restyle = []
    for loan_id, resolved_amounts, section in sorted(pending_new_loans, key=lambda loan: section_rank(loan[2])):
        section_start = status_headers[section] if section else platform_row
        later_headers = [r for r in status_headers.values() if r > section_start]
        insert_row = min(later_headers) if later_headers else end_row
        row_length = max([geo_col, target_col] + list(country_columns.values()))
        row_values = [""] * row_length
        row_values[geo_col - 1] = loan_id
        row_values[target_col - 1] = f"=SOMME({first_country_letter}{insert_row}:{insert_row})"
        for country_col, amount in resolved_amounts.items():
            row_values[country_col - 1] = amount
        # Hérite du format de la ligne au-dessus, jamais de celle de la plateforme suivante (jaune).
        _call_with_retry(
            worksheet.insert_rows, [row_values], insert_row,
            value_input_option="USER_ENTERED", inherit_from_before=True,
        )
        new_rows_to_restyle.append(rowcol_to_a1(insert_row, geo_col))
        for status, header_row_idx in status_headers.items():
            if header_row_idx >= insert_row:
                status_headers[status] = header_row_idx + 1
        end_row += 1

    if new_rows_to_restyle:
        _call_with_retry(worksheet.format, new_rows_to_restyle, name_style)

    logger.info(
        "Mise à jour géographique %s terminée (%d existant(s), %d ajouté(s), %d supprimé(s), %d en-tête(s) créé(s)).",
        platform, len(existing_rows), len(pending_new_loans), len(rows_to_delete), created_headers,
    )
    return issues


def _notify_geo_result(platform: str, fill) -> list:
    """Exécute `fill()` (renvoie la liste d'anomalies) et prévient par mail des anomalies ou de l'erreur bloquante
    (relancée ensuite) - les appelants Lande/Bricks ne font que les logger."""
    try:
        issues = fill()
    except Exception as exc:
        _notify_geo_issues([], platform, error=str(exc) or type(exc).__name__)
        raise
    _notify_geo_issues(issues, platform)
    return issues


def fill_lande_loan_geo_amounts(loan_amounts: dict, loan_statuses=None) -> list:
    """Lignes de prêts Lande : voir fill_platform_loan_geo_amounts()."""
    return _notify_geo_result("Lande", lambda: fill_platform_loan_geo_amounts(
        "Lande", loan_amounts, loan_statuses, LANDE_STATUS_ORDER, LANDE_STATUS_HEADER_LABELS, _lande_status_of_header,
    ))


BRICKS_STATUS_ORDER = ("current", "delay", "default")
BRICKS_STATUS_HEADER_LABELS = {"delay": "en retard", "default": "en défaut"}


def _bricks_status_of_header(name: str):
    """Statut Bricks correspondant à une ligne d'en-tête de section, ou None."""
    n = name.strip().casefold()
    if "défaut" in n or "defaut" in n:
        return "default"
    if "retard" in n:
        return "delay"
    return None


def fill_bricks_project_geo_amounts(project_amounts: dict, project_statuses=None) -> list:
    """Lignes de projets Bricks (voir _fill_bricks_project_geo_amounts), avec mail en cas d'anomalie ou d'erreur."""
    return _notify_geo_result("Bricks", lambda: _fill_bricks_project_geo_amounts(project_amounts, project_statuses))


def _fill_bricks_project_geo_amounts(project_amounts: dict, project_statuses=None) -> list:
    """Lignes de projets Bricks : voir fill_platform_loan_geo_amounts().
    ``project_amounts`` = ``{nom_projet: {pays: capital restant}}``,
    ``project_statuses`` = ``{nom_projet: "current"|"delay"|"default"}``.
    La ligne "Bricks" devient la somme de ses sous-lignes ("non investi" incluse) : l'en-tête de
    section "Crowdfunding immobilier" est donc réécrit en ``=C<ligne Bricks>`` pour ne rien compter deux fois.
    """
    issues = fill_platform_loan_geo_amounts(
        "Bricks", project_amounts, project_statuses, BRICKS_STATUS_ORDER, BRICKS_STATUS_HEADER_LABELS, _bricks_status_of_header,
    )
    worksheet = get_worksheet_by_name("Répartition géographique")
    grid = _load_grid(worksheet)
    geo_pos = find_cell_by_value(grid, "Répartition géographique")
    section_row = find_first_cell_containing_below(grid, geo_pos[0], geo_pos[1], "Crowdfunding immobilier") if geo_pos else None
    platform_row = find_first_cell_containing_below(grid, geo_pos[0], geo_pos[1], "Bricks") if geo_pos else None
    if section_row and platform_row and section_row < platform_row:
        letter = _col_letter(geo_pos[1] + 1)
        _call_with_retry(
            worksheet.update, rowcol_to_a1(section_row, geo_pos[1] + 1), [[f"={letter}{platform_row}"]],
            value_input_option="USER_ENTERED",
        )
    return issues


def fill_bienpreter_borrower_geo_amounts(borrowers: dict):
    """
    borrowers : {nom_emprunteur: {nom_pays: montant}} - les prêts Bienprêter
    actuellement en cours (statut "en remboursement"), regroupés/sommés par
    (emprunteur, pays) (ex. "EXCAVAN": {"Espagne": 300.0}). Un emprunteur
    ayant des prêts dans PLUSIEURS pays a simplement plusieurs clés - son
    montant est alors réparti sur les colonnes pays correspondantes de sa
    ligne, une par pays (FIXÉ 2026-09-08 : l'ancien comportement ne gardait
    que le premier pays trouvé et jetait silencieusement le reste,
    faussant le total réel - cas réel "ROMRADIATOARE", Roumanie + Pays Bas).

    Contrairement à fill_geographic_repartition_amounts() (un seul montant
    juste à droite du nom), le bloc "Bienprêter" de "Répartition
    géographique" est une VRAIE matrice pays x emprunteur : une colonne par
    pays (en-têtes sur la ligne "Répartition géographique" elle-même, à
    partir de geo_col+2 - la colonne juste à droite du nom, geo_col+1, est
    une colonne "total" séparée, sans en-tête pays). Pour chaque emprunteur :
    - Si une ligne du bloc porte déjà ce nom (recherche insensible à la
      casse), le montant de CHAQUE pays est écrit dans la colonne
      correspondante sur cette ligne ; toute colonne pays déjà remplie sur
      cette ligne mais absente du relevé actuel (le prêt dans ce pays n'est
      plus en cours) est remise à 0, per explicit user request - le montant
      ne doit pas rester affiché s'il n'existe plus réellement.
    - Sinon, une nouvelle ligne est INSÉRÉE juste avant la ligne de la
      plateforme suivante (donc juste après le dernier emprunteur du bloc
      Bienprêter), avec le nom + le(s) montant(s) dans la/les bonne(s)
      colonne(s) pays - son nom est explicitement formaté (aligné à droite,
      police taille 9, non gras) pour matcher le style des autres lignes
      emprunteur, car une ligne insérée hérite par défaut du style de la
      ligne d'en-tête de plateforme suivante (gras, aligné à gauche), pas
      de ses voisines.
    - Toute ligne du bloc dont le nom n'apparaît PLUS dans `borrowers` (plus
      aucun prêt en cours pour cet emprunteur, dans AUCUN pays) est
      SUPPRIMÉE.

    Par ailleurs, la colonne "total" (geo_col+1, juste à droite du nom) de
    TOUTES les lignes du bloc restantes (pas seulement celles mises à jour
    ce run) est réécrite comme une formule vivante
    "=SOMME(<1re colonne pays><ligne>:<ligne>)" (ex. "=SOMME(E395:395)") -
    cette colonne ne contenait auparavant qu'un "0,00 €" statique qui ne
    reflétait jamais les montants par pays déjà présents sur la ligne.

    IMPORTANT : la ligne "Bienprêter" elle-même (son propre total en
    geo_col+1) n'est JAMAIS touchée ici - explicitement exclue à la
    demande de l'utilisateur (ce solde est maintenu manuellement).

    Retourne une liste de courtes descriptions de problèmes rencontrés
    (pays introuvable comme en-tête de colonne, pays inconnu pour un
    emprunteur) - liste vide si tout s'est bien passé. Utilisée par
    bienpreter_diversification.py pour décider d'envoyer un email
    d'alerte (ne lève jamais d'exception pour ces cas-là, seulement pour
    une vraie erreur bloquante, ex. section/plateforme introuvable).
    """
    logger.info(
        "Début mise à jour Répartition géographique / Bienprêter (%d emprunteur(s))",
        len(borrowers),
    )

    issues = []

    worksheet = get_worksheet_by_name("Répartition géographique")
    grid = _load_grid(worksheet)

    geo_pos = find_cell_by_value(grid, "Répartition géographique")
    if not geo_pos:
        message = "La section 'Répartition géographique' n'a pas été trouvée (feuille sans doute plus ancienne) - répartition par emprunteur non écrite."
        logger.warning(message)
        issues.append(message)
        return issues
    geo_row, geo_col = geo_pos

    bienpreter_row = find_first_cell_containing_below(grid, geo_row, geo_col, "Bienprêter")
    if not bienpreter_row:
        message = "La cellule 'Bienprêter' n'a pas été trouvée sous 'Répartition géographique' - répartition par emprunteur non écrite."
        logger.warning(message)
        issues.append(message)
        return issues

    grid = _ensure_geo_country_columns(
        worksheet, grid, geo_row, geo_col,
        [country for countries in borrowers.values() for country in countries], "Bienprêter", issues,
    )
    end_row = _find_geo_block_end_row(grid, geo_row, geo_col, bienpreter_row, "Bienprêter")

    header_row = grid[geo_row - 1]
    country_columns = {
        _country_sort_key(header_row[col_idx - 1]): col_idx
        for col_idx in range(geo_col + 1, len(header_row) + 1)
        if header_row[col_idx - 1].strip()
    }
    if not country_columns:
        raise RuntimeError("Aucune colonne pays trouvée à droite de 'Répartition géographique'.")

    target_col = geo_col + 1
    first_country_col = min(country_columns.values())
    first_country_letter = _col_letter(first_country_col)

    active_names = {_normalize_borrower_name(name) for name in borrowers}

    # Toutes les lignes du bloc (SANS dédoublonner par nom, contrairement à
    # `existing_rows` ci-dessous) - sert à décider quelles lignes supprimer :
    # une ligne dont le nom n'est plus dans `borrowers` est supprimée, même
    # si un doublon du même nom existe ailleurs dans le bloc.
    #
    # BUG FIXÉ 2026-08-10 : la ligne "non investi" (ajoutée le jour même,
    # juste sous la ligne "Bienprêter") n'est PAS un emprunteur, mais son
    # nom n'est jamais vide - sans l'exclusion ci-dessous, elle finissait
    # systématiquement dans `rows_to_delete` (aucun emprunteur ne s'appelle
    # "non investi") et était supprimée à chaque run, avant même que
    # fill_geographic_repartition_uninvested_amount() ait pu y écrire quoi
    # que ce soit - d'où un "non investi" introuvable/jamais rempli pour
    # Bienprêter dans le mail récapitulatif.
    rows_to_delete = []
    existing_rows = {}
    for row_idx in range(bienpreter_row + 1, end_row):
        row = grid[row_idx - 1]
        name = row[geo_col - 1].strip() if geo_col - 1 < len(row) else ""
        if not name or name.lower() == "non investi":
            continue
        normalized = _normalize_borrower_name(name)
        existing_rows.setdefault(normalized, row_idx)
        if normalized not in active_names:
            rows_to_delete.append(row_idx)

    updates = []

    logger.info(
        "Ligne %s ('%s' elle-même) ne sera PAS écrite - seules les lignes %s à %s le seront.",
        bienpreter_row, "Bienprêter", bienpreter_row + 1, end_row - 1,
    )

    # Réécrit la formule SOMME sur les lignes du bloc qui restent (pas
    # celles sur le point d'être supprimées, ni la ligne "non investi" -
    # même exclusion/raison que ci-dessus : ce n'est pas une ligne
    # emprunteur, sa colonne total (target_col) est alimentée séparément
    # par fill_geographic_repartition_uninvested_amount()).
    for row_idx in range(bienpreter_row + 1, end_row):
        if row_idx in rows_to_delete:
            continue
        row = grid[row_idx - 1]
        name = row[geo_col - 1].strip() if geo_col - 1 < len(row) else ""
        if name.lower() == "non investi":
            continue
        formula = f"=SOMME({first_country_letter}{row_idx}:{row_idx})"
        address = rowcol_to_a1(row_idx, target_col)
        updates.append({"range": address, "values": [[formula]]})
        logger.info("Préparation écriture formule : %s = %s", address, formula)

    pending_new_borrowers = []
    name_cells_to_restyle = []

    for name, country_amounts in borrowers.items():
        # {country_col: summed_amount} for every country actually resolvable
        # to a real column - a borrower with loans in several countries ends
        # up with several entries here instead of just one.
        resolved_country_cols = {}
        for country, amount in country_amounts.items():
            country = (country or "").strip()
            country_col = country_columns.get(_country_sort_key(country)) if country else None
            if country and country_col is None:
                message = f"Pays '{country}' (emprunteur '{name}') introuvable comme en-tête de colonne - montant non écrit."
                logger.warning(message)
                issues.append(message)
            elif not country:
                message = f"Emprunteur '{name}' : pays inconnu pour {amount:.2f} EUR - montant non écrit (ligne quand même créée/mise à jour)."
                logger.warning(message)
                issues.append(message)
            if country_col is not None:
                resolved_country_cols[country_col] = resolved_country_cols.get(country_col, 0.0) + amount

        row_idx = existing_rows.get(_normalize_borrower_name(name))
        if row_idx is not None:
            name_cells_to_restyle.append(rowcol_to_a1(row_idx, geo_col))
            # Also clear any country column this row already has a value in
            # but that isn't part of this run's resolved countries anymore
            # (that country's loan is no longer active) - otherwise a stale
            # amount would keep being counted in the row's SOMME total.
            row = grid[row_idx - 1]
            currently_filled_cols = {
                col_idx for col_idx in country_columns.values()
                if col_idx - 1 < len(row) and row[col_idx - 1].strip()
            }
            for country_col in currently_filled_cols | set(resolved_country_cols):
                amount = resolved_country_cols.get(country_col, 0)
                address = rowcol_to_a1(row_idx, country_col)
                updates.append({"range": address, "values": [[amount]]})
                logger.info("Préparation écriture : %s (ligne %s) / colonne %s = %s (%s)", name, row_idx, country_col, amount, address)
        else:
            pending_new_borrowers.append((name, resolved_country_cols))

    if updates:
        _call_with_retry(worksheet.batch_update, updates, value_input_option="USER_ENTERED")

    # Style des lignes emprunteur (confirmé en direct le 2026-07-31 sur des
    # lignes déjà correctes, ex. 374/392) : nom aligné à droite, police
    # taille 9, non gras - réappliqué explicitement à CHAQUE emprunteur
    # touché ce run (existant ou nouveau), pas seulement les nouvelles
    # lignes : une ligne INSÉRÉE via insert_rows() hérite par défaut du
    # style de la ligne d'en-tête de plateforme suivante (gras, aligné à
    # gauche), pas de ses voisines emprunteur - un ancien run l'a déjà vécu
    # (ligne 'SAMAG'), d'où le fait de corriger aussi les lignes existantes.
    borrower_name_format = {
        "horizontalAlignment": "RIGHT",
        "textFormat": {"fontSize": 9, "bold": False},
    }

    insert_row = end_row
    for name, resolved_country_cols in pending_new_borrowers:
        row_length = max([geo_col, target_col] + list(resolved_country_cols))
        row_values = [""] * row_length
        row_values[geo_col - 1] = name
        row_values[target_col - 1] = f"=SOMME({first_country_letter}{insert_row}:{insert_row})"
        for country_col, amount in resolved_country_cols.items():
            row_values[country_col - 1] = amount

        logger.info(
            "Insertion d'une nouvelle ligne emprunteur '%s' à la ligne %s (colonnes pays=%s)",
            name, insert_row, resolved_country_cols,
        )
        # Hérite du format de la ligne au-dessus (un emprunteur), jamais de la plateforme suivante (gras) : sinon le total
        # et les cellules pays de la nouvelle ligne seraient en gras.
        _call_with_retry(
            worksheet.insert_rows, [row_values], insert_row,
            value_input_option="USER_ENTERED", inherit_from_before=True,
        )
        name_cells_to_restyle.append(rowcol_to_a1(insert_row, geo_col))
        insert_row += 1

    if name_cells_to_restyle:
        _call_with_retry(worksheet.format, name_cells_to_restyle, borrower_name_format)

    # Suppression des lignes emprunteur devenues obsolètes - de la plus
    # basse à la plus haute pour ne jamais invalider l'index d'une ligne
    # encore à supprimer (supprimer une ligne ne décale que celles EN
    # DESSOUS, jamais celles au-dessus).
    for row_idx in sorted(rows_to_delete, reverse=True):
        logger.info("Suppression de la ligne emprunteur obsolète %s (plus de prêt en cours).", row_idx)
        _call_with_retry(worksheet.delete_rows, row_idx, row_idx)

    logger.info(
        "Mise à jour Répartition géographique / Bienprêter terminée (%d ligne(s) existante(s) mise(s) à "
        "jour, %d nouvelle(s) ligne(s) ajoutée(s), %d ligne(s) supprimée(s)).",
        len(existing_rows), len(pending_new_borrowers), len(rows_to_delete),
    )

    return issues


def get_geo_platform_snapshot(platform: str, next_label: str) -> dict:
    """Relevé de l'état investi d'une plateforme dans "Répartition
    géographique" (la configuration des robots - actif, taux, plafonds - vit
    désormais dans l'onglet "config robots", voir shared/robot_config.py).

    `next_label` : libellé de la plateforme/section suivante, qui borne le
    bloc de `platform`.

    Retourne :
    - `country_amounts` : {pays: montant investi} lu sur la ligne de la
      plateforme (tous loans confondus, actifs ou non).
    - `loan_invested` : {nom du loan: montant investi} pour chaque ligne du
      bloc.
    - `loan_countries` : {nom du loan: pays} pour les loans dont la ligne n'a
      qu'UNE colonne pays renseignée (repli si la colonne Pays de la config
      est vide).
    """
    worksheet = get_worksheet_by_name("Répartition géographique")
    grid = _load_grid(worksheet)

    geo_pos = find_cell_by_value(grid, "Répartition géographique")
    if not geo_pos:
        raise RuntimeError("La section 'Répartition géographique' n'a pas été trouvée.")
    geo_row, geo_col = geo_pos

    platform_row = find_first_cell_containing_below(grid, geo_row, geo_col, platform)
    if not platform_row:
        raise RuntimeError(f"La cellule '{platform}' n'a pas été trouvée sous 'Répartition géographique'.")

    end_row = find_first_cell_containing_below(grid, platform_row, geo_col, next_label)
    if not end_row:
        raise RuntimeError(
            f"La cellule '{next_label}' n'a pas été trouvée sous '{platform}' "
            f"(elle délimite la fin du bloc {platform})."
        )
    # Une plateforme ajoutée automatiquement entre les deux ne doit pas être lue avec ce bloc.
    end_row = min(end_row, _find_geo_block_end_row(grid, geo_row, geo_col, platform_row, platform))

    header_row = grid[geo_row - 1]
    country_columns = {
        col_idx: header_row[col_idx - 1].strip()
        for col_idx in range(geo_col + 1, len(header_row) + 1)
        if header_row[col_idx - 1].strip()
    }
    if not country_columns:
        raise RuntimeError("Aucune colonne pays trouvée à droite de 'Répartition géographique'.")

    def cell(row, col_idx) -> str:
        return row[col_idx - 1].strip() if col_idx - 1 < len(row) else ""

    platform_data_row = grid[platform_row - 1]
    country_amounts = {
        country: _parse_french_amount(cell(platform_data_row, col_idx)) or 0.0
        for col_idx, country in country_columns.items()
    }

    loan_invested = {}
    loan_countries = {}
    for row_idx in range(platform_row + 1, end_row):
        row = grid[row_idx - 1]
        name = cell(row, geo_col)
        if not name or name.lower() == "non investi":
            continue
        loan_invested[name] = _parse_french_amount(cell(row, geo_col + 1)) or 0.0
        filled = [country for col_idx, country in country_columns.items() if cell(row, col_idx)]
        if len(filled) == 1:
            loan_countries[name] = filled[0]

    logger.info(
        "Relevé géographique %s : %d pays, %d loans (investi total %.2f).",
        platform, len(country_amounts), len(loan_invested), sum(loan_invested.values()),
    )
    return {
        "country_amounts": country_amounts,
        "loan_invested": loan_invested,
        "loan_countries": loan_countries,
    }


if __name__ == "__main__":
    fill_current_month_amounts(
        platform="Bienprêter",
        amounts={
            "total": 1000,
            "gross_interest_received": 50
        }
    )