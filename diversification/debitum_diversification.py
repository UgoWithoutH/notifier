"""Debitum Investments portfolio diversification (by lending company)
fetcher.

Debitum (debitum.investments) is a Latvian business-loan crowdlending
platform. Its frontend is a React SPA calling a JSON REST API under
debitum.investments/gtw/... (an internal API gateway, "gtw" prefix) -
pure HTTP, no Playwright/browser needed (same category as Nectaro/Go &
Grow/Bricks/Iuvo).

Auth flow (reverse-engineered 2026-09-08 via a real login + Playwright
network capture, then independently replayed with a plain
`requests.Session()` - see repo memory for the full exploration):
  1. Submitting the login form (email/password) does NOT itself validate
     credentials against the server - it just navigates the SPA to
     /fr/confirm-login (the 2FA code entry screen), client-side only. The
     actual authentication happens in ONE combined call once the TOTP code
     is entered:
     `POST https://debitum.investments/gtw/oauth/token`
     `Content-Type: application/x-www-form-urlencoded`
     body: `username=<email>&password=<password>&grant_type=password&
     client_id=debitumapp&client_secret=x58GUKN8TQHB3FG&
     verification_code=<6-digit TOTP code>`
     (`client_id`/`client_secret` are hardcoded, public values baked into
     the frontend JS bundle - not a per-user secret, confirmed identical
     across runs - safe to hardcode here too, same as the app itself does)
     -> `{"access_token": <JWT>, "refresh_token": <str>, "token_type":
     "Bearer", "expires_in": 599}` (~10 min lifetime - a single run
     finishes in seconds, no refresh-token handling needed).
  2. A second call, `POST https://debitum.investments/gtw/2fa` with
     `Authorization: Bearer <access_token>` and JSON body
     `{"confirmationCode": <same TOTP code>}`, is ALSO fired by the real
     UI right after (empty response) - replicated here for parity with
     the real login flow, though it was not proven strictly required for
     subsequent API calls to succeed.
  3. Every subsequent authenticated call sends `Authorization: Bearer
     <access_token>` (confirmed live: without this header, even a
     structurally-valid request gets HTTP 401 "Access Denied" - session
     cookies set during login are NOT sufficient on their own).

Data endpoints (all under debitum.investments/gtw/..., `Authorization:
Bearer` auth):
  - `GET /gtw/loans/api/balances` -> `investedEur` (current outstanding/
    invested total) and `fiatEur` (uninvested cash wallet, "non investi").
  - `GET /gtw/loans/api/investments/charts` -> `loanOriginatorChart.
    entries: [{"originatorName", "amount"}, ...]` - the CURRENT outstanding
    amount per lending company, used directly for the "Répartition
    géographique" breakdown (no percentage-multiplication trick needed,
    unlike Swaper/Iuvo - this is already an absolute EUR figure per
    company).
  - `POST /gtw/loans/api/balances/v3/transactions-summary` body
    `{"transactionTypes": [], "periodFrame": "CUSTOM"|"ALLTIME",
    "period": {"start": "YYYY-MM-DD", "end": "YYYY-MM-DD"}|null}` -> a
    SERVER-SIDE PRE-AGGREGATED summary for the given range: `interest`
    (gross interest received), `totalTax` (withholding tax), `bonusReferral`
    (referral/loyalty bonus - AFFILIATE-type transactions), `principal`.
    GOTCHA (found 2026-10-02): the period keys are `start`/`end`; the old
    `from`/`to` were silently ignored, so every CUSTOM call returned LIFETIME
    totals (interest, tax and bonus all wrong per month).
    An EMPTY `transactionTypes` array means "every type included" (per
    explicit user request "regarde dans le filtre tout les transactions
    type pour tous les prendre en compte") - confirmed live this is the
    SAME convention the real UI itself uses by default (its own default
    "AFFICHER LES RÉSULTATS" filter submission sends an empty array).
    `periodFrame="CUSTOM"` + a real `period.from`/`period.to` (YYYY-MM-DD)
    is used for "this month" (month start -> today); `periodFrame=
    "ALLTIME"` (period=null) is used for lifetime/since-inception totals
    (needed for the XIRR Bonus/Taxes/Intérêts counterfactual shares below)
    - MUCH simpler than Nectaro/Afranga here since these totals are
    already aggregated server-side, no per-transaction classification
    needed for them at all.
  - `POST /gtw/loans/api/balances/v3/all-transactions?page=N&size=500`
    (same body shape as transactions-summary above) -> paginated raw
    transaction list, response shape `{"content": [...], "page": {"size",
    "totalElements", "totalPages", "number"}}`. Each entry:
    `{"amount", "transactionType", "invoiceId", "originatorName",
    "createdOn", "id"}` - `id` is a real, stable, per-row unique string
    (e.g. "FIAT:TAX:<uuid>") - only used here for (a) the since-inception
    DEPOSIT/WITHDRAWAL cashflow list feeding XIRR, and (b) the day-by-day
    cash-wallet reconstruction feeding Cash drag (see
    `_cash_delta_for_transaction()`'s docstring for the verified
    SUBSCRIPTION-vs-INVESTMENT accounting quirk this relies on).
  - `GET /gtw/loans/api/interest-calculator/xirr` -> Debitum's OWN native
    XIRR time series (`{"my": [{"date", "rate"}, ...]}, "top1": [...
    a platform-wide benchmark, unused here]}`) - NOT used for the "XIRR"
    row itself (this repo computes its own since-inception XIRR from real
    DEPOSIT/WITHDRAWAL cashflows + today's total value, exactly like every
    other platform, so the "XIRR Bonus"/"XIRR Cash drag"/etc. counterfactual
    shares can be derived consistently) - kept only as a cross-check
    reference in a future session if the two ever need reconciling.

Since-inception XIRR/Cash drag block (mirrors nectaro_diversification.py's
design exactly - see that module's own docstring for the full
methodology): supports a REPORT_DATE-backfilled past month too - the account
value at that date is the live balances minus every cash/invested movement
after it (see run()).
  - XIRR cashflows: every DEPOSIT (negative, money invested) and
    WITHDRAWAL (positive, money returned) transaction, since account
    inception, fetched incrementally via `debitum_xirr_cashflows_state.json`
    (deduped by Debitum's own transaction "id" field).
  - Terminal cashflow: today's real `investedEur + fiatEur`.
  - Cash drag / XIRR Cash drag / XIRR Bonus / XIRR Taxes/Frais / XIRR
    Intérêts: same counterfactual-XIRR technique as every other platform
    with this block (add the lifetime bonus/taxes/interest total - read
    DIRECTLY from the ALLTIME transactions-summary call, no manual summing
    needed - back to today's total value, recompute XIRR, contribution =
    xirr_real - xirr_counterfactual). Cash drag's own avg-idle-cash input
    is computed via `shared.weighted_average.compute_time_weighted_average()`
    fed by `_cash_delta_for_transaction()` - a day-by-day reconstruction of
    the "non investi" (fiatEur) wallet balance.
  - `_cash_delta_for_transaction()` - IMPORTANT verified accounting quirk:
    Debitum records BOTH a "SUBSCRIPTION" and an "INVESTMENT" transaction
    for the same loan purchase (same amount, different timestamps) - only
    ONE of them is a real cash-wallet movement. Verified live (summed every
    transaction type's own signed `amount` across the account's full
    history): excluding ONLY "INVESTMENT" (treating it as a neutral
    internal reclassification from a pending "subscriptionsAmount" bucket
    into "investedEur") reproduces the live `fiatEur` balance EXACTLY
    (0.9737... EUR, matching to sub-cent precision) - "SUBSCRIPTION" is the
    real debit (the money actually leaves the uninvested wallet when
    SUBSCRIBING, not when the pending subscription later converts into a
    booked investment). Every OTHER observed type's `amount` (TAX,
    AFFILIATE, INTEREST_REPAYMENT, INTEREST_BOOST_REPAYMENT, SUBSCRIPTION,
    DEPOSIT) is ALREADY correctly signed for its cash effect - no
    type-to-sign lookup table needed, unlike most other platforms in this
    repo. A future unrecognized type is NOT specially handled (its
    `amount` is used as-is, since every type observed so far follows this
    same signed-amount convention) - logged for visibility only.

    UPDATE 2026-12-16 (live audit, 83 rows): types seen are DEPOSIT, WITHDRAWAL,
    INTEREST_REPAYMENT, INTEREST_BOOST_REPAYMENT, AFFILIATE, CASHBACK, TAX,
    SUBSCRIPTION, INVESTMENT (KNOWN_TRANSACTION_TYPES). Any other type, and any
    non-zero summary fee/principal/coupon field that the code never reads
    (_UNREAD_SUMMARY_KEYS), is now reported (log.warning + e-mail, see
    shared/flow_types.py).

Added 2026-09-09: switched the XIRR Bonus/Cash drag/Taxes/Intérêts shares
from isolated counterfactuals (cancel ONE factor, XIRR_real - XIRR_without
that factor) to a proper Shapley-value decomposition (see
shared/xirr_shapley.py's module docstring) - the old method left an
unexplained gap between XIRR and the sum of its "explaining" shares
because XIRR is non-linear in its cashflows (interaction effects between
factors were silently dropped). Shapley shares are additive by
construction: XIRR Bonus + XIRR Cash drag + XIRR Taxes + XIRR Frais + XIRR
Intérêts now sums back to XIRR real - XIRR with every factor neutralized
(checked at runtime, warns if off by more than 0.0001). Also split the old
single "XIRR Taxes/Frais" share into "XIRR Taxes" (withholding tax, i.e.
`totalTax`) and "XIRR Frais" - Debitum has no platform-fee concept
distinct from withholding tax (transactions-summary only ever exposes
`totalTax`, no separate fee field), so "XIRR Frais" is hardcoded to 0.0,
not computed via Shapley.

Required environment variables:
    DEBITUM_EMAIL, DEBITUM_PASSWORD -> login credentials.
    DEBITUM_TOTP_SECRET             -> base32 TOTP secret (2FA is always
                                       enabled on the observed test
                                       account).
    GOOGLE_SHEET_ID, GOOGLE_CREDENTIALS -> used to write this month's
                                       totals to the Google Sheet, same
                                       convention as every other
                                       *_diversification.py.
"""

import logging
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import pyotp
import requests
from dotenv import load_dotenv

load_dotenv()

from shared.google_sheet import (
    fill_current_month_amounts,
    fill_current_month_bonus_breakdown,
    fill_geographic_repartition_amounts,
    fill_geographic_repartition_uninvested_amount,
    fill_remaining_duration_amounts,
    country_name_key,
    french_country_name,
    with_countries,
)
from shared.rate_sheet import fill_rate_amounts
from shared.flow_types import report_unknown_flow_types
from shared.remaining_duration import (
    RateWeights,
    base_term_between,
    base_term_from_days,
    overdue_months_and_days,
    remaining_months_and_days,
)
from shared.report_date import get_report_date, is_current_month
from shared.retry import retry_call
from shared.session_cache import get_or_refresh_session
from shared.state import load_state, save_state
from shared.weighted_average import INVESTED_BALANCE_LABEL, NON_INVESTED_BALANCE_LABEL, compute_time_weighted_average
from shared.monthly_yield_waterfall import compute_monthly_yield_shares
from shared.xirr import compute_xirr
from shared.xirr_waterfall import compute_waterfall_xirr_shares

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("debitum_diversification")

API_BASE = "https://debitum.investments/gtw"
OAUTH_TOKEN_URL = f"{API_BASE}/oauth/token"
TWO_FA_URL = f"{API_BASE}/2fa"
BALANCES_URL = f"{API_BASE}/loans/api/balances"
INVESTMENTS_CHARTS_URL = f"{API_BASE}/loans/api/investments/charts"
TRANSACTIONS_SUMMARY_URL = f"{API_BASE}/loans/api/balances/v3/transactions-summary"
ALL_TRANSACTIONS_URL = f"{API_BASE}/loans/api/balances/v3/all-transactions"
INVESTMENT_ENTRIES_URL = f"{API_BASE}/loans/api/investments/entries/v3"
INVESTMENT_ENTRIES_PAGE_SIZE = 500

DEBITUM_EMAIL = os.environ.get("DEBITUM_EMAIL")
DEBITUM_PASSWORD = os.environ.get("DEBITUM_PASSWORD")
DEBITUM_TOTP_SECRET = os.environ.get("DEBITUM_TOTP_SECRET")

# Hardcoded, public OAuth client credentials baked into Debitum's own
# frontend JS bundle (NOT a per-user secret) - confirmed identical across
# runs via a real Playwright network capture.
OAUTH_CLIENT_ID = "debitumapp"
OAUTH_CLIENT_SECRET = "x58GUKN8TQHB3FG"

_BASE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
}

ALL_TRANSACTIONS_PAGE_SIZE = 500

# XIRR is a since-inception money-weighted return - this start date is
# early enough to cover any real account's full history.
XIRR_HISTORY_START_DATE = date(2000, 1, 1)

SESSION_STATE_FILE = Path(__file__).parent / "debitum_diversification_session_state.json"
XIRR_CASHFLOWS_STATE_FILE = Path(__file__).parent / "debitum_xirr_cashflows_state.json"
# v2: rows are keyed by (id, transactionType) - an INTEREST_REPAYMENT and its INTEREST_BOOST_REPAYMENT share one `id`.
XIRR_CACHE_SCHEMA_VERSION = 2
XIRR_CASHFLOWS_STATE_DEFAULT = {"transactions": [], "last_fetched_date": None, "schema_version": None}
# Rows can be posted days after their own date, so re-fetch this many days before the cache frontier.
XIRR_CACHE_OVERLAP_DAYS = 30

# Every transaction type seen live (see module docstring); anything else is reported by run().
KNOWN_TRANSACTION_TYPES = {
    "DEPOSIT", "WITHDRAWAL", "INTEREST_REPAYMENT", "INTEREST_BOOST_REPAYMENT", "AFFILIATE",
    "CASHBACK", "TAX", "SUBSCRIPTION", "INVESTMENT",
}
# transactions-summary fields never read by the code (all 0 on the real account).
_UNREAD_SUMMARY_KEYS = (
    "totalFeeDeb", "premiumServiceFee", "totalPremiumServiceFee", "totalLoyaltyDebs",
    "couponEur", "couponRemovalEur", "principal", "totalBuybackRepaidEur", "debsSoldEur", "debsBoughtEur",
)


def login(session: requests.Session) -> str:
    """Log in to Debitum using DEBITUM_EMAIL/PASSWORD + DEBITUM_TOTP_SECRET
    (2FA always enabled on the observed test account). Returns the real
    access token (a JWT) to use as `Authorization: Bearer <token>` on every
    subsequent call. See the module docstring for the full verified flow -
    unlike most other platforms in this repo, credentials + the TOTP code
    are submitted together in ONE combined password-grant call."""
    if not DEBITUM_EMAIL or not DEBITUM_PASSWORD:
        raise RuntimeError("DEBITUM_EMAIL and DEBITUM_PASSWORD environment variables are required.")
    if not DEBITUM_TOTP_SECRET:
        raise RuntimeError("DEBITUM_TOTP_SECRET environment variable is required (2FA is always enabled).")

    totp = pyotp.TOTP(DEBITUM_TOTP_SECRET)
    now = time.time()
    # Same-window retries are a no-op (pyotp.now() called twice within a
    # second returns the identical code) - try 3 DISTINCT candidate codes
    # (current/previous/next 30s window) instead, same resilience pattern
    # as every other TOTP-gated platform in this repo.
    candidates = [totp.at(now), totp.at(now - 30), totp.at(now + 30)]

    last_response = None
    last_error = None
    for attempt, code in enumerate(candidates, start=1):
        log.info("Submitting credentials + TOTP code (attempt %d/%d)...", attempt, len(candidates))
        try:
            r = session.post(
                OAUTH_TOKEN_URL,
                data={
                    "username": DEBITUM_EMAIL,
                    "password": DEBITUM_PASSWORD,
                    "grant_type": "password",
                    "client_id": OAUTH_CLIENT_ID,
                    "client_secret": OAUTH_CLIENT_SECRET,
                    "verification_code": code,
                },
                headers=_BASE_HEADERS,
                timeout=45,
            )
        except (requests.Timeout, requests.ConnectionError) as exc:
            # Debitum's login endpoint occasionally hangs from GitHub runners - retry instead of failing the whole job.
            last_error = exc
            log.warning("Login attempt %d/%d failed with a network error (%s) - retrying.", attempt, len(candidates), exc)
            time.sleep(3)
            continue
        last_response = r
        if r.ok:
            data = r.json()
            token = data.get("access_token")
            if token:
                log.info("Logged in successfully.")
                # Diagnostic only (no secret/code values logged): compare
                # Debitum's server-reported clock to our local clock - same
                # precaution as every other TOTP-gated platform in this
                # repo, after multiple real GitHub Actions TOTP-rejection
                # incidents that turned out unrelated to clock skew but
                # were only ruled out this way.
                server_date_header = r.headers.get("Date")
                if server_date_header:
                    try:
                        server_time = parsedate_to_datetime(server_date_header)
                        skew = (datetime.now(timezone.utc) - server_time).total_seconds()
                        log.info("Clock check: local vs. Debitum server Date header skew = %.1fs", skew)
                    except Exception:
                        pass

                # Mirrors the real UI's own second call - soft-fail, not
                # proven strictly required for subsequent API calls.
                try:
                    session.post(
                        TWO_FA_URL,
                        json={"confirmationCode": code},
                        headers={**_BASE_HEADERS, "Authorization": f"Bearer {token}"},
                        timeout=20,
                    )
                except Exception:
                    log.warning("The follow-up /gtw/2fa confirmation call failed - continuing anyway (not proven required).")
                return token
        log.info("Login attempt %d/%d rejected (status=%s)...", attempt, len(candidates), r.status_code)

    raise RuntimeError(
        f"Debitum rejected the login (all {len(candidates)} TOTP candidates) - "
        f"last status={last_response.status_code if last_response is not None else 'N/A'}."
    ) from last_error


def fetch_balances(session: requests.Session, headers: dict) -> dict:
    """Fetch the LIVE account balances: `cash_balance` (uninvested wallet,
    "non investi", `fiatEur`) and `invested_funds` (current outstanding/
    invested total, `investedEur`)."""
    r = session.get(BALANCES_URL, headers=headers, timeout=20)
    r.raise_for_status()
    data = r.json()
    cash_balance = data.get("fiatEur", 0.0)
    invested_funds = data.get("investedEur", 0.0)
    log.info("Balances: cash_balance=%.2f EUR, invested_funds=%.2f EUR.", cash_balance, invested_funds)
    return {"cash_balance": cash_balance, "invested_funds": invested_funds}


def fetch_portfolio_by_lending_company(session: requests.Session, headers: dict) -> list:
    """Fetch the current outstanding amount per lending company via the
    investments/charts endpoint's `loanOriginatorChart` - already an
    absolute EUR figure per company, no percentage-multiplication needed.
    Returns a list of {"name", "amount"} dicts, sorted by amount descending."""
    r = session.get(INVESTMENTS_CHARTS_URL, headers=headers, timeout=20)
    r.raise_for_status()
    entries = r.json().get("loanOriginatorChart", {}).get("entries", [])

    companies = [{"name": e["originatorName"], "amount": e.get("amount", 0.0)} for e in entries]
    companies.sort(key=lambda c: c["amount"], reverse=True)
    return companies


ORIGINATORS_URL = f"{API_BASE}/loans/api/originators"


def fetch_originator_countries() -> dict:
    """{country_name_key(originator): country (French name)} from `GET /gtw/loans/api/originators` (public, no
    token; verified live 2026-12-01: `name` + `country` = the originator's ISO2 home country, e.g. AFORTI -> PL).
    Best effort: {} on any error."""
    try:
        r = requests.get(ORIGINATORS_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        r.raise_for_status()
        originators = r.json()
    except Exception:
        log.exception("Could not fetch Debitum's originators list.")
        return {}
    countries = {}
    for originator in originators:
        country = french_country_name(originator.get("country"))
        if country:
            countries[country_name_key(originator.get("name"))] = country
        else:
            log.warning("Unknown Debitum country %r for %s.", originator.get("country"), originator.get("name"))
    return countries


def _fetch_investment_entries(session: requests.Session, headers: dict, body: dict) -> list:
    """All pages of `POST /gtw/loans/api/investments/entries/v3` for `body`."""
    entries = []
    page = 0
    while True:
        r = session.post(
            INVESTMENT_ENTRIES_URL, params={"page": page, "size": INVESTMENT_ENTRIES_PAGE_SIZE},
            json=body, headers=headers, timeout=20,
        )
        r.raise_for_status()
        page_data = r.json().get("page") or {}
        entries.extend(page_data.get("content") or [])
        page += 1
        if page >= (page_data.get("page") or {}).get("totalPages", 0):
            return entries


def _parse_entry_date(raw) -> date | None:
    try:
        return date.fromisoformat(raw[:10])
    except (TypeError, ValueError):
        return None


def _fetch_invoice_base_term(session: requests.Session, headers: dict, invoice_id) -> tuple | None:
    """Base (original) term of a loan: `GET /gtw/loans/api/invoices/{invoiceId}/personal` exposes `issueDate` and
    `termDate` (verified live 2026-10-26; `initialTermInDays` is the same span in days and is the fallback). The
    entry's own `termInDays` is NOT the base term (it is the remaining term, 1 day stale). None if unknown."""
    if not invoice_id:
        return None
    try:
        r = session.get(f"{API_BASE}/loans/api/invoices/{invoice_id}/personal", headers=headers, timeout=20)
        r.raise_for_status()
        invoice = r.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("Could not fetch the invoice %s to get its base term: %s", invoice_id, exc)
        return None
    base_term = base_term_between(_parse_entry_date(invoice.get("issueDate")), _parse_entry_date(invoice.get("termDate")))
    return base_term if base_term is not None else base_term_from_days(invoice.get("initialTermInDays"))


def fetch_loan_investments(session: requests.Session, headers: dict, today: date) -> list:
    """Every active loan investment: `POST /gtw/loans/api/investments/entries/v3`
    (empty body = active investments, verified live 2026-10-16): each entry
    has `originator`, `remainingAmount` and `term`, the exact maturity date
    (ISO timestamp). A second call with the UI's own late filters
    (`gracePeriod` / `lateAfterGracePeriod`, verified live 2026-10-16: they
    filter, 0 hits on a healthy account) is merged by entry `id`, so late
    loans can't be missed whatever the default listing hides.

    Late/default signals per entry (the live account had no late loan on
    2026-10-16, every entry was `status` INVESTED, `termStatus` CURRENT,
    `lateDays` 0, `daysInGracePeriod` 0; the other values below come from
    Debitum's own frontend bundle, not from a live late entry):
    `termStatus` CURRENT / GRACE_PERIOD / LATE, `status` INVESTED / LATE /
    DEFAULTED / ..., `lateDays` (days late after the grace period) and
    `daysInGracePeriod` (of `gracePeriod` days). Late = `termStatus` in
    (GRACE_PERIOD, LATE), `status` in (LATE, DEFAULTED) or `lateDays` > 0;
    default = `status` DEFAULTED. The missed payment date is `term` when it
    is in the past, else (inferred) today - (`lateDays` + `daysInGracePeriod`).
    Returns [{"originator", "amount", "maturity", "late", "default",
    "overdue_since", "rate"}]; entries without a usable `term` keep maturity None.
    `rate` = gross yield in percent: `interestRate` + `interestBoostRate`
    (both already in percent, e.g. 11.5 + 0.5 = 12.0), None if absent.
    `base_term` = (months, days) original term of the loan (issue date to maturity of its invoice, see
    _fetch_invoice_base_term, one call per distinct `invoiceId`), None if unknown."""
    entries = {}
    for body in ({}, {"gracePeriod": True, "lateAfterGracePeriod": True}):
        for entry in _fetch_investment_entries(session, headers, body):
            entries.setdefault(entry.get("id") or id(entry), entry)

    base_terms = {}
    investments = []
    for entry in entries.values():
        invoice_id = entry.get("invoiceId")
        if invoice_id not in base_terms:
            base_terms[invoice_id] = _fetch_invoice_base_term(session, headers, invoice_id)
        default = entry.get("status") == "DEFAULTED"
        late_days = int(entry.get("lateDays") or 0)
        grace_days = int(entry.get("daysInGracePeriod") or 0)
        late = (
            default
            or entry.get("status") == "LATE"
            or entry.get("termStatus") in ("GRACE_PERIOD", "LATE")
            or late_days > 0
        )
        maturity = _parse_entry_date(entry.get("term"))
        overdue_since = None
        if late:
            overdue_since = maturity if maturity is not None and maturity < today else None
            if overdue_since is None and late_days + grace_days > 0:
                overdue_since = today - timedelta(days=late_days + grace_days)
        base_rate = entry.get("interestRate")
        rate = None if base_rate is None else float(base_rate) + float(entry.get("interestBoostRate") or 0.0)
        investments.append(
            {
                "rate": rate,
                "base_term": base_terms[invoice_id],
                "originator": entry.get("originator") or "Unknown",
                "amount": float(entry.get("remainingAmount") or 0.0),
                "maturity": maturity,
                "late": late,
                "default": default,
                "overdue_since": overdue_since,
            }
        )
    return investments


def aggregate_remaining_durations(investments: list, today: date, rates: RateWeights | None = None) -> dict:
    """Group investments by lending company, then by remaining term as of
    `today` (months, days): {originator: {(months, days): remaining amount}}.
    Late loans are grouped by how long ago the missed payment was due
    (overdue_months_and_days, negated; defaulted ones get the "default"
    marker) when that date is in the past, otherwise they keep their
    remaining term. Entries with neither a maturity nor an overdue date are
    skipped (warning)."""
    result = {}
    for inv in investments:
        term = None
        if inv.get("late") and inv.get("overdue_since"):
            term = overdue_months_and_days(today, inv["overdue_since"], default=bool(inv.get("default")))
        if term is None:
            if inv.get("maturity") is None:
                log.warning("No maturity date found for an investment of %s (%.2f EUR) - skipped.", inv["originator"], inv["amount"])
                continue
            term = remaining_months_and_days(today, inv["maturity"])
        durations = result.setdefault(inv["originator"], {})
        durations[term] = durations.get(term, 0.0) + inv["amount"]
        if rates is not None:
            if inv.get("base_term") is None:
                log.warning("No base term found for an investment of %s (%.2f EUR) - excluded from the 'taux' sheet.", inv["originator"], inv["amount"])
            rates.add(inv["originator"], term, inv["amount"], inv.get("rate"), base_term=inv.get("base_term"))
    return result


def fetch_remaining_durations(session: requests.Session, headers: dict, today: date, rates: RateWeights | None = None) -> dict:
    """{originator: {term: remaining amount}} for the "durée" sheet, see
    fetch_loan_investments() and aggregate_remaining_durations()."""
    return aggregate_remaining_durations(fetch_loan_investments(session, headers, today), today, rates)


def fetch_transactions_summary(session: requests.Session, headers: dict, start_date: date | None, end_date: date | None) -> dict:
    """Fetch the server-side pre-aggregated transaction summary for
    [start_date, end_date] (inclusive) - or the whole account history if
    both are None (periodFrame="ALLTIME"). `transactionTypes` is
    deliberately left empty (every type included, see module docstring)."""
    if start_date is None and end_date is None:
        body = {"transactionTypes": [], "periodFrame": "ALLTIME", "period": None}
    else:
        body = {
            "transactionTypes": [],
            "periodFrame": "CUSTOM",
            "period": {"start": start_date.strftime("%Y-%m-%d"), "end": end_date.strftime("%Y-%m-%d")},
        }
    r = session.post(TRANSACTIONS_SUMMARY_URL, json=body, headers=headers, timeout=20)
    r.raise_for_status()
    summary = r.json()
    _report_unreadable_summary_fields(summary)
    return summary


def _report_unreadable_summary_fields(summary: dict) -> None:
    unknown = {}
    for key in _UNREAD_SUMMARY_KEYS:
        try:
            value = float(summary.get(key) or 0.0)
        except (TypeError, ValueError):
            continue
        if abs(value) >= 0.005:
            unknown[key] = f"{value:.2f} EUR dans le résumé des transactions - non pris en compte dans XIRR/rendement"
    report_unknown_flow_types("Debitum", unknown)


def _report_unknown_transaction_types(transactions: list) -> None:
    unknown = {}
    for t in transactions:
        ttype = t.get("transactionType")
        if ttype not in KNOWN_TRANSACTION_TYPES:
            entry = unknown.setdefault(ttype, [0, 0.0])
            entry[0] += 1
            entry[1] += t.get("amount") or 0.0
    report_unknown_flow_types("Debitum", {
        k: f"{count} ligne(s), {total:.2f} EUR - montant compté tel quel dans le cash, hors XIRR/rendement"
        for k, (count, total) in unknown.items()
    })


def _fetch_all_transactions_page(session: requests.Session, headers: dict, start_date: date, end_date: date, page: int) -> dict:
    body = {
        "transactionTypes": [],
        "periodFrame": "CUSTOM",
        "period": {"start": start_date.strftime("%Y-%m-%d"), "end": end_date.strftime("%Y-%m-%d")},
    }
    r = session.post(
        ALL_TRANSACTIONS_URL,
        params={"page": page, "size": ALL_TRANSACTIONS_PAGE_SIZE},
        json=body,
        headers=headers,
        timeout=20,
    )
    r.raise_for_status()
    return r.json()


def fetch_all_transactions(session: requests.Session, headers: dict, start_date: date, end_date: date) -> list:
    """Fetch every transaction in [start_date, end_date] (inclusive),
    paginating via the response's own `page.totalPages`/`page.number`."""
    all_transactions = []
    page = 0
    while True:
        data = _fetch_all_transactions_page(session, headers, start_date, end_date, page)
        rows = data.get("content", [])
        log.info("all-transactions page %d: %d row(s) fetched.", page, len(rows))
        all_transactions.extend(rows)
        page_info = data.get("page", {})
        if page + 1 >= page_info.get("totalPages", 1):
            break
        page += 1
    return all_transactions


def get_cached_all_transactions(session: requests.Session, headers: dict, end_date: date) -> list:
    """Incremental fetch of every transaction ever seen, cached in
    XIRR_CASHFLOWS_STATE_FILE and deduped by Debitum's own transaction
    `id` field (a real, stable, per-row unique string, confirmed live)."""
    state = load_state(XIRR_CASHFLOWS_STATE_FILE, XIRR_CASHFLOWS_STATE_DEFAULT)
    if state.get("schema_version") != XIRR_CACHE_SCHEMA_VERSION:
        log.info("Transactions cache has an outdated shape - discarding it and re-fetching the full history.")
        state = dict(XIRR_CASHFLOWS_STATE_DEFAULT)
    cached = {(t["id"], t.get("transactionType")): t for t in state["transactions"]}

    last_fetched_date_str = state.get("last_fetched_date")
    last_fetched_date = (
        datetime.strptime(last_fetched_date_str, "%Y-%m-%d").date() if last_fetched_date_str else None
    )
    fetch_start = (
        max(XIRR_HISTORY_START_DATE, last_fetched_date - timedelta(days=XIRR_CACHE_OVERLAP_DAYS))
        if last_fetched_date
        else XIRR_HISTORY_START_DATE
    )

    if fetch_start > end_date:
        # Cache already covers past end_date (e.g. a live run advanced it,
        # then a backfill run asked for an earlier REPORT_DATE) - skip the
        # fetch instead of sending an inverted start>end range to the API.
        log.info(
            "Cache already covers up to %s (requested end date %s) - skipping fetch, using cached data only.",
            fetch_start, end_date,
        )
        return list(cached.values())

    log.info("Fetching transactions from %s to %s (incremental cache)...", fetch_start, end_date)
    new_rows = fetch_all_transactions(session, headers, fetch_start, end_date)
    for row in new_rows:
        cached[(row["id"], row.get("transactionType"))] = row

    state["transactions"] = list(cached.values())
    state["schema_version"] = XIRR_CACHE_SCHEMA_VERSION
    state["last_fetched_date"] = max(end_date, last_fetched_date or end_date).strftime("%Y-%m-%d")
    save_state(XIRR_CASHFLOWS_STATE_FILE, state)

    log.info("%d cached transaction(s) in total.", len(cached))
    return list(cached.values())


def _parse_transaction_date(raw: str) -> date:
    """Parse Debitum's own ISO 8601 `createdOn` timestamp (e.g.
    "2026-09-01T01:33:05.161549Z") into a plain date."""
    return datetime.strptime(raw[:10], "%Y-%m-%d").date()


# Verified live (see module docstring): every transaction type's own
# `amount` is ALREADY correctly signed for its cash-wallet effect, EXCEPT
# "INVESTMENT" - which is a neutral internal reclassification from a
# pending "subscriptionsAmount" bucket (debited at SUBSCRIPTION time) into
# "investedEur", not a second real cash movement.
_CASH_NEUTRAL_TRANSACTION_TYPES = {"INVESTMENT"}


def _cash_delta_for_transaction(transaction: dict) -> float:
    """Signed delta to the uninvested cash wallet for one transaction."""
    if transaction.get("transactionType") in _CASH_NEUTRAL_TRANSACTION_TYPES:
        return 0.0
    return transaction.get("amount", 0.0)


# Signed delta to the INVESTED (outstanding) balance - "SUBSCRIPTION" is
# the real cash debit (see the module docstring's accounting-quirk
# paragraph), so the invested balance INCREASES by -amount at that date.
# Using "INVESTMENT" (booked ~12h-1 day later) left that money in neither
# bucket for a day, understating the day-weighted average total balance
# (-6.8% in 08/2026) - the neutral INVESTMENT row is ignored here. No principal-repayment transaction type has been
# observed yet on this (young) account to decrease it - every other type
# is treated as neutral here, same "don't guess" convention as elsewhere
# in this repo. If a real principal-repayment type is ever observed, add
# it here (decrease = -amount) instead of leaving this at 0.0.
_INVESTED_INCREASE_TRANSACTION_TYPES = {"SUBSCRIPTION"}


def _invested_delta_for_transaction(transaction: dict) -> float:
    if transaction.get("transactionType") in _INVESTED_INCREASE_TRANSACTION_TYPES:
        return -transaction.get("amount", 0.0)
    return 0.0


def _bonus_tax_for_period(transactions: list, start_date: date, end_date: date) -> float:
    """Sum (positive) of TAX rows withheld on bonuses in [start_date, end_date].
    An AFFILIATE's TAX row shares its id UUID suffix; a CASHBACK's TAX row shares its createdOn second."""
    affiliate_suffixes = {
        t["id"].rsplit(":", 1)[-1] for t in transactions if t.get("transactionType") == "AFFILIATE" and t.get("id")
    }
    cashback_seconds = {t["createdOn"][:19] for t in transactions if t.get("transactionType") == "CASHBACK" and t.get("createdOn")}
    total = 0.0
    for t in transactions:
        if t.get("transactionType") != "TAX":
            continue
        if t.get("id", "").rsplit(":", 1)[-1] not in affiliate_suffixes and t.get("createdOn", "")[:19] not in cashback_seconds:
            continue
        try:
            t_date = _parse_transaction_date(t["createdOn"])
        except (KeyError, ValueError):
            continue
        if start_date <= t_date <= end_date:
            total -= t.get("amount", 0.0)
    return total


def run() -> None:
    if not DEBITUM_EMAIL or not DEBITUM_PASSWORD:
        log.error("DEBITUM_EMAIL and DEBITUM_PASSWORD environment variables are required.")
        sys.exit(1)

    # Needs the live balances as final cashflow; for a backfilled month they are backed out to the report date.
    current_month = is_current_month()

    log.info("Starting Debitum diversification run (pure HTTP, no browser).")

    session = requests.Session()
    try:
        (balances, companies), extra = get_or_refresh_session(
            session, SESSION_STATE_FILE,
            fetch_fn=lambda extra: (
                fetch_balances(session, {**_BASE_HEADERS, "Authorization": f"Bearer {extra['token']}"}),
                fetch_portfolio_by_lending_company(session, {**_BASE_HEADERS, "Authorization": f"Bearer {extra['token']}"}),
            ),
            login_fn=lambda: (None, {"token": login(session)}),
            platform_name="Debitum",
        )
        headers = {**_BASE_HEADERS, "Authorization": f"Bearer {extra['token']}"}
    except Exception:
        log.exception("Failed to log in or fetch Debitum's portfolio/balances.")
        sys.exit(1)

    log.info("Fetched %d lending compan(y/ies).", len(companies))
    for c in companies:
        log.info("  %s: %.2f EUR", c["name"], c["amount"])

    today_date = get_report_date()
    month_start_date = today_date.replace(day=1)

    amounts = {
        "total": balances["invested_funds"] + balances["cash_balance"],
        "gross_interest_received": 0.0,
        "net_interest_received": 0.0,
        "withholding_tax": 0.0,
        "bonus_cashback_contest": 0.0,
    }

    try:
        month_summary = retry_call(
            lambda: fetch_transactions_summary(session, headers, month_start_date, today_date),
            "this month's transactions summary",
        )
        gross_interest = month_summary.get("interest", 0.0) or 0.0
        withholding_tax = month_summary.get("totalTax", 0.0) or 0.0
        amounts["gross_interest_received"] = gross_interest
        amounts["net_interest_received"] = gross_interest - withholding_tax
        amounts["withholding_tax"] = withholding_tax
        # bonusReferral covers every bonus type (AFFILIATE + CASHBACK...), unlike summing AFFILIATE rows alone.
        amounts["bonus_cashback_contest"] = month_summary.get("bonusReferral", 0.0) or 0.0
        log.info(
            "This month's totals: gross_interest=%.2f EUR, withholding_tax=%.2f EUR, bonus=%.2f EUR.",
            gross_interest, withholding_tax, amounts["bonus_cashback_contest"],
        )
    except Exception:
        log.exception("Failed to fetch this month's transactions summary - aborting rather than writing 0 to the Sheet.")
        sys.exit(1)

    # Since-inception XIRR/Cash drag block - see module docstring for the
    # full methodology (mirrors nectaro_diversification.py's design).
    xirr_value = None
    cash_drag_brut_value = None
    cash_drag_net_value = None
    bonus_xirr_contribution = None
    cash_drag_xirr_contribution = None
    taxes_xirr_contribution = None
    frais_xirr_contribution = None
    interest_xirr_contribution = None
    rendement_brut_value = None
    monthly_yield_shares: dict = {}
    avg_invested_balance = None
    avg_non_invested_balance = None
    earliest_transaction_date = None

    # Fetched through the real today (not the report date) so a backfill can back out later events.
    real_today = date.today()
    all_transactions = None
    try:
        all_transactions = get_cached_all_transactions(session, headers, max(today_date, real_today))
    except Exception:
        log.exception("Failed to fetch the since-inception transaction history - XIRR/Cash drag will not be updated.")

    if all_transactions is not None:
        _report_unknown_transaction_types(all_transactions)
        # The summary's totalTax covers interest AND bonus tax - split them.
        month_bonus_tax = _bonus_tax_for_period(all_transactions, month_start_date, today_date)
        month_interest_tax = amounts["withholding_tax"] - month_bonus_tax
        amounts["withholding_tax_bonus"] = month_bonus_tax
        amounts["withholding_tax_interest"] = month_interest_tax
        amounts["net_interest_received"] = amounts["gross_interest_received"] - month_interest_tax
        log.info("This month's taxes: on interest=%.2f EUR, on bonus=%.2f EUR.", month_interest_tax, month_bonus_tax)

        cash_events = []
        invested_events = []
        for t in all_transactions:
            try:
                t_date = _parse_transaction_date(t["createdOn"])
            except (KeyError, ValueError):
                log.warning("Skipping a transaction with an unparseable date: %r", t)
                continue
            cash_events.append((t_date, _cash_delta_for_transaction(t)))
            invested_events.append((t_date, _invested_delta_for_transaction(t)))
            if earliest_transaction_date is None or t_date < earliest_transaction_date:
                earliest_transaction_date = t_date

        # Anchored on the real LIVE balances["invested_funds"]/["cash_balance"]
        # (only meaningful for the real current month - no historical
        # equivalent exists on Debitum) instead of a pure since-inception
        # reconstruction (opening_balance=0.0) - bounds any transaction
        # misclassification drift to just this month's own events instead
        # of the account's entire history. Falls back to the plain
        # reconstruction for a backfilled month.
        if current_month:
            period_invested = [(d, v) for d, v in invested_events if month_start_date <= d <= today_date]
            avg_invested_balance = compute_time_weighted_average(
                period_invested, month_start_date, today_date,
                opening_balance=balances["invested_funds"] - sum(v for _, v in period_invested),
            )
            period_cash = [(d, v) for d, v in cash_events if month_start_date <= d <= today_date]
            avg_non_invested_balance = compute_time_weighted_average(
                period_cash, month_start_date, today_date,
                opening_balance=balances["cash_balance"] - sum(v for _, v in period_cash),
            )
        else:
            avg_invested_balance = compute_time_weighted_average(invested_events, month_start_date, today_date)
            avg_non_invested_balance = compute_time_weighted_average(cash_events, month_start_date, today_date)
        log.info(
            "Solde moyen pondéré - investi: %.2f EUR, non investi: %.2f EUR (%s to %s).",
            avg_invested_balance, avg_non_invested_balance, month_start_date, today_date,
        )

        # Cash drag/Rendements % brut's DENOMINATOR uses the PREVIOUS
        # calendar month's average balances, not this month's - added
        # 2026-09-15. Debitum pays interest with a one-month lag (a given
        # month's accrued interest is only credited/visible the FOLLOWING
        # month), so the interest actually received this month was earned
        # by whatever capital was invested during the PRIOR month, not
        # this one. The NUMERATOR (amounts[...] below) deliberately stays
        # on THIS month. Deliberately a SEPARATE pair of averages from
        # avg_invested_balance/avg_non_invested_balance above (which stays
        # THIS month - it feeds the standalone "solde moyen pondéré" Sheet
        # rows, unrelated to this fix). No live-balance anchoring: the
        # live balances are only a valid anchor for TODAY, not for the end
        # of the previous month, so this always uses the plain
        # since-inception reconstruction.
        prev_month_end_date = month_start_date - timedelta(days=1)
        prev_month_start_date = prev_month_end_date.replace(day=1)
        avg_invested_prev_month = compute_time_weighted_average(invested_events, prev_month_start_date, prev_month_end_date)
        avg_non_invested_prev_month = compute_time_weighted_average(cash_events, prev_month_start_date, prev_month_end_date)
        log.info(
            "Solde moyen pondéré (mois N-1, dénominateur du rendement) - investi: %.2f EUR, non investi: %.2f EUR (%s to %s).",
            avg_invested_prev_month, avg_non_invested_prev_month, prev_month_start_date, prev_month_end_date,
        )

        if avg_invested_prev_month is not None and avg_invested_prev_month > 0:
            cash_weight = avg_non_invested_prev_month / (avg_non_invested_prev_month + avg_invested_prev_month)
            monthly_yield_rate_brut = amounts["gross_interest_received"] / avg_invested_prev_month
            monthly_yield_rate_net = amounts["net_interest_received"] / avg_invested_prev_month
            cash_drag_brut_value = cash_weight * monthly_yield_rate_brut
            cash_drag_net_value = cash_weight * monthly_yield_rate_net
            log.info(
                "Computed Cash drag: brut=%.4f%% net=%.4f%% (avg idle cash %.2f EUR).",
                cash_drag_brut_value * 100, cash_drag_net_value * 100, avg_non_invested_prev_month,
            )

            # Monthly gross-yield waterfall ("Rendements % brut" block,
            # added 2026-09-14) - the non-annualized, this-period-only
            # sibling of the since-inception XIRR waterfall below. See
            # shared/monthly_yield_waterfall.py's module docstring for why
            # this is a plain division (no IRR-solving needed). Computed
            # for a backfilled month too, same as Cash drag above (both
            # only need this period's own already-fetched amounts).
            # Debitum has no platform-fee concept distinct from
            # withholding tax (same reasoning as "XIRR Frais" below).
            avg_total_balance_month = avg_invested_prev_month + avg_non_invested_prev_month
            missed_earnings_month = cash_drag_brut_value * avg_total_balance_month
            monthly_yield_steps = [
                ("Intérêts brut %", amounts["gross_interest_received"] + missed_earnings_month),
                ("Cash drag brut %", -missed_earnings_month),
                ("Bonus brut %", amounts["bonus_cashback_contest"]),
                ("Frais brut %", 0.0),
                ("Taxes brut %", -amounts["withholding_tax"]),
            ]
            monthly_yield_shares = compute_monthly_yield_shares(
                avg_total_balance_month, monthly_yield_steps, log=log, log_context="Debitum",
            )
            rendement_brut_value = sum(v for v in monthly_yield_shares.values() if v is not None)
            log.info(
                "Monthly gross-yield waterfall shares: Rendements %% brut=%.2f%% %r",
                rendement_brut_value * 100, {k: round(v * 100, 4) for k, v in monthly_yield_shares.items() if v is not None},
            )

        if earliest_transaction_date is not None and earliest_transaction_date <= today_date:
            deposit_dates = [
                _parse_transaction_date(t["createdOn"]) for t in all_transactions
                if t.get("transactionType") == "DEPOSIT" and _parse_transaction_date(t["createdOn"]) <= today_date
            ]
            if today_date >= real_today:
                total_invested = balances["invested_funds"]
                cash_value = balances["cash_balance"]
            else:
                # Backfill: back out every cash/invested movement after the report date from the live balances.
                total_invested = balances["invested_funds"] - sum(v for d, v in invested_events if d > today_date)
                cash_value = balances["cash_balance"] - sum(v for d, v in cash_events if d > today_date)
                log.info(
                    "Backfilled account value as of %s: invested=%.2f EUR, cash=%.2f EUR.",
                    today_date, total_invested, cash_value,
                )
            total_account_value = total_invested + cash_value

            signed_cashflows = []
            for t in all_transactions:
                ttype = t.get("transactionType")
                if ttype not in ("DEPOSIT", "WITHDRAWAL"):
                    continue
                try:
                    t_date = _parse_transaction_date(t["createdOn"])
                except (KeyError, ValueError):
                    continue
                if t_date > today_date:
                    continue
                amount = t.get("amount", 0.0)
                # Debitum's `amount` is wallet-signed (DEPOSIT > 0, WITHDRAWAL < 0), so investor-side flow is -amount for both.
                signed_cashflows.append((t_date, -amount))
            signed_cashflows.append((today_date, total_account_value))

            xirr_value = compute_xirr(signed_cashflows)
            if xirr_value is None:
                log.warning("Could not compute XIRR from %d cashflow(s) - XIRR row will not be updated.", len(signed_cashflows))
            else:
                log.info(
                    "Computed since-inception XIRR: %.2f%% (current total value %.2f EUR).",
                    xirr_value * 100, total_account_value,
                )

                try:
                    lifetime_summary = (
                        fetch_transactions_summary(session, headers, None, None)
                        if today_date >= real_today
                        else fetch_transactions_summary(session, headers, XIRR_HISTORY_START_DATE, today_date)
                    )
                except Exception:
                    log.exception("Failed to fetch lifetime transactions summary - XIRR Bonus/Taxes/Intérêts shares will not be updated.")
                    lifetime_summary = None

                if lifetime_summary is not None:
                    lifetime_bonus_total = lifetime_summary.get("bonusReferral", 0.0) or 0.0
                    lifetime_withholding_tax = lifetime_summary.get("totalTax", 0.0) or 0.0
                    lifetime_gross_interest = lifetime_summary.get("interest", 0.0) or 0.0
                    # waterfall_shares call moved further below (needs
                    # missed_earnings, computed together with Cash drag) so
                    # all steps are evaluated in the fixed waterfall order
                    # (shared/xirr_waterfall.py).

                # cash_drag_brut_value is now computed earlier (unconditionally,
                # backfill-aware) - only the lifetime waterfall shares
                # still need this current-month-only XIRR block.
                if deposit_dates and lifetime_summary is not None and total_invested > 0:
                    since_inception_date = min(deposit_dates)
                    avg_idle_cash_lifetime = compute_time_weighted_average(cash_events, since_inception_date, today_date)
                    # Time-weighted like the idle cash: end-of-period total_invested understates the yield on a fast-growing account.
                    avg_invested_lifetime = compute_time_weighted_average(invested_events, since_inception_date, today_date)
                    if avg_invested_lifetime is None or avg_invested_lifetime <= 0:
                        avg_invested_lifetime = total_invested
                    cash_weight_lifetime = avg_idle_cash_lifetime / (avg_idle_cash_lifetime + avg_invested_lifetime)
                    lifetime_yield_rate = lifetime_gross_interest / avg_invested_lifetime
                    cash_drag_lifetime_total = cash_weight_lifetime * lifetime_yield_rate
                    missed_earnings = cash_drag_lifetime_total * (avg_idle_cash_lifetime + avg_invested_lifetime)

                    # Waterfall decomposition (switched from Shapley
                    # 2026-09-09, see shared/xirr_waterfall.py's
                    # module docstring for why): walks a true
                    # 0%-return baseline up to total_account_value in
                    # the fixed order Intérêts -> Cash drag -> Bonus
                    # -> Frais -> Taxes, using GROSS interest (not
                    # net) at the Intérêts step and subtracting
                    # missed_earnings right after - each euro counted
                    # exactly once, so the shares sum EXACTLY to XIRR
                    # real (checked at runtime via a warning log).
                    # Debitum has no platform-fee concept distinct
                    # from withholding tax (transactions-summary only
                    # ever exposes "totalTax", no separate fee field)
                    # - "XIRR Frais" is hardcoded to 0.0 rather than
                    # duplicating/inventing a value, and is skipped
                    # from the steps below.
                    steps = [
                        ("XIRR Intérêts", lifetime_gross_interest + missed_earnings),
                        ("XIRR Cash drag", -missed_earnings),
                        ("XIRR Bonus", lifetime_bonus_total),
                        ("XIRR Taxes", -lifetime_withholding_tax),
                    ]
                    waterfall_shares = compute_waterfall_xirr_shares(
                        signed_cashflows[:-1], today_date, total_account_value, steps,
                        log=log, log_context="Debitum",
                    )
                    bonus_xirr_contribution = waterfall_shares.get("XIRR Bonus")
                    cash_drag_xirr_contribution = waterfall_shares.get("XIRR Cash drag")
                    taxes_xirr_contribution = waterfall_shares.get("XIRR Taxes")
                    frais_xirr_contribution = 0.0
                    interest_xirr_contribution = waterfall_shares.get("XIRR Intérêts")
                    log.info(
                        "XIRR Waterfall shares (since-inception, missed earnings ~%.2f EUR): %r",
                        missed_earnings, {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
                    )

    # For a backfilled (non-current) month, only write to the Sheet if the
    # account actually existed by then (had at least one real transaction
    # on or before today_date) - otherwise every month before the account
    # was opened would get 0.00 EUR written into every cell instead of
    # staying blank, which looks like real (if empty) data was recorded
    # for a period the account didn't exist yet.
    account_existed_this_period = current_month or (
        all_transactions is None or (earliest_transaction_date is not None and today_date >= earliest_transaction_date)
    )
    if not account_existed_this_period:
        log.info(
            "Debitum account had no transactions as of %s (first known transaction %s) - "
            "skipping all Sheet writes for this backfilled month.",
            today_date, earliest_transaction_date,
        )
        return

    fill_current_month_amounts(
        platform="Debitum",
        amounts=amounts,
        skip_total=not current_month,
    )

    bonus_breakdown = {
        "prélèvements": amounts.get("withholding_tax_interest", amounts["withholding_tax"]),
    }
    if "withholding_tax_bonus" in amounts:
        bonus_breakdown["prélèvements bonus"] = amounts["withholding_tax_bonus"]
    bonus_breakdown["Bonus"] = amounts["bonus_cashback_contest"]
    if xirr_value is not None:
        bonus_breakdown["XIRR"] = xirr_value
    if rendement_brut_value is not None:
        bonus_breakdown["Rendements % brut"] = rendement_brut_value
    for step_name in ("Intérêts brut %", "Cash drag brut %", "Bonus brut %", "Frais brut %", "Taxes brut %"):
        step_value = monthly_yield_shares.get(step_name)
        if step_value is not None:
            bonus_breakdown[step_name] = step_value
    if bonus_xirr_contribution is not None:
        bonus_breakdown["XIRR Bonus"] = bonus_xirr_contribution
    if cash_drag_xirr_contribution is not None:
        bonus_breakdown["XIRR Cash drag"] = cash_drag_xirr_contribution
    if taxes_xirr_contribution is not None:
        bonus_breakdown["XIRR Taxes"] = taxes_xirr_contribution
    if frais_xirr_contribution is not None:
        bonus_breakdown["XIRR Frais"] = frais_xirr_contribution
    if interest_xirr_contribution is not None:
        bonus_breakdown["XIRR Intérêts"] = interest_xirr_contribution
    if avg_invested_balance is not None:
        bonus_breakdown[INVESTED_BALANCE_LABEL] = avg_invested_balance
    if avg_non_invested_balance is not None:
        bonus_breakdown[NON_INVESTED_BALANCE_LABEL] = avg_non_invested_balance

    fill_current_month_bonus_breakdown(
        platform="Debitum",
        breakdown=bonus_breakdown,
    )

    if current_month:
        fill_geographic_repartition_amounts(with_countries(companies, fetch_originator_countries()), platform="Debitum")
        fill_geographic_repartition_uninvested_amount("Debitum", balances["cash_balance"])

        # Own try/except: the "durée" tab is a secondary view, its failure
        # must not fail the whole run.
        rates = RateWeights()
        try:
            fill_remaining_duration_amounts(
                "Debitum", fetch_remaining_durations(session, headers, today_date, rates), rates=rates
            )
        except Exception:
            log.exception("Failed to update the 'durée' sheet for Debitum.")
        else:
            # Only when the durations were fetched: an empty `rates` would wipe the base-term rows of "taux".
            try:
                fill_rate_amounts("Debitum", rates)
            except Exception:
                log.exception("Failed to update the 'taux' sheet for Debitum.")


if __name__ == "__main__":
    run()