import unittest

from scripts.journal_crypto_assets import HEADER_TOTAL_VALUE, SheetStructureError, insertion_indexes, read_layout


class FakeWorksheet:
    title = "Journal crypto"

    def __init__(self, column_names):
        block = ["Actif", "Valeur (€)", "Cours actuel (€)"]
        headers = [HEADER_TOTAL_VALUE, "", "", ""]
        headers += [f"{name} {asset}" for name in column_names for asset in ("BTC", "ETH")]
        self.headers = headers
        self.grid = [["", *block], ["", "BTC", "1", "1"], ["", "ETH", "1", "1"]]

    def row_values(self, _row):
        return self.headers

    def get(self, cells):
        return self.grid if cells == "A1:AZ6" else [[row[1]] for row in self.grid[1:]]


class ReadLayoutTest(unittest.TestCase):
    def test_cost_block_is_optional(self):
        layout = read_layout(FakeWorksheet(["Qté", "Coût éco", "Prix moyen"]))
        # colonnes 4-5, 6-7, 8-9 : chaque insertion décale les suivantes
        self.assertEqual(insertion_indexes(layout), {"Qté": 5, "Coût éco": 8, "Prix moyen": 11})

    def test_cost_block_is_still_maintained_when_present(self):
        layout = read_layout(FakeWorksheet(["Qté", "Coût", "Coût éco", "Prix moyen"]))
        self.assertEqual(insertion_indexes(layout), {"Qté": 5, "Coût": 8, "Coût éco": 11, "Prix moyen": 14})

    def test_missing_economic_cost_is_refused(self):
        with self.assertRaises(SheetStructureError):
            read_layout(FakeWorksheet(["Qté", "Coût", "Prix moyen"]))


if __name__ == "__main__":
    unittest.main()
