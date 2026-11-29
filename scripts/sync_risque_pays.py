"""Synchronise les notations de risque pays de p2pempire.com (https://p2pempire.com/fr/risque-pays)
dans l'onglet Google Sheet "risque pays".

Source (page publique, aucun login, pas de navigateur) : le JSON Next.js de la page
(`__NEXT_DATA__`) contient, pour chaque pays, le score /10 et ses trois composantes
(recouvrement judiciaire, cycle du crédit, risque de change), ainsi que les traductions
françaises des noms de pays.

L'onglet est entièrement réécrit à chaque lancement : une ligne par pays, triée comme le site
(meilleur score d'abord). Le niveau de risque et la phase du cycle de crédit sont déduits du score
et du taux de prêts non performants avec les seuils affichés par le site.

Lancement : python -m scripts.sync_risque_pays   (DRY_RUN=1 pour ne rien écrire)
"""
import json
import logging
import os
import re
import traceback
from datetime import datetime
from pathlib import Path

import gspread
import requests
from gspread.utils import rowcol_to_a1

from scripts.site_drift import new_keys, new_values, notify_novelties, split_novelties
from scripts.sync_bilans_financiers import HEADERS_HTTP
from shared.google_sheet import _call_with_retry, get_worksheet_by_name
from shared.notifier import send_risque_pays_changes_email, send_risque_pays_sync_issues_email

log = logging.getLogger(__name__)

SHEET_NAME = "risque pays"
ANCHOR_SHEET_NAME = "notes bilans"  # onglet voisin, sert uniquement à retrouver le classeur si SHEET_NAME est absent
PAGE_URL = "https://p2pempire.com/fr/risque-pays"
DOMAIN = "p2pempire.com"
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
DRIFT_STATE_FILE = Path(__file__).parent / "risque_pays_site_drift_state.json"
MIN_COUNTRIES = 30  # en dessous, la page est considérée comme cassée : écriture annulée

KNOWN_COUNTRY_KEYS = {"countryName", "countryIso3", "countryScore", "enforcement", "creditCycle", "currency",
                      "currencyRisk"}
CURRENCY_RISK_FR = {"Low": "Faible", "Moderate": "Modéré", "High": "Élevé"}

# Seuils affichés par le site (score pays, puis taux de prêts non performants en %)
SCORE_LOW_FROM, SCORE_MODERATE_FROM = 6.9, 3.7
NPL_STABLE_BELOW, NPL_LATE_UP_TO = 3, 7

COLUMNS = ["Pays", "Code ISO3", "Pays (nom anglais)", "Devise", "Score pays (/10)", "Niveau de risque pays",
           "Recouvrement (indice WJP)", "Cycle du crédit (prêts non performants %)", "Phase du cycle du crédit",
           "Risque de change"]
WIDTH = len(COLUMNS)
# colonne (index) -> motif d'affichage Google Sheets
NUMBER_PATTERNS = {4: "0.0", 6: "0.00", 7: "0.0"}


def fetch_page(url: str = PAGE_URL) -> str:
    response = requests.get(url, headers=HEADERS_HTTP, timeout=30)
    response.raise_for_status()
    response.encoding = "utf-8"
    return response.text


def parse_next_data(page: str) -> dict:
    match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', page, re.S)
    if not match:
        raise RuntimeError("JSON __NEXT_DATA__ introuvable : la structure de la page a changé.")
    return json.loads(match.group(1))["props"]["pageProps"]


def risk_level(score: float) -> str:
    if score >= SCORE_LOW_FROM:
        return "Faible"
    return "Modéré" if score >= SCORE_MODERATE_FROM else "Élevé"


def credit_phase(npl: float) -> str:
    if npl < NPL_STABLE_BELOW:
        return "Stable (peu de défauts)"
    return "Fin de cycle (défauts en hausse)" if npl <= NPL_LATE_UP_TO else "Contraction (défauts élevés)"


def _num(value):
    return round(float(value), 4) if isinstance(value, (int, float)) and not isinstance(value, bool) else ""


def build_grid(page_props: dict) -> tuple[list[list], list[str]]:
    """(tableau avec en-tête, anomalies)."""
    countries = page_props.get("countriesData") or []
    translations = page_props.get("_nextI18Next", {}).get("initialI18nStore", {}).get("fr", {}).get("translation", {})
    issues = new_keys("risque pays, pays", countries, KNOWN_COUNTRY_KEYS)
    issues += new_values("risque de change", (c.get("currencyRisk") for c in countries), CURRENCY_RISK_FR)

    rows = []
    for c in countries:
        english = str(c.get("countryName") or "").strip()
        score = _num(c.get("countryScore"))
        if not english or score == "":
            issues.append(f"Pays ignoré (nom ou score absent) : {c}")
            continue
        french = translations.get(english.replace(" ", "_"))
        if not french:
            issues.append(f"Nom français introuvable pour « {english} » : nom anglais utilisé.")
            french = english
        npl = _num(c.get("creditCycle"))
        rows.append([french, c.get("countryIso3") or "", english, c.get("currency") or "", score, risk_level(score),
                     _num(c.get("enforcement")), npl, credit_phase(npl) if npl != "" else "",
                     CURRENCY_RISK_FR.get(c.get("currencyRisk"), c.get("currencyRisk") or "")])
    rows.sort(key=lambda r: (-r[4], r[0].casefold()))
    return [COLUMNS] + rows, issues


def apply_format(ws, total_rows: int) -> None:
    last_col = rowcol_to_a1(1, WIDTH)[:-1]
    formats = [
        {"range": f"A2:{last_col}{total_rows}", "format": {
            "textFormat": {"bold": False, "italic": False, "fontSize": 10},
            "backgroundColor": {"red": 1, "green": 1, "blue": 1},
            "horizontalAlignment": "LEFT", "wrapStrategy": "CLIP", "numberFormat": {"type": "TEXT"}}},
        {"range": f"A1:{last_col}1", "format": {
            "textFormat": {"bold": True, "foregroundColor": {"red": 1, "green": 1, "blue": 1}},
            "backgroundColor": {"red": 0.07, "green": 0.23, "blue": 0.26}, "wrapStrategy": "WRAP"}},
    ]
    for idx, pattern in NUMBER_PATTERNS.items():
        col = rowcol_to_a1(1, idx + 1)[:-1]
        formats.append({"range": f"{col}2:{col}{total_rows}", "format": {
            "numberFormat": {"type": "NUMBER", "pattern": pattern}, "horizontalAlignment": "RIGHT"}})
    ws.batch_format(formats)
    ws.freeze(rows=1, cols=1)


def get_or_create_worksheet():
    try:
        return get_worksheet_by_name(SHEET_NAME)
    except gspread.exceptions.WorksheetNotFound:
        log.info("Onglet '%s' absent : création.", SHEET_NAME)
        spreadsheet = get_worksheet_by_name(ANCHOR_SHEET_NAME).spreadsheet
        return _call_with_retry(spreadsheet.add_worksheet, title=SHEET_NAME, rows=100, cols=WIDTH)


def _clean(value) -> str:
    return " ".join(str(value).split())


def emptied_columns(existing: list[list[str]], grid: list[list]) -> list[str]:
    """Colonnes renseignées dans l'onglet actuel mais entièrement vides dans le nouveau tableau."""
    if len(existing) < 2:
        return []
    old_header = [_clean(c) for c in existing[0]]
    issues = []
    for i, column in enumerate(COLUMNS):
        if column not in old_header:
            continue
        old_idx = old_header.index(column)
        was_filled = any(old_idx < len(r) and _clean(r[old_idx]) for r in existing[1:])
        is_filled = any(_clean(r[i]) for r in grid[1:])
        if was_filled and not is_filled:
            issues.append(f"Colonne « {column} » : renseignée dans l'onglet mais plus aucune valeur n'est "
                          "lue sur le site ; elle vient d'être vidée.")
    return issues


def _same(old: str, new) -> bool:
    old, new = _clean(old).replace(",", "."), _clean(new)
    try:
        return float(old) == float(new)
    except ValueError:
        return old == new


def find_changes(existing: list[list[str]], grid: list[list]) -> tuple[list[str], list[str], list[dict]]:
    """(pays ajoutés, pays supprimés, modifications) entre l'onglet actuel et le nouveau tableau.
    Seules les colonnes présentes dans l'ancien en-tête sont comparées."""
    old_header = [_clean(c) for c in existing[0]]
    compared = [(c, old_header.index(c), i) for i, c in enumerate(COLUMNS) if c in old_header and i > 0]
    old_rows = {_clean(r[0]): r for r in existing[1:] if r and _clean(r[0])}
    new_rows = {r[0]: r for r in grid[1:]}
    added = [n for n in new_rows if n not in old_rows]
    removed = [n for n in old_rows if n not in new_rows]
    modified = []
    for name, new_row in new_rows.items():
        old_row = old_rows.get(name)
        if old_row is None:
            continue
        changes = []
        for column, old_idx, new_idx in compared:
            old = old_row[old_idx] if old_idx < len(old_row) else ""
            if not _same(old, new_row[new_idx]):
                changes.append((column, _clean(old), _clean(new_row[new_idx])))
        if changes:
            modified.append({"name": name, "changes": changes})
    return added, removed, modified


def run() -> None:
    try:
        sync()
    except Exception:
        log.exception("Échec de la synchronisation du risque pays.")
        if not DRY_RUN:
            send_risque_pays_sync_issues_email([], error=traceback.format_exc())
        raise


def sync() -> None:
    grid, issues = build_grid(parse_next_data(fetch_page()))
    issues, novelties = split_novelties(issues)
    log.info("Site : %d pays.", len(grid) - 1)
    if len(grid) - 1 < MIN_COUNTRIES:
        raise RuntimeError(f"Seulement {len(grid) - 1} pays lus sur le site (minimum {MIN_COUNTRIES}) : écriture annulée.")
    if DRY_RUN:
        for issue in issues + novelties:
            log.warning(issue)
        for row in grid[:15]:
            log.info("%s", row)
        log.info("DRY_RUN : aucune écriture.")
        return

    ws = get_or_create_worksheet()
    existing = _call_with_retry(ws.get_all_values, value_render_option="UNFORMATTED_VALUE")  # valeurs brutes, pas arrondies par le format
    issues += emptied_columns(existing, grid)
    for issue in issues + novelties:
        log.warning(issue)
    if issues:
        send_risque_pays_sync_issues_email(issues)
    notify_novelties("Risque pays", novelties, DRIFT_STATE_FILE, DOMAIN)

    total_rows = max(len(grid), len(existing))
    padded = [r + [""] * (WIDTH - len(r)) for r in grid] + [[""] * WIDTH for _ in range(total_rows - len(grid))]
    if ws.row_count < total_rows or ws.col_count < WIDTH:
        _call_with_retry(ws.resize, rows=max(ws.row_count, total_rows), cols=max(ws.col_count, WIDTH))
    _call_with_retry(ws.update, values=padded, range_name=f"A1:{rowcol_to_a1(total_rows, WIDTH)}", raw=True)
    old_width = max((len(r) for r in existing), default=0)
    if old_width > WIDTH:
        _call_with_retry(ws.batch_clear, [f"{rowcol_to_a1(1, WIDTH + 1)}:{rowcol_to_a1(total_rows, old_width)}"])
    _call_with_retry(apply_format, ws, total_rows)
    log.info("Onglet '%s' mis à jour (%s).", SHEET_NAME, datetime.now().strftime("%Y-%m-%d %H:%M"))

    # Onglet vide (première exécution) : rien à comparer, pas de mail.
    if len(existing) > 1:
        added, removed, modified = find_changes(existing, grid)
        if added or removed or modified:
            log.info("Changements : %d ajout(s), %d suppression(s), %d modification(s).",
                     len(added), len(removed), len(modified))
            send_risque_pays_changes_email(added, removed, modified)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    run()
