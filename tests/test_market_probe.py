import json
import os
import time
import unittest
from unittest import mock

import requests

os.environ.setdefault("GOOGLE_SHEET_ID", "x")
os.environ.setdefault("GOOGLE_CREDENTIALS", "{}")

from monitors import income_marketplace_invest_bot as income
from monitors import market_probe as probe
from monitors import swaper_invest_bot as swaper
from shared.market_log import duration_tranche


class IncomePagesTest(unittest.TestCase):
    PAGES = 20

    def _read(self, fail):
        """Reads a 20-page listing (one loan per page); `fail(number, logins)` gives the HTTP status of a page."""
        calls, logins = [], []

        def post_pages(_body, numbers):
            calls.append(list(numbers))
            return [
                {"status": status, "text": json.dumps(
                    {"pages": self.PAGES, "loanCount": self.PAGES, "loanList": [{"loan_id": number}]}
                )}
                for number in numbers for status in [fail(number, len(logins))]
            ]

        with mock.patch.object(income.time, "sleep"):
            loans = [
                loan["loan_id"]
                for batch, _total in probe.iter_income_pages(post_pages, lambda: logins.append(1), "a") for loan in batch
            ]
        return sorted(loans), calls, len(logins)

    def test_every_page_is_read_once_in_parallel_batches(self):
        loans, calls, _logins = self._read(lambda number, logins: 200)
        self.assertEqual(loans, list(range(1, 21)))
        self.assertEqual([len(numbers) for numbers in calls], [1, 8, 8, 3])

    def test_expired_token_logs_in_once_and_asks_only_the_failed_pages_again(self):
        loans, calls, logins = self._read(lambda number, logins: 401 if number >= 12 and not logins else 200)
        self.assertEqual(loans, list(range(1, 21)))
        self.assertEqual(logins, 1)
        self.assertIn([12, 13, 14, 15, 16, 17], calls)

    def test_a_page_that_always_fails_is_an_error(self):
        with self.assertRaises(RuntimeError):
            self._read(lambda number, logins: 500 if number == 5 else 200)


class SwaperPagesTest(unittest.TestCase):
    def test_reads_until_every_announced_loan_is_seen(self):
        pages = {1: [1, 2], 2: [2, 3], 3: [4]}

        def fetch_loans(_page, _captured, groups, page_size, page_number):
            return {"totalRecords": 4, "results": [{"id": loan_id} for loan_id in pages[page_number]]}

        with mock.patch.object(swaper, "fetch_loans", fetch_loans):
            loans = [loan["id"] for batch, _total in probe.iter_swaper_loans(None, "a") for loan in batch]
        self.assertEqual(loans, [1, 2, 3, 4])


class CompletenessTest(unittest.TestCase):
    def test_loans_without_an_announced_total_are_an_error(self):
        for payload in ({"results": [{"id": 1}]}, None):
            with mock.patch.object(swaper, "fetch_loans", return_value=payload), self.assertRaises(probe.IncompleteListing):
                list(probe.iter_swaper_loans(None, "a"))
        with self.assertRaises(probe.IncompleteListing):
            list(probe.iter_income_pages(lambda _body, _numbers: [{"status": 200, "text": '{"loanList": [{}]}'}], None, "a"))

    def test_a_partial_listing_is_an_error_but_a_few_loans_sold_meanwhile_are_not(self):
        problems = []
        probe._check_complete(problems, "a", 99, 100)
        probe._check_complete(problems, "none", 0, 0)
        probe._raise_if_incomplete(problems)
        probe._check_complete(problems, "b", 200, 5244)
        with self.assertRaisesRegex(probe.IncompleteListing, "b: 200 of 5244"):
            probe._raise_if_incomplete(problems)


class LoginPauseTest(unittest.TestCase):
    def _paused_after(self, error) -> bool:
        state = {}
        with self.assertRaises(type(error)), probe._logging_in(state):
            raise error
        return state["login_paused_until"] > 0

    def test_only_a_refused_login_pauses_the_next_ones(self):
        self.assertTrue(self._paused_after(RuntimeError("code refused")))
        self.assertTrue(self._paused_after(requests.HTTPError(response=mock.Mock(status_code=403))))
        self.assertFalse(self._paused_after(requests.HTTPError(response=mock.Mock(status_code=503))))
        self.assertFalse(self._paused_after(requests.ReadTimeout()))
        self.assertFalse(self._paused_after(RuntimeError("Page.goto: net::ERR_CERT_VERIFIER_CHANGED at x")))

    def test_a_paused_run_fails_and_keeps_the_pause(self):
        until = time.time() + 60
        with mock.patch.multiple(
            probe, get_platform_config=mock.DEFAULT, save_state=mock.DEFAULT,
            load_state=mock.Mock(return_value={"login_paused_until": until}),
            PROBES={"swaper": ("Swaper", lambda _config, state: probe._check_login_allowed(state))},
        ) as patched:
            with self.assertRaises(SystemExit) as raised:
                probe.run("swaper")
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(patched["save_state"].call_args.args[1]["login_paused_until"], until)


class TermInMonthsTest(unittest.TestCase):
    def test_whole_months_stay_in_their_tranche(self):
        def tranche(months):
            return duration_tranche(probe._swaper_term_months({"term": {"unit": "MONTHS", "value": months}}))

        self.assertEqual(
            [tranche(months) for months in (0, 1, 2, 2.1, 13, 48)],
            ["0-1 mois", "0-1 mois", "1-2 mois", "2-3 mois", "12-13 mois", "47-48 mois"],
        )


if __name__ == "__main__":
    unittest.main()
