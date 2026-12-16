"""Income Marketplace (getincome.com) portfolio diversification fetcher.

Income Marketplace is a Vue SPA (frontend at getincome.com) on top of a
pure JSON REST API (api.getincome.com), using Auth0 for authentication.
Reverse-engineered live 2026-09-08 via a real login + Playwright network
capture (see repo memory for the full exploration).

Auth flow:
    1. POST https://api.getincome.com/api/auth0-login
       JSON body {"username": <email>, "password": <password>}
       -> {"success": false, "mfa_required": true, "mfa_token": <opaque
           Iron-sealed string>} (2FA is always enabled on the observed
       test account).
    2. POST https://api.getincome.com/api/auth0-login-mfa
       JSON body {"mfa_token": <from step 1>, "otp": <6-digit TOTP code>}
       -> the real access/refresh tokens (delivered to the SPA, which
       stores them in `localStorage["accessToken"]`/`["refreshToken"]` -
       the accessToken is a ~24h JWT, sent as `Authorization: Bearer
       <accessToken>` on every subsequent call).
    Added 2026-09-11: `login()` now reuses a persisted session first
    (accessToken restored into localStorage via Playwright's own
    storage_state mechanism, `STORAGE_STATE_FILE`) - a real 2FA login is
    only performed when there's no persisted token or it's stopped working
    (the ~24h JWT expired). A fresh login on EVERY month of a month-range
    backfill was found to trigger Income Marketplace's own anti-abuse
    rate-limiting (2 separate months' logins rejected outright, see repo
    memory) - reusing the session across the whole backfill (and across
    scheduled runs, since the state file is cache-persisted in CI too)
    avoids repeating a real TOTP submission unless truly necessary.
    A DIRECT plain `requests` replay of step 1 (no browser at all) was
    tried and got an HTTP 503 - but the response body was Michelin's own
    "Security threat detected" corporate-proxy block page, NOT a real
    getincome.com response (confirmed by the page title/HTML) - i.e. this
    is the same LOCAL-ONLY corporate-proxy gotcha already documented
    elsewhere in this repo for POST-to-a-login-path requests, not proof
    that the real server blocks pure HTTP. Since this couldn't be
    conclusively re-tested from a non-Michelin network, this module stays
    Playwright-based for BOTH login and every data call (via
    `page.evaluate(fetch(...))`, reusing the same `Authorization: Bearer`
    header read from localStorage) rather than risk an unverified plain
    `requests.Session()` architecture - same safety-first precedent as
    Swaper's permanently-Playwright-based design elsewhere in this repo.

Data endpoints (all under api.getincome.com, `Authorization: Bearer` auth):
    - GET /api/investor-details -> `funds` (available=uninvested cash,
      invested=current outstanding total, total=available+invested),
      `earnings` (`interest`=lifetime gross interest), `marketplace_earned`
      (`all_time`/`ytd`/`mtd`=month-to-date, matches the account-statement
      "Interest collected" turnover for the current month exactly),
      `charts.division.by_loan_originator` = [{"loan_originator": <name>,
      "total_sum": <current outstanding EUR>}] - the exact per-lending-
      company breakdown needed for "Répartition géographique" (same
      "group by loan originator" convention as Swaper/Nectaro/Iuvo in this
      repo, despite the Sheet section being named "géographique").
    - GET /api/account-statement/{start:YYYY-MM-DD}/{end:YYYY-MM-DD}/{page}
      -> `{"opening_balance", "closing_balance", "invested_start_balance",
      "invested_balance", "statement": [{"account_type": <numeric id str>,
      "account_type_name": <label>, "opening_balance", "closing_balance",
      "turnover2": <sum for the period>, "turnover": [{"Date"
      (YYYY-MM-DD), "Amount", "transaction_id", "lo_name", ...}]}]}` - this
      ALWAYS returns every category (no "type" filter to omit - there
      isn't one on this endpoint at all), directly satisfying the user's
      "prends en compte tous les types de transactions" request with no
      extra code needed. Verified live (full lifetime history, brand-new
      test account created 2026-08-25) - only 7 categories exist:
      2199021 "Deposits made" (cash IN, not invested), 2199022 "Principal
      collected" (cash IN, invested DECREASE), 2199023 "Interest collected"
      (cash IN, not invested - the gross interest figure), 2199024 "Bonus
      collected" (cash IN, not invested - the bonus/cashback figure),
      2199025 "Investments made" (cash OUT - `Amount` is ALREADY negative
      in the raw data, invested INCREASE), 2199026 "Withdrawals" (cash OUT
      - never observed live yet, ASSUMED negative like "Investments made"
      to match every other observed category's sign convention - if a
      real withdrawal ever shows a POSITIVE `Amount` instead, the
      reconstructed closing-balance cross-check below will flag a
      mismatch), 2199027 "Principal collected by enforced buyback
      obligation" (never observed live yet, treated identically to
      "Principal collected" by its name). NO withholding-tax category
      exists at all - `withholding_tax` is hardcoded 0.0 (a genuinely
      verified absence, not a placeholder - re-check with a wider date
      dump if a future run's diagnostics ever show tax being withheld).
    UPDATE 2026-12-16: any account_type outside CASH_IN_TYPES/CASH_OUT_TYPES is
    now reported (log.warning + e-mail, see shared/flow_types.py) rather than
    only logged. Live re-check (full history): 2199026 "Withdrawals" (13 rows,
    all negative) and 2199027 enforced-buyback principal (23 rows, all
    positive) HAVE now been observed, confirming the sign assumptions above;
    still only these 7 categories exist.
      PAGINATION GOTCHA (found live 2026-09-08): the trailing `{page}`
      path segment does NOT paginate safely past page 0 - requesting page
      1 returns a PDF blob (`%PDF-1.4...`) instead of a JSON "empty next
      page", crashing a naive fetch/JSON-parse. Since this account is
      small (a handful of dozens of rows per category over its whole
      lifetime, confirmed live), page 0 only is requested; a category
      reaching a possible page-size limit makes the date range get split
      into smaller ranges instead - see
      `fetch_all_statement_transactions()`'s own docstring.
      IMPORTANT GOTCHA (same class of bug as Afranga's/Debitum's own
      documented lesson): the same `transaction_id` is reused across
      MULTIPLE distinct rows for one real underlying event (e.g. a single
      loan repayment splits into a "Principal collected" row AND an
      "Interest collected" row sharing one `transaction_id`) - the
      incremental cache below dedupes on (account_type, transaction_id,
      date, amount), never `transaction_id` alone.

Since-inception XIRR/Cash drag block (mirrors nectaro_diversification.py's
design almost exactly, including using the SAME shared
`shared.weighted_average.compute_time_weighted_average()` helper for
"solde moyen pondéré investi"/"non investi"): also supports a
REPORT_DATE-backfilled past month - the account value at that date is the
live balances minus every cash/invested movement after it (see run()).

Added 2026-09-09: switched the XIRR Bonus/Cash drag/Intérêts shares from
isolated counterfactuals (cancel ONE factor, XIRR_real - XIRR_without that
factor) to a proper Shapley-value decomposition (see
shared/xirr_shapley.py's module docstring) - the old method left an
unexplained gap between XIRR and the sum of its "explaining" shares
because XIRR is non-linear in its cashflows (interaction effects between
factors were silently dropped). Shapley shares are additive by
construction: XIRR Bonus + XIRR Cash drag + XIRR Intérêts now sums back to
XIRR real - XIRR with every factor neutralized (checked at runtime, warns
if off by more than 0.0001). Also split the old single "XIRR Taxes/Frais"
share into "XIRR Taxes" and "XIRR Frais" - Income Marketplace has NEITHER
a withholding-tax category NOR a distinct platform-fee category anywhere
in its account-statement API, so BOTH are hardcoded to 0.0, not computed
via Shapley (neither is part of the game).

Required environment variables:
    INCOME_MARKETPLACE_EMAIL, INCOME_MARKETPLACE_PASSWORD -> login
                                       credentials.
    INCOME_MARKETPLACE_TOTP_SECRET   -> base32 TOTP secret (2FA is always
                                       enabled on the observed test
                                       account).
    GOOGLE_SHEET_ID, GOOGLE_CREDENTIALS -> used to write this month's
                                       totals to the Google Sheet, same
                                       convention as every other
                                       *_diversification.py.
"""

import html
import logging
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import pyotp
import requests
from dotenv import load_dotenv
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

load_dotenv()

from shared.browser_stealth import apply_stealth, get_context_options, get_launch_options
from shared.google_sheet import (
    fill_current_month_amounts,
    fill_current_month_bonus_breakdown,
    fill_geographic_repartition_amounts,
    fill_geographic_repartition_uninvested_amount,
    fill_remaining_duration_amounts,
    default_after_late_days,
    french_country_name,
)
from shared.rate_sheet import fill_rate_amounts
from shared.flow_types import report_unknown_flow_types
from shared.remaining_duration import (
    BUYBACK_GRACE_DAYS,
    RateWeights,
    base_term_between,
    overdue_months_and_days,
    remaining_months_and_days,
)
from shared.report_date import get_report_date, is_current_month
from shared.retry import retry_call
from shared.state import load_state, save_state
from shared.weighted_average import INVESTED_BALANCE_LABEL, NON_INVESTED_BALANCE_LABEL, compute_time_weighted_average
from shared.monthly_yield_waterfall import compute_monthly_yield_shares
from shared.xirr import compute_xirr
from shared.xirr_waterfall import compute_waterfall_xirr_shares

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("income_marketplace_diversification")

LOGIN_PAGE_URL = "https://getincome.com/login"
API_BASE = "https://api.getincome.com/api"
INVESTOR_DETAILS_URL = f"{API_BASE}/investor-details"
ACCOUNT_STATEMENT_URL_TEMPLATE = API_BASE + "/account-statement/{start}/{end}/{page}"
INVESTMENTS_URL = API_BASE + "/investments/"
INVESTMENTS_DEFAULT_PAGE_SIZE = 1000
# A statement category returning this many rows may be cut by a page-size limit - see fetch_all_statement_transactions().
STATEMENT_ROW_COUNT_SPLIT_THRESHOLD = 200

INCOME_MARKETPLACE_EMAIL = os.environ.get("INCOME_MARKETPLACE_EMAIL")
INCOME_MARKETPLACE_PASSWORD = os.environ.get("INCOME_MARKETPLACE_PASSWORD")
INCOME_MARKETPLACE_TOTP_SECRET = os.environ.get("INCOME_MARKETPLACE_TOTP_SECRET")

# Account-type classification (numeric ids, stable/currency-scoped -
# verified live, see module docstring). Never silently guess an unknown
# id - _cash_delta_for_type()/_invested_delta_for_type() log a warning and
# treat it as neutral (0) instead.
CASH_IN_TYPES = {"2199021", "2199022", "2199023", "2199024", "2199027"}  # Deposits/Principal/Interest/Bonus/enforced-buyback-principal
CASH_OUT_TYPES = {"2199025", "2199026"}  # Investments made/Withdrawals (Amount already negative)
INVESTED_INCREASE_TYPES = {"2199025"}  # Investments made
INVESTED_DECREASE_TYPES = {"2199022", "2199027"}  # Principal collected (incl. enforced buyback)
DEPOSIT_TYPE = "2199021"
WITHDRAWAL_TYPE = "2199026"
INTEREST_TYPE = "2199023"
BONUS_TYPE = "2199024"

XIRR_HISTORY_START_DATE = date(2000, 1, 1)
# Rows can show up in the statement days after their own Date (e.g. a withdrawal dated 09-29 only visible on 10-02), so re-fetch this many days before the cache frontier.
XIRR_CACHE_OVERLAP_DAYS = 30
XIRR_CASHFLOWS_STATE_FILE = Path(__file__).parent / "income_marketplace_xirr_cashflows_state.json"
XIRR_CASHFLOWS_STATE_DEFAULT = {"transactions": [], "last_fetched_date": None}
STORAGE_STATE_FILE = Path(__file__).parent / "income_marketplace_diversification_storage_state.json"
LOGIN_SUBMIT_MAX_ATTEMPTS = 3
LOGIN_RESPONSE_TIMEOUT_MS = 60000
LOGIN_RETRY_DELAY_SECONDS = 10
FETCH_MAX_ATTEMPTS = 4
FETCH_RETRY_BASE_DELAY_SECONDS = 3


def _goto_login_page(page) -> None:
    """Open the login page without requiring a fully idle network: the site
    keeps background requests going, so `wait_until="networkidle"` regularly
    timed out on CI. Wait for DOM ready, then give the network a short,
    best-effort chance to settle."""
    page.goto(LOGIN_PAGE_URL, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except PlaywrightTimeoutError:
        log.info("Login page network not idle after 15s, continuing anyway.")


def _reuse_persisted_session(page) -> str | None:
    """Try to reuse a previously persisted session (an accessToken restored
    into localStorage via Playwright's storage_state, see
    STORAGE_STATE_FILE) instead of logging in again - assumes the page has
    already navigated to Income Marketplace's own origin. Returns the
    still-valid accessToken, or None if there's no persisted token or it no
    longer works (the ~24h JWT expired)."""
    token = page.evaluate("() => localStorage.getItem('accessToken')")
    if not token:
        return None
    try:
        status = page.evaluate(
            """
            async ({url, token}) => {
                const r = await fetch(url, {
                    headers: {'Accept': 'application/json', 'Authorization': 'Bearer ' + token}
                });
                return r.status;
            }
            """,
            {"url": INVESTOR_DETAILS_URL, "token": token},
        )
    except Exception:
        return None
    return token if status == 200 else None


def _submit_credentials(page):
    """Fill + submit the login form and return the auth0-login response.
    On a CI runner the POST sometimes never gets any response within the
    timeout (slow/throttled first hit), so reload the login page and retry
    a couple of times, logging failed requests / page text for diagnosis."""
    failed_requests: list[str] = []
    page.on("requestfailed", lambda r: failed_requests.append(f"{r.method} {r.url} -> {r.failure}"))
    last_exc: PlaywrightTimeoutError | None = None
    for attempt in range(1, LOGIN_SUBMIT_MAX_ATTEMPTS + 1):
        log.info("Submitting credentials (attempt %d/%d)...", attempt, LOGIN_SUBMIT_MAX_ATTEMPTS)
        page.fill("#input-username", INCOME_MARKETPLACE_EMAIL)
        page.fill("#input-password", INCOME_MARKETPLACE_PASSWORD)
        try:
            with page.expect_response(lambda r: r.url.endswith("/api/auth0-login"), timeout=LOGIN_RESPONSE_TIMEOUT_MS) as resp_info:
                page.click("button[type='submit']")
            return resp_info.value
        except PlaywrightTimeoutError as exc:
            last_exc = exc
            try:
                page_text = " ".join(page.inner_text("body").split())[:300]
            except Exception:
                page_text = "<unavailable>"
            log.warning(
                "No auth0-login response within %ds (attempt %d/%d). Failed requests: %s. Page text: %s",
                LOGIN_RESPONSE_TIMEOUT_MS // 1000, attempt, LOGIN_SUBMIT_MAX_ATTEMPTS, failed_requests[-5:], page_text,
            )
            if attempt < LOGIN_SUBMIT_MAX_ATTEMPTS:
                time.sleep(LOGIN_RETRY_DELAY_SECONDS * attempt)
                _goto_login_page(page)
    raise last_exc


def login(page) -> str:
    """Log in to Income Marketplace using INCOME_MARKETPLACE_EMAIL/PASSWORD
    + INCOME_MARKETPLACE_TOTP_SECRET (2FA is always enabled on the
    observed test account). Returns the real access token (a JWT) from
    localStorage, to use as `Authorization: Bearer <token>` on every
    subsequent `page.evaluate(fetch(...))` call.

    Reuses a persisted session first (see STORAGE_STATE_FILE/
    `_reuse_persisted_session()`) - a fresh login every run (incl. a real
    TOTP submission) is what triggered Income Marketplace's own anti-abuse
    2FA rejection during a rapid month-range backfill (see repo memory,
    2026-09-11), so this skips logging in again as long as the last saved
    accessToken is still valid."""
    _goto_login_page(page)

    reused_token = _reuse_persisted_session(page)
    if reused_token:
        log.info("Reused a previous session (persisted accessToken still valid) - skipping login.")
        return reused_token

    if not INCOME_MARKETPLACE_EMAIL or not INCOME_MARKETPLACE_PASSWORD:
        raise RuntimeError("INCOME_MARKETPLACE_EMAIL and INCOME_MARKETPLACE_PASSWORD environment variables are required.")

    resp = _submit_credentials(page)
    login_data = resp.json()

    if not login_data.get("mfa_required"):
        # Not observed live (2FA always enabled on the test account), kept
        # as a defensive fallback in case it's ever disabled.
        token = page.evaluate("() => localStorage.getItem('accessToken')")
        if token:
            log.info("Logged in successfully (no 2FA prompt).")
            return token
        raise RuntimeError(f"Income Marketplace login did not ask for 2FA but no accessToken was found: {login_data}")

    mfa_token = login_data.get("mfa_token")
    if not mfa_token:
        raise RuntimeError(f"Income Marketplace login said 2FA is required but returned no mfa_token: {login_data}")

    if not INCOME_MARKETPLACE_TOTP_SECRET:
        raise RuntimeError(
            "Income Marketplace is asking for a 2FA code but INCOME_MARKETPLACE_TOTP_SECRET is not set. "
            "Set it to the base32 secret used to configure the authenticator app."
        )

    # Diagnostic only (no secret/code values logged): compare the server's
    # Date response header to our local clock - same precaution as every
    # other TOTP-gated platform in this repo.
    server_date_header = resp.headers.get("date")
    if server_date_header:
        try:
            server_time = parsedate_to_datetime(server_date_header)
            skew = (datetime.now(timezone.utc) - server_time).total_seconds()
            log.info("Clock check: local vs. Income Marketplace server Date header skew = %.1fs", skew)
        except Exception:
            pass

    page.wait_for_selector("input[placeholder='123456']", timeout=15000)

    totp = pyotp.TOTP(INCOME_MARKETPLACE_TOTP_SECRET)
    now = time.time()
    # Same-window retries are a no-op (calling totp.now() twice within a
    # second returns the identical code) - try 3 DISTINCT candidate codes
    # (current/previous/next 30s window) instead, same resilience pattern
    # as every other TOTP-gated platform in this repo.
    candidates = [totp.at(now), totp.at(now - 30), totp.at(now + 30)]
    for attempt, code in enumerate(candidates, start=1):
        log.info("2FA prompt detected, submitting TOTP candidate %d/%d...", attempt, len(candidates))
        page.fill("input[placeholder='123456']", "")
        page.fill("input[placeholder='123456']", code)
        try:
            with page.expect_response(lambda r: r.url.endswith("/api/auth0-login-mfa"), timeout=15000):
                page.click("button:has-text('Verify')")
        except PlaywrightTimeoutError:
            log.warning("No auth0-login-mfa response observed for candidate %d - retrying.", attempt)
            continue
        time.sleep(1.5)
        token = page.evaluate("() => localStorage.getItem('accessToken')")
        if token:
            log.info("Logged in successfully after 2FA.")
            return token

    raise RuntimeError("Income Marketplace rejected the TOTP code (all 3 candidates).")


def _fetch_json(page, url: str, token: str) -> dict:
    """Fetch `url` from inside the already-authenticated page's own JS
    context (never a plain `requests` call - see module docstring for why
    this stays Playwright-based) with the given Bearer token."""
    # A browser-level "TypeError: Failed to fetch" is a transient network
    # failure (no HTTP response at all, e.g. connection reset on a CI runner),
    # so retry it with a short backoff before giving up.
    result = None
    for attempt in range(1, FETCH_MAX_ATTEMPTS + 1):
        try:
            result = page.evaluate(
                """
                async ({url, token}) => {
                    const r = await fetch(url, {
                        headers: {'Accept': 'application/json', 'Authorization': 'Bearer ' + token}
                    });
                    const body = await r.json();
                    return {status: r.status, body: body};
                }
                """,
                {"url": url, "token": token},
            )
            break
        except PlaywrightError as exc:
            if "Failed to fetch" not in str(exc) or attempt == FETCH_MAX_ATTEMPTS:
                raise
            delay = FETCH_RETRY_BASE_DELAY_SECONDS * attempt
            log.warning("GET %s failed with a network error (attempt %d/%d) - retrying in %ds.", url, attempt, FETCH_MAX_ATTEMPTS, delay)
            time.sleep(delay)
    if result["status"] != 200:
        raise RuntimeError(f"GET {url} returned HTTP {result['status']}: {result['body']}")
    return result["body"]


def fetch_investor_details(page, token: str) -> dict:
    """Fetch the LIVE account overview: `cash_balance` (uninvested wallet,
    "non investi"), `invested_total` (current outstanding, "total" on the
    platform's own Crowdlending row), and `companies` (per-lending-company
    current outstanding amounts, for "Répartition géographique")."""
    data = _fetch_json(page, INVESTOR_DETAILS_URL, token)
    funds = data.get("funds", {})
    cash_balance = funds.get("available", 0.0)
    invested_total = funds.get("invested", 0.0)

    division = data.get("charts", {}).get("division", {})
    companies = [
        {"name": c["loan_originator"], "amount": c.get("total_sum", 0.0)}
        for c in division.get("by_loan_originator", [])
    ]
    companies.sort(key=lambda c: c["amount"], reverse=True)

    log.info("Investor details: cash_balance=%.2f EUR, invested_total=%.2f EUR, %d compan(y/ies).", cash_balance, invested_total, len(companies))
    return {"cash_balance": cash_balance, "invested_total": invested_total, "companies": companies}


def _base_term(item: dict) -> tuple | None:
    """Original term of a loan as (months, days): `loan_term_period` (a number of months, verified live 2026-10-26:
    it always equals `loan_issued_date` -> `loan_due_date`, e.g. 3, 9, 10, 12, 18, 24), else derived from
    `loan_issued_date` and `loan_due_date`. None if neither is usable."""
    try:
        months = int(item.get("loan_term_period"))
    except (TypeError, ValueError):
        months = 0
    if months > 0:
        return (months, 0)
    try:
        return base_term_between(
            date.fromisoformat(str(item.get("loan_issued_date"))[:10]), date.fromisoformat(str(item.get("loan_due_date"))[:10])
        )
    except ValueError:
        return None


def fetch_investments(page, token: str) -> list:
    """Every investment of the "My investments" page (GET /api/investments/
    ?page_size=1000, `{"items": [...], "total": N}`, verified live
    2026-10-16). The `page` query parameter is ignored by the API (page=1 and
    page=2 return the same 20 rows), so everything is fetched in a single
    page: if fewer than `total` rows come back, it is requested again with
    page_size=total, and a `RuntimeError` is raised if rows are still missing.
    Returns [{"originator", "outstanding", "maturity", "status",
    "overdue_since", "rate", "base_term"}] where `rate` is the investor's interest rate in
    percent (`loan_investor_interest_rate`, e.g. "15.00000" -> 15.0, verified
    live 2026-10-26), None if missing; `maturity` is the loan's `loan_due_date` (the
    platform itself shows the remaining term as that date minus today), or
    None if missing/unparseable; `status` is the raw `loan_status` and
    `overdue_since` the loan's `overdue_base_date` (None if missing).
    Verified live 2026-10-16: `loan_status` is "Current" or a lateness
    bucket "1-15d"/"16-30d"/"31-60d", and `overdue_base_date` is the next
    scheduled payment date for current loans but the missed payment date for
    late ones (days since it always fall in the loan's bucket). The platform's
    i18n also defines "60+d"/"buybackInitiated" ("Buyback initiated": more
    than 60 days late, buyback obligation triggered; observed live 2026-10-31),
    "forcedBuyback" and "paidBack" - never observed on the account, so only
    inferred. `buyback_guarantee` is `loan_buyback_guarantee == 1`. `buyback_date` is the loan's early-buyback date
    (`loan_buyback_date`, only for a guaranteed loan, None otherwise or if unparseable). `base_term` is the loan's original term
    (see _base_term), None if unknown."""
    data = _fetch_json(page, f"{INVESTMENTS_URL}?page_size={INVESTMENTS_DEFAULT_PAGE_SIZE}", token)
    items = data.get("items") or []
    total = data.get("total", len(items))
    if len(items) < total:
        # More investments than the default page size: ask for exactly `total` rows.
        log.info("Only %d of %s investments returned - retrying with page_size=%s.", len(items), total, total)
        data = _fetch_json(page, f"{INVESTMENTS_URL}?page_size={total}", token)
        items = data.get("items") or []
    if len(items) < total:
        raise RuntimeError(f"Only {len(items)} of {total} investments returned - remaining-duration amounts would be incomplete.")
    investments = []
    for item in items:
        try:
            maturity = date.fromisoformat(str(item.get("loan_due_date"))[:10])
        except ValueError:
            maturity = None
        try:
            overdue_since = date.fromisoformat(str(item.get("overdue_base_date"))[:10])
        except ValueError:
            overdue_since = None
        try:
            rate = float(item.get("loan_investor_interest_rate"))
        except (TypeError, ValueError):
            rate = None
        try:
            buyback_date = date.fromisoformat(str(item.get("loan_buyback_date"))[:10]) if item.get("loan_buyback_guarantee") == 1 else None
        except ValueError:
            buyback_date = None
        investments.append(
            {
                "rate": rate,
                "base_term": _base_term(item),
                "originator": (item.get("loan_originator_name") or "Unknown").strip(),
                "outstanding": float(item.get("investment_outstanding_principal") or 0.0),
                "maturity": maturity,
                "buyback_date": buyback_date,
                "status": str(item.get("loan_status") or "").strip(),
                "overdue_since": overdue_since,
                "buyback_guarantee": item.get("loan_buyback_guarantee") == 1,
            }
        )
    return investments


LOAN_ORIGINATOR_PAGE_URL = "https://getincome.com/loan-originators/{slug}/"
ORIGINATOR_COUNTRY_RE = re.compile(r"Country\s*</span>\s*<span[^>]*>\s*([^<]+?)\s*</span>", re.IGNORECASE)
def fetch_originator_country(name: str) -> str | None:
    """French country name of a loan originator, read from its public page on getincome.com
    (/loan-originators/<slug>/, "Country" line, verified live 2026-12-01 on Virtus Lending -> Kosovo).
    None if the page, the country or its translation is not found."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")
    if not slug:
        return None
    try:
        response = requests.get(
            LOAN_ORIGINATOR_PAGE_URL.format(slug=slug), headers={"User-Agent": "Mozilla/5.0"}, timeout=20,
        )
    except requests.RequestException as exc:
        log.warning("Country of '%s' not read (%s).", name, exc)
        return None
    match = ORIGINATOR_COUNTRY_RE.search(response.text) if response.status_code == 200 else None
    if not match:
        log.warning("Country of '%s' not found on %s (HTTP %s).", name, response.url, response.status_code)
        return None
    english = html.unescape(match.group(1)).strip()
    country = french_country_name(english)
    if not country:
        log.warning("Unknown country '%s' for '%s': add it to google_sheet.ENGLISH_COUNTRY_TO_ISO2.", english, name)
    return country


def add_originator_countries(companies: list) -> list:
    """`companies` ([{"name", "amount"}]) with the originator's "country" when it can be detected, so that
    fill_geographic_repartition_amounts() fills the matching country column of "Répartition géographique"."""
    result = []
    for company in companies:
        country = fetch_originator_country(company["name"]) if company["amount"] > 0 else None
        result.append({**company, "country": country} if country else company)
    return result


def companies_from_investments(investments: list) -> list:
    """Per-originator outstanding totals [{"name", "amount"}] summed from the investments, i.e. the same
    figures as the 'durée'/'taux' sheets (the investor-details chart can lag behind them)."""
    totals = {}
    for inv in investments:
        if inv["outstanding"] > 0:
            totals[inv["originator"]] = totals.get(inv["originator"], 0.0) + inv["outstanding"]
    return sorted(({"name": n, "amount": round(a, 2)} for n, a in totals.items()), key=lambda c: c["amount"], reverse=True)


# Lateness bucket -> minimum days late, only used when overdue_base_date is unusable.
LATE_BUCKET_MIN_DAYS = {"1-15d": 1, "16-30d": 16, "31-60d": 31}
# More than 60 days late. "Buyback initiated" was observed live 2026-10-31 (loan_is_active 0, nothing received yet,
# loan_buyback_guarantee 1): the originator owes the buyback, so it is only a loss ("default") if the loan has no buyback guarantee.
DEFAULT_STATUSES = {"60+d", "buyback initiated", "buybackinitiated"}
# Explicit buyback status of the API: the "durée" tab needs no buyback delay for this platform (see google_sheet.API_BUYBACK_PLATFORMS).
BUYBACK_STATUSES = {"buyback initiated", "buybackinitiated"}
NON_LATE_STATUSES = {"", "current", "paid back", "paidback", "forced buyback", "forcedbuyback"}
# A guaranteed loan still "Buyback initiated" after shared.remaining_duration.DEFAULT_AFTER_LATE_DAYS of lateness is
# counted as a default (buyback not honored); the platform exposes no "buyback failed" status.


def _overdue_term(inv: dict, today: date):
    """Late/default duration key of an investment (see shared.remaining_duration.
    overdue_months_and_days), or None if it isn't late. Measured from the missed
    payment date (`overdue_since`); if that isn't in the past, from today minus
    the minimum days of the loan's lateness bucket. A status the platform
    doesn't document here is counted as a default (and logged) rather than
    silently as a healthy loan."""
    status = inv.get("status", "").lower()
    if status in NON_LATE_STATUSES:
        return None
    beyond_60_days = status in DEFAULT_STATUSES
    if status not in LATE_BUCKET_MIN_DAYS and not beyond_60_days:
        log.warning("Unknown Income Marketplace loan status %r (%s, %.2f EUR) - counted as a default.", inv.get("status"), inv.get("originator"), inv.get("outstanding", 0.0))
        beyond_60_days, is_default = True, True
    else:
        is_default = beyond_60_days and not inv.get("buyback_guarantee", False)
    overdue_since = inv.get("overdue_since")
    if beyond_60_days and not is_default:
        late_days = (today - overdue_since).days if overdue_since else 61
        log.warning("%s (%.2f EUR): %s, %d days late - buyback guaranteed but not paid yet.", inv.get("originator"), inv.get("outstanding", 0.0), inv.get("status"), late_days)
        if late_days > default_after_late_days("Income Marketplace", inv.get("originator")):
            log.warning("Buyback still unpaid after %d days of grace - counted as a default.", BUYBACK_GRACE_DAYS)
            is_default = True
    min_days = 61 if beyond_60_days else LATE_BUCKET_MIN_DAYS.get(status)
    term = (
        overdue_months_and_days(today, overdue_since or today, default=is_default)
        or overdue_months_and_days(today, today - timedelta(days=min_days), default=is_default)
    )
    if term is not None and len(term) == 2 and not is_default and status in BUYBACK_STATUSES:
        term = (-term[0], -term[1], "buyback")
    if status in BUYBACK_STATUSES:
        log.info(
            "[Income Marketplace] prêt %s en %r : overdue_since=%s (%s), défaut=%s, terme retenu=%s, encours=%.2f.",
            inv.get("originator"), inv.get("status"), overdue_since, "absente -> repli 61 j" if not overdue_since else f"{(today - overdue_since).days} j de retard",
            is_default, term, inv.get("outstanding", 0.0),
        )
    return term


def aggregate_remaining_durations(
    investments: list, today: date, rates: RateWeights | None = None, buyback_terms: dict | None = None,
) -> dict:
    """Group investments by loan originator (same key as the geographic
    repartition), then by remaining term as of `today` (months, days):
    {originator: {(months, days): outstanding}}. Late loans (status "1-15d"/
    "16-30d"/"31-60d", verified live) use the negated lateness since the missed
    payment date; "Buyback initiated" (60+ days, verified live 2026-10-31) ones
    get the "buyback" key variant while the loan has a buyback guarantee, otherwise a "default"
    marker (see _overdue_term). Fully repaid investments are ignored;
    non-late ones without a maturity date are skipped (with a warning).
    `buyback_terms` (filled in place when given): {originator: {term: {(months, days) to the early-buyback date:
    outstanding}}} for every loan that has a buyback date, late or not; negative once the date is past."""
    result = {}
    for inv in investments:
        if inv["outstanding"] <= 0:
            continue
        term = _overdue_term(inv, today)
        if term is None and inv["maturity"] is None:
            log.warning("No maturity date for an investment of %s (%.2f EUR) - skipped.", inv["originator"], inv["outstanding"])
            continue
        if term is None:
            term = remaining_months_and_days(today, inv["maturity"])
        durations = result.setdefault(inv["originator"], {})
        durations[term] = durations.get(term, 0.0) + inv["outstanding"]
        buyback_date = inv.get("buyback_date")
        if buyback_terms is not None and buyback_date is not None:
            by_buyback = buyback_terms.setdefault(inv["originator"], {}).setdefault(term, {})
            buyback_term = remaining_months_and_days(today, buyback_date)
            by_buyback[buyback_term] = by_buyback.get(buyback_term, 0.0) + inv["outstanding"]
        if rates is not None:
            if inv.get("base_term") is None:
                log.warning("No base term found for an investment of %s (%.2f EUR) - excluded from the 'taux' sheet.", inv["originator"], inv["outstanding"])
            rates.add(inv["originator"], term, inv["outstanding"], inv.get("rate"), base_term=inv.get("base_term"))
    return result


def fetch_account_statement(page, token: str, start_date: date, end_date: date, page_num: int = 0) -> dict:
    url = ACCOUNT_STATEMENT_URL_TEMPLATE.format(
        start=start_date.strftime("%Y-%m-%d"), end=end_date.strftime("%Y-%m-%d"), page=page_num
    )
    return _fetch_json(page, url, token)


def fetch_all_statement_transactions(page, token: str, start_date: date, end_date: date) -> list:
    """Fetch every statement transaction in [start_date, end_date]
    (inclusive), flattened across every account_type category (there's no
    "type" filter to worry about on this endpoint - it always returns
    every category, see module docstring).

    IMPORTANT: unlike every other paginated *_diversification.py endpoint
    in this repo, this one does NOT paginate safely - requesting page 1 (or
    higher) returns a PDF blob instead of JSON (verified live 2026-09-08,
    `Page.evaluate: SyntaxError: ... is not valid JSON` - the response body
    starts with the PDF magic bytes "%PDF-1.4", not an empty/next JSON
    page). So only page 0 is ever requested, and the date range is what gets
    "paginated" instead: if any category of a response reaches
    STATEMENT_ROW_COUNT_SPLIT_THRESHOLD rows (a possible page-size limit),
    the range is split in two halves (disjoint, both inclusive) that are
    fetched separately, recursively, down to a single day (a single day
    still at the threshold raises rather than silently truncating)."""
    body = fetch_account_statement(page, token, start_date, end_date, page_num=0)
    groups = body.get("statement", [])
    if any(len(group.get("turnover", [])) >= STATEMENT_ROW_COUNT_SPLIT_THRESHOLD for group in groups):
        if start_date >= end_date:
            raise RuntimeError(
                f"Account statement for {start_date} still returns {STATEMENT_ROW_COUNT_SPLIT_THRESHOLD}+ rows in a "
                "category on a single day - it may be truncated by a page-size limit that can't be paged past."
            )
        middle = start_date + (end_date - start_date) // 2
        log.info("Account statement (%s to %s) hit the row threshold - splitting at %s.", start_date, end_date, middle)
        return (
            fetch_all_statement_transactions(page, token, start_date, middle)
            + fetch_all_statement_transactions(page, token, middle + timedelta(days=1), end_date)
        )
    all_transactions = []
    for group in groups:
        account_type = group.get("account_type")
        account_type_name = group.get("account_type_name")
        rows = group.get("turnover", [])
        for row in rows:
            all_transactions.append({
                "account_type": account_type,
                "account_type_name": account_type_name,
                "date": row.get("Date"),
                "amount": row.get("Amount", 0.0),
                "transaction_id": row.get("transaction_id"),
            })
    log.info("Account statement (%s to %s): %d row(s) fetched.", start_date, end_date, len(all_transactions))
    return all_transactions


def get_cached_statement_transactions(page, token: str, end_date: date) -> list:
    """Incremental fetch of every statement transaction ever seen, cached
    in XIRR_CASHFLOWS_STATE_FILE. Deduped on (account_type, transaction_id,
    date, amount) - NOT transaction_id alone, since the same transaction_id
    is reused across distinct rows in different categories for one real
    underlying event (see module docstring)."""
    state = load_state(XIRR_CASHFLOWS_STATE_FILE, XIRR_CASHFLOWS_STATE_DEFAULT)
    cached = {
        f"{t['account_type']}|{t['transaction_id']}|{t['date']}|{t['amount']}": t
        for t in state["transactions"]
    }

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
        # then a backfill run asked for an earlier REPORT_DATE) - the API
        # rejects a start>end range with a non-JSON "End date must be..."
        # error body, which crashes page.evaluate's JSON parse, so skip
        # the fetch entirely and just filter the existing cache instead.
        log.info(
            "Cache already covers up to %s (requested end date %s) - skipping fetch, using cached data only.",
            fetch_start, end_date,
        )
        return list(cached.values())

    log.info("Fetching statement transactions from %s to %s (incremental cache)...", fetch_start, end_date)
    new_rows = fetch_all_statement_transactions(page, token, fetch_start, end_date)
    for row in new_rows:
        key = f"{row['account_type']}|{row['transaction_id']}|{row['date']}|{row['amount']}"
        cached[key] = row

    state["transactions"] = list(cached.values())
    state["last_fetched_date"] = max(end_date, last_fetched_date or end_date).strftime("%Y-%m-%d")
    save_state(XIRR_CASHFLOWS_STATE_FILE, state)

    log.info("%d cached statement transaction(s) in total.", len(cached))
    return list(cached.values())


def _parse_transaction_date(raw: str) -> date:
    return datetime.strptime(raw, "%Y-%m-%d").date()


def _cash_delta_for_type(account_type: str, amount: float) -> float:
    """Signed delta to the uninvested cash wallet - every observed
    category's raw `Amount` is ALREADY correctly signed for this purpose
    (Deposits/Principal/Interest/Bonus positive, Investments made
    negative) - see module docstring for the "Withdrawals never observed,
    assumed negative" caveat."""
    if account_type in CASH_IN_TYPES or account_type in CASH_OUT_TYPES:
        return amount
    report_unknown_flow_types(
        "Income Marketplace",
        {str(account_type): f"account_type, {amount:.2f} EUR - compté comme delta de cash nul, hors XIRR/rendement"},
    )
    return 0.0


def _invested_delta_for_type(account_type: str, amount: float) -> float:
    """Signed delta to the INVESTED (outstanding) balance - "Investments
    made" (amount already negative) increases it, "Principal collected"
    (incl. enforced buyback) decreases it. Every other category is a
    neutral cash-only reallocation (interest/bonus/deposits/withdrawals)."""
    if account_type in INVESTED_INCREASE_TYPES:
        return -amount
    if account_type in INVESTED_DECREASE_TYPES:
        return -amount
    return 0.0


def run() -> None:
    if not INCOME_MARKETPLACE_EMAIL or not INCOME_MARKETPLACE_PASSWORD:
        log.error("INCOME_MARKETPLACE_EMAIL and INCOME_MARKETPLACE_PASSWORD environment variables are required.")
        sys.exit(1)

    # Needs the live balances as final cashflow; for a backfilled month they are backed out to the report date.
    current_month = is_current_month()

    log.info("Starting Income Marketplace diversification run.")

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, **get_launch_options())
            storage_state = str(STORAGE_STATE_FILE) if STORAGE_STATE_FILE.exists() else None
            context = browser.new_context(storage_state=storage_state, **get_context_options(browser))
            apply_stealth(context)
            page = context.new_page()
            token = login(page)
            context.storage_state(path=str(STORAGE_STATE_FILE))
            overview = fetch_investor_details(page, token)

            today_date = get_report_date()

            remaining_durations = None
            investments_companies = None
            duration_rates = RateWeights()
            buyback_terms = {}
            if current_month:
                # Own try/except: the "durée" tab is a secondary view, its failure must not fail the whole run.
                try:
                    investments = fetch_investments(page, token)
                    investments_companies = companies_from_investments(investments)
                    remaining_durations = aggregate_remaining_durations(investments, today_date, duration_rates, buyback_terms)
                    durations_total = sum(a for terms in remaining_durations.values() for a in terms.values())
                    if abs(durations_total - overview["invested_total"]) > 0.01:
                        log.warning(
                            "Remaining-duration total %.2f EUR differs from the invested total %.2f EUR.",
                            durations_total, overview["invested_total"],
                        )
                except Exception:
                    log.exception("Failed to fetch the investments' maturity dates for the 'durée' sheet.")

            amounts = {
                "total": overview["invested_total"] + overview["cash_balance"],
                "gross_interest_received": 0.0,
                "net_interest_received": 0.0,
                "withholding_tax": 0.0,
                "bonus_cashback_contest": 0.0,
            }

            try:
                month_start_date = today_date.replace(day=1)
                this_month_transactions = retry_call(
                    lambda: fetch_all_statement_transactions(page, token, month_start_date, today_date),
                    "this month's statement transactions",
                )
                gross_interest = sum(t["amount"] for t in this_month_transactions if t["account_type"] == INTEREST_TYPE)
                bonus = sum(t["amount"] for t in this_month_transactions if t["account_type"] == BONUS_TYPE)
                amounts["gross_interest_received"] = gross_interest
                amounts["net_interest_received"] = gross_interest
                amounts["bonus_cashback_contest"] = bonus
                log.info(
                    "This month's statement totals: gross_interest=%.2f EUR, bonus=%.2f EUR.",
                    gross_interest, bonus,
                )
            except Exception:
                log.exception("Failed to fetch this month's statement totals - aborting rather than writing 0 to the Sheet.")
                sys.exit(1)

            # Since-inception XIRR/Cash drag block - see module docstring.
            xirr_value = None
            cash_drag_brut_value = None
            cash_drag_net_value = None
            bonus_xirr_contribution = None
            cash_drag_xirr_contribution = None
            taxes_xirr_contribution = 0.0  # no withholding-tax category exists at all, see docstring
            frais_xirr_contribution = 0.0  # no distinct fee category exists either, same reasoning
            interest_xirr_contribution = None
            rendement_brut_value = None
            monthly_yield_shares: dict = {}
            avg_invested_balance = None
            avg_non_invested_balance = None

            # Fetched through the real today so a backfill can back out later events.
            real_today = date.today()
            all_transactions = None
            try:
                all_transactions = get_cached_statement_transactions(page, token, max(today_date, real_today))
            except Exception:
                log.exception("Failed to fetch the since-inception statement history - XIRR/Cash drag will not be updated.")

            if all_transactions is not None:
                cash_events = []
                invested_events = []
                for t in all_transactions:
                    try:
                        t_date = _parse_transaction_date(t["date"])
                    except (KeyError, ValueError, TypeError):
                        log.warning("Skipping a statement transaction with an unparseable date: %r", t)
                        continue
                    cash_events.append((t_date, _cash_delta_for_type(t["account_type"], t["amount"])))
                    invested_events.append((t_date, _invested_delta_for_type(t["account_type"], t["amount"])))

                if current_month:
                    reconstructed_cash = sum(v for _, v in cash_events)
                    if abs(reconstructed_cash - overview["cash_balance"]) > 0.05:
                        log.warning(
                            "Reconstructed wallet balance (%.2f EUR) != live cash balance (%.2f EUR) - "
                            "statement history is likely incomplete, XIRR may be wrong.",
                            reconstructed_cash, overview["cash_balance"],
                        )

                # Anchored on the real LIVE overview["invested_total"]/
                # ["cash_balance"] (only meaningful for the real current
                # month - no historical equivalent exists on Income
                # Marketplace) instead of a pure since-inception
                # reconstruction (opening_balance=0.0) - bounds any
                # transaction misclassification drift to just this month's
                # own events instead of the account's entire history.
                # Falls back to the plain reconstruction for a backfilled
                # month.
                if current_month:
                    period_invested = [(d, v) for d, v in invested_events if month_start_date <= d <= today_date]
                    avg_invested_balance = compute_time_weighted_average(
                        period_invested, month_start_date, today_date,
                        opening_balance=overview["invested_total"] - sum(v for _, v in period_invested),
                    )
                    period_cash = [(d, v) for d, v in cash_events if month_start_date <= d <= today_date]
                    avg_non_invested_balance = compute_time_weighted_average(
                        period_cash, month_start_date, today_date,
                        opening_balance=overview["cash_balance"] - sum(v for _, v in period_cash),
                    )
                else:
                    avg_invested_balance = compute_time_weighted_average(invested_events, month_start_date, today_date)
                    avg_non_invested_balance = compute_time_weighted_average(cash_events, month_start_date, today_date)
                log.info(
                    "Solde moyen pondéré - investi: %.2f EUR, non investi: %.2f EUR (%s to %s).",
                    avg_invested_balance, avg_non_invested_balance, month_start_date, today_date,
                )

                # Cash drag/Rendements % brut's DENOMINATOR uses the
                # PREVIOUS calendar month's average balances, not this
                # month's - added 2026-09-15. Income Marketplace pays
                # interest with a one-month lag (a given month's accrued
                # interest is only credited/visible the FOLLOWING month),
                # so the interest actually received this month was earned
                # by whatever capital was invested during the PRIOR month,
                # not this one. The NUMERATOR (amounts[...] below)
                # deliberately stays on THIS month. Deliberately a
                # SEPARATE pair of averages from avg_invested_balance/
                # avg_non_invested_balance above (which stays THIS month -
                # it feeds the standalone "solde moyen pondéré" Sheet
                # rows, unrelated to this fix). No live-balance anchoring:
                # the live overview totals are only a valid anchor for
                # TODAY, not for the end of the previous month.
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

                    # Monthly gross-yield waterfall ("Rendements % brut"
                    # block, added 2026-09-14) - the non-annualized,
                    # this-period-only sibling of the since-inception XIRR
                    # waterfall below. See
                    # shared/monthly_yield_waterfall.py's module docstring
                    # for why this is a plain division (no IRR-solving
                    # needed). Computed for a backfilled month too, same
                    # as Cash drag above. No withholding-tax or fee
                    # category exists at all (both brut % hardcoded 0.0,
                    # same reasoning as taxes_xirr_contribution/
                    # frais_xirr_contribution above).
                    avg_total_balance_month = avg_invested_prev_month + avg_non_invested_prev_month
                    missed_earnings_month = cash_drag_brut_value * avg_total_balance_month
                    monthly_yield_steps = [
                        ("Intérêts brut %", amounts["gross_interest_received"] + missed_earnings_month),
                        ("Cash drag brut %", -missed_earnings_month),
                        ("Bonus brut %", amounts["bonus_cashback_contest"]),
                        ("Frais brut %", 0.0),
                        ("Taxes brut %", 0.0),
                    ]
                    monthly_yield_shares = compute_monthly_yield_shares(
                        avg_total_balance_month, monthly_yield_steps, log=log, log_context="Income Marketplace",
                    )
                    rendement_brut_value = sum(v for v in monthly_yield_shares.values() if v is not None)
                    log.info(
                        "Monthly gross-yield waterfall shares: Rendements %% brut=%.2f%% %r",
                        rendement_brut_value * 100, {k: round(v * 100, 4) for k, v in monthly_yield_shares.items() if v is not None},
                    )

                transactions_as_of = []
                for t in all_transactions:
                    try:
                        if _parse_transaction_date(t["date"]) <= today_date:
                            transactions_as_of.append(t)
                    except (KeyError, ValueError, TypeError):
                        continue

                if transactions_as_of:
                    deposit_dates = [
                        _parse_transaction_date(t["date"]) for t in transactions_as_of if t["account_type"] == DEPOSIT_TYPE
                    ]
                    if today_date >= real_today:
                        total_invested = overview["invested_total"]
                        cash_value = overview["cash_balance"]
                    else:
                        # Backfill: back out every cash/invested movement after the report date from the live balances.
                        total_invested = overview["invested_total"] - sum(v for d, v in invested_events if d > today_date)
                        cash_value = overview["cash_balance"] - sum(v for d, v in cash_events if d > today_date)
                        log.info(
                            "Backfilled account value as of %s: invested=%.2f EUR, cash=%.2f EUR.",
                            today_date, total_invested, cash_value,
                        )
                    total_account_value = total_invested + cash_value

                    signed_cashflows = []
                    for t in transactions_as_of:
                        if t["account_type"] not in (DEPOSIT_TYPE, WITHDRAWAL_TYPE):
                            continue
                        try:
                            t_date = _parse_transaction_date(t["date"])
                        except (KeyError, ValueError, TypeError):
                            continue
                        # A deposit credits the wallet (+amount) but is a
                        # NEGATIVE cashflow for the investor (money paid in);
                        # a withdrawal debits the wallet (assumed -amount)
                        # but is a POSITIVE cashflow (money paid out) - both
                        # are simply the negation of the wallet-side delta.
                        signed_cashflows.append((t_date, -_cash_delta_for_type(t["account_type"], t["amount"])))
                    signed_cashflows.append((today_date, total_account_value))

                    xirr_value = compute_xirr(signed_cashflows)
                    if xirr_value is None:
                        log.warning("Could not compute XIRR from %d cashflow(s) - XIRR row will not be updated.", len(signed_cashflows))
                    else:
                        log.info(
                            "Computed since-inception XIRR: %.2f%% (current total value %.2f EUR).",
                            xirr_value * 100, total_account_value,
                        )

                        lifetime_bonus_total = sum(t["amount"] for t in transactions_as_of if t["account_type"] == BONUS_TYPE)
                        lifetime_gross_interest = sum(t["amount"] for t in transactions_as_of if t["account_type"] == INTEREST_TYPE)

                        # cash_drag_brut_value is now computed earlier
                        # (unconditionally, backfill-aware) - only the
                        # lifetime waterfall shares still need this
                        # current-month-only XIRR block.
                        if deposit_dates and total_invested > 0:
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

                            # Waterfall decomposition (switched from
                            # Shapley 2026-09-09, see
                            # shared/xirr_waterfall.py's module
                            # docstring for why) - walks a true
                            # 0%-return baseline up to
                            # total_account_value in the fixed order
                            # Intérêts -> Cash drag -> Bonus (Taxes/
                            # Frais are excluded, both hardcoded 0.0,
                            # no distinct data source exists for
                            # either on this platform, see
                            # docstring). No withholding tax here, so
                            # lifetime_gross_interest already is the
                            # net figure.
                            steps = [
                                ("XIRR Intérêts", lifetime_gross_interest + missed_earnings),
                                ("XIRR Cash drag", -missed_earnings),
                                ("XIRR Bonus", lifetime_bonus_total),
                            ]
                            waterfall_shares = compute_waterfall_xirr_shares(
                                signed_cashflows[:-1], today_date, total_account_value, steps,
                                log=log, log_context="Income Marketplace",
                            )
                            bonus_xirr_contribution = waterfall_shares.get("XIRR Bonus")
                            cash_drag_xirr_contribution = waterfall_shares.get("XIRR Cash drag")
                            interest_xirr_contribution = waterfall_shares.get("XIRR Intérêts")
                            log.info(
                                "XIRR Waterfall shares (since-inception, missed earnings ~%.2f EUR): %r",
                                missed_earnings, {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
                            )

            browser.close()
    except Exception:
        log.exception("Failed to log in or fetch Income Marketplace's portfolio/overview.")
        sys.exit(1)

    fill_current_month_amounts(
        platform="Income Marketplace",
        amounts=amounts,
        skip_total=not current_month,
    )

    bonus_breakdown = {
        "prélèvements": amounts["withholding_tax"],
    }
    bonus_breakdown["Bonus"] = amounts["bonus_cashback_contest"]
    if rendement_brut_value is not None:
        bonus_breakdown["Rendements % brut"] = rendement_brut_value
    for step_name in ("Intérêts brut %", "Cash drag brut %", "Bonus brut %", "Frais brut %", "Taxes brut %"):
        step_value = monthly_yield_shares.get(step_name)
        if step_value is not None:
            bonus_breakdown[step_name] = step_value
    if xirr_value is not None:
        bonus_breakdown["XIRR"] = xirr_value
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
        platform="Income Marketplace",
        breakdown=bonus_breakdown,
    )

    if current_month:
        companies = overview["companies"]
        if investments_companies is not None:
            chart = {c["name"]: c["amount"] for c in companies}
            for c in investments_companies:
                if abs(c["amount"] - chart.get(c["name"], 0.0)) > 0.01:
                    log.warning(
                        "%s: investor-details chart says %.2f EUR but the investments add up to %.2f EUR - using the investments.",
                        c["name"], chart.get(c["name"], 0.0), c["amount"],
                    )
            companies = investments_companies
        fill_geographic_repartition_amounts(add_originator_countries(companies), platform="Income Marketplace")
        fill_geographic_repartition_uninvested_amount("Income Marketplace", overview["cash_balance"])

        if remaining_durations is not None:
            try:
                fill_remaining_duration_amounts(
                    "Income Marketplace", remaining_durations, rates=duration_rates, reclassify_buyback=False, buyback_terms=buyback_terms,
                )
            except Exception:
                log.exception("Failed to update the 'durée' sheet for Income Marketplace.")
            else:
                # Only when the durations were filled: an empty `duration_rates` would wipe the base-term rows of "taux".
                try:
                    fill_rate_amounts("Income Marketplace", duration_rates)
                except Exception:
                    log.exception("Failed to update the 'taux' sheet for Income Marketplace.")


if __name__ == "__main__":
    run()