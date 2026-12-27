import json
import os
import unittest
from unittest import mock

os.environ.setdefault("GOOGLE_SHEET_ID", "x")
os.environ.setdefault("GOOGLE_CREDENTIALS", "{}")

from monitors import afranga_invest_bot as afranga
from monitors import income_marketplace_invest_bot as income
from monitors import market_probe as probe
from monitors import mintos_invest_bot as mintos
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


class AfrangaPremiumTest(unittest.TestCase):
    def test_a_secondary_loan_at_par_is_recorded_as_zero(self):
        rows = [{"market_secondary_id": number, "originator": {"name": "a"}, "premium": premium, "max_principal": 10}
                for number, premium in enumerate((0, -3))]
        config = mock.Mock()
        config.find_loan.return_value = mock.Mock()
        config.find_loan.return_value.name = "a"

        def fetch_market(_session, page_url, _filters):
            return mock.Mock(rows=rows if page_url == afranga.SECONDARY_PAGE_URL else [])

        with mock.patch.object(probe, "load_session_state", return_value={}), \
                mock.patch.object(probe, "save_session_state"), \
                mock.patch.object(probe.requests, "Session"), \
                mock.patch.object(afranga, "fetch_market", fetch_market), \
                mock.patch.object(probe.market_log, "record") as record:
            probe.probe_afranga(config, {})
        self.assertEqual([call.kwargs["premium"] for call in record.call_args_list], [0.0, -3.0])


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


class MintosMarketsTest(unittest.TestCase):
    def _probe(self, **markets):
        """Probes one originator whose listings have two pages; returns the URLs read and the loans recorded."""
        urls = []

        def post(url, json, **_kwargs):
            urls.append(url.rsplit("/", 1)[-1])
            page = json["pagination"]["page"]
            note = {
                "isin": "LV1", "shareId": f"s{page}", "manualInvestmentAllowed": True, "interestRate": 12,
                "maturityDate": "2099-01-01", "shareAmount": {"currency": "EUR", "amount": "50"},
                "availableForInvestmentAmount": {"currency": "EUR", "amount": "7"}, "premiumOrDiscount": -2,
            }
            pagination = {"total": 2 if urls[-1] == "secondary" else 1,
                          "hasNextPage": urls[-1] == "secondary" and page == 1}
            return mock.Mock(ok=True, json=lambda: {"items": [note], "pagination": pagination})

        session = mock.Mock(post=post)
        config = mock.Mock(loans={"a": None}, **markets)
        with mock.patch.object(mintos, "open_session", return_value=(session, {})), \
                mock.patch.object(mintos, "get_csrf_token"), \
                mock.patch.object(mintos, "_check_authenticated"), \
                mock.patch.object(mintos, "fetch_lenders"), \
                mock.patch.object(mintos, "resolve_lender_ids", return_value=[1]), \
                mock.patch.object(probe, "save_session_state"), \
                mock.patch.object(probe.market_log, "record") as record:
            probe.probe_mintos(config, {})
        return urls, record.call_args_list

    def test_each_share_on_sale_is_recorded_with_its_premium(self):
        urls, calls = self._probe(probe_primary=False, probe_secondary=True)
        self.assertEqual(urls, ["secondary", "secondary"])
        self.assertEqual(
            [(call.args[0], call.args[2], call.args[5], call.kwargs["premium"]) for call in calls],
            [("secondaire", "s1", 50.0, -2.0), ("secondaire", "s2", 50.0, -2.0)],
        )

    def test_only_the_selected_market_is_read(self):
        urls, calls = self._probe(probe_primary=True, probe_secondary=False)
        self.assertEqual(urls, ["primary"])
        self.assertEqual([(call.args[0], call.args[5]) for call in calls], [("primaire", 7.0)])


class NoMarketSelectedTest(unittest.TestCase):
    def test_a_platform_without_secondary_market_is_not_read_when_primary_is_off(self):
        config = mock.Mock(probe_minutes=60, probe_primary=False, probe_secondary=True)
        with mock.patch.object(probe, "get_platform_config", return_value=config), \
                mock.patch.object(probe, "record_market") as record_market:
            probe.run("swaper")
        record_market.assert_not_called()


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
