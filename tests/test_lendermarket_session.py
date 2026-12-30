"""Lendermarket session reuse: the LENDERMARKET_SESSION secret and the re-saved cookies."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import requests

from monitors import lendermarket_invest_bot as bot
from shared.session_cache import load_session_state

SECRET = json.dumps({
    "cookies": [{"name": "users_session", "value": "abc", "domain": ".lendermarket.com", "path": "/", "secure": True}],
    "extra": {"investor_id": "investor-1"},
})


class LendermarketSessionTest(unittest.TestCase):
    def test_live_secret_session_skips_the_password_login(self):
        session = requests.Session()
        with mock.patch.object(bot, "LENDERMARKET_SESSION", SECRET), \
                mock.patch.object(bot, "_fetch_balance_payload", return_value={}), \
                mock.patch.object(bot, "login") as login:
            self.assertEqual(bot.authenticate(session), "investor-1")
        login.assert_not_called()
        self.assertEqual(session.cookies.get("users_session"), "abc")

    def test_dead_secret_session_falls_back_to_a_clean_password_login(self):
        session = requests.Session()
        with mock.patch.object(bot, "LENDERMARKET_SESSION", SECRET), \
                mock.patch.object(bot, "_fetch_balance_payload", side_effect=requests.HTTPError("401")), \
                mock.patch.object(bot, "login", return_value="investor-2"):
            self.assertEqual(bot.authenticate(session), "investor-2")
        self.assertEqual(len(session.cookies), 0)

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
