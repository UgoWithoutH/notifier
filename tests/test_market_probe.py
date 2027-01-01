import json
import os
import re
import unittest
from datetime import datetime, timedelta
from unittest import mock

import requests

os.environ.setdefault("GOOGLE_SHEET_ID", "x")
os.environ.setdefault("GOOGLE_CREDENTIALS", "{}")

from diversification import afranga_diversification, nectaro_diversification
from monitors import afranga_invest_bot as afranga
from monitors import income_marketplace_invest_bot as income
from monitors import market_probe as probe
from monitors import mintos_invest_bot as mintos
from monitors import swaper_invest_bot as swaper
from shared import missing_loans, robot_config
from shared.market_log import MarketLog, duration_tranche
from shared.robot_config import PlatformConfig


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
        config = mock.Mock(probe_companies=["a"])

        def fetch_market(_session, page_url, _filters):
            return mock.Mock(rows=rows if page_url == afranga.SECONDARY_PAGE_URL else [])

        with mock.patch.object(probe, "load_session_state", return_value={}), \
                mock.patch.object(probe, "save_session_state"), \
                mock.patch.object(probe.requests, "Session"), \
                mock.patch.object(afranga, "fetch_market", fetch_market), \
                mock.patch.object(afranga_diversification, "fetch_originator_names", return_value=["a"]), \
                mock.patch.object(probe.market_log, "record") as record:
            probe.probe_afranga(config, {}, {}, set())
        self.assertEqual([call.kwargs["premium"] for call in record.call_args_list], [0.0, -3.0])


class SwaperPagesTest(unittest.TestCase):
    def test_reads_until_every_announced_loan_is_seen(self):
        pages = {1: [1, 2], 2: [2, 3], 3: [4]}

        def fetch_loans(_page, _captured, groups, page_size, page_number):
            return {"totalRecords": 4, "results": [{"id": loan_id} for loan_id in pages[page_number]]}

        with mock.patch.object(swaper, "fetch_loans", fetch_loans):
            loans = [loan["id"] for batch, _total in probe.iter_swaper_loans(None, "a") for loan in batch]
        self.assertEqual(loans, [1, 2, 3, 4])


class SwaperSessionTest(unittest.TestCase):
    def test_a_session_refused_by_the_loans_api_is_dropped_before_logging_in_again(self):
        page = mock.MagicMock(url="https://swaper.com/en/loans")
        calls = mock.Mock()
        calls.fetch.side_effect = [swaper.SwaperSessionExpired("401"), {"totalRecords": 0, "results": []}]
        with mock.patch("playwright.sync_api.sync_playwright"), mock.patch("shared.ci_chrome.goto"), \
                mock.patch.object(swaper, "open_swaper_page") as open_page, \
                mock.patch.object(swaper, "fetch_loans", calls.fetch), \
                mock.patch.object(swaper, "forget_session", calls.forget), \
                mock.patch.object(swaper, "login_and_report", calls.login):
            open_page.return_value.__enter__.return_value = page
            probe.probe_swaper(mock.Mock(probe_companies=[]), {}, {}, set())
        self.assertEqual([call[0] for call in calls.mock_calls], ["fetch", "forget", "login", "fetch"])
        page.context.storage_state.assert_called_once()

    def test_a_loop_keeps_the_browser_until_a_reading_fails(self):
        empty = {"totalRecords": 0, "results": []}
        config, kept = mock.Mock(probe_companies=[]), {}
        with mock.patch("playwright.sync_api.sync_playwright"), mock.patch("shared.ci_chrome.goto"), \
                mock.patch.object(swaper, "open_swaper_page") as open_page, \
                mock.patch.object(swaper, "fetch_loans", side_effect=[empty, empty, RuntimeError("HTTP 500"), empty]):
            open_page.return_value.__enter__.return_value = mock.MagicMock(url="https://swaper.com/en/loans")
            for _reading in range(2):
                probe.probe_swaper(config, {}, {}, set(), kept)
            self.assertEqual((open_page.call_count, open_page.return_value.__exit__.call_count), (1, 0))
            with self.assertRaises(RuntimeError):
                probe.probe_swaper(config, {}, {}, set(), kept)
            probe.probe_swaper(config, {}, {}, set(), kept)
            probe._close_browser(kept)
        self.assertEqual((open_page.call_count, open_page.return_value.__exit__.call_count), (2, 2))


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
        config = mock.Mock(probe_companies=["a"], **markets)
        with mock.patch.object(mintos, "open_session", return_value=(session, {})), \
                mock.patch.object(mintos, "get_csrf_token"), \
                mock.patch.object(mintos, "_check_authenticated"), \
                mock.patch.object(mintos, "fetch_lenders"), \
                mock.patch.object(mintos, "resolve_lender_ids", return_value=[1]), \
                mock.patch.object(probe, "save_session_state"), \
                mock.patch.object(probe.market_log, "record") as record:
            probe.probe_mintos(config, {}, {}, set())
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
    def _assert_nothing_read(self, **settings):
        config = mock.Mock(probe_minutes=60, **settings)
        with mock.patch.object(probe, "get_platform_config", return_value=config), \
                mock.patch.object(probe, "ensure_schedule_interval"), \
                mock.patch.object(probe, "record_market") as record_market:
            probe.run("swaper")
        record_market.assert_not_called()

    def test_a_platform_without_secondary_market_is_not_read_when_primary_is_off(self):
        self._assert_nothing_read(probe_primary=False, probe_secondary=True, probe_companies=["a"])

    def test_nothing_is_read_without_a_selected_company(self):
        self._assert_nothing_read(probe_primary=True, probe_companies=[])


class UnknownCompanyTest(unittest.TestCase):
    def _report(self, platform, found, known=(), invested=(), sent=True, gates=None, now=0):
        gates = {} if gates is None else gates
        with mock.patch.object(probe, "send_unknown_probe_companies_email", return_value=sent) as send, \
                mock.patch.object(probe, "_invested_companies", return_value=list(invested)), \
                mock.patch.object(missing_loans.time, "time", return_value=now):
            probe._report_unknown(platform, list(found), found, set(known), gates)
        return [call.args for call in send.call_args_list]

    def test_an_unknown_company_is_mailed_once_with_the_closest_name(self):
        gates = {}
        found = {"Evergren": False, "ID Finance": True}
        calls = self._report("Mintos", found, known=["Evergreen Finance", "ID Finance"], sent=False, gates=gates)
        self.assertEqual(calls, [("Mintos", ["Evergren"], {"Evergren": "Evergreen Finance"})])
        # the email did not leave: sent again, then only once
        self.assertEqual(len(self._report("Mintos", found, gates=gates)), 1)
        self.assertEqual(self._report("Mintos", found, gates=gates), [])

    def test_a_company_without_loans_waits_and_an_invested_one_is_never_reported(self):
        gates = {}
        found = {"DanaKredi": False, "Nope": False}
        self.assertEqual(self._report("Income Marketplace", found, invested=["DanaKredi"], gates=gates), [])
        later = probe.TRANSIENT_GRACE_SECONDS
        calls = self._report("Income Marketplace", found, invested=["DanaKredi"], gates=gates, now=later)
        self.assertEqual([call[1] for call in calls], [["Nope"]])

    def test_the_probed_companies_are_read_even_if_the_probe_then_fails(self):
        def failing_probe(_config, _state, found, _known):
            found["Typo"] = False
            raise probe.IncompleteListing("partial")

        config = PlatformConfig(platform="Mintos", country_max_pct=None, probe_minutes=60, probe_secondary=False,
                                probe_companies=["Typo"])
        with mock.patch.dict(probe.PROBES, {"mintos": ("Mintos", failing_probe)}), \
                mock.patch.object(probe, "get_platform_config", return_value=config), \
                mock.patch.object(probe, "ensure_schedule_interval"), \
                mock.patch.object(probe, "load_state", return_value={}), \
                mock.patch.object(probe, "save_state"), \
                mock.patch.object(probe, "record_market", lambda _platform, _state, run, _watched, **_kwargs: run()), \
                mock.patch.object(probe, "send_unknown_probe_companies_email") as send, \
                self.assertRaises(probe.IncompleteListing):
            probe.run("mintos")
        send.assert_called_once()


class ProbeLoopTest(unittest.TestCase):
    def test_passes_are_repeated_and_a_later_failure_does_not_fail_the_run(self):
        answers = [True, probe.IncompleteListing("partial"), False]
        found = {}

        def fake_probe(_config, _state, seen, _known):
            answer = answers.pop(0)
            # A company without loan on a later pass stays known from the first one.
            seen["Evergreen"] = len(answers) == 2
            if isinstance(answer, Exception):
                raise answer
            return answer

        with mock.patch.object(probe, "loop_passes", return_value=[1, 2, 3, 4]), \
                mock.patch.object(probe, "record_market", lambda _platform, _state, run, _watched, **_kwargs: run()):
            probe._probe_loop("Lendermarket", fake_probe, None, {}, {}, [], found, set())
        self.assertEqual(answers, [])  # False (maintenance) ends the loop before the 4th pass
        self.assertEqual(found, {"Evergreen": True})

    def test_a_loop_waits_for_the_end_of_a_maintenance(self):
        answers = [False, True]
        with mock.patch.object(probe, "loop_passes", return_value=[1, 2]), \
                mock.patch.object(probe.time, "sleep") as sleep, \
                mock.patch.object(probe, "record_market", lambda _platform, _state, run, _watched, **_kwargs: run()):
            probe._probe_loop("Swaper", lambda *_args: answers.pop(0), mock.Mock(probe_loop=True), {}, {}, [], {}, set())
        self.assertEqual(answers, [])
        sleep.assert_called_once_with(probe.MAINTENANCE_WAIT_SECONDS)

    def test_in_a_loop_the_hours_only_note_arrivals_grouped_by_ten_minutes(self):
        log, state = MarketLog(), {}
        now = datetime(2027, 1, 1, 9, 0)
        for minute, offers, repeat in ((0, ["a"], False), (1, ["a"], True), (3, ["a", "b"], True),
                                       (15, ["a", "b"], True), (16, ["a", "b", "c"], True)):
            for offer in offers:
                log.record("primaire", "Lendivo", offer, 10, 1, 100)
            rows = log.day_rows(state, now + timedelta(minutes=minute), [("primaire", "Lendivo")], repeat=repeat)
        self.assertEqual(re.findall(r"\d\d:\d\d \+\d+|\d\d:\d\d", rows[0][7]), ["09:00 +100", "09:16 +100"])


    def test_in_a_two_market_loop_each_pass_reads_and_records_only_the_due_markets(self):
        config = PlatformConfig(platform="Mintos", country_max_pct=None, probe_loop=True, probe_minutes=30)
        passes = [(1, {"primary", "secondary"}), (2, {"primary"}), (3, {"secondary"})]
        read, recorded = [], []

        def record(_platform, _state, run, watched, **options):
            run()
            recorded.append((watched, options["unread"], options["steady"]))
            return True

        with mock.patch.object(probe, "market_passes", return_value=iter(passes)), \
                mock.patch.object(probe, "record_market", record):
            probe._probe_loop(
                "Mintos", lambda cfg, *_args: read.append((cfg.probe_primary, cfg.probe_secondary)), config, {}, {},
                [("primaire", "a"), ("secondaire", "a")], {}, set())
        self.assertEqual(read, [(True, True), (True, False), (False, True)])
        self.assertEqual(recorded[1], ([("primaire", "a")], {"secondaire"}, set()))
        self.assertEqual(recorded[2], ([("secondaire", "a")], {"primaire"}, {"secondaire"}))

    def test_a_market_left_out_of_a_pass_keeps_its_amounts_to_compare_with(self):
        log, state = MarketLog(), {}
        now = datetime(2027, 1, 1, 9, 0)
        log.record("secondaire", "Lendivo", "s", 10, 1, 100)
        log.day_rows(state, now, [("secondaire", "Lendivo")])
        log.record("primaire", "Lendivo", "p", 10, 1, 50)
        log.day_rows(state, now + timedelta(minutes=1), [("primaire", "Lendivo")], repeat=True, unread={"secondaire"})
        log.record("secondaire", "Lendivo", "s", 10, 1, 100)
        rows = log.day_rows(state, now + timedelta(minutes=30), [("secondaire", "Lendivo")], repeat=True,
                            unread={"primaire"}, steady={"secondaire"})
        # noted at its own reading, with nothing new since the previous one
        self.assertIn("09:30 +0", next(row[7] for row in rows if row[2] == "secondaire"))


class WindowAndWaitTest(unittest.TestCase):
    def _run(self, in_window=True, env=None, low=5, high=10):
        config = PlatformConfig(
            platform="Mintos", country_max_pct=None, probe_minutes=60, probe_window=(540, 600), probe_companies=["a"],
            probe_secondary=False, probe_wait_min_minutes=low, probe_wait_max_minutes=high,
        )
        with mock.patch.dict(os.environ, {"MINTOS_LOGIN_PASS": "", "MINTOS_PROBE_CRON_JOB_ID": "42", **(env or {})}), \
                mock.patch.object(probe, "get_platform_config", return_value=config), \
                mock.patch.object(probe, "ensure_schedule_interval") as self.schedule, \
                mock.patch.object(robot_config, "in_run_window", return_value=in_window), \
                mock.patch.object(probe, "apply_startup_jitter") as wait, \
                mock.patch.object(probe, "load_state", return_value={}), \
                mock.patch.object(probe, "save_state"), \
                mock.patch.object(probe, "record_market") as record_market:
            probe.run("mintos")
        return [call.args[1] for call in wait.call_args_list], record_market.call_count

    def test_the_probe_waits_between_its_bounds_inside_its_window(self):
        self.assertEqual(self._run(low=10, high=5), ([(5, 10)], 1))
        self.assertEqual(self._run(high=None), ([], 1))

    def test_nothing_is_read_outside_the_window(self):
        self.assertEqual(self._run(in_window=False), ([], 0))
        # the cron job is still brought in line with the sheet, like the bot
        self.assertEqual(self.schedule.call_args.args[:2], (60, "42"))
        self.assertEqual(self.schedule.call_args.kwargs, {"window": (540, 600)})

    def test_the_mintos_login_pass_does_not_check_the_window_or_wait_again(self):
        self.assertEqual(self._run(in_window=False, env={"MINTOS_LOGIN_PASS": "1"}), ([], 1))
        self.schedule.assert_not_called()


class ProbeColumnsTest(unittest.TestCase):
    def test_probe_wait_and_window_are_separate_from_the_bot_ones(self):
        headers = [
            "Nom", "Pays", "Actif marché primaire", "Taux min", "Taux max", "Pourcentage max du solde par pays",
            "Pourcentage max du solde par loan", "Montant min", "Montant max", "Répartition équivalente",
            "Sonde attente borne inférieure", "Sonde attente borne supérieure", "Sonde plage horaire début",
            "Sonde plage horaire fin", "Temps attente avant démarrage borne inférieure",
            "Temps attente avant démarrage borne supérieure", "Plage horaire début", "Plage horaire fin",
            "Sonde sociétés de prêt",
        ]
        row = ["Swaper"] + [""] * 9 + ["0min", "1h", "08:00", "09:30", "2min", "3min", "21:00", "22:00",
                                       "SW Finance; Wandoo Finance Group;sw finance\n"]
        worksheet = mock.Mock(get_all_values=mock.Mock(return_value=[headers, row, ["Some loan"] + [""] * 18]))
        with mock.patch.object(robot_config, "get_worksheet_by_name", return_value=worksheet):
            config = robot_config.get_platform_config("Swaper")
        # the probed companies do not come from the robot's loan rows
        self.assertEqual(config.probe_companies, ["SW Finance", "Wandoo Finance Group"])
        self.assertEqual(
            (config.probe_wait_min_minutes, config.probe_wait_max_minutes, config.probe_window), (0, 60, (480, 570)),
        )
        self.assertEqual(
            (config.startup_wait_min_minutes, config.startup_wait_max_minutes, config.run_window), (2, 3, (1260, 1320)),
        )


class LoanchRangesTest(unittest.TestCase):
    def test_large_ranges_of_remaining_days_are_halved_until_each_loan_is_read_once(self):
        days_of_loans = [0] * 3 + [30] * 9 + [31, 90, 4000]  # 30 days alone holds more than a range

        def get_page(days, number):
            matched = [(i, d) for i, d in enumerate(days_of_loans) if days[0] <= d <= days[1]]
            return {
                "count": len(matched), "total_pages": max(1, -(-len(matched) // 2)),
                "results": [i for i, _ in matched[(number - 1) * 2:number * 2]],
            }

        with mock.patch.object(probe, "LOANCH_RANGE_SIZE", 4):
            batches = list(probe.iter_loanch_loans(get_page))
        self.assertEqual(sorted(i for batch, _total in batches for i in batch), list(range(15)))
        self.assertEqual({total for _batch, total in batches}, {15})


class LoanchServerErrorTest(unittest.TestCase):
    def _read(self, fails):
        """Ids read by the Loanch probe, 11 loans listed in pages of 4, `fails(size, page)` answering HTTP 500."""
        def get(url, params, timeout):
            response = requests.Response()
            response.status_code = 200
            if "originators" in url:
                payload = {"results": [{"originator_name": "AhaPay", "originator_id": "a"}]}
            else:
                size, number = params["page_size"], params["page"]
                if fails(size, number):
                    response.status_code = 500
                loans = [{"id": i, "interest_rate": "12", "remaining_days": 30} for i in range(11)]
                payload = {"count": 11, "total_pages": -(-11 // size), "results": loans[(number - 1) * size:number * size]}
            response._content = json.dumps(payload).encode()
            return response

        session = mock.Mock()
        session.get.side_effect = get
        with mock.patch.object(probe.requests, "Session", return_value=session), \
                mock.patch.object(probe, "LOANCH_PAGE_SIZE", 4), \
                mock.patch.object(probe.time, "sleep"), \
                mock.patch.object(probe.market_log, "record") as record:
            probe.probe_loanch(mock.Mock(probe_companies=["AhaPay"]), {}, {}, set())
        return sorted(call.args[2] for call in record.call_args_list)

    def test_a_page_the_server_fails_on_is_read_in_smaller_pages(self):
        self.assertEqual(self._read(lambda size, page: (size, page) in {(4, 1), (4, 2), (2, 3)}), list(range(11)))

    def test_a_server_failing_at_every_page_size_still_fails_the_probe(self):
        with self.assertRaises(requests.HTTPError):
            self._read(lambda _size, _page: True)


class NectaroProbeTest(unittest.TestCase):
    def test_quoted_names_match_and_an_expired_token_logs_in_again(self):
        loan = {"id": 1, "lendingCompany": 'SIA "Abele Finance"', "maturityDate": "2999-01-01",
                "interestRate": 12, "availableAmount": 10}
        expired = mock.Mock(status_code=401)
        page = mock.Mock(status_code=200)
        page.json.return_value = {"data": {"payload": [loan], "meta": {"total": 1}}}
        session = mock.Mock()
        session.post.side_effect = [expired, page]
        session.get.return_value.json.return_value = {
            "data": {"3": {"entity": {"loanOriginator": {"legalName": 'SIA "Abele Finance"'}}}},
        }
        config = mock.Mock(probe_companies=["SIA Abele Finance", "Nobody"])
        found = {}
        with mock.patch.object(probe.requests, "Session", return_value=session), \
                mock.patch.object(probe, "load_session_state", return_value={"token": "old"}), \
                mock.patch.object(probe, "save_session_state"), \
                mock.patch.object(nectaro_diversification, "login", return_value="new") as login, \
                mock.patch.object(probe.market_log, "record") as record:
            probe.probe_nectaro(config, {}, found, set())
        login.assert_called_once()
        self.assertEqual(session.post.call_args.kwargs["headers"]["Authorization"], "Bearer new")
        self.assertEqual([call.args[:3] for call in record.call_args_list], [("primaire", "SIA Abele Finance", 1)])
        self.assertEqual(found, {"SIA Abele Finance": True, "Nobody": False})


class PeerberryProbeTest(unittest.TestCase):
    def test_every_page_is_read_without_the_bot_filters(self):
        def loan(loan_id, originator, allowed=True):
            return {"loanId": loan_id, "loanOriginator": originator, "interestRate": 8.5, "remainingTerm": 719,
                    "availableToInvest": 100, "allowedToInvest": allowed}

        loans = [loan(3, "Si Baltic LLC"), loan(2, "CrediWise"), loan(1, "Si Baltic LLC", allowed=False)]
        listings = []

        def get(url, **kwargs):
            response = mock.Mock()
            if url.endswith("/loans"):
                listings.append(kwargs["params"])
                offset = kwargs["params"]["offset"]
                response.json.return_value = {"data": loans[offset:offset + 2], "total": 3}
            else:
                response.json.return_value = {"originators": [{"title": "Si Baltic LLC"}, {"title": "CrediWise"}]}
            return response

        session = mock.Mock()
        session.get.side_effect = get
        config = mock.Mock(probe_companies=["Si Baltic LLC", "Nobody"])
        found = {}
        with mock.patch.object(probe.requests, "Session", return_value=session), \
                mock.patch.object(probe, "get_or_refresh_session", return_value=("id", {})), \
                mock.patch.object(probe.market_log, "record") as record:
            probe.probe_peerberry(config, {}, found, set())
        self.assertEqual(listings, [{"sort": "-loanId", "offset": offset, "pageSize": 40} for offset in (0, 2)])
        self.assertEqual([call.args[:3] for call in record.call_args_list], [("primaire", "Si Baltic LLC", 3)])
        self.assertEqual(found, {"Si Baltic LLC": True, "Nobody": False})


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
