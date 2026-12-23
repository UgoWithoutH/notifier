import unittest
from unittest import mock

import requests

from shared import http_session


def _response(status: int, headers: dict | None = None) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers or {})
    return response


class PacedSessionTest(unittest.TestCase):
    def test_spaces_requests_and_retries_once_on_429(self):
        responses = [_response(200), _response(429, {"Retry-After": "7"}), _response(429)]
        with mock.patch.object(requests.Session, "request", side_effect=responses) as request, \
                mock.patch.object(http_session.time, "sleep") as sleep, \
                mock.patch.object(http_session.time, "monotonic", return_value=100.0), \
                mock.patch.object(http_session.random, "uniform", return_value=1.5):
            session = http_session.PacedSession()
            session.get("https://example.com")
            sleep.assert_not_called()
            self.assertEqual(session.get("https://example.com").status_code, 429)

        self.assertEqual(request.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.5, 7.0, 1.5])

    def test_accept_language_matches_chrome_format(self):
        self.assertEqual(http_session.accept_language(["fr-FR", "fr", "en-US"]), "fr-FR,fr;q=0.9,en-US;q=0.8")
        self.assertEqual(http_session.accept_language(None), "en-US,en;q=0.9")


if __name__ == "__main__":
    unittest.main()
