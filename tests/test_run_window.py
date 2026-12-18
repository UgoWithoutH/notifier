import unittest
from datetime import datetime

from shared.cron_schedule import (
    _build_schedule,
    in_run_window,
    parse_run_window,
    parse_time_of_day,
    window_hours,
)


class RunWindowTests(unittest.TestCase):
    def test_parse_time_of_day(self):
        self.assertEqual(parse_time_of_day("21:00"), 1260)
        self.assertEqual(parse_time_of_day("9h30"), 570)
        self.assertEqual(parse_time_of_day("21:00:00"), 1260)
        self.assertEqual(parse_time_of_day("24:00"), 0)
        self.assertIsNone(parse_time_of_day("25:00"))
        self.assertIsNone(parse_time_of_day("abc"))

    def test_parse_run_window(self):
        self.assertIsNone(parse_run_window("", ""))
        self.assertEqual(parse_run_window("21:00", "22:00"), (1260, 1320))
        for bad in (("21:00", ""), ("", "22:00"), ("21:00", "21:00"), ("x", "22:00")):
            with self.assertRaises(ValueError):
                parse_run_window(*bad)

    def test_in_run_window_start_included_end_excluded(self):
        window = (1260, 1320)
        self.assertFalse(in_run_window(window, datetime(2026, 1, 1, 20, 59)))
        self.assertTrue(in_run_window(window, datetime(2026, 1, 1, 21, 0)))
        self.assertTrue(in_run_window(window, datetime(2026, 1, 1, 21, 59)))
        self.assertFalse(in_run_window(window, datetime(2026, 1, 1, 22, 0)))
        self.assertTrue(in_run_window(None, datetime(2026, 1, 1, 3, 0)))

    def test_window_passing_midnight(self):
        window = parse_run_window("22:00", "02:00")
        self.assertTrue(in_run_window(window, datetime(2026, 1, 1, 23, 30)))
        self.assertTrue(in_run_window(window, datetime(2026, 1, 1, 1, 59)))
        self.assertFalse(in_run_window(window, datetime(2026, 1, 1, 2, 0)))
        self.assertFalse(in_run_window(window, datetime(2026, 1, 1, 12, 0)))
        self.assertEqual(window_hours(window), [0, 1, 22, 23])

    def test_cron_hours_follow_the_window(self):
        self.assertEqual(_build_schedule(2, (1260, 1320))["hours"], [21])
        self.assertEqual(_build_schedule(2)["hours"], [-1])
        self.assertEqual(_build_schedule(2, (1290, 1335))["hours"], [21, 22])
        self.assertEqual(_build_schedule(120, (1260, 1380))["hours"], [22])
        self.assertEqual(_build_schedule(360, (1260, 1320))["hours"], [21])
        daily = _build_schedule(1440, (1260, 1320))
        self.assertEqual((daily["hours"], daily["minutes"]), ([21], [0]))


if __name__ == "__main__":
    unittest.main()
