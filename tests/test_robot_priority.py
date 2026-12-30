import re
import unittest
from datetime import date, datetime
from unittest import mock

from shared.market_log import MarketLog, merge_history
from shared.robot_config import (
    Candidate,
    CapTracker,
    LoanConfig,
    PlatformConfig,
    months_from_days,
    plan_allocations,
)


def loan(name, **overrides) -> LoanConfig:
    values = dict(name=name, country=None, active=True, min_rate=None, max_rate=None,
                  max_loan_pct=50.0, min_amount=10, max_amount=None, equal_split=True)
    values.update(overrides)
    return LoanConfig(**values)


def plan(loans, candidates, budget, invested):
    config = PlatformConfig(platform="P", country_max_pct=None, loans={item.name: item for item in loans})
    tracker = CapTracker(config, 1000.0, {}, dict(invested), {})
    return plan_allocations(candidates, tracker, budget, 10)


class PriorityTest(unittest.TestCase):
    # Targets are 500 EUR each: "far" is 400 EUR behind, "near" only 50 EUR.
    INVESTED = {"far": 100.0, "near": 450.0}
    CANDIDATES = [Candidate("f", "far", 1000, 15), Candidate("n", "near", 1000, 15)]

    def test_priority_beats_the_gap_to_target_and_overflows_to_the_next(self):
        result = plan([loan("far"), loan("near", priority=1)], self.CANDIDATES, 200, self.INVESTED)
        self.assertEqual(result, {"n": 50, "f": 150})

    def test_equal_priority_lets_the_gap_decide(self):
        result = plan([loan("far", priority=1), loan("near", priority=1)], self.CANDIDATES, 200, self.INVESTED)
        self.assertEqual(result, {"f": 200})

    def test_unnumbered_loans_come_after_numbered_ones(self):
        loans = [loan("far"), loan("near", priority=2)]
        self.assertEqual(plan(loans, self.CANDIDATES, 50, self.INVESTED), {"n": 50})


class ShortestTermFirstTest(unittest.TestCase):
    def test_shortest_loans_are_filled_first_to_the_day_and_equal_split_applies_between_equal_terms(self):
        candidates = [
            Candidate("31d", "a", 1000, 15, days=31),
            Candidate("29d-1", "a", 30, 15, days=29),
            Candidate("29d-2", "a", 1000, 15, days=29),
            Candidate("30d", "a", 40, 15, days=30),
        ]
        self.assertEqual(plan([loan("a")], candidates, 20, {}), {"29d-1": 10, "29d-2": 10})
        result = plan([loan("a")], candidates[:2] + candidates[3:], 100, {})
        self.assertEqual(list(result.items()), [("29d-1", 30), ("30d", 40), ("31d", 30)])

    def test_shortest_loan_leaves_enough_for_the_next_one_to_reach_its_minimum(self):
        candidates = [Candidate("29d", "a", 12, 15, days=29), Candidate("30d", "a", 500, 15, days=30)]
        self.assertEqual(plan([loan("a")], candidates, 20, {}), {"29d": 10, "30d": 10})
        self.assertEqual(plan([loan("a")], candidates, 30, {}), {"29d": 12, "30d": 18})

    def test_sequential_loan_takes_the_shortest_first(self):
        candidates = [Candidate("long", "a", 1000, 15, days=120), Candidate("short", "a", 60, 15, days=30)]
        result = plan([loan("a", equal_split=False)], candidates, 100, {})
        self.assertEqual(list(result.items()), [("short", 60), ("long", 40)])


class NoIdleCashTest(unittest.TestCase):
    INVESTED = {"a": 350.0, "b": 300.0}

    def test_offers_under_the_minimum_reserve_nothing_for_their_loan(self):
        candidates = [Candidate("b1", "b", 9, 15), Candidate("b2", "b", 4, 15), Candidate("a1", "a", 33, 15)]
        self.assertEqual(plan([loan("a"), loan("b")], candidates, 20, self.INVESTED), {"a1": 20})

    def test_what_a_loan_cannot_place_completes_another_purchase(self):
        candidates = [Candidate("a1", "a", 12, 15), Candidate("b1", "b", 80, 15)]
        result = plan([loan("a"), loan("b")], candidates, 37, {"a": 100.0, "b": 100.0})
        self.assertEqual(result, {"a1": 12, "b1": 25})


class MonthsFromDaysTest(unittest.TestCase):
    def test_exactly_n_calendar_months_is_not_above_n(self):
        today = date(2026, 7, 1)
        self.assertEqual(months_from_days((date(2027, 1, 1) - today).days, today), 6)
        self.assertGreater(months_from_days((date(2027, 1, 2) - today).days, today), 6)


class MarketLogTest(unittest.TestCase):
    def test_an_offer_counts_once_a_day_at_its_largest_amount(self):
        log, state = MarketLog(), {}

        def run(day, *offers):
            for offer_id, months, amount in offers:
                log.record("primaire", "a", offer_id, 15.5, months, amount)
            return [row[2:6] for row in log.day_rows(state, day)]

        first = run(datetime(2026, 1, 1, 8), (1, 1, 100), (2, 1.5, 50))
        self.assertEqual(first, [["primaire", "0-1 mois", 15, 100], ["primaire", "1-2 mois", 15, 50]])
        self.assertEqual(run(datetime(2026, 1, 1, 9), (1, 1, 40), (3, 0.5, 10))[0], ["primaire", "0-1 mois", 15, 110])
        self.assertEqual(run(datetime(2026, 1, 2, 8), (1, 0.9, 40)), [["primaire", "0-1 mois", 15, 40]])

    def test_each_time_carries_the_real_durations_of_the_loans_arrived(self):
        log, state, today = MarketLog(), {}, date(2026, 1, 1)

        def run(hour, *days):
            for value in days:
                log.record("primaire", "a", value, 15, months_from_days(value, today), 10)
            return log.day_rows(state, datetime(2026, 1, 1, hour), [("primaire", "a")])[0][7]

        with mock.patch("shared.market_log._today", return_value=today):
            # sans arrivée : les prêts vus, une seule fois par jour
            self.assertEqual(run(8, 162), "08:00 =10 € [5m11]")
            self.assertEqual(run(9, 162, 154, 178), "08:00 =10 € [5m11], 09:00 +20 € =30 € [5m3-5m27]")
            self.assertTrue(run(10, 162).endswith("10:00 +0 € =10 €"))

    def test_each_line_keeps_the_times_it_was_seen_that_day(self):
        log, state = MarketLog(), {}

        def run(now, *months):
            for value in months:
                log.record("primaire", "a", value, 15, value, 10)
            return [(row[0], row[3], re.sub(r" =[\d ]+ €| \[.*?\]", "", row[7])) for row in log.day_rows(state, now)]

        run(datetime(2026, 1, 1, 14), 1, 2)
        self.assertEqual(run(datetime(2026, 1, 1, 14, 30), 2), [
            ("2026-01-01", "0-1 mois", "14:00"), ("2026-01-01", "1-2 mois", "14:00, 14:30 +0 €"),
        ])
        self.assertEqual(run(datetime(2026, 1, 2, 14), 1), [("2026-01-02", "0-1 mois", "14:00 +10 €")])

    def test_each_time_carries_the_amount_arrived_since_the_previous_run(self):
        log, state = MarketLog(), {}

        def run(now, offers, complete=True):
            for offer_id, amount in offers.items():
                log.record("primaire", "a", offer_id, 15, 1, amount)
            rows = log.day_rows(state, now, [("primaire", "a")], complete)
            return re.sub(r" =[\d ]+ €| \[.*?\]", "", rows[0][7]) if rows else None

        self.assertIsNone(run(datetime(2026, 1, 1, 8), {}))
        self.assertEqual(run(datetime(2026, 1, 1, 9), {1: 1000, 2: 500}), "09:00 +1 500 €")
        # 1 partly bought, 2 refilled, 3 new
        self.assertEqual(run(datetime(2026, 1, 1, 10), {1: 400, 2: 700, 3: 50}), "09:00 +1 500 €, 10:00 +250 €")
        run(datetime(2026, 1, 1, 11), {3: 50}, complete=False)
        self.assertTrue(run(datetime(2026, 1, 1, 12), {1: 400, 2: 700, 3: 50}).endswith("12:00 +0 €"))
        self.assertEqual(run(datetime(2026, 1, 2, 8), {1: 400, 4: 20}), "08:00 +20 €")

    def test_each_time_carries_the_amount_available_at_that_run(self):
        log, state = MarketLog(), {}

        def run(hour, offers, complete=True):
            for offer_id, amount in offers.items():
                log.record("primaire", "a", offer_id, 15, 1, amount)
            rows = log.day_rows(state, datetime(2026, 1, 1, hour), [("primaire", "a")], complete)
            return re.sub(r" \[.*?\]", "", rows[0][7])

        run(8, {1: 1000, 2: 500})
        self.assertTrue(run(9, {1: 400}).endswith("09:00 +0 € =400 €"))
        # lecture partielle : le total disponible n'est pas connu
        self.assertTrue(run(10, {1: 400}, complete=False).endswith("10:00 +0 €"))

    def test_an_offer_changing_tranche_or_rate_keeps_its_first_line_of_the_day(self):
        log, state = MarketLog(), {}
        log.record("primaire", "a", 1, 15, 2.1, 100)
        log.day_rows(state, datetime(2026, 1, 1, 8))
        log.record("primaire", "a", 1, 16, 2, 110)
        rows = log.day_rows(state, datetime(2026, 1, 1, 9))
        self.assertEqual([row[2:6] for row in rows], [["primaire", "2-3 mois", 15, 110]])

    def test_secondary_offers_are_split_by_premium(self):
        # "old" : relevé plus tôt dans la journée, avant l'ajout de la décote / prime.
        state = {"date": "2026-01-01", "tranches": "mois", "offers": {"secondaire|a": {"old": [10, "0-1 mois", 15]}}}
        log = MarketLog()
        for offer_id, premium in (("old", -2), (1, -0.54), (2, -0.46), (3, -0.04), (4, 1.25)):
            log.record("secondaire", "a", offer_id, 15, 1, 10, premium=premium)
        rows = log.day_rows(state, datetime(2026, 1, 1, 8))
        self.assertEqual(
            sorted((str(row[6]), row[5]) for row in rows),
            [("", 10), ("-0.5", 20), ("0.0", 10), ("1.2", 10)],
        )

    def test_history_keeps_the_largest_volume_and_drops_old_days_and_tranches(self):
        row = ["a", "primaire", "0-1 mois", 15]
        existing = [
            ["2026-01-10", *row, 200], ["2026-01-09", *row, 70], ["2026-01-08", *row, 5],
            ["2026-01-10", "a", "primaire", "3-6 mois", 15, 9],
        ]
        result = merge_history(existing, [["2026-01-10", *row, 120]], 2, date(2026, 1, 10))
        self.assertEqual(result, [["2026-01-10", *row, 200, "", ""], ["2026-01-09", *row, 70, "", ""]])

    def test_history_merges_the_times_of_a_line(self):
        row = ["2026-01-10", "a", "primaire", "0-1 mois", 15]
        result = merge_history([[*row, 50, "", "09:00, 14:00"]], [[*row, 60, "", "14:00, 14:30"]], 2, date(2026, 1, 10))
        self.assertEqual(result, [[*row, 60, "", "09:00, 14:00, 14:30"]])
        result = merge_history([[*row, 50, "", "09:00 +5 €, 14:00"]], [[*row, 60, "", "09:00, 14:00 +7 €"]], 2,
                               date(2026, 1, 10))
        self.assertEqual(result, [[*row, 60, "", "09:00 +5 €, 14:00 +7 €"]])

    def test_history_keeps_one_line_per_premium(self):
        row = ["2026-01-10", "a", "secondaire", "0-1 mois", 15]
        result = merge_history([[*row, 50, -1], [*row, 7]], [[*row, 60, -1.0], [*row, 30, 0.0]], 2, date(2026, 1, 10))
        self.assertEqual(sorted((str(line[6]), line[5]) for line in result), [("", 7), ("-1", 60), ("0.0", 30)])


if __name__ == "__main__":
    unittest.main()
