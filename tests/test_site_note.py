import os
import unittest

os.environ.setdefault("GOOGLE_SHEET_ID", "test")
os.environ.setdefault("GOOGLE_CREDENTIALS", "{}")

from scripts.sync_plateformes import site_note


class SiteNoteTests(unittest.TestCase):
    def test_note_is_rounded_like_the_site(self):
        for note, shown in ((2.968253, "2,95"), (1.333333, "1,35"), (1.67, "1,65"), (5, "5,00")):
            self.assertEqual(site_note({"text": "x", "note": note}), shown)

    def test_missing_note_stays_empty(self):
        self.assertEqual(site_note({"text": "—", "note": 0}), "")
        self.assertEqual(site_note({}), "")


if __name__ == "__main__":
    unittest.main()
