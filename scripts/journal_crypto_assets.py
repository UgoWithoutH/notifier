"""Ajoute un nouvel actif crypto (SOL...) à la feuille "Journal crypto" quand OKX en fait apparaître un.

Un actif suivi, c'est :
- des colonnes "Qté <actif>", "Coût éco <actif>" et "Prix moyen <actif>" (utilisées par la web app), plus
  "Coût <actif>" tant que la feuille porte encore ce bloc ;
- une ligne dans le bloc "Portefeuille actuel" (quantité, cours, valeur, coût, plus-value latente) ;
- un terme dans la formule "Valeur totale du portefeuille avant la vente" (colonne L) ;
- sa présence dans les listes déroulantes "Actif cédé" / "Actif reçu".

Chaque composant est détecté puis ajouté séparément : l'opération est idempotente et reprend un ajout interrompu.
Les insertions de colonnes et de ligne partent dans un seul batchUpdate (tout ou rien) et se placent à l'intérieur
des plages existantes, que Google Sheets étend lui-même dans toutes les formules. Toute structure inattendue
est refusée avant la moindre modification.
"""
import logging
import re

from gspread.utils import rowcol_to_a1

from shared.google_sheet import _call_with_retry

log = logging.getLogger(__name__)

ASSET_COLUMN_NAMES = ("Qté", "Coût", "Coût éco", "Prix moyen")
ASSET_CODE_RE = re.compile(r"^[A-Z0-9]{2,12}$")
NUMERIC_CELL_RE = re.compile(r"^[-+\d\s\u202f\u00a0.,%€]+$")
HEADER_TOTAL_VALUE = "Valeur totale du portefeuille avant la vente"
FORMULA_END = ';"")'
LAST_TERM_RE = re.compile(
    r'\+\(SUMIFS\(([^;]+);([^;]+);"[A-Z0-9]+"\)-SUMIFS\(([^;]+);([^;]+);"[A-Z0-9]+"\)\)'
    r'\*(?:IFERROR\()?INDEX\(GOOGLEFINANCE\("CURRENCY:[A-Z0-9]+";"close";(\$A\d+)\);2;2\)')


class SheetStructureError(RuntimeError):
    pass


def column_letter(index: int) -> str:
    return rowcol_to_a1(1, index + 1).rstrip("0123456789")


def read_layout(worksheet) -> dict:
    """Repère les colonnes par actif et le bloc "Portefeuille actuel" ; lève SheetStructureError si la structure diffère."""
    headers = [str(h).strip() for h in _call_with_retry(worksheet.row_values, 1)]
    qty = {h[4:]: i for i, h in enumerate(headers) if h.startswith("Qté ")}
    found = {name: {a: headers.index(f"{name} {a}") for a in qty if f"{name} {a}" in headers}
             for name in ASSET_COLUMN_NAMES[1:]}
    # Dans l'ordre de la feuille ; le bloc "Coût" est facultatif
    columns = {"Qté": qty, **{name: cols for name, cols in found.items() if cols or name != "Coût"}}

    block = None
    for row_number, row in enumerate(_call_with_retry(worksheet.get, "A1:AZ6"), start=1):
        cells = [str(c).strip() for c in row]
        if "Valeur (€)" in cells and "Cours actuel (€)" in cells:
            value_col = cells.index("Valeur (€)")
            asset_col = max((i for i, c in enumerate(cells[:value_col]) if c == "Actif"), default=-1)
            width = 0
            # Le bloc s'arrête au premier libellé manquant ou à la première valeur numérique (colonne de données adjacente)
            while (asset_col >= 0 and asset_col + width < len(cells) and cells[asset_col + width]
                   and not NUMERIC_CELL_RE.match(cells[asset_col + width])):
                width += 1
            block = {"header_row": row_number, "asset_col": asset_col, "width": width,
                     "price_col": cells.index("Cours actuel (€)")}
            break

    problems = []
    if len(qty) < 2 or any(set(cols) != set(qty) for cols in columns.values()):
        problems.append('colonnes %s absentes ou incomplètes' % " / ".join(f'"{name} <actif>"' for name in columns))
    else:
        for name, cols in columns.items():
            indexes = sorted(cols.values())
            if indexes != list(range(indexes[0], indexes[0] + len(indexes))):
                problems.append(f'colonnes "{name} <actif>" non contiguës')
        blocks = list(columns.values())
        if any(max(left.values()) > min(right.values()) for left, right in zip(blocks, blocks[1:])):
            problems.append('blocs de colonnes dans un ordre inattendu (%s)' % ", ".join(columns))
    if block is None or block["asset_col"] < 0:
        problems.append('bloc "Portefeuille actuel" introuvable')
    elif qty and block["asset_col"] + block["width"] > min(qty.values()):
        problems.append('bloc "Portefeuille actuel" à droite de la première colonne "Qté"')
    if HEADER_TOTAL_VALUE not in headers:
        problems.append(f'colonne "{HEADER_TOTAL_VALUE}" absente')
    if problems:
        raise SheetStructureError("Structure de '%s' inattendue : %s." % (worksheet.title, " ; ".join(problems)))

    letter, first = column_letter(block["asset_col"]), block["header_row"] + 1
    labels = _call_with_retry(worksheet.get, f"{letter}{first}:{letter}{first + 40}")
    rows = []
    for offset, cell in enumerate(labels):
        label = (cell[0] if cell else "").strip()
        if label == "" or label.lower().startswith("total"):
            break
        rows.append((first + offset, label))
    if len(rows) < 2:
        raise SheetStructureError("Bloc 'Portefeuille actuel' de '%s' : au moins deux actifs attendus." % worksheet.title)

    block["rows"] = rows
    return {"columns": columns, "block": block, "total_col": headers.index(HEADER_TOTAL_VALUE)}


def insertion_indexes(layout: dict) -> dict:
    """Position de la nouvelle colonne de chaque bloc, en comptant les colonnes insérées avant elle."""
    return {name: max(cols.values()) + offset for offset, (name, cols) in enumerate(layout["columns"].items())}


def structure_requests(worksheet, layout: dict, missing_columns: bool, missing_row: bool) -> list:
    sheet_id, rows = worksheet.id, worksheet.row_count
    requests = []

    def copy(source: dict, destination: dict):
        requests.append({"copyPaste": {"source": {"sheetId": sheet_id, **source},
                                       "destination": {"sheetId": sheet_id, **destination}, "pasteType": "PASTE_NORMAL"}})

    if missing_columns:
        # Insertion avant la dernière colonne de chaque bloc (de gauche à droite) : Google Sheets étend les plages
        # des formules ; les formules de la colonne voisine sont recopiées (références relatives adaptées).
        for index in insertion_indexes(layout).values():
            requests.append({"insertDimension": {"range": {"sheetId": sheet_id, "dimension": "COLUMNS",
                                                           "startIndex": index, "endIndex": index + 1},
                                                 "inheritFromBefore": True}})
            copy({"startRowIndex": 0, "endRowIndex": rows, "startColumnIndex": index - 1, "endColumnIndex": index},
                 {"startRowIndex": 0, "endRowIndex": rows, "startColumnIndex": index, "endColumnIndex": index + 1})

    if missing_row:
        block = layout["block"]
        last_row = block["rows"][-1][0]  # 1-based ; la nouvelle ligne s'insère avant le dernier actif (dans la somme "Total")
        columns = {"startColumnIndex": block["asset_col"], "endColumnIndex": block["asset_col"] + block["width"]}
        requests.append({"insertRange": {"range": {"sheetId": sheet_id, "startRowIndex": last_row - 1,
                                                   "endRowIndex": last_row, **columns}, "shiftDimension": "ROWS"}})
        copy({"startRowIndex": last_row - 2, "endRowIndex": last_row - 1, **columns},
             {"startRowIndex": last_row - 1, "endRowIndex": last_row, **columns})

    return requests


def extend_total_formulas(worksheet, total_col: int, asset: str):
    """Ajoute le terme de l'actif à la formule de la colonne L de chaque ligne qui en porte une."""
    letter = column_letter(total_col)
    formulas = _call_with_retry(worksheet.get, f"{letter}2:{letter}{worksheet.row_count}", value_render_option="FORMULA")
    updated, changed = [], False

    for row in formulas:
        formula = row[0] if row else ""
        if (isinstance(formula, str) and formula.startswith("=") and "GOOGLEFINANCE" in formula
                and f'"{asset}"' not in formula and formula.endswith(FORMULA_END)):
            match = LAST_TERM_RE.search(formula[formula.rindex("+(SUMIFS("):])
            if not match:
                raise SheetStructureError(f"Formule inattendue en colonne {letter} : {formula[:120]}")
            sum_f, sum_e, sum_d, sum_c, date_cell = match.groups()
            row = date_cell.lstrip("$A")
            col = lambda letter: f"${letter}$1:${letter}{row}"
            traded = f'(({col("E")}="{asset}")+({col("C")}="{asset}")>0)*ISNUMBER({col("G")})*({col("G")}>0)'
            traded_price = f'{col("G")}/IF({col("E")}="{asset}";{col("F")};{col("D")})'
            # Sans cours GOOGLEFINANCE : dernier prix de transaction de l'actif dans le journal (figé, ne dépend pas du cours du jour)
            fallback = f'IFERROR(LOOKUP(2;ARRAYFORMULA(1/{traded});ARRAYFORMULA({traded_price}));0)'
            term = (f'+(SUMIFS({sum_f};{sum_e};"{asset}")-SUMIFS({sum_d};{sum_c};"{asset}"))'
                    f'*IFERROR(INDEX(GOOGLEFINANCE("CURRENCY:{asset}EUR";"close";{date_cell});2;2);{fallback})')
            formula = formula[:-len(FORMULA_END)] + term + FORMULA_END
            changed = True
        updated.append([formula])

    if changed:
        _call_with_retry(worksheet.batch_update, [{"range": f"{letter}2", "values": updated}],
                         value_input_option="USER_ENTERED")


def extend_validations(worksheet, asset: str):
    """Ajoute l'actif aux listes déroulantes de saisie (mêmes plages que la règle actuelle)."""
    title, rows = worksheet.title, worksheet.row_count
    meta = _call_with_retry(worksheet.spreadsheet.fetch_sheet_metadata, {
        "ranges": [f"'{title}'!C2:C{rows}", f"'{title}'!E2:E{rows}"], "includeGridData": True,
        "fields": "sheets(data(startColumn,rowData(values(dataValidation))))"})
    requests = []

    for sheet in meta["sheets"]:
        for data in sheet.get("data", []):
            rules = [v.get("dataValidation") for row in data.get("rowData", []) for v in row.get("values", [])]
            rule = next((r for r in rules if r and r.get("condition", {}).get("type") == "ONE_OF_LIST"), None)
            if not rule or any(v["userEnteredValue"] == asset for v in rule["condition"]["values"]):
                continue
            rule["condition"]["values"].append({"userEnteredValue": asset})
            column = data["startColumn"]
            requests.append({"setDataValidation": {"range": {"sheetId": worksheet.id, "startRowIndex": 1, "endRowIndex": rows,
                                                             "startColumnIndex": column, "endColumnIndex": column + 1},
                                                   "rule": rule}})

    if requests:
        _call_with_retry(worksheet.spreadsheet.batch_update, {"requests": requests})


def ensure_asset(worksheet, asset: str, price: float):
    """Complète la feuille pour `asset` (cours en € initial, 0 si inconnu). Retourne la feuille rafraîchie."""
    if not ASSET_CODE_RE.match(asset):
        raise SheetStructureError(f"Code d'actif inattendu : {asset!r}")

    layout = read_layout(worksheet)
    block = layout["block"]
    existing_rows = {label: row for row, label in block["rows"]}
    missing_columns, missing_row = asset not in layout["columns"]["Qté"], asset not in existing_rows

    if missing_columns or missing_row:
        indexes = insertion_indexes(layout)
        new_row = block["rows"][-1][0]
        _call_with_retry(worksheet.spreadsheet.batch_update,
                         {"requests": structure_requests(worksheet, layout, missing_columns, missing_row)})
        worksheet = worksheet.spreadsheet.get_worksheet_by_id(worksheet.id)

        updates = []
        if missing_columns:
            updates += [{"range": rowcol_to_a1(1, index + 1), "values": [[f"{name} {asset}"]]}
                        for name, index in indexes.items()]
        if missing_row:
            existing_rows[asset] = new_row
            updates += [{"range": rowcol_to_a1(new_row, block["asset_col"] + 1), "values": [[asset]]},
                        {"range": rowcol_to_a1(new_row, block["price_col"] + 1), "values": [[price]]}]
        _call_with_retry(worksheet.batch_update, updates, value_input_option="USER_ENTERED")
        log.info("Actif %s ajouté à '%s' (colonnes : %s, ligne du portefeuille : %s).", asset, worksheet.title,
                 missing_columns, missing_row)

    extend_total_formulas(worksheet, layout["total_col"], asset)
    extend_validations(worksheet, asset)
    return worksheet
