import asyncio
import logging
import tempfile
import unittest
from datetime import date
from pathlib import Path

from portfolio.run_log import run_logged
from portfolio.trade_republic_fetch import _read_timelines, relabel_by_cash_account

from portfolio.sheet_journal_bourse import (
    BUY, SELL, Row, changed_from, drop_unbacked_sales, find_missing, group_trades, layout_problem, merge_rows,
    parse_journal, parse_trades, resolve_new_isins, unhandled_events,
)

ASSETS = {"IE00B4ND3602": "Physical Gold", "FR0011871110": "NASDAQ 100"}


def ledger_entry(account, timestamp, isin, shares, price, fees="Gratuit", subtitle="Plan d'épargne exécuté",
                 event="TRADING_SAVINGSPLAN_EXECUTED", amount=None):
    entry = {
        "account": account,
        "item": {"eventType": event, "title": "ETF", "subtitle": subtitle, "timestamp": timestamp,
                 "icon": f"https://assets/logos/{isin}/v2"},
        "detail": {"sections": [{"title": "Synthèse", "data": [
            {"title": "Transaction", "detail": {"text": f"{shares} × {price}"}},
            {"title": "Frais", "detail": {"text": fees}},
        ]}]},
    }
    if amount is not None:
        entry["item"]["amount"] = {"currency": "EUR", "value": amount, "fractionDigits": 2}
    return entry


class ParseTradesTest(unittest.TestCase):
    def test_price_comes_from_the_exact_event_amount_not_the_rounded_detail_price(self):
        ledger = {"a": ledger_entry("PEA", "2026-05-04T09:00:00.000+0000", "FR0011871110", "3", "7,02 €", amount=-21.05)}
        trades, notes = parse_trades(ledger)
        rows, _ = group_trades(trades, ASSETS)
        self.assertEqual(notes, [])
        self.assertEqual((rows[0].shares, rows[0].price), (3, round(21.05 / 3, 6)))

    def test_sale_price_adds_the_fees_back_to_the_net_amount(self):
        ledger = {"a": ledger_entry("CTO", "2026-05-04T09:00:00.000+0000", "FR0011871110", "3,0744", "4,878 €", "1,00 €",
                                    "Vente", "TRADING_TRADE_EXECUTED", amount=14.0)}
        trades, notes = parse_trades(ledger)
        self.assertEqual(notes, [])
        self.assertAlmostEqual(trades[0].unit_price * trades[0].shares, 15.0)

    def test_amount_far_from_quantity_times_price_is_reported(self):
        ledger = {"a": ledger_entry("PEA", "2026-05-04T09:00:00.000+0000", "FR0011871110", "3", "7,00 €", amount=-30.0)}
        self.assertEqual(len(parse_trades(ledger)[1]), 1)
    def test_reads_trade_and_converts_to_paris_day(self):
        ledger = {"a": ledger_entry("CTO", "2026-05-31T22:30:00.000+0000", "IE00B4ND3602", "1,385211", "75,80 €")}
        trades, notes = parse_trades(ledger)
        self.assertEqual(notes, [])
        self.assertEqual(trades[0].day, date(2026, 6, 1))
        self.assertEqual((trades[0].shares, trades[0].price, trades[0].fees), (1.385211, 75.8, 0.0))

    def test_sale_and_fees(self):
        ledger = {"a": ledger_entry("PEA", "2026-05-04T09:00:00.000+0000", "FR0011871110", "2", "80,00 €", "1,00 €",
                                    "Vente", "TRADING_TRADE_EXECUTED")}
        trade = parse_trades(ledger)[0][0]
        self.assertEqual((trade.side, trade.fees), (SELL, 1.0))

    def test_other_events_ignored_and_missing_detail_reported(self):
        missing_detail = ledger_entry("PEA", "2026-05-04T09:00:00.000+0000", "FR0011871110", "1", "1")
        del missing_detail["detail"]
        ledger = {"a": {"account": "PEA", "item": {"eventType": "CREDIT"}}, "b": missing_detail}
        trades, notes = parse_trades(ledger)
        self.assertEqual((trades, len(notes)), ([], 1))


class GroupAndMatchTest(unittest.TestCase):
    def test_same_day_executions_are_merged_with_weighted_price(self):
        ledger = {
            "a": ledger_entry("PEA", "2026-05-04T08:00:00.000+0000", "FR0011871110", "1", "80,00 €", "1,00 €"),
            "b": ledger_entry("PEA", "2026-05-04T09:00:00.000+0000", "FR0011871110", "3", "84,00 €", "1,00 €"),
            "c": ledger_entry("PEA", "2026-05-04T09:00:00.000+0000", "XX0000000000", "3", "84,00 €"),
        }
        rows, unknown = group_trades(parse_trades(ledger)[0], ASSETS)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].shares, rows[0].price, rows[0].fees), (4, 83.0, 2.0))
        self.assertEqual(list(unknown), ["XX0000000000"])

    def test_saveback_is_a_cto_purchase_merged_with_the_plan_of_the_same_day(self):
        ledger = {
            "a": ledger_entry("CTO", "2026-04-02T06:30:00.000+0000", "IE00B4ND3602", "1,15414", "77,98 €"),
            "b": ledger_entry(None, "2026-04-02T07:00:00.000+0000", "IE00B4ND3602", "0.192350", "77,98 €",
                              subtitle="Saveback", event="SAVEBACK_AGGREGATE"),
        }
        # Trade Republic writes saveback quantities with a dot and a plain "x"
        ledger["b"]["detail"]["sections"][0]["data"][0]["detail"]["text"] = "0.192350 x  77,98 €"
        rows, unknown = group_trades(parse_trades(ledger)[0], {"IE00B4ND3602": "Physical Gold"})
        self.assertEqual((len(rows), rows[0].envelope, round(rows[0].shares, 5), rows[0].price), (1, "CTO", 1.34649, 77.98))

    def test_tiny_amount_rounded_to_the_cent_still_matches_the_journal_row(self):
        wanted = [Row(date(2025, 12, 2), BUY, "CTO", "S&P 500", 0.013337, 0.4 / 0.013337, 0)]
        journal = [Row(date(2025, 12, 10), BUY, "CTO", "S&P 500", 0.013337, 29.65, 0)]
        self.assertEqual(find_missing(wanted, journal), ([], []))

    def test_present_rows_are_not_added_even_with_a_small_date_gap(self):
        wanted = [Row(date(2026, 5, 1), BUY, "PEA", "NASDAQ 100", 2, 80, 0),
                  Row(date(2026, 6, 1), BUY, "PEA", "NASDAQ 100", 2, 81, 0)]
        journal = [Row(date(2026, 5, 2), BUY, "PEA", "NASDAQ 100", 2, 80, 0)]
        missing, warnings = find_missing(wanted, journal)
        self.assertEqual([r.day for r in missing], [date(2026, 6, 1)])
        self.assertEqual(warnings, [])

    def test_close_date_with_other_quantity_is_a_warning_not_a_duplicate(self):
        wanted = [Row(date(2026, 5, 2), BUY, "PEA", "NASDAQ 100", 3, 80, 0)]
        journal = [Row(date(2026, 5, 1), BUY, "PEA", "NASDAQ 100", 2, 80, 0)]
        missing, warnings = find_missing(wanted, journal)
        self.assertEqual((missing, len(warnings)), ([], 1))

    def test_monthly_purchase_dated_on_the_1st_matches_the_mid_month_execution(self):
        wanted = [Row(date(2026, 5, 18), BUY, "PEA", "S&P 500", 15, 32.229, 0),
                  Row(date(2026, 6, 16), BUY, "PEA", "S&P 500", 6, 33.013, 0)]
        journal = [Row(date(2026, 5, 1), BUY, "PEA", "S&P 500", 15, 32.229, 0),
                   Row(date(2026, 6, 1), BUY, "PEA", "S&P 500", 6, 33.013, 0)]
        self.assertEqual(find_missing(wanted, journal), ([], []))

    def test_same_price_with_other_quantity_is_reported_not_added(self):
        wanted = [Row(date(2026, 4, 2), BUY, "CTO", "Physical Gold", 1.15414, 77.98, 0)]
        journal = [Row(date(2026, 4, 1), BUY, "CTO", "Physical Gold", 1.34651, 77.9786, 0)]
        missing, warnings = find_missing(wanted, journal)
        self.assertEqual((missing, len(warnings)), ([], 1))

    def test_same_quantity_outside_the_window_is_a_new_trade(self):
        wanted = [Row(date(2026, 6, 18), BUY, "PEA", "S&P 500", 6, 32.0, 0)]
        journal = [Row(date(2026, 5, 1), BUY, "PEA", "S&P 500", 6, 30.0, 0)]
        self.assertEqual(len(find_missing(wanted, journal)[0]), 1)

    def test_one_journal_row_matches_only_one_trade(self):
        wanted = [Row(date(2026, 5, 1), BUY, "CTO", "Physical Gold", 1.5, 70, 0),
                  Row(date(2026, 5, 2), BUY, "CTO", "Physical Gold", 1.5, 71, 0)]
        journal = [Row(date(2026, 5, 1), BUY, "CTO", "Physical Gold", 1.5, 70, 0)]
        missing, _ = find_missing(wanted, journal)
        self.assertEqual(len(missing), 1)

    def test_same_quantity_with_other_price_close_in_time_is_reported_as_a_typo(self):
        wanted = [Row(date(2025, 6, 16), BUY, "PEA", "MSCI Emerging Asia", 1, 25.51, 0)]
        journal = [Row(date(2025, 6, 1), BUY, "PEA", "MSCI Emerging Asia", 1, 24.51, 0)]
        missing, warnings = find_missing(wanted, journal)
        self.assertEqual((missing, len(warnings)), ([], 1))

    def test_sale_without_position_in_the_envelope_is_not_added(self):
        journal = [Row(date(2025, 6, 1), BUY, "PEA", "MSCI World", 74, 4.82, 0)]
        sale = Row(date(2025, 7, 3), SELL, "CTO", "MSCI World", 3, 4.878, 1)
        ok_sale = Row(date(2025, 7, 3), SELL, "PEA", "MSCI World", 3, 4.878, 1)
        kept, warnings = drop_unbacked_sales(journal, [sale, ok_sale])
        self.assertEqual((kept, len(warnings)), ([ok_sale], 1))


class RelabelTest(unittest.TestCase):
    def test_envelope_comes_from_the_cash_account_of_the_event(self):
        accounts = [{"productType": "DEFAULT", "cashAccountNumber": "11"},
                    {"productType": "TAX_WRAPPER", "cashAccountNumber": "13"}]
        ledger = {"a": {"account": "CTO", "item": {"cashAccountNumber": "13"}},
                  "b": {"account": None, "item": {"cashAccountNumber": "11"}},
                  "c": {"account": "CTO", "item": {}}}
        relabel_by_cash_account(accounts, ledger)
        self.assertEqual([ledger[k]["account"] for k in "abc"], ["PEA", "CTO", "CTO"])


class MergeTest(unittest.TestCase):
    def test_missing_past_row_is_inserted_in_order_and_writing_starts_there(self):
        first = Row(date(2026, 5, 1), BUY, "PEA", "NASDAQ 100", 1, 80, 0)
        last = Row(date(2026, 7, 1), BUY, "PEA", "NASDAQ 100", 1, 82, 0)
        new = Row(date(2026, 6, 1), BUY, "PEA", "NASDAQ 100", 1, 81, 0)
        merged = merge_rows([first, last], [new])
        self.assertEqual(merged, [first, new, last])
        self.assertEqual(changed_from([first, last], merged), 1)

    def test_new_trades_after_the_last_row_are_appended_only(self):
        first = Row(date(2026, 5, 1), BUY, "PEA", "NASDAQ 100", 1, 80, 0)
        new = Row(date(2026, 8, 1), BUY, "PEA", "NASDAQ 100", 1, 82, 0)
        self.assertEqual(changed_from([first], merge_rows([first], [new])), 1)

    def test_purchase_goes_before_sale_of_the_same_day(self):
        sale = Row(date(2026, 5, 1), SELL, "PEA", "NASDAQ 100", 1, 80, 0)
        purchase = Row(date(2026, 5, 1), BUY, "PEA", "NASDAQ 100", 1, 80, 0)
        self.assertEqual(merge_rows([sale], [purchase]), [purchase, sale])


class ResolveIsinsTest(unittest.TestCase):
    JOURNAL = [Row(date(2026, 3, 2), BUY, "PEA", "S&P 500", 1.5, 100, 0),
               Row(date(2026, 4, 1), BUY, "CTO", "Physical Gold", 2, 70, 0)]

    def resolve(self, entries, mapping=None, journal=None):
        ledger = {str(i): e for i, e in enumerate(entries)}
        return resolve_new_isins(parse_trades(ledger)[0], mapping or {}, self.JOURNAL if journal is None else journal)

    def test_name_is_deduced_from_matching_journal_rows(self):
        entry = ledger_entry("PEA", "2026-03-03T09:00:00.000+0000", "FR0000000001", "1,5", "100 €")
        decision = self.resolve([entry])[0]
        self.assertEqual((decision.actif, decision.origin), ("S&P 500", "déduit du journal"))

    def test_trade_after_the_journal_creates_a_new_asset_named_after_trade_republic(self):
        entry = ledger_entry("CTO", "2026-06-02T09:00:00.000+0000", "FR0000000002", "1", "10 €")
        decision = self.resolve([entry])[0]
        self.assertEqual((decision.actif, decision.origin), ("ETF", "nouvel actif"))

    def test_old_unmatched_trade_is_left_for_the_user(self):
        entry = ledger_entry("CTO", "2026-02-02T09:00:00.000+0000", "FR0000000003", "1", "10 €")
        self.assertEqual(self.resolve([entry])[0].actif, "")

    def test_isin_already_mapped_is_not_resolved_again(self):
        entry = ledger_entry("PEA", "2026-03-03T09:00:00.000+0000", "FR0000000001", "1,5", "100 €")
        self.assertEqual(self.resolve([entry], {"FR0000000001": ""}), [])


class SheetReadTest(unittest.TestCase):
    def test_parse_journal_and_layout_check(self):
        values = [[45809, "Achat", "PEA", "NASDAQ 100", 1, 24.51], [], [45840, "Achat", "PEA", "NASDAQ 100", 1, 25]]
        journal = parse_journal(values)
        self.assertEqual(journal[0].day, date(2025, 6, 1))
        self.assertIsNotNone(layout_problem(values, journal))
        self.assertIsNone(layout_problem([values[0], values[2]], journal))


class TimelineWindowTest(unittest.TestCase):
    def test_stops_paging_at_the_first_page_older_than_the_window(self):
        pages = {
            None: {"items": [{"id": "new", "timestamp": "2026-12-02T08:00:00.000+0000"},
                             {"id": "mid", "timestamp": "2026-11-20T08:00:00.000+0000"}], "cursors": {"after": "p2"}},
            "p2": {"items": [{"id": "edge", "timestamp": "2026-11-10T08:00:00.000+0000"},
                             {"id": "old", "timestamp": "2026-08-01T08:00:00.000+0000"}], "cursors": {"after": "p3"}},
            "p3": {"items": [{"id": "never", "timestamp": "2026-01-01T08:00:00.000+0000"}], "cursors": {}},
        }
        asked = []

        class FakeSocket:
            async def request(self, payload):
                asked.append(payload.get("after"))
                return pages[payload.get("after")]

        ledger = {}
        asyncio.run(_read_timelines(FakeSocket(), [], ledger, "2026-11-01"))
        self.assertEqual(set(ledger), {"new", "mid", "edge"})
        self.assertEqual(asked, [None, "p2"])


class LoggingTest(unittest.TestCase):
    def test_unhandled_events_reports_failed_plans_and_unknown_investment_types(self):
        def event(kind):
            return {"item": {"eventType": kind, "title": "ETF", "timestamp": "2026-03-16T08:00:00.000+0000"}}

        ledger = {
            "a": event("TRADING_SAVINGSPLAN_EXECUTION_FAILED"),
            "b": event("TRADING_SAVINGSPLAN_EXECUTED"),
            "c": event("SSP_CORPORATE_ACTION_CASH"),
            "d": event("SSP_CORPORATE_ACTION_CASH"),
            "e": event("CARD_TRANSACTION"),
            "f": event("PEA_SAVINGS_PLAN_PAY_IN"),
        }
        notes = unhandled_events(ledger)
        self.assertEqual(len(notes), 2)
        self.assertIn("non exécuté", notes[0])
        self.assertIn("(2 fois) : SSP_CORPORATE_ACTION_CASH", notes[1])

    def test_run_logged_writes_the_traceback_and_a_failure_summary(self):
        def crash():
            raise ValueError("boom")

        with tempfile.TemporaryDirectory() as directory:
            code = run_logged(Path(directory), "test", crash)
            logging.shutdown()
            text = (Path(directory) / "sync.log").read_text(encoding="utf-8")
            logging.getLogger().handlers.clear()
        self.assertEqual(code, 2)
        self.assertIn("ValueError: boom", text)
        self.assertIn("ÉCHEC", text)

    def test_run_logged_logs_the_message_of_a_system_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            code = run_logged(Path(directory), "test", lambda: (_ for _ in ()).throw(SystemExit("Connexion non confirmée")))
            logging.shutdown()
            text = (Path(directory) / "sync.log").read_text(encoding="utf-8")
            logging.getLogger().handlers.clear()
        self.assertEqual(code, 1)
        self.assertIn("ERROR - Connexion non confirmée", text)


if __name__ == "__main__":
    unittest.main()
