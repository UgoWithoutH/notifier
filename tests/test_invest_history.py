import os
import unittest
from datetime import date
from unittest import mock

os.environ.setdefault("GOOGLE_SHEET_ID", "x")
os.environ.setdefault("GOOGLE_CREDENTIALS", "{}")

from monitors import swaper_invest_bot as swaper
from shared import invest_history as history


class InvestHistoryTest(unittest.TestCase):
    def test_merge_keeps_identical_purchases_newest_first_and_drops_old_days(self):
        existing = [["2026-12-28", "09:00", "A", "primaire", 10], ["2026-12-01", "09:00", "Old"], ["", ""]]
        new = [
            ["2026-12-28", "10:00", "B", "primaire", 10],
            ["2026-12-28", "10:00", "B", "primaire", 10],
        ]
        block = history.merge_history(existing, new, 7, date(2026, 12, 28))
        self.assertEqual([row[2] for row in block], ["B", "B", "A"])
        self.assertTrue(all(len(row) == len(history.HEADERS) for row in block))

    def test_flush_writes_each_purchase_once_and_never_raises(self):
        log = history.InvestHistory()
        log.record("Stikcredit", 10.5, rate="12", term_days=91.3, market="secondaire", premium=-1.234, principal=10.67)
        with mock.patch.object(history, "_write", side_effect=RuntimeError("quota")) as write, \
                self.assertLogs(history.log, "ERROR"):
            log.flush("Afranga")
            log.flush("Afranga")
        write.assert_called_once()
        platform, rows = write.call_args.args
        self.assertEqual(platform, "Afranga")
        self.assertEqual(rows[0][2:], ["Stikcredit", "secondaire", 10.5, 10.67, 12.0, 91, -1.23, "", ""])

    def test_swaper_records_only_accepted_purchases(self):
        def buy(status, body="{}"):
            return {"method": "POST", "url": "https://swaper.com/rest/buy", "status": status, "body": body}

        attempts = [
            {"confirmed": True, "originator": "A", "amount": 20,
             "confirm_api_calls": [buy(200, '{"investment": {"investedAmount": 15}}')]},
            {"confirmed": True, "originator": "B", "amount": 20, "confirm_api_calls": [buy(400)]},
            {"confirmed": True, "originator": "C", "amount": 20, "confirm_api_calls": []},
            {"confirmed": False, "originator": "D", "amount": 20},
        ]
        with mock.patch.object(swaper, "invest_history", history.InvestHistory()) as log:
            swaper._record_history(attempts)
        self.assertEqual(
            [(row[2], row[4], bool(row[10])) for row in log._rows], [("A", 15.0, False), ("C", 20.0, True)],
        )


if __name__ == "__main__":
    unittest.main()
