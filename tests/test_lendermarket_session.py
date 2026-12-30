"""Lendermarket session reuse: the re-saved cookies."""

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import requests

from monitors import lendermarket_invest_bot as bot
from monitors.lendermarket_browser_login import _block_without_token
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

    def test_a_login_without_security_token_is_not_sent(self):
        for body, sent in (({"email": "a", "password": "b"}, False), ({"turnstileToken": "t"}, True)):
            route = mock.Mock()
            route.request.post_data_json = body
            _block_without_token(route)
            self.assertEqual((route.continue_.called, route.abort.called), (sent, not sent))


if __name__ == "__main__":
    unittest.main()
