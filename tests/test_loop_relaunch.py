import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from shared import loop_relaunch
from shared.robot_config import LoanConfig, PlatformConfig, loop_passes, market_passes

ENV = {
    "GITHUB_WORKFLOW_REF": "me/notifier/.github/workflows/peerberry-market-probe.yml@refs/heads/main",
    "GITHUB_REPOSITORY": "me/notifier",
    "GITHUB_REF_NAME": "main",
    "GITHUB_RUN_ID": "9",
    "GH_TOKEN": "token",
}


def _run(run_id, conclusion, created="2027-01-01T06:40:00Z"):
    return {"id": run_id, "conclusion": conclusion, "created_at": created}


class LoopRelaunchTest(unittest.TestCase):
    def _relaunched(self, previous=(), failed=True, time_limit="", in_window=True, probe=True, **settings):
        config = PlatformConfig(platform="Peerberry", country_max_pct=None,
                                **{"probe_loop": True, "probe_window": (450, 570), "probe_companies": ["A"], **settings})
        runs = {"workflow_runs": [_run(9, None), *previous]}
        with mock.patch.dict(os.environ, {**ENV, "LOOP_FAILED": str(failed).lower(), "LOOP_TIME_LIMIT": time_limit}), \
                mock.patch.object(loop_relaunch, "get_platform_config", return_value=config) as read, \
                mock.patch.object(loop_relaunch, "in_run_window", return_value=in_window), \
                mock.patch.object(loop_relaunch, "datetime", wraps=datetime) as clock, \
                mock.patch.object(loop_relaunch.requests, "get") as get, \
                mock.patch.object(loop_relaunch.requests, "post") as post:
            clock.now.return_value = datetime(2027, 1, 1, 8, 0, tzinfo=loop_relaunch.ZoneInfo("Europe/Paris"))
            get.return_value.json.return_value = runs
            loop_relaunch.main(["Peerberry", "--probe"] if probe else ["Peerberry"])
        self.read_sheet = read.called
        if post.called:
            self.assertTrue(post.call_args.args[0].endswith("/peerberry-market-probe.yml/dispatches"))
        return post.called

    def test_a_failed_run_is_relaunched_until_the_third_failure_in_a_row(self):
        self.assertTrue(self._relaunched())
        self.assertTrue(self._relaunched([_run(8, "cancelled"), _run(7, "failure")]))
        self.assertFalse(self._relaunched([_run(8, "failure"), _run(7, "cancelled"), _run(6, "failure")]))

    def test_a_success_or_an_earlier_window_resets_the_count(self):
        self.assertTrue(self._relaunched([_run(8, "failure"), _run(7, "success"), _run(6, "failure")]))
        yesterday = "2026-12-31T06:40:00Z"
        self.assertTrue(self._relaunched([_run(8, "failure", yesterday), _run(7, "failure", yesterday)]))

    def test_no_relaunch_outside_the_window_without_loop_or_company(self):
        self.assertFalse(self._relaunched(in_window=False))
        self.assertFalse(self._relaunched(probe_loop=False))
        self.assertFalse(self._relaunched(probe_companies=[]))
        # a robot with no active company
        self.assertFalse(self._relaunched(probe=False, loop=True))

    def test_a_successful_run_is_relaunched_only_after_the_job_time_limit(self):
        self.assertFalse(self._relaunched(failed=False))
        self.assertFalse(self.read_sheet)
        self.assertTrue(self._relaunched(failed=False, time_limit="1"))


class MarketLoopTest(unittest.TestCase):
    def _config(self, platform="Mintos", secondary_active=True, **settings):
        loan = LoanConfig("A", None, True, None, None, None, None, None, False, secondary_active=secondary_active)
        return PlatformConfig(platform=platform, country_max_pct=None, loans={"A": loan}, loop_pause_seconds=60,
                              schedule_sufficient_minutes=2, schedule_insufficient_minutes=30, **settings)

    def test_the_market_without_loop_keeps_its_frequency_while_the_other_loops(self):
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds

        # the primary window (600, 660) closes after 4 minutes, the secondary market has none
        config = self._config(loop=True, run_window=(600, 660))
        with mock.patch("shared.robot_config.in_run_window", lambda window: window is None or now[0] < 240):
            passes = [markets for _, markets in market_passes(config, sleep=sleep, clock=lambda: now[0])]
        both = {"primary", "secondary"}
        self.assertEqual(passes, [both, {"primary"}, both, {"primary"}])
        self.assertFalse(config.cron_loop)
        self.assertEqual(config.schedule_minutes(True), 2)

    def test_only_markets_with_an_active_loan_drive_the_cron(self):
        settings = {"loop": True, "run_window": (600, 660), "secondary_window": (840, 900)}
        self.assertEqual(self._config(**settings).cron_window, ((600, 660), (840, 900)))
        for config in (self._config(secondary_active=False, **settings), self._config("Peerberry", **settings)):
            self.assertEqual(config.cron_window, (600, 660))
            self.assertTrue(config.cron_loop)


class TimeLimitSignalTest(unittest.TestCase):
    def _signal(self, window_closes_at):
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds

        config = PlatformConfig(platform="Peerberry", country_max_pct=None, loop=True, loop_pause_seconds=3600)
        with tempfile.TemporaryDirectory() as folder:
            env_file = Path(folder) / "env"
            env_file.write_text("")
            with mock.patch.dict(os.environ, {"GITHUB_ENV": str(env_file)}), \
                    mock.patch("shared.robot_config.in_run_window", lambda _window: now[0] < window_closes_at):
                list(loop_passes(config, sleep=sleep, clock=lambda: now[0]))
            return env_file.read_text()

    def test_only_a_loop_stopped_by_the_job_limit_asks_to_be_relaunched(self):
        self.assertEqual(self._signal(window_closes_at=100_000), "LOOP_TIME_LIMIT=1\n")
        self.assertEqual(self._signal(window_closes_at=7200), "")


if __name__ == "__main__":
    unittest.main()
