import os
import unittest
from unittest import mock

os.environ.setdefault("GOOGLE_SHEET_ID", "x")
os.environ.setdefault("GOOGLE_CREDENTIALS", "{}")

from monitors import afranga_invest_bot as bot
from shared.robot_config import CapTracker, LoanConfig, PlatformConfig


def _row(number, rate, premium=None, principal=500.0, months=24):
    row = {
        "loan_id": number, "originator": {"name": "A"}, "interest_rate": f"{rate:.2f} %",
        "remaining_term": f"{months}m.", "max_principal": principal, "min_principal": 10,
        # bullet loan: interest until maturity, per EUR
        "preview": {"interest_wht_per_eur": rate / 100 * months / 12},
    }
    if premium is not None:
        row.update(market_secondary_id=number, premium=premium, min_principal=100)
    return row


def _plan(secondary, primary, budget):
    loan = LoanConfig("A", country=None, active=True, min_rate=None, max_rate=None, max_loan_pct=None,
                      min_amount=None, max_amount=None, equal_split=False, secondary_active=True)
    config = PlatformConfig(platform="Afranga", country_max_pct=None, loans={"A": loan})
    tracker = CapTracker(config, 10_000.0, country_invested={}, loan_invested={}, loan_countries={})
    return bot.plan_purchases(secondary, primary, tracker, budget)


class RealYieldTest(unittest.TestCase):
    def test_premium_is_spread_over_the_remaining_term(self):
        self.assertEqual(bot.real_yield(_row(1, 12)), 12)
        self.assertAlmostEqual(bot.real_yield(_row(1, 12, premium=2)), (12 - 1) / 1.02)
        self.assertAlmostEqual(bot.real_yield(_row(1, 12, premium=-2, months=6)), (12 + 4) / 0.98)


class PlanPurchasesTest(unittest.TestCase):
    def test_both_markets_are_ranked_together_by_real_yield(self):
        secondary = [_row(1, 12, premium=0), _row(2, 16, premium=-1), _row(3, 18, premium=8, months=3)]
        plan = _plan(secondary, [_row(4, 14)], 2000.0)
        # listing 3 loses money (8% premium for 3 months of 18%): never bought
        self.assertEqual([(line.market, line.row["loan_id"]) for line in plan],
                         [("secondary", 2), ("primary", 4), ("secondary", 1)])

    def test_secondary_purchase_is_paid_at_its_price_and_leaves_100_eur(self):
        (line,) = _plan([_row(1, 16, premium=-2, principal=250.0)], [], 200.0)
        self.assertEqual((line.amount, line.cost), (150.0, 147.0))
        (line,) = _plan([_row(1, 16, premium=2, principal=250.0)], [], 255.0)
        self.assertEqual((line.amount, line.cost), (250.0, 255.0))
        self.assertEqual(_plan([_row(1, 16, premium=2, principal=150.0)], [], 152.0), [])

    def test_budget_left_after_the_secondary_market_goes_to_the_primary(self):
        plan = _plan([_row(1, 16, premium=1.5, principal=100.0)], [_row(2, 12)], 130.0)
        self.assertEqual([(line.market, line.amount, line.cost) for line in plan],
                         [("secondary", 100.0, 101.5), ("primary", 28.5, 28.5)])


if __name__ == "__main__":
    unittest.main()
