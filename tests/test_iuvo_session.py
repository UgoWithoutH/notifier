"""Iuvo: login form with a reCAPTCHA ticked by the user, and expired session tokens."""

import unittest
from unittest import mock

from diversification import iuvo_diversification as iuvo


def _response(text):
    return mock.Mock(text=text)


class IuvoSessionTest(unittest.TestCase):
    def test_an_expired_token_triggers_a_new_login_and_the_request_is_sent_again(self):
        session = mock.Mock(spec=["get"])
        session.get.side_effect = [
            _response('{"status":{"status":"ui_error","msg":"session is expired !","code":"RMA003"}}'),
            _response("<html>page</html>"),
        ]

        def new_login(s):
            s.iuvo_token = "new"
            return "new"

        with mock.patch.object(iuvo, "login", new_login), mock.patch.object(iuvo, "save_session_state") as save:
            resp = iuvo._api_get(session, "/p2p-ui/v2/app", "old", {"p0": "overview_page"}, {})

        self.assertEqual(resp.text, "<html>page</html>")
        self.assertEqual([c.kwargs["params"]["p2"] for c in session.get.call_args_list], ["old", "new"])
        self.assertEqual(save.call_args.kwargs["extra"], {"session_token": "new"})

    def test_an_error_answer_is_not_read_as_an_empty_page(self):
        session = mock.Mock(spec=["get"])
        session.get.return_value = _response('{"status":{"status":"ui_error","msg":"nope","code":"X1"}}')
        with self.assertRaises(RuntimeError):
            iuvo._api_get(session, "/p2p-ui/v2/app", "token", {"p0": "overview_page"}, {})

    def test_the_form_is_submitted_again_only_once_the_user_has_ticked_the_box(self):
        page, context = mock.Mock(), mock.Mock()
        button = page.locator.return_value
        answers = iter(["", "", "ticked", "ticked"])
        clicks_when_read = []

        def read_answer(_script):
            clicks_when_read.append(button.click.call_count)
            return next(answers)

        page.evaluate.side_effect = read_answer
        cookie = [{"name": "session_token", "value": "abc"}]
        context.cookies.side_effect = [[], [], [], [], cookie]
        with mock.patch.object(iuvo, "IN_CI", False), mock.patch.object(iuvo, "human_type"), \
                mock.patch.object(iuvo, "human_pause"):
            self.assertEqual(iuvo._submit_login_form(page, context), "abc")

        self.assertEqual(clicks_when_read, [1, 1, 1, 2])
        self.assertEqual(button.click.call_count, 2)


    def test_nothing_is_read_from_the_page_once_the_accepted_login_redirects_it(self):
        page = mock.Mock()
        context = mock.MagicMock()
        context.__enter__.return_value.new_page.return_value = page
        page.evaluate.return_value = "agent"

        def submit(_page, _context):
            page.evaluate.side_effect = RuntimeError("Execution context was destroyed")
            return "abc"

        session = mock.Mock(headers={})
        with mock.patch.object(iuvo, "sync_playwright"), mock.patch.object(iuvo, "real_chrome", return_value=context), \
                mock.patch.object(iuvo, "goto"), mock.patch.object(iuvo, "human_mouse_wander"), \
                mock.patch.object(iuvo, "set_login_output"), mock.patch.object(iuvo, "_submit_login_form", submit):
            self.assertEqual(iuvo.login(session), "abc")
        self.assertEqual(session.headers["User-Agent"], "agent")


if __name__ == "__main__":
    unittest.main()
