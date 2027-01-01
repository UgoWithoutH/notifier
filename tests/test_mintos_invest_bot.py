import tempfile
import unittest
from datetime import date
from email import message_from_string
from pathlib import Path
from unittest import mock

from monitors import mintos_invest_bot as bot
from shared import notifier
from monitors.mintos_invest_bot import (
    ULID_ALPHABET,
    cents_plan,
    generate_ulid,
    note_available_eur,
    note_rejection_reason,
    parse_confirm_response,
    resolve_lender_ids,
)
from shared.robot_config import LoanConfig, PlatformConfig

TODAY = date(2026, 1, 1)

LENDERS = [
    {"id": 130, "groupId": 85, "name": "Evergreen Finance London Limited", "lenderGroupIdentifier": "Evergreen",
     "image": {"title": "Evergreen Finance"}},
    {"id": 131, "groupId": 85, "name": "Evergreen Finance Discount", "lenderGroupIdentifier": "Evergreen",
     "image": {"title": "Evergreen Finance"}},
    {"id": 7, "groupId": 3, "name": "ID Finance Spain", "lenderGroupIdentifier": "IDFinance", "image": {"title": "ID Finance"}},
]


def loan(**overrides) -> LoanConfig:
    values = dict(name="Evergreen Finance", country=None, active=True, min_rate=None, max_rate=None,
                  max_loan_pct=None, min_amount=None, max_amount=None, equal_split=False)
    values.update(overrides)
    return LoanConfig(**values)


def note(**overrides) -> dict:
    values = {
        "isin": "LVX1", "manualInvestmentAllowed": True, "maturityDate": "2026-07-01T00:00:00+03:00",
        "availableForInvestmentAmount": {"currency": "EUR", "amount": "123.97"},
    }
    values.update(overrides)
    return values


class BlockedLoginTest(unittest.TestCase):
    def test_run_fails_and_only_the_last_attempt_alerts(self):
        for more_attempts, alerts in ((True, 0), (False, 1)):
            with mock.patch.multiple(
                bot, LOGIN_PASS=True, MORE_ATTEMPTS=more_attempts, RESET_PURCHASE_BLOCK=False,
                load_state=mock.DEFAULT, save_state=mock.DEFAULT, _log_invest_diagnostics=mock.DEFAULT,
                _alert_once=mock.DEFAULT, open_session=mock.Mock(side_effect=RuntimeError("CAPTCHA")),
            ) as mocks:
                with self.assertRaises(SystemExit) as raised:
                    bot.run()
            self.assertEqual(raised.exception.code, 1)
            self.assertEqual(mocks["_alert_once"].call_count, alerts)

    def test_first_pass_fails_too_when_the_session_cannot_be_opened(self):
        with mock.patch.multiple(
            bot, LOGIN_PASS=False, MORE_ATTEMPTS=True, RESET_PURCHASE_BLOCK=False,
            load_state=mock.DEFAULT, save_state=mock.DEFAULT, _log_invest_diagnostics=mock.DEFAULT,
            begin_run=mock.Mock(return_value=(False, None)), apply_startup_jitter=mock.DEFAULT,
            open_session=mock.Mock(side_effect=RuntimeError("HTTP 503")),
        ):
            with self.assertRaises(SystemExit) as raised:
                bot.run()
        self.assertEqual(raised.exception.code, 1)


class ReportSessionTest(unittest.TestCase):
    def test_logs_in_only_when_the_saved_session_no_longer_works(self):
        from diversification import mintos_diversification, mintos_get_session as report

        def get_csrf_token(session):
            if session.cookies.get("PHPSESSID") != "fresh":
                raise RuntimeError("expired")

        # the accounts endpoint still accepts the old session, the pages do not
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
            report, "SESSION_STATE_FILE", Path(folder) / "session.json",
        ), mock.patch.object(mintos_diversification, "fetch_account_summary"), mock.patch.object(
            mintos_diversification, "get_csrf_token", get_csrf_token,
        ), mock.patch.object(
            report, "login_and_get_cookies", return_value={"PHPSESSID": "fresh", "MW_SESSION_ID": "mw"},
        ) as login:
            report.SESSION_STATE_FILE.write_text(
                '{"cookies": [{"name": "PHPSESSID", "value": "old", "domain": "www.mintos.com"}]}', encoding="utf-8",
            )
            report.open_session()
            session = report.open_session()

        login.assert_called_once()
        self.assertEqual(session.cookies.get("PHPSESSID"), "fresh")


class ResolveLenderIdsTest(unittest.TestCase):
    def test_title_match_returns_the_whole_group(self):
        self.assertEqual(resolve_lender_ids("Evergreen Finance", LENDERS), [130, 131])

    def test_partial_match_and_unknown_name(self):
        self.assertEqual(resolve_lender_ids("ID Finance", LENDERS), [7])
        self.assertEqual(resolve_lender_ids("Nobody", LENDERS), [])


class NoteRulesTest(unittest.TestCase):
    def test_available_amount_is_floored_to_the_cent_and_eur_only(self):
        self.assertEqual(note_available_eur(note()), 123.97)
        self.assertEqual(note_available_eur(note(availableForInvestmentAmount={"currency": "GBP", "amount": "50"})), 0)

    def test_accepts_note_within_all_bounds(self):
        rules = loan(min_months=3, max_months=12)
        self.assertIsNone(note_rejection_reason(note(), rules, TODAY))

    def test_rejects_out_of_bounds_notes(self):
        self.assertIn("durée", note_rejection_reason(note(), loan(max_months=3), TODAY))
        self.assertIsNotNone(note_rejection_reason(note(manualInvestmentAllowed=False), loan(), TODAY))

    def test_unknown_value_under_a_configured_bound_rejects(self):
        self.assertIn("inconnu", note_rejection_reason(note(maturityDate="n/a"), loan(max_months=12), TODAY))
        self.assertIsNone(note_rejection_reason(note(maturityDate="n/a"), loan(), TODAY))


class PlanAndConfirmTest(unittest.TestCase):
    def test_cents_plan_floors_to_the_cent_and_drops_below_minimum(self):
        config = PlatformConfig(platform="Mintos", country_max_pct=None, loans={"Evergreen Finance": loan()})
        lookup = {"A": ("Evergreen Finance", 10.0), "B": ("Evergreen Finance", 10.0)}
        self.assertEqual(cents_plan({"A": 231.8049, "B": 9.99}, lookup, config), {"A": 231.8})

    def test_confirm_response_is_split_by_planned_isin(self):
        payload = {"successfulItems": [{"isin": "A", "amount": "10"}], "failedItems": [{"isin": "B", "error": "sold out"}]}
        succeeded, failed = parse_confirm_response(payload, {"A", "B"})
        self.assertEqual(succeeded, {"A"})
        self.assertIn("sold out", failed["B"])
        self.assertIsNone(parse_confirm_response({}, {"A"}))

    def test_confirm_response_real_shape_identifies_notes_by_id(self):
        payload = {
            "successfulItems": [{"id": "LVX0000WVP13", "investmentAmount": {"currency": "EUR", "amount": "231.0"},
                                 "assetType": "loans"}],
            "failedItems": [],
        }
        self.assertEqual(parse_confirm_response(payload, {"LVX0000WVP13"}), ({"LVX0000WVP13"}, {}))

    def test_confirm_reference_is_a_valid_ulid(self):
        ulid = generate_ulid(now_ms=1_700_000_000_000)
        self.assertRegex(ulid, r"^[0-9A-HJKMNP-TV-Z]{26}$")
        self.assertEqual(
            sum(ULID_ALPHABET.index(c) * 32 ** i for i, c in enumerate(reversed(ulid[:10]))), 1_700_000_000_000,
        )
        self.assertNotEqual(ulid, generate_ulid(now_ms=1_700_000_000_000))


class FakeResponse:
    def __init__(self, payload, ok=True):
        self.payload, self.ok, self.status_code, self.text = payload, ok, 200 if ok else 400, str(payload)

    def json(self):
        return self.payload


def share(share_id="s1", **overrides) -> dict:
    """A share on sale: 100 EUR of principal for 101 EUR (1 % premium)."""
    values = {
        "shareId": share_id, "isin": "LVX9", "manualInvestmentAllowed": True, "interestRate": 12,
        "maturityDate": "2026-03-01", "premiumOrDiscount": 1, "weightedAverageYieldToMaturity": "6.0",
        "shareAmount": {"currency": "EUR", "amount": "100"}, "sharePrice": {"currency": "EUR", "amount": "101"},
    }
    values.update(overrides)
    return values


class PrimaryListingTest(unittest.TestCase):
    def test_a_note_listed_on_two_pages_counts_once_and_best_rate_comes_first(self):
        pages = [[("A", 10), ("B", 10)], [("B", 10), ("C", 12)]]

        def post(_url, json, **_kwargs):
            number = json["pagination"]["page"]
            return FakeResponse({
                "items": [{"isin": isin, "interestRate": rate} for isin, rate in pages[number - 1]],
                "pagination": {"hasNextPage": number < len(pages)},
            })

        with mock.patch.object(bot, "_check_authenticated"):
            notes = bot.fetch_primary_notes(mock.Mock(post=post), {}, [130])
        self.assertEqual([n["isin"] for n in notes], ["C", "A", "B"])


class ListingRetryTest(unittest.TestCase):
    def _fetch(self, *statuses):
        responses = []
        for status in statuses:
            response = FakeResponse({"items": [share()]}, ok=status == 200)
            response.status_code = status
            responses.append(response)
        session = mock.Mock(post=mock.Mock(side_effect=responses))
        with mock.patch.object(bot, "_check_authenticated"), mock.patch.object(bot.time, "sleep"), \
                mock.patch.object(bot, "_log_invest_diagnostics") as log:
            shares = bot.fetch_secondary_shares(session, {}, [130])
        return shares, session.post.call_count, log

    def test_a_passing_gateway_error_is_retried(self):
        shares, calls, log = self._fetch(502, 200)
        self.assertEqual(([s["shareId"] for s in shares], calls), (["s1"], 2))
        log.assert_not_called()

    def test_a_lasting_error_gives_up_and_records_its_status(self):
        shares, calls, log = self._fetch(502, 503, 504)
        self.assertEqual((shares, calls), (None, 3))
        self.assertEqual(log.call_args.kwargs["status"], 504)


class ShareRulesTest(unittest.TestCase):
    RULES = dict(secondary_active=True, min_rate=12, max_months=3, max_premium=1)

    def test_sheet_bounds_and_real_yield(self):
        rules = loan(**self.RULES)
        self.assertIsNone(bot.share_rejection_reason(share(), rules, TODAY))
        self.assertIn("décote/prime", bot.share_rejection_reason(share(premiumOrDiscount=2), rules, TODAY))
        self.assertIn("taux", bot.share_rejection_reason(share(interestRate=10), rules, TODAY))
        self.assertIn("nul ou négatif", bot.share_rejection_reason(
            share(weightedAverageYieldToMaturity="-0.4"), rules, TODAY))

    def test_no_share_is_left_with_a_rest_under_one_euro(self):
        config = PlatformConfig(platform="Mintos", country_max_pct=None, loans={"E": loan()})
        lookup = {"a": ("E",), "b": ("E",)}
        self.assertEqual(bot.cents_plan({"a": 100.5, "b": 101}, lookup, config, {"a": 101, "b": 101}),
                         {"a": 100.0, "b": 101.0})


class SecondaryPurchaseTest(unittest.TestCase):
    def _buy(self, price_in_cart):
        cart, posted = [], []

        def post(url, json, **_kwargs):
            posted.append(url)
            if url == bot.SHARES_ADD_URL:
                cart.extend({"shareId": item["id"], "investmentAmountWithPremiumOrDiscount":
                             {"currency": "EUR", "amount": price_in_cart or item["price"]}} for item in json)
                return FakeResponse({})
            return FakeResponse({"successfulItems": [{"id": "s1"}], "failedItems": []})

        session = mock.Mock(post=post, get=lambda *a, **k: FakeResponse({"items": list(cart)}),
                            delete=lambda *a, **k: cart.clear() or FakeResponse({}))
        with mock.patch.object(bot, "save_state"), mock.patch.object(bot, "_log_invest_diagnostics"), \
                mock.patch.object(bot, "_check_authenticated"), \
                mock.patch.object(bot, "_balance_available", return_value=500.0):
            result = bot.buy_notes(session, {}, {"s1": 50.0}, {}, secondary=True)
        return result, posted

    def test_buys_the_share_at_the_planned_price(self):
        (succeeded, failed, fatal), posted = self._buy(None)
        self.assertEqual((succeeded, failed, fatal), ({"s1": 50.0}, {}, False))
        self.assertEqual(posted, [bot.SHARES_ADD_URL, bot.SHARES_CONFIRM_URL])

    def test_never_confirms_a_cart_with_another_amount(self):
        (succeeded, _failed, fatal), posted = self._buy("101")
        self.assertEqual((succeeded, fatal), ({}, True))
        self.assertEqual(posted, [bot.SHARES_ADD_URL])


class BothMarketsTest(unittest.TestCase):
    def test_best_real_yield_first_then_shortest_and_secondary_pause_keeps_primary(self):
        config = PlatformConfig(platform="Mintos", country_max_pct=None,
                                loans={"Evergreen Finance": loan(secondary_active=True, max_amount=60)})
        primary = [note(isin="P12", interestRate=12, maturityDate="2030-01-01")]
        shares = [
            share("premium", weightedAverageYieldToMaturity="6.0", maturityDate="2030-01-01"),
            share("long", weightedAverageYieldToMaturity="14.04", maturityDate="2031-01-01"),
            share("short", weightedAverageYieldToMaturity="13.96", maturityDate="2030-06-01"),
        ]
        for state, expected in (({}, ["short", "long", "P12"]),
                                ({"secondary_blocked_until": float("inf")}, ["P12"])):
            logged = {}
            with mock.patch.multiple(
                bot, DRY_RUN=True, fetch_loan_investments=mock.Mock(return_value=[]), get_csrf_token=mock.DEFAULT,
                fetch_lenders=mock.Mock(return_value=LENDERS), report_missing_loans=mock.DEFAULT,
                fetch_primary_notes=mock.Mock(return_value=primary),
                fetch_secondary_shares=mock.Mock(return_value=shares),
                _log_invest_diagnostics=lambda tag, **fields: logged.__setitem__(tag, fields),
            ):
                bot.invest_notes(None, 160.0, config, None, state)
            self.assertEqual(list(logged["plan"]["plan"]), expected)


class SummaryEmailTest(unittest.TestCase):
    def test_each_purchase_is_detailed_with_the_discount_on_the_secondary_market_only(self):
        secondary = {"loan": "E (secondaire)", "market": "secondaire", "rate": 12.0, "term_days": 20}
        stats = {"invested": [
            {"loan": "E", "market": "primaire", "amount": 30.0, "rate": 11.0, "term_days": 10, "premium": None},
            {**secondary, "amount": 50.0, "premium": -1.5},
            {**secondary, "amount": 20.0, "premium": 0.5},
        ]}
        with mock.patch.multiple(
            notifier, SMTP_HOST="h", SMTP_USER="u", SMTP_PASSWORD="p", EMAIL_FROM="u", EMAIL_TO="t",
        ), mock.patch.object(notifier.smtplib, "SMTP") as smtp:
            notifier.send_mintos_invest_summary_email(stats)
        sent = smtp.return_value.__enter__.return_value.sendmail.call_args.args[2]
        body = message_from_string(sent).get_payload(0).get_payload(decode=True).decode()

        self.assertIn("- E : 30.00 € | taux : 11.00% | durée : 10 j\n", body)
        self.assertIn("- E (secondaire) : 70.00 € en 2 prêts", body)
        self.assertIn("• 50.00 € | taux : 12.00% | durée : 20 j | décote : -1.50%", body)
        self.assertIn("• 20.00 € | taux : 12.00% | durée : 20 j | prime : +0.50%", body)


class CaptureTest(unittest.TestCase):
    def test_exchanges_are_recorded_without_session_secrets(self):
        session = bot.requests.Session()
        response = mock.Mock(url="https://x", status_code=200, text="{}", headers={"Set-Cookie": "secret"})
        response.request = mock.Mock(method="POST", body=b'{"a": 1}',
                                     headers={"Cookie": "secret", "Anti-Csrf-Token": "secret"})
        with mock.patch.object(bot, "_log_invest_diagnostics") as log:
            with bot._capture_exchanges(session):
                session.hooks["response"][0](response)
        self.assertNotIn("secret", str(log.call_args))
        self.assertEqual(session.hooks["response"], [])

    def test_site_code_snippets_around_the_cart_calls(self):
        files = {"a.js": "x" * 5000 + 'o.SHARES_BASE_URL="/v1/cart/note-series-shares"' + "y" * 5000}
        snippets = bot._site_code_snippets(files)
        self.assertEqual(len(snippets), 1)
        self.assertIn("note-series-shares", snippets[0]["code"])


if __name__ == "__main__":
    unittest.main()
