import unittest
from unittest import mock

import requests

from monitors import peerberry_invest_bot as bot
from shared.robot_config import LoanConfig, PlatformConfig, build_tracker, loop_passes


def _config(loop=False, pause=0, **loan):
    company = LoanConfig(
        name="CrediWise", country=None, active=True, min_rate=None, max_rate=None, max_loan_pct=None,
        min_amount=None, max_amount=None, equal_split=False, **loan,
    )
    return PlatformConfig(
        platform="Peerberry", country_max_pct=None, loans={"CrediWise": company},
        loop=loop, loop_pause_seconds=pause,
    )


def _loan(loan_id, available=20):
    return {"loanId": loan_id, "loanOriginator": "CrediWise", "availableToInvest": available, "interestRate": 10,
            "remainingTerm": 30}


class LoopPassesTest(unittest.TestCase):
    def test_with_a_loop_the_cron_launches_it_once_a_day_whatever_the_frequencies(self):
        config = _config(loop=True)
        config.probe_loop = True
        self.assertEqual((config.schedule_minutes(True), config.schedule_minutes(False), config.probe_schedule_minutes),
                         (1440, 1440, 1440))

    def _passes(self, pause, window_open):
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds

        with mock.patch("shared.robot_config.in_run_window", side_effect=lambda window: window_open(now[0])):
            return list(loop_passes(_config(loop=True, pause=pause), sleep=sleep, clock=lambda: now[0]))

    def test_a_single_pass_without_loop(self):
        self.assertEqual(list(loop_passes(_config())), [1])

    def test_passes_follow_each_other_until_the_window_closes(self):
        self.assertEqual(self._passes(20, lambda seconds: seconds < 60), [1, 2, 3])

    def test_an_open_window_loops_until_the_github_job_limit(self):
        # more than 5 h, less than the 6 h of a job
        self.assertEqual(len(self._passes(3600, lambda seconds: True)), 6)


class PeerberryInvestTest(unittest.TestCase):
    def _invest(self, balance, listings, outcomes):
        config = _config(loop=True)
        stats = {"attempts": 0, "successes": 0, "failures": 0, "invested": [], "failed_attempts": []}
        with mock.patch.object(bot, "loop_passes", return_value=range(1, len(listings) + 1)), \
                mock.patch.object(bot, "fetch_loans", side_effect=listings) as fetch, \
                mock.patch.object(bot, "attempt_investment", side_effect=outcomes) as attempt, \
                mock.patch.object(bot, "_report_unknown"), \
                mock.patch.object(bot, "invest_history"), \
                mock.patch.object(bot, "fetch_balance", return_value=balance), \
                mock.patch.object(bot, "fetch_invested", return_value=[]), \
                mock.patch.object(bot, "FAILED_LOAN_COOLDOWN_SECONDS", 0):
            bot.invest(mock.Mock(), "id", config, build_tracker(config, balance, None), stats, balance, {})
        return stats, fetch, [(call.args[1]["loanId"], call.args[2]) for call in attempt.call_args_list]

    def test_loops_until_the_balance_is_spent(self):
        stats, fetch, bought = self._invest(30, [[], [_loan(1)], [_loan(2)], [_loan(3)]], [(None, False)] * 2)
        self.assertEqual(bought, [(1, 20), (2, 10)])
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(stats["balance_after"], 0)

    def test_a_refused_loan_is_not_retried_for_ever_and_a_network_error_does_not_end_the_loop(self):
        listings = [[_loan(1)], [_loan(1)], requests.Timeout(), [_loan(1)], [_loan(1)]]
        stats, _fetch, bought = self._invest(100, listings, [("HTTP 400", True)] * 3)
        self.assertEqual(len(bought), bot.MAX_LOAN_FAILURES)
        self.assertEqual(stats["failures"], 3)

    def test_a_purchase_without_answer_is_never_sent_again(self):
        _stats, _fetch, bought = self._invest(100, [[_loan(1)], [_loan(1)]], [("exception : timeout", False)])
        self.assertEqual(bought, [(1, 20)])


if __name__ == "__main__":
    unittest.main()
