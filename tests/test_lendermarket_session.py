"""Lendermarket session reuse: the re-saved cookies."""

import tempfile
import time
import unittest
from pathlib import Path

import requests

from monitors import lendermarket_invest_bot as bot
from shared.session_cache import load_session_state


class LendermarketSessionTest(unittest.TestCase):
    def test_saved_cookies_are_still_sent_after_their_original_expiry(self):
        session = requests.Session()
        session.cookies.set("users_session", "abc", domain=".lendermarket.com", expires=int(time.time()) - 60)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            bot.save_lendermarket_session(session, path, "investor-1")
            restored = requests.Session()
            self.assertEqual(load_session_state(restored, path), {"investor_id": "investor-1"})
        request = restored.prepare_request(requests.Request("GET", "https://api.lendermarket.com/x"))
        self.assertEqual(request.headers.get("Cookie"), "users_session=abc")


if __name__ == "__main__":
    unittest.main()
