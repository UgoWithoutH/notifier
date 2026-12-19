import unittest
from datetime import date

from monitors.mintos_invest_bot import (
    ULID_ALPHABET,
    generate_ulid,
    note_available_eur,
    note_rejection_reason,
    parse_confirm_response,
    resolve_lender_ids,
    whole_euro_plan,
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
        "lendingCompanyRiskScore": {"score": "7.4"}, "lateLoanExposure": 2,
    }
    values.update(overrides)
    return values


class ResolveLenderIdsTest(unittest.TestCase):
    def test_title_match_returns_the_whole_group(self):
        self.assertEqual(resolve_lender_ids("Evergreen Finance", LENDERS), [130, 131])

    def test_partial_match_and_unknown_name(self):
        self.assertEqual(resolve_lender_ids("ID Finance", LENDERS), [7])
        self.assertEqual(resolve_lender_ids("Nobody", LENDERS), [])


class NoteRulesTest(unittest.TestCase):
    def test_available_amount_is_floored_to_whole_eur_and_eur_only(self):
        self.assertEqual(note_available_eur(note()), 123)
        self.assertEqual(note_available_eur(note(availableForInvestmentAmount={"currency": "GBP", "amount": "50"})), 0)

    def test_accepts_note_within_all_bounds(self):
        rules = loan(min_months=3, max_months=12, max_late_exposure=5, min_risk_score=7)
        self.assertIsNone(note_rejection_reason(note(), rules, TODAY))

    def test_rejects_out_of_bounds_notes(self):
        self.assertIn("durée", note_rejection_reason(note(), loan(max_months=3), TODAY))
        self.assertIn("retard", note_rejection_reason(note(), loan(max_late_exposure=1), TODAY))
        self.assertIn("risque", note_rejection_reason(note(), loan(min_risk_score=8), TODAY))
        self.assertIsNotNone(note_rejection_reason(note(manualInvestmentAllowed=False), loan(), TODAY))

    def test_unknown_value_under_a_configured_bound_rejects(self):
        self.assertIn("inconnu", note_rejection_reason(note(lateLoanExposure=None), loan(max_late_exposure=5), TODAY))
        self.assertIsNone(note_rejection_reason(note(lateLoanExposure=None), loan(), TODAY))


class PlanAndConfirmTest(unittest.TestCase):
    def test_whole_euro_plan_floors_and_drops_below_minimum(self):
        config = PlatformConfig(platform="Mintos", country_max_pct=None, loans={"Evergreen Finance": loan()})
        lookup = {"A": ("Evergreen Finance", 10.0), "B": ("Evergreen Finance", 10.0)}
        self.assertEqual(whole_euro_plan({"A": 33.33, "B": 9.99}, lookup, config), {"A": 33})

    def test_confirm_response_is_split_by_planned_isin(self):
        payload = {"successfulItems": [{"isin": "A", "amount": "10"}], "failedItems": [{"isin": "B", "error": "sold out"}]}
        succeeded, failed = parse_confirm_response(payload, {"A", "B"})
        self.assertEqual(succeeded, {"A"})
        self.assertIn("sold out", failed["B"])
        self.assertIsNone(parse_confirm_response({}, {"A"}))

    def test_confirm_reference_is_a_valid_ulid(self):
        ulid = generate_ulid(now_ms=1_700_000_000_000)
        self.assertRegex(ulid, r"^[0-9A-HJKMNP-TV-Z]{26}$")
        self.assertEqual(
            sum(ULID_ALPHABET.index(c) * 32 ** i for i, c in enumerate(reversed(ulid[:10]))), 1_700_000_000_000,
        )
        self.assertNotEqual(ulid, generate_ulid(now_ms=1_700_000_000_000))


if __name__ == "__main__":
    unittest.main()
