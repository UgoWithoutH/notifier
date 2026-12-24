import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("GOOGLE_SHEET_ID", "test")
os.environ.setdefault("GOOGLE_CREDENTIALS", "{}")

from diversification.twino_diversification import (
    _rename_country_history, aggregate_remaining_durations, lenders_from_holdings,
)
from shared import duration_status_history, rate_history
from shared.remaining_duration import RateWeights


def holding(country, amount):
    return {"country": country, "amount": amount, "rate": 10, "remaining_months": 3, "base_months": 3}


class TwinoLenderTests(unittest.TestCase):
    def test_holdings_are_grouped_under_the_lending_company(self):
        holdings = [holding("PL", 10), holding("PL", 5), holding("VN", 2)]
        self.assertEqual(lenders_from_holdings(holdings), [
            {"name": "Fincard", "amount": 15, "country": "Pologne"},
            {"name": "Hoang Kim Nhat Company Limited (Vamo)", "amount": 2, "country": "Vietnam"},
        ])
        self.assertEqual(list(aggregate_remaining_durations(holdings, RateWeights())),
                         ["Fincard", "Hoang Kim Nhat Company Limited (Vamo)"])

    def test_country_without_known_lender_keeps_the_country_name(self):
        self.assertEqual(lenders_from_holdings([holding("LV", 1), holding(None, 2)]), [
            {"name": "Autres", "amount": 2},
            {"name": "Lettonie", "amount": 1, "country": "Lettonie"},
        ])
    def test_country_history_is_moved_to_the_lender(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(duration_status_history, "STATE_DIR", Path(folder)), \
                mock.patch.object(rate_history, "STATE_DIR", Path(folder)):
            for history in (duration_status_history, rate_history):
                history.save_history(history.state_path("Twino"), {"2026-12-23": {"pologne": [1]}},
                                     {"pologne": "Pologne"}, {"2026-12-23": {"pologne": [[1]]}})
            _rename_country_history()
            for history in (duration_status_history, rate_history):
                self.assertEqual(history.load_history(history.state_path("Twino")), (
                    {"2026-12-23": {"fincard": [1]}}, {"fincard": "Fincard"}, {"2026-12-23": {"fincard": [[1]]}}))


if __name__ == "__main__":
    unittest.main()
