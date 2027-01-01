"""Lendermarket statement summary: which "...Amount" fields are reported as unknown."""

import unittest
from datetime import date
from unittest import mock

from diversification import lendermarket_diversification as report


class StatementSummaryTest(unittest.TestCase):
    def _reported(self, **amounts) -> list:
        session = mock.Mock()
        session.get.return_value.json.return_value = {"data": {
            "investorReceivedInterestsAmount": "51.86", "investorReceivedDelayedInterestsAmount": "9.23", **amounts,
        }}
        session.cookies.get.return_value = None
        with mock.patch.object(report, "report_unknown_flow_types") as reported:
            summary = report.fetch_statement_summary(session, "investor-1", date(2026, 12, 1), date(2026, 12, 31))
        self.assertAlmostEqual(summary["interest_received"], 61.09)
        return list(reported.call_args.args[1])

    def test_the_profits_subtotal_is_only_reported_when_it_does_not_add_up(self):
        self.assertEqual(self._reported(investorProfitsReceivedAmount="61.09"), [])
        self.assertEqual(
            self._reported(investorProfitsReceivedAmount="78.09", investorBonusesAmount="17.00"), [],
        )
        self.assertEqual(self._reported(investorProfitsReceivedAmount="70.00"), ["investorProfitsReceivedAmount"])


if __name__ == "__main__":
    unittest.main()
