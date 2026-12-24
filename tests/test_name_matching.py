import os
import unittest

os.environ.setdefault("GOOGLE_SHEET_ID", "test")
os.environ.setdefault("GOOGLE_CREDENTIALS", "{}")

from scripts.name_matching import alias_map, find_unmatched
from scripts.sync_bilans_financiers import COLUMNS, build_grid, norm, parse_sheet

PLATFORMS = [{"id": 1, "nom": "Peerberry"}]
HEADER = ["Nom"] + COLUMNS


class NameMatchingTests(unittest.TestCase):
    def test_unmatched_lines_get_the_closest_name_unless_an_alias_links_them(self):
        notes = [["Nom", "ID site"], ["Crowdlending", ""], ["Peerberry", "P1"], ["Crediwise ZA", "S2"]]
        geo = [["", "Nom", "Total"], ["", "Crowdlending", ""], ["", "Peerberry", "10 €"], ["", "CrediWise", "10 €"],
               ["", "Non investi", "1 €"], ["", "Ancien prêteur", "0 €"]]
        robots = [["Nom"], ["Crowdlending"], ["Peerberry"], ["CrediWise"]]
        [item] = find_unmatched(notes, geo, robots, ["Peerberry"], {})
        self.assertEqual((item["name"], item["sources"], item["suggestion"]),
                         ("CrediWise", ["investi", "config robots"], "Crediwise ZA"))
        aliases = alias_map([["CrediWise", "Crediwise ZA"]])
        self.assertEqual(find_unmatched(notes, geo, robots, ["Peerberry"], aliases), [])

    def test_site_rename_is_followed_by_id_and_keeps_the_sheet_label(self):
        def row(name, site_id="", site_name=""):
            line = [name] + [""] * len(COLUMNS)
            line[1 + COLUMNS.index("ID site")], line[1 + COLUMNS.index("Nom sur le site")] = site_id, site_name
            return line

        sheet = [HEADER, row("Crowdlending"), row("Peerberry", "P1", "Peerberry"), row("CrediWise", "S2", "Crediwise ZA")]
        items = parse_sheet(sheet, {norm("Peerberry")})
        renames = []
        grid, _, issues = build_grid(HEADER, items, [], PLATFORMS, [{"id": 2, "nom": "Smart Loans ZA"}], [],
                                     renames=renames)
        self.assertEqual(renames, [("CrediWise", "Crediwise ZA", "Smart Loans ZA")])
        self.assertEqual(issues, [])
        self.assertEqual([r[0] for r in grid[1:]], ["Crowdlending", "Peerberry", "CrediWise"])
        self.assertEqual(grid[3][-2:], ["S2", "Smart Loans ZA"])


if __name__ == "__main__":
    unittest.main()
