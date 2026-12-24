"""Rapprochement des noms de sociétés entre les onglets.

L'onglet "correspondances" (deux noms d'une même société par ligne) est lu par ce module et par
la web app. `check_names` signale par email, une seule fois par cas, les sociétés où l'on est
investi ("répartition géographique") ou configurées ("config robots") qui n'ont aucune
correspondance dans "notes bilans", avec le nom le plus proche en suggestion, ainsi que les
renommages du site repérés par la synchronisation des bilans.
"""
import difflib
import logging
import re
import unicodedata
from pathlib import Path

import gspread

from shared.google_sheet import _call_with_retry
from shared.notifier import send_name_mismatch_email
from shared.state import load_state, save_state

log = logging.getLogger(__name__)

ALIAS_SHEET_NAME = "correspondances"
ALIAS_HEADER = ["Nom", "Autre nom de la même société"]
DEFAULT_ALIASES = [
    ["Lande", "Lande Finance"],
    ["Creditstar", "Credistar"],
    ["Evergreen Finance", "Evergreen Finance London Limited"],
    ["ECOFINANCE IFN SA", "Ecofin. CreditPrime Roum."],
    ["DanaKredi", "DanaRupiah"],
    ["CrediWise", "Crediwise ZA"],
    ["ITF Group JSC", "ITF Group"],
]
GEO_SHEET_NAME = "répartition géographique"
ROBOTS_SHEET_NAME = "config robots"
NOTES_SHEET_NAME = "notes bilans"
STATE_FILE = Path(__file__).parent / "bilans_names_state.json"


def key(name) -> str:
    """Même normalisation que la web app : casse, accents, espaces et ponctuation ignorés."""
    text = unicodedata.normalize("NFKD", str(name or "").replace("&", "and")).casefold()
    return re.sub(r"[^a-z0-9]", "", "".join(c for c in text if not unicodedata.combining(c)))


def alias_map(rows: list[list[str]]) -> dict[str, str]:
    """{clé: clé commune} à partir des lignes de l'onglet (sans l'en-tête)."""
    parent: dict[str, str] = {}

    def root(k: str) -> str:
        while k in parent:
            k = parent[k]
        return k

    for row in rows:
        a, b = (key(row[0]), key(row[1])) if len(row) > 1 else ("", "")
        if a and b and root(a) != root(b):
            parent[root(a)] = root(b)
    return {k: root(k) for k in parent}


def get_alias_sheet(spreadsheet):
    """Onglet "correspondances", créé avec les correspondances connues s'il n'existe pas."""
    try:
        return _call_with_retry(spreadsheet.worksheet, ALIAS_SHEET_NAME)
    except gspread.exceptions.WorksheetNotFound:
        ws = _call_with_retry(spreadsheet.add_worksheet, title=ALIAS_SHEET_NAME, rows=200, cols=2)
        _call_with_retry(ws.update, values=[ALIAS_HEADER] + DEFAULT_ALIASES, range_name="A1", raw=True)
        _call_with_retry(ws.format, "A1:B1", {"textFormat": {"bold": True}})
        _call_with_retry(ws.columns_auto_resize, 0, 2)
        _call_with_retry(ws.freeze, rows=1)
        log.info("Onglet '%s' créé.", ALIAS_SHEET_NAME)
        return ws


def geo_platform_names(spreadsheet) -> list[str]:
    """Plateformes de "répartition géographique", reconnues comme la web app à leur mise en forme."""
    meta = _call_with_retry(spreadsheet.fetch_sheet_metadata, params={
        "includeGridData": "true", "ranges": [f"'{GEO_SHEET_NAME}'!B:B"],
        "fields": "sheets(data.rowData.values(formattedValue,effectiveFormat("
                  "textFormat(bold,italic,fontSize),horizontalAlignment)))"})
    names, crowd = [], False
    for row in meta["sheets"][0]["data"][0].get("rowData", []):
        cell = (row.get("values") or [{}])[0]
        text = str(cell.get("formattedValue", "")).strip()
        fmt = cell.get("effectiveFormat", {})
        font = fmt.get("textFormat", {})
        if not text or not font.get("bold"):
            continue
        if font.get("fontSize", 10) >= 11:
            crowd = text.casefold().startswith("crowd")
            continue
        if (crowd and not font.get("italic") and fmt.get("horizontalAlignment") not in ("RIGHT", "CENTER")
                and not re.match(r"total\b", text, re.I)):
            names.append(re.sub(r"\s*\(.*?\)\s*$", "", text.replace("*", "")).strip())
    return names


def _amount(text) -> float:
    try:
        return float(re.sub(r"[^\d,.\-]", "", str(text)).replace(",", "."))
    except ValueError:
        return 0.0


def _label(row: list, col: int) -> str:
    return str(row[col]).replace("*", "").strip() if len(row) > col else ""


def companies_by_platform(notes: list[list[str]], platforms: dict[str, str], aliases: dict) -> dict[str, list[str]]:
    """{clé plateforme: [sociétés]} de l'onglet "notes bilans"."""
    header = [str(c).strip() for c in notes[0]]
    id_col = header.index("ID site") if "ID site" in header else None
    out: dict[str, list[str]] = {}
    current = None
    for row in notes[1:]:
        name = _label(row, 0)
        if not name:
            continue
        k = aliases.get(key(name), key(name))
        if k.startswith("crowd"):
            current = None
        elif k in platforms or (id_col is not None and _label(row, id_col).startswith("P")):
            current = k
            out.setdefault(k, [])
        elif current:
            out[current].append(name)
    return out


def invested_lines(geo: list[list[str]], platforms: dict[str, str], aliases: dict) -> list[tuple[str, str]]:
    """(clé plateforme, société) des lignes de "répartition géographique" avec un montant."""
    out, current = [], None
    for row in geo[1:]:
        name = _label(row, 1)
        k = aliases.get(key(name), key(name))
        if k.startswith("crowd") or k in ("bourse", "or", "pee", "epargne", "cryptomonaieentree"):
            current = None
        elif k in platforms:
            current = k
        elif current and k not in ("", "total", "noninvesti") and not name.isdigit() and _amount(_label(row, 2)):
            out.append((current, name))
    return out


def robot_lines(robots: list[list[str]], platforms: dict[str, str], aliases: dict) -> list[tuple[str, str]]:
    """(clé plateforme, société) configurées dans "config robots"."""
    out, current = [], None
    for row in robots[1:]:
        name = _label(row, 0)
        if not name:
            break
        k = aliases.get(key(name), key(name))
        if k.startswith("crowd"):
            current = None
        elif k in platforms:
            current = k
        elif current:
            out.append((current, name))
    return out


def find_unmatched(notes, geo, robots, platform_names: list[str], aliases: dict) -> list[dict]:
    """Sociétés investies ou configurées sans correspondance. Les plateformes sans société dans
    "notes bilans" (prêts ou projets listés un par un) sont ignorées."""
    platforms = {aliases.get(key(n), key(n)): n for n in platform_names}
    companies = companies_by_platform(notes, platforms, aliases)

    def canon(name):
        return aliases.get(key(name), key(name))

    out: dict[tuple, dict] = {}
    for source, lines, partial in (("investi", invested_lines(geo, platforms, aliases), True),
                                   ("config robots", robot_lines(robots, platforms, aliases), False)):
        for platform, name in lines:
            known = companies.get(platform)
            wanted = canon(name)
            # Comme la web app : un montant compte aussi pour la société dont le nom est contenu dans la ligne.
            if not known or any(canon(c) == wanted or (partial and len(canon(c)) >= 3 and canon(c) in wanted)
                                for c in known):
                continue
            by_key = {canon(c): c for c in known}
            close = difflib.get_close_matches(wanted, by_key, n=1, cutoff=0.6)
            item = out.setdefault((platform, wanted), {
                "platform": platforms[platform], "name": name, "sources": [],
                "suggestion": by_key[close[0]] if close else ""})
            item["sources"].append(source)
    return list(out.values())


def check_names(spreadsheet, renames: list[tuple[str, str, str]], state_file: Path = STATE_FILE) -> None:
    """`renames` : (libellé dans "notes bilans", ancien nom du site, nouveau nom). Le libellé est
    conservé et la correspondance avec le nouveau nom est ajoutée à l'onglet."""
    ws = get_alias_sheet(spreadsheet)
    rows = _call_with_retry(ws.get_all_values)[1:]
    aliases = alias_map(rows)
    new_rows = []
    for label, _, new in renames:
        if aliases.get(key(new), key(new)) != aliases.get(key(label), key(label)):
            new_rows.append([new, label])
            aliases = alias_map(rows + new_rows)
    if new_rows:
        _call_with_retry(ws.append_rows, new_rows, value_input_option="RAW")

    def values(title):
        return _call_with_retry(_call_with_retry(spreadsheet.worksheet, title).get_all_values)

    unmatched = find_unmatched(values(NOTES_SHEET_NAME), values(GEO_SHEET_NAME), values(ROBOTS_SHEET_NAME),
                               geo_platform_names(spreadsheet), aliases)
    lines = {f"rename|{old}|{new}": f"Renommé sur le site : « {old} » s'appelle maintenant « {new} ». Ton libellé "
                                    f"« {label} » est conservé et la correspondance est enregistrée."
             for label, old, new in renames}
    for item in unmatched:
        hint = (f" Nom le plus proche : « {item['suggestion']} ». Si c'est la même société, ajoute la ligne "
                f"« {item['name']} » | « {item['suggestion']} »." if item["suggestion"] else "")
        lines[f"{key(item['platform'])}|{key(item['name'])}"] = (
            f"{item['platform']} : « {item['name']} » ({', '.join(item['sources'])}) sans correspondance "
            f"dans « notes bilans ».{hint}")

    notified = set(load_state(state_file, {"notified": []})["notified"])
    fresh = {k: line for k, line in lines.items() if k not in notified}
    log.info("Noms sans correspondance : %d (dont %d à signaler).", len(unmatched), len(fresh))
    if fresh and send_name_mismatch_email(list(fresh.values())):
        save_state(state_file, {"notified": sorted(notified | set(fresh))})
