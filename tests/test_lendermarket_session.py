"""Lendermarket session reuse: the re-saved cookies."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import requests

from monitors import lendermarket_invest_bot as bot
from monitors.lendermarket_browser_login import (
    CHROME_VARIANTS, _CheckNotPassed, _block_without_token, _form_positions, _login_in_chrome, _login_vpn,
)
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

    def test_the_session_sent_from_the_pc_replaces_the_browser_login_until_it_expires(self):
        opened = requests.Session()
        opened.cookies.set("users_session", "abc", domain=".lendermarket.com", expires=int(time.time()) - 60)
        sent = json.dumps(bot.lendermarket_session_state(opened, "investor-1"))
        browser_login = "monitors.lendermarket_browser_login.browser_password_login"
        with mock.patch.dict("os.environ", {"LENDERMARKET_SESSION": sent}), \
                mock.patch.object(bot, "LENDERMARKET_EMAIL", "a"), mock.patch.object(bot, "LENDERMARKET_PASSWORD", "b"), \
                mock.patch(browser_login, side_effect=RuntimeError("browser")) as browser, \
                mock.patch.object(bot, "_fetch_balance_payload") as balance:
            session = requests.Session()
            self.assertEqual(bot.login(session), "investor-1")
            self.assertEqual(session.cookies.get("users_session"), "abc")
            browser.assert_not_called()

            balance.side_effect = requests.HTTPError("401")
            with self.assertRaisesRegex(RuntimeError, "browser"):
                bot.login(session)
            self.assertIsNone(session.cookies.get("users_session"))

    def test_a_login_without_security_token_is_not_sent(self):
        for body, sent in (({"email": "a", "password": "b"}, False), ({"turnstileToken": "t"}, True)):
            route = mock.Mock()
            route.request.post_data_json = body
            _block_without_token(route)
            self.assertEqual((route.continue_.called, route.abort.called), (sent, not sent))

    def test_the_form_is_located_with_the_checkbox_in_the_widget_frame_not_in_the_hidden_one(self):
        def frame(url, **box):
            result = mock.Mock(url=url)
            result.frame_element.return_value.bounding_box.return_value = box
            return result

        cloudflare = "https://challenges.cloudflare.com/turnstile"
        hidden = frame(cloudflare, x=0, y=0, width=1, height=1)
        widget = frame(cloudflare, x=500, y=400, width=300, height=65)
        page = mock.Mock(frames=[frame("https://app.lendermarket.com/fr/connexion"), hidden, widget])
        # The pointer put at (600, 600) is seen at (590, 510): the page starts at (10, 90) on the screen.
        page.evaluate.side_effect = [None, [590, 510]]
        page.locator.return_value.bounding_box.return_value = {"x": 500, "y": 200, "width": 400, "height": 50}
        with mock.patch("monitors.lendermarket_browser_login.glide_mouse") as glide:
            self.assertEqual(
                _form_positions(page), {"checkbox": (531, 522), "email": (710, 315), "password": (710, 315)}
            )
        glide.assert_called_once_with(600, 600)
        page.frames = [hidden]
        with self.assertRaises(RuntimeError):
            _form_positions(page)

    def test_a_blocked_attempt_moves_on_to_other_chrome_flags_but_a_refusal_stops(self):
        module = "monitors.lendermarket_browser_login"
        with mock.patch(f"{module}._attempt_login") as attempt, mock.patch(f"{module}.set_login_output") as output:
            attempt.side_effect = [_CheckNotPassed("no token"), ("body", "date", [])]
            self.assertEqual(_login_in_chrome("a", "b", "api"), ("body", "date", []))
            self.assertEqual([call.args[-1] for call in attempt.call_args_list], [v[1] for v in CHROME_VARIANTS[:2]])
            self.assertEqual(output.call_args.args, ("success",))

            attempt.reset_mock()
            attempt.side_effect = RuntimeError("refused")
            with self.assertRaisesRegex(RuntimeError, "refused"):
                _login_in_chrome("a", "b", "api")
            attempt.assert_called_once()
            self.assertEqual(output.call_args.args, ("failure",))

    def test_the_vpn_is_taken_down_after_a_failed_login_and_only_used_when_installed(self):
        with mock.patch("subprocess.run") as run:
            run.return_value.stdout = "loc=NL\n"
            with mock.patch.dict("os.environ", {"LOGIN_VPN_INTERFACE": "wg0"}), self.assertRaises(RuntimeError):
                with _login_vpn():
                    raise RuntimeError("refused")
            self.assertEqual(
                [call.args[0][-2:] for call in run.call_args_list[::2]], [["up", "wg0"], ["down", "wg0"]]
            )
            run.reset_mock()
            with mock.patch.dict("os.environ", {"LOGIN_VPN_INTERFACE": ""}), _login_vpn():
                pass
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
