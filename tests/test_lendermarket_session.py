"""Lendermarket session reuse: the re-saved cookies."""

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import requests

from monitors import lendermarket_invest_bot as bot
from monitors.lendermarket_browser_login import _block_without_token, _checkbox_screen_position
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

    def test_the_checkbox_is_located_in_the_widget_frame_not_in_the_hidden_one(self):
        def frame(url, **box):
            result = mock.Mock(url=url)
            result.frame_element.return_value.bounding_box.return_value = box
            return result

        cloudflare = "https://challenges.cloudflare.com/turnstile"
        hidden = frame(cloudflare, x=0, y=0, width=1, height=1)
        widget = frame(cloudflare, x=500, y=400, width=300, height=65)
        page = mock.Mock(frames=[frame("https://app.lendermarket.com/fr/connexion"), hidden, widget])
        # The pointer put at (600, 600) is seen at (590, 510): the page starts at (10, 90) on the screen.
        page.evaluate.side_effect = [None, [590, 510], []]
        with mock.patch("monitors.lendermarket_browser_login.glide_mouse") as glide:
            self.assertEqual(_checkbox_screen_position(page), (531, 522))
        glide.assert_called_once_with(600, 600)
        page.frames = [hidden]
        self.assertIsNone(_checkbox_screen_position(page))


if __name__ == "__main__":
    unittest.main()
