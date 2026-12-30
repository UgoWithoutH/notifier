"""A login failure caught by the caller still fails the run."""

import unittest
from unittest import mock

from shared import login_guard


class Maintenance(RuntimeError):
    pass


class LoginGuardTest(unittest.TestCase):
    def _run_swallowing(self, error) -> None:
        @login_guard.tracked_login(ignore=(Maintenance,))
        def login():
            if error:
                raise error
            return "token"

        try:
            login()
        except RuntimeError:
            pass

    def test_swallowed_failure_fails_the_run(self):
        with mock.patch.object(login_guard, "_failed", set()):
            self._run_swallowing(RuntimeError("refused"))
            with self.assertRaises(SystemExit) as raised:
                login_guard.exit_if_login_failed()
        self.assertEqual(raised.exception.code, 1)

    def test_success_and_ignored_errors_do_not(self):
        with mock.patch.object(login_guard, "_failed", set()):
            self._run_swallowing(None)
            self._run_swallowing(Maintenance("site down"))
            login_guard.exit_if_login_failed()

    def test_a_successful_retry_clears_the_failure(self):
        outcomes = iter([RuntimeError("refused"), "token"])

        @login_guard.tracked_login()
        def login():
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with mock.patch.object(login_guard, "_failed", set()):
            with self.assertRaises(RuntimeError):
                login()
            self.assertEqual(login(), "token")
            login_guard.exit_if_login_failed()


if __name__ == "__main__":
    unittest.main()
