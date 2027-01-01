import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from diversification import lande_get_session as lande
from diversification import mintos_get_session as mintos
from monitors import swaper_invest_bot as swaper
from shared import ci_chrome


class LoginOutputTest(unittest.TestCase):
    """The workflow keeps or empties the Chrome profile from the last `login=` line written by the script."""

    def _run(self, page_displayed: bool) -> str:
        playwright = mock.MagicMock()
        browser = playwright.return_value.__enter__.return_value.chromium.connect_over_cdp.return_value
        context = browser.contexts[0]
        context.pages = [mock.MagicMock(url="https://lande.finance/investor")]
        context.cookies.return_value = [
            {"name": name, "value": "x"} for name in ("cf_clearance", "lande_session", "XSRF-TOKEN")
        ]
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "github_output"
            output.touch()
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}), \
                    mock.patch.object(lande.subprocess, "Popen"), \
                    mock.patch.multiple(
                        lande, IN_CI=False, sync_playwright=playwright, find_chrome=mock.DEFAULT,
                        _debug_port_open=mock.Mock(return_value=True),
                        _wait_for_login_page=mock.Mock(return_value=page_displayed),
                        human_mouse_wander=mock.DEFAULT, close_real_chrome=mock.DEFAULT,
                        build_session_from_cookies=mock.DEFAULT,
                        get_report_date_list=mock.Mock(return_value=[None]),
                        run_diversification=mock.Mock(side_effect=RuntimeError("sheet error")),
                    ):
                with self.assertRaises(RuntimeError if page_displayed else SystemExit):
                    lande.main()
            return output.read_text(encoding="utf-8").splitlines()[-1]

    def test_error_after_the_login_keeps_the_profile(self):
        self.assertEqual(self._run(page_displayed=True), "login=success")

    def test_blocked_by_cloudflare_keeps_the_saved_profile(self):
        self.assertEqual(self._run(page_displayed=False), "login=unreachable")


class ChallengeScreenTest(unittest.TestCase):
    """The click screenshots are uploaded to a public repository: none may show a page past the challenge."""

    def _kept(self, on_challenge: list) -> bool:
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(ci_chrome, "EVIDENCE_DIR", Path(folder)), \
                mock.patch.object(ci_chrome.shutil, "which", return_value="import"), \
                mock.patch.object(ci_chrome.subprocess, "run", side_effect=lambda cmd, **_: Path(cmd[-1]).touch()):
            ci_chrome.capture_challenge_screen("x.png", mock.Mock(side_effect=on_challenge))
            return (Path(folder) / "x.png").exists()

    def test_kept_only_while_the_challenge_stays_on_screen(self):
        self.assertTrue(self._kept([True, True]))
        self.assertFalse(self._kept([True, False]))
        self.assertFalse(self._kept([False]))


class SwaperLoginOutputTest(unittest.TestCase):
    def _written(self, login_error=None) -> str:
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "github_output"
            output.touch()
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}), \
                    mock.patch.object(swaper, "login", side_effect=login_error):
                try:
                    swaper.login_and_report(mock.MagicMock())
                except RuntimeError:
                    pass
            return output.read_text(encoding="utf-8").strip()

    def test_outcome_of_the_login(self):
        self.assertEqual(self._written(), "login=success")
        self.assertEqual(self._written(swaper.SwaperInvalidCredentials("refused")), "login=failure")

    def test_maintenance_leaves_the_profile_as_it_is(self):
        self.assertEqual(self._written(swaper.SwaperMaintenanceMode("maintenance")), "")

    def test_network_error_is_not_a_refused_login(self):
        self.assertEqual(self._written(RuntimeError("Page.goto: net::ERR_CERT_VERIFIER_CHANGED at x")), "login=unreachable")


class SwaperCookieRestoreTest(unittest.TestCase):
    def test_the_saved_file_does_not_overwrite_the_profile_cookies(self):
        def cookie(name, value):
            return {"name": name, "value": value, "domain": "swaper.com", "path": "/"}

        context = mock.MagicMock()
        context.cookies.return_value = [cookie("trusted", "from-profile")]
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "state.json"
            state.write_text(json.dumps({"cookies": [cookie("trusted", "old"), cookie("session", "x")]}), encoding="utf-8")
            with mock.patch.object(swaper, "real_chrome") as chrome:
                chrome.return_value.__enter__.return_value = context
                with swaper.open_swaper_page(mock.MagicMock(), state):
                    pass
        context.add_cookies.assert_called_once_with([cookie("session", "x")])


class SwaperLoginRetryTest(unittest.TestCase):
    def test_a_refused_login_keeps_the_google_cookies(self):
        page = mock.MagicMock()
        with mock.patch.object(swaper, "human_pause"), mock.patch.object(
            swaper, "_login_attempt", side_effect=[swaper.SwaperInvalidCredentials("refused"), None],
        ):
            swaper.login(page)
        domain = page.context.clear_cookies.call_args.kwargs["domain"]
        self.assertTrue(domain.search("swaper.com"))
        self.assertTrue(domain.search(".swaper.com"))
        self.assertFalse(domain.search(".google.com"))


class MintosLoginOutputTest(unittest.TestCase):
    def _last_output(self, goto_error) -> str:
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "github_output"
            output.touch()
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}), mock.patch.multiple(
                mintos, _ensure_real_chrome_running=mock.DEFAULT, sync_playwright=mock.DEFAULT,
                goto=mock.Mock(side_effect=ci_chrome.PlaywrightError(goto_error)),
            ), self.assertRaises(ci_chrome.PlaywrightError):
                mintos.login_and_get_cookies()
            return output.read_text(encoding="utf-8").splitlines()[-1]

    def test_only_a_network_error_keeps_the_profile(self):
        self.assertEqual(self._last_output("net::ERR_CONNECTION_RESET"), "login=unreachable")
        self.assertEqual(self._last_output("Target closed"), "login=failure")


class GotoTest(unittest.TestCase):
    def test_only_network_errors_are_retried(self):
        page = mock.MagicMock()
        with mock.patch.object(ci_chrome, "human_pause"):
            page.goto.side_effect = [ci_chrome.PlaywrightError("net::ERR_CERT_VERIFIER_CHANGED"), None]
            ci_chrome.goto(page, "x")
            self.assertEqual(page.goto.call_count, 2)
            page.goto.side_effect = ci_chrome.PlaywrightError("Target closed")
            with self.assertRaises(ci_chrome.PlaywrightError):
                ci_chrome.goto(page, "x")
        self.assertEqual(page.goto.call_count, 3)


class SwaperEmailTest(unittest.TestCase):
    def test_a_failed_login_sends_no_email(self):
        with mock.patch.multiple(
            swaper, SWAPER_EMAIL="a@b.c", SWAPER_PASSWORD="x",
            begin_run=mock.Mock(return_value=(False, None)), apply_startup_jitter=mock.DEFAULT,
            load_state=mock.Mock(return_value={}), save_state=mock.DEFAULT,
            sync_playwright=mock.DEFAULT, open_swaper_page=mock.DEFAULT,
            login_and_report=mock.Mock(side_effect=swaper.SwaperInvalidCredentials("refused")),
            resolve_schedule_minutes=mock.Mock(return_value=None),
            send_swaper_investment_summary_email=mock.DEFAULT,
        ) as patched:
            with self.assertRaises(SystemExit):
                swaper.run()
        patched["send_swaper_investment_summary_email"].assert_not_called()


if __name__ == "__main__":
    unittest.main()
