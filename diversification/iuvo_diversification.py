"""Iuvo (iuvo-group.com) portfolio balance + loan-originator diversification
fetcher.

The data is read with plain `requests`; only the login goes through the real
Chrome (persistent profile), because since 2027-01-01 the server asks for a
reCAPTCHA v2 ("FO303 Invalid captcha!" on a plain HTTP login, also from a
residential IP). On a GitHub runner (the "iuvo" jobs of
diversification-protected.yml: Cloudflare WARP IP and Chrome profile kept
between runs, as for Mintos) the script ticks its box (xdotool, under
xvfb-run), locally the user does. An image puzzle is never solved by the
script: the attempt fails and another one is made on a fresh runner.

Underlying architecture: legacy "TeleBid/TB p2p" white-label engine (the
same backend engine also runs Swaper - see swaper_diversification.py -
but that's a separate deployment; don't assume this pure-HTTP technique
transfers there without re-testing).

Auth mechanism: the login page's script stores the accepted login's
`session_token` in a cookie of the same name; it must be passed as the `p2=`
query-string param on every subsequent tbp2p.iuvo-group.com API call.
`token_expiration_seconds` is only 300 (5 minutes); an expired token is
answered with HTTP 200 and a JSON error (code RMA003), on which _api_get()
logs in again.

Data sources (both real endpoints, found 2026-07-27 by capturing a
Playwright-driven browser's network traffic during exploration):
  - `GET https://tbp2p.iuvo-group.com/p2p-ui/v2/app?p0=overview_page;
    p2=<token>;lang=en_US&screen_width=1280&screen_height=720` -> a
    server-rendered HTML page (NOT a JSON API) that embeds a
    `var investors = [{...}];` JavaScript literal directly in a `<script>`
    tag - this is FULL-PRECISION JSON (unlike the "Chart by loans" widget
    rendered from the same data, which visually rounds to the nearest
    whole EUR). `investors[0].accountBalance` has: `availableFunds` =
    "Available Funds", `investedFunds` = "Receivables in P2P",
    `productInvestedFunds` = "Receivables in iuvoSAVE", `totalAmount` =
    "Total" (verified 2026-07-27: 0.00 + 1000.00 + 0.00 = 1000.00 EUR,
    same real-account figures as the original Playwright version).
    `investmentsByLoanOriginator` is a list of
    `{"aggregator": <name>, "value": <exact float>, "percentage": <pct>}`
    - `value` is used DIRECTLY as each originator's amount (no more
    percentage-of-total computation trick needed like Swaper/Bricks, since
    this `value` is already full precision - confirmed 2026-07-27:
    VivaCredit value=1000.0, exact match with investedFunds).
  - `GET https://tbp2p.iuvo-group.com/p2p-ui/v2/app?p0=
    account_statement_grouped_page;p2=<token>;lang=en_US&screen_width=
    1280&screen_height=720` (no extra params) - called ONCE first just to
    scrape `investor_account_id` (a stable per-currency-account id, e.g.
    29101 for this EUR account) out of the pre-selected
    `<option value="29101" selected="selected">EUR (€)</option>` in the
    page's own "Accounts" filter `<select>` - then the SAME endpoint is
    called AGAIN with `investor_account_id=<id>&trans_category=all&
    date_from=<1st of month>&date_to=<today>&p2=<token>&lang=en_US&
    screen_width=...&screen_height=...` added, which returns the actual
    date-filtered `<table class="table table-bordered p2p-table">` (this
    table's rows are technically malformed HTML - missing `</tr>` closing
    tags - so it's parsed with a regex matching each row's
    `<a class="btn p2p-trans" value="TYPE">...</a></td><td class="
    (positive|negative)-turnover">AMOUNT</td>` pair directly, rather than
    per-`<tr>` DOM/BeautifulSoup parsing, verified 2026-07-27 to correctly
    extract both rows of a real 2-row statement). Same `trans_type`
    classification convention as the original Playwright version:
    `payment_interest`/`payment_interest_buyback`/`payment_interest_early`
    summed into gross interest, `bonus` summed into
    bonus_cashback_contest. Iuvo has no separate withholding-tax
    transaction type, so net_interest_received == gross_interest_received
    and withholding_tax defaults to 0.0 (same convention as
    Swaper/Loanch/etc.).

Added 2026-08-18: XIRR Intérêts, the counterfactual XIRR share
attributable to real net interest received since inception (mirrors
bienpreter_diversification.py's/afranga_diversification.py's own XIRR
Intérêts blocks). Since Iuvo has no withholding tax at all (see above -
net_interest_received == gross_interest_received always), "lifetime net
interest" here is simply the sum of every cached month's own
gross_interest_received - no separate gross/tax reconstruction needed,
unlike Bienprêter/Afranga. This exists because "Intérêts" was previously
only ever a RESIDUAL on the spreadsheet/dashboard side (XIRR - XIRR Bonus
- XIRR Cash drag - XIRR Taxes/Frais), which can legitimately go negative
when the bonus's counterfactual XIRR share is disproportionately large
relative to the account's real underlying (non-bonus) performance - that's
not a bug, it's the correct signal that the account's return is propped up
almost entirely by the bonus. XIRR Intérêts instead gives a genuine,
independently-measured figure (same category of computation as Bonus, not
a derived leftover), so the two can be compared/sanity-checked against
each other on the sheet/dashboard side.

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
share into "XIRR Taxes" and "XIRR Frais" - Iuvo has NEITHER a withholding-
tax transaction type NOR a distinct platform-fee transaction type at all,
so BOTH are hardcoded to 0.0, not computed via Shapley (neither is part of
the game).

UPDATE 2026-12-16 (full trans_type audit, 35 dropdown values): fee types
(FEE_TRANS_TYPES; none ever seen) are now summed as "fees" and feed
"Frais brut %"/"XIRR Frais", `late_fee` and
`structured_product_interest_received` count as interest, and only the exact
`withdraw` type is a withdrawal (the old "withdraw" substring also matched
withdraw requests/cancellations/fees). Any trans_type not listed in the
constants near the top (e.g. currency exchange, secondary-market discounts,
iuvoSAVE renewals with interest) is reported as unknown (log.warning +
e-mail, see shared/flow_types.py) instead of being silently dropped.

UPDATE 2026-09-07 (implemented after all - backward reconstruction,
supersedes the "NOT IMPLEMENTED" finding below): forward-reconstructing
`total_invested` (the live `balance_data["total"] - available_funds`
split for a past date) is still impossible for the reason below, but
total_account_value at a past `today_date` CAN be derived BACKWARD from
TODAY's known live `balance_data["total"]`: every cached month's own
`deposits`/`withdrawals`/`gross_interest_received`/`bonus_cashback_contest`
already capture every real external cashflow/earning that occurred - so
subtracting the sum of those fields for every month AFTER `today_date`'s
own month from today's live total gives that month's real
total_account_value, with no need to ever know the live-only invested/
wallet split for a past date at all. `total_invested` at that date then
falls out as a remainder (that total minus the month's own real closing
wallet balance, already cached). This is what now lets XIRR/Cash drag/the
pie-chart shares be computed for a backfilled month too (previously
current-month-only) - see run()'s `real_today`/`monthly_summaries_as_of`
split. "total" itself still isn't written for a backfilled month (still
skip_total, unchanged).

ORIGINAL 2026-09-07 finding (still true, explains why FORWARD
reconstruction specifically doesn't work): `total_invested` here is
`balance_data["total"] - balance_data["available_funds"]`, itself built
from the LIVE `investors[0].accountBalance` JS literal on the
`overview_page` (no date param exists for it) - there is no way to know
what this figure actually WAS on some past date without a genuine
per-transaction dated ledger (the date-filtered `account_statement_grouped_page`
call above only returns TYPE-GROUPED totals for a queried range, no
running/closing-balance field for the INVESTED portion specifically).

Required env vars:
    IUVO_EMAIL, IUVO_PASSWORD            -> Iuvo account credentials
Optional:
    GOOGLE_SHEET_ID, GOOGLE_CREDENTIALS   -> used to write this month's
                                             totals/breakdown to the Google
                                             Sheet via
                                             fill_current_month_amounts()/
                                             fill_geographic_repartition_amounts()
                                             (see google_sheet.py)
"""

import calendar
import json
import logging
import os
import random
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

import requests

try:
    from shared.retry import retry_call
    from shared.google_sheet import default_after_late_days, fill_current_month_amounts, fill_current_month_bonus_breakdown, fill_geographic_repartition_amounts, fill_geographic_repartition_uninvested_amount, fill_remaining_duration_amounts
    from shared.monthly_yield_waterfall import compute_monthly_yield_shares
    from shared.rate_sheet import fill_rate_amounts
    from shared.remaining_duration import RateWeights, base_term_between, overdue_months_and_days, remaining_months_and_days
    from shared.report_date import get_report_now, is_current_month
    from shared.session_cache import get_or_refresh_session
    from shared.state import load_state, save_state
    from shared.weighted_average import INVESTED_BALANCE_LABEL, NON_INVESTED_BALANCE_LABEL
    from shared.xirr import compute_xirr
    from shared.xirr_waterfall import compute_waterfall_xirr_shares
    from shared.daily_balances import DailyBalances, build_daily_balances, first_active_day, previous_month_range, refresh_daily_cache
except ModuleNotFoundError:
    # Support direct execution (python diversification/iuvo_diversification.py)
    # where the project root may not be on sys.path.
    project_root = Path(__file__).resolve().parents[1]
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    from shared.retry import retry_call
    from shared.google_sheet import default_after_late_days, fill_current_month_amounts, fill_current_month_bonus_breakdown, fill_geographic_repartition_amounts, fill_geographic_repartition_uninvested_amount, fill_remaining_duration_amounts
    from shared.monthly_yield_waterfall import compute_monthly_yield_shares
    from shared.rate_sheet import fill_rate_amounts
    from shared.remaining_duration import RateWeights, base_term_between, overdue_months_and_days, remaining_months_and_days
    from shared.report_date import get_report_now, is_current_month
    from shared.session_cache import get_or_refresh_session
    from shared.state import load_state, save_state
    from shared.weighted_average import INVESTED_BALANCE_LABEL, NON_INVESTED_BALANCE_LABEL
    from shared.xirr import compute_xirr
    from shared.xirr_waterfall import compute_waterfall_xirr_shares
    from shared.daily_balances import DailyBalances, build_daily_balances, first_active_day, previous_month_range, refresh_daily_cache

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("iuvo_diversification")

from shared.google_sheet import country_name_key, french_country_name, with_countries
from shared.flow_types import report_unknown_flow_types
from shared.login_guard import exit_if_login_failed, tracked_login
from playwright.sync_api import Error as PlaywrightError

from monitors.lendermarket_browser_login import _viewport_origin
from shared.browser_stealth import human_mouse_wander, human_pause, human_type
from shared.ci_chrome import (
    IN_CI, capture_evidence, click_screen, goto, is_network_error, real_chrome, set_login_output, sync_playwright,
)
from shared.session_cache import save_session_state

ORIGINATORS_PAGE_URL = "https://iuvo-group.com/en/originators/"
_ORIGINATOR_ROW_RE = re.compile(
    r'<div class="td td_originators">.*?<strong>([^<]+)</strong>.*?data-th="Country">\s*<img[^>]*title="([^"]*)"', re.S
)
# One flag title is typed with a Cyrillic "а" ("Bulgariа").
_CYRILLIC_LOOKALIKES = str.maketrans("аеорсх", "aeopcx")


def fetch_originator_countries() -> dict:
    """{country_name_key(originator): country (French name)} from Iuvo's public originators page (no login; verified
    live 2026-12-01: each row has the originator in <strong> and its country as the flag's `title`). Best effort: {} on
    any error."""
    try:
        r = requests.get(ORIGINATORS_PAGE_URL, headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en"}, timeout=30)
        r.raise_for_status()
    except Exception:
        log.exception("Could not fetch Iuvo's public originators page.")
        return {}
    countries = {}
    for name, title in _ORIGINATOR_ROW_RE.findall(r.text):
        country = french_country_name(title.translate(_CYRILLIC_LOOKALIKES).strip())
        if country:
            countries[country_name_key(name)] = country
        else:
            log.warning("Unknown Iuvo country %r for %s.", title, name)
    return countries

# FIXED 2026-09-11 (live-verified via a read-only Sheet dump): the real
# Sheet rows under Iuvo are actually labelled "solde moyen pondéré
# investi"/"solde moyen pondéré non investi" - the SAME shared labels
# every other platform uses (imported above from shared.weighted_average),
# not the Iuvo-only "solde investi"/"solde non investi" strings this file
# used to define locally. Since find_rows_by_texts_below() matches by
# substring, "solde investi" is NOT a substring of "solde moyen pondéré
# investi" (extra words in between) - those local labels silently never
# matched any real row, so this block's two rows were never actually
# written despite the code computing real values for them every run.

LOGIN_PAGE_URL = "https://iuvo-group.com/en/login/"
API_BASE = "https://tbp2p.iuvo-group.com"
# Pin the timezone explicitly (rather than relying on the executing
# machine's local clock, e.g. UTC on a CI runner) so "today"/"this month"
# are computed in the account's own local time, same pattern as every
# other *_diversification.py.
REPORT_TIMEZONE = ZoneInfo("Europe/Paris")

# Verified 2026-07-27 against the real `trans_type` filter dropdown's
# option values and the account statement transaction rows' `value`
# attributes (see module docstring). Dropdown re-audited live 2026-12-16
# (35 values) - every value is either listed below or reported as unknown.
# `structured_product_interest_received` = iuvoSAVE interest; `late_fee` =
# late fees received on loans (income).
INTEREST_TRANS_TYPES = {
    "payment_interest", "payment_interest_buyback", "payment_interest_early",
    "structured_product_interest_received", "late_fee",
}
BONUS_TRANS_TYPES = {"bonus"}
# Verified live 2026-08-14 (full-history dump): a deposit shows up as
# `value="deposit"` with a positive-turnover amount. Withdrawals are the
# exact `withdraw` type (-921.53 seen live 2026-12-16); the other
# `withdraw_*` types are requests/cancellations/fees, NOT withdrawals.
DEPOSIT_TRANS_TYPES = {"deposit"}
WITHDRAWAL_TRANS_TYPES = {"withdraw"}
# Platform fees (negative turnover), never seen on this account yet.
FEE_TRANS_TYPES = {
    "withdraw_fee", "withdraw_request_fee", "withdraw_cancelled_fee", "withdraw_rejected_fee",
    "secondary_market_sell_brokerage_fee", "structured_product_early_withdraw_fee",
}
# Capital moving between the wallet and loans/iuvoSAVE: no effect on the
# account's total value, so not a return nor an external cashflow.
CAPITAL_TRANS_TYPES = {
    "payment_principal", "payment_principal_buyback", "payment_principal_early",
    "primary_market_auto_invest", "primary_market_invest",
    "secondary_market_invest", "secondary_market_sale",
    "structured_product_contribution", "structured_product_investment", "structured_product_maturity",
    "structured_product_early_withdraw", "structured_product_final_early_withdraw",
    "reinvestment_invested_amount_only",
}

IUVO_EMAIL = os.environ.get("IUVO_EMAIL")
IUVO_PASSWORD = os.environ.get("IUVO_PASSWORD")

# Cache of one aggregate statement summary per calendar month since account
# inception (see get_cached_monthly_summaries() below) - Iuvo's
# account_statement_grouped_page endpoint only returns TYPE-GROUPED totals
# for a queried date range (no per-transaction dated ledger, confirmed live
# 2026-08-14: each row is one aggregated trans_type, not one dated event) -
# same monthly-aggregate approximation already used for Lendermarket's XIRR
# block (see lendermarket_diversification.py's module docstring for the
# full methodology this mirrors).
SESSION_STATE_FILE = Path(__file__).parent / "iuvo_diversification_session_state.json"
XIRR_CASHFLOWS_STATE_FILE = Path(__file__).parent / "iuvo_xirr_cashflows_state.json"
XIRR_CASHFLOWS_STATE_DEFAULT = {"monthly_summaries": {}, "last_fetched_month": None}
# One statement query per calendar day (real deposit dates, true daily balances) - see shared/daily_balances.py.
DAILY_STATE_FILE = Path(__file__).parent / "iuvo_daily_state.json"
# Name expected by scripts/chrome_profile_cache.sh.
CHROME_PROFILE_DIR = os.path.join(os.path.expanduser("~"), ".iuvo_get_session_chrome_profile")
CHROME_DEBUG_PORT = 9337
LOGIN_WAIT_SECONDS = 30
CAPTCHA_WAIT_SECONDS = 300  # time left to the user to tick the reCAPTCHA
# From the left edge of the reCAPTCHA widget to the centre of its box.
CHECKBOX_OFFSET_X = 28
# Conservative floor for the one-time yearly scan used to find the
# account's real inception year (see _find_first_active_year()) - well
# before Iuvo existed, just a safety bound on the scan length.
XIRR_HISTORY_FALLBACK_START_YEAR = 2015


def _parse_amount(text):
    """Parse a currency-formatted amount (e.g. "1000.00", "-1000.00")
    into a float. Iuvo's own figures use '.' as the decimal separator and
    ',' only as a thousands separator (never both meaning decimals)."""
    if text is None:
        return None
    cleaned = text.replace("\xa0", " ").replace("EUR", "").replace("€", "").strip()
    cleaned = cleaned.replace(" ", "").replace(",", "")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _session_token_cookie(context) -> str | None:
    """Set by the login page's own script once the login is accepted."""
    return next((c["value"] for c in context.cookies() if c["name"] == "session_token" and c["value"]), None)


def _captcha_answer(page) -> str:
    """Non-empty once the reCAPTCHA box has been ticked."""
    try:
        return page.evaluate("() => window.grecaptcha?.getResponse?.() || ''")
    except PlaywrightError:  # the page is navigating
        return ""


def _tick_captcha_box(page, origin: tuple) -> bool:
    """Clicks the reCAPTCHA box with real X events, `origin` being the screen position of the page's top left corner.
    False while the box is not displayed."""
    try:
        for frame in page.frames:
            if "/recaptcha/" not in frame.url or "/anchor" not in frame.url:
                continue
            widget = frame.frame_element()
            if not widget.is_visible():
                continue
            widget.scroll_into_view_if_needed()
            human_pause()
            box = widget.bounding_box()
            click_screen(round(origin[0] + box["x"] + CHECKBOX_OFFSET_X), round(origin[1] + box["y"] + box["height"] / 2))
            log.info("Clicked the reCAPTCHA box.")
            return True
    except PlaywrightError as exc:  # the widget is still loading
        log.warning("Could not click the reCAPTCHA box yet: %s", exc)
    return False


def _submit_login_form(page, context) -> str:
    human_type(page.locator("#p2p_login_form_login"), IUVO_EMAIL)
    human_pause()
    human_type(page.locator("#p2p_login_form_password"), IUVO_PASSWORD)
    human_pause()
    button = page.locator("#p2p_login_form_login_btn")
    # Measured before the reCAPTCHA shows up: its frame would hide the pointer from the page.
    origin = _viewport_origin(page) if IN_CI else None
    button.click()
    if not IN_CI:
        log.warning("If Chrome shows the reCAPTCHA box, tick it: the form is then submitted for you.")
    deadline = time.monotonic() + (LOGIN_WAIT_SECONDS if IN_CI else CAPTCHA_WAIT_SECONDS)
    submitted = ""
    clicked = False
    while not (token := _session_token_cookie(context)) and time.monotonic() < deadline:
        answer = _captcha_answer(page)
        if answer and answer != submitted:  # the box has been ticked
            button.click()
            submitted = answer
        elif origin and not answer and not clicked:
            clicked = _tick_captcha_box(page, origin)
        page.wait_for_timeout(500)
    if not token:
        # Emptied first: the screenshot is uploaded by the workflow.
        page.fill("#p2p_login_form_login", "")
        page.fill("#p2p_login_form_password", "")
        capture_evidence("iuvo_login_challenge.png", page=page)
        raise RuntimeError(f"Iuvo login failed: {page.locator('#p2p_login_form_err').inner_text().strip() or 'no session token'}")
    return token


@tracked_login()
def login(session: requests.Session) -> str:
    """Logs in to Iuvo in the real Chrome: its server asks for a reCAPTCHA ("FO303 Invalid captcha!" on a plain HTTP
    login), ticked by the script on a runner and by the user locally. Returns the `session_token` ("p2") that must be passed on every subsequent
    API call."""
    log.info("Logging in to Iuvo as %s...", IUVO_EMAIL)
    set_login_output("failure")
    with sync_playwright() as p, real_chrome(p, CHROME_PROFILE_DIR, CHROME_DEBUG_PORT) as context:
        page = context.new_page()
        try:
            goto(page, LOGIN_PAGE_URL)
        except PlaywrightError as exc:
            if is_network_error(exc):
                set_login_output("unreachable")
            raise
        # Forget the previous login kept by the profile. The page's own failure counter must be reset too: from 3 on,
        # its script silently ignores "Login" until the reCAPTCHA, which it does not show on load, is ticked.
        page.evaluate("() => { localStorage.removeItem('session'); localStorage.setItem('invalid_login_attempts', 0); }")
        context.clear_cookies(name="session_token")
        goto(page, LOGIN_PAGE_URL)
        try:
            # The cookie banner hides the form.
            page.get_by_role("button", name="Use necessary cookies only").click(timeout=5_000)
        except Exception:
            log.info("No cookie banner to close.")
        human_mouse_wander(page)
        # Read before submitting: the accepted login redirects, and evaluating a navigating page fails.
        session.headers["User-Agent"] = page.evaluate("navigator.userAgent")
        session_token = _submit_login_form(page, context)
        set_login_output("success")

    log.info("Logged in successfully.")
    session.iuvo_token = session_token
    return session_token


def _api_get(session: requests.Session, path: str, session_token: str, params: dict, headers: dict) -> requests.Response:
    """Authenticated GET. The token only lives a few minutes and an expired one is answered with HTTP 200 and a JSON
    error, which would read as an empty page: log in again (once), and raise on any such error."""
    for may_log_in in (True, False):
        token = getattr(session, "iuvo_token", session_token)  # a later login() replaces the caller's token
        resp = session.get(f"{API_BASE}{path}", params={**params, "p2": token}, headers=headers, timeout=30)
        if may_log_in and '"RMA003"' in resp.text[:200]:
            log.info("Iuvo session expired - logging in again.")
            save_session_state(session, SESSION_STATE_FILE, extra={"session_token": login(session)})
            continue
        if '"ui_error"' in resp.text[:200]:
            raise RuntimeError(f"Iuvo {params.get('p0')} failed: {resp.text[:200]}")
        return resp


def fetch_balance_and_originators(session: requests.Session, session_token: str) -> dict:
    """Fetch the "Account Balance" widget's exact figures + per-loan-
    originator breakdown from the overview_page's embedded
    `var investors = [...]` JS literal. See module docstring."""
    log.info("Fetching Iuvo overview page (balance + loan-originator breakdown)...")
    resp = _api_get(
        session, "/p2p-ui/v2/app", session_token,
        params={
            "p0": "overview_page", "lang": "en_US",
            "screen_width": 1280, "screen_height": 720,
        },
        headers={"Referer": "https://iuvo-group.com/en/dashboard/"},
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Iuvo overview_page returned HTTP {resp.status_code}")

    match = re.search(r"var investors = (\[.*?\]);", resp.text)
    if not match:
        raise RuntimeError("Could not find 'var investors = [...]' in the overview_page response.")
    investors = json.loads(match.group(1))
    if not investors:
        raise RuntimeError("The 'investors' array in the overview_page response is empty.")

    balance = investors[0].get("accountBalance") or {}
    log.info("Raw accountBalance payload: %r", balance)
    total = _parse_amount(str(balance.get("totalAmount")))
    invested_funds = _parse_amount(str(balance.get("investedFunds")))
    available_funds = _parse_amount(str(balance.get("availableFunds")))
    if total is None or invested_funds is None:
        raise RuntimeError(f"Could not parse 'totalAmount'/'investedFunds' out of {balance!r}")

    originators = []
    for entry in balance.get("investmentsByLoanOriginator") or []:
        name = entry.get("aggregator")
        value = entry.get("value")
        if name is None or value is None:
            continue
        originators.append({"name": str(name).strip(), "amount": round(float(value), 2)})

    return {
        "total": total,
        "receivables_p2p": invested_funds,
        "available_funds": available_funds if available_funds is not None else 0.0,
        "originators": originators,
    }


def fetch_investment_statuses(session: requests.Session, session_token: str) -> dict:
    """{loan_id: status} for every loan held, read from the "My investments"
    table (paged by 100). The status cell reads "Current", or "<N> Days
    delay" with N = days since the oldest unpaid instalment fell due
    (verified live 2026-10-16: matches the payment schedule on all 5 late
    loans held); the filter's other status, "In recovery" (the default
    state), is not currently held so its cell text is inferred."""
    statuses = {}
    total_pages = 1
    page_num = 0
    while page_num < total_pages:
        resp = _api_get(
            session, "/p2p-ui/v2/app", session_token,
            params={
                "p0": "my_investments_page", "lang": "en_US",
                "page_loans_count": 100, "page_num": page_num,
                "screen_width": 1280, "screen_height": 720,
            },
            headers={"Referer": "https://iuvo-group.com/en/dashboard/"},
        )
        resp.raise_for_status()
        total_pages_match = re.search(r"var totalPages = Number\('(\d+)'\)", resp.text)
        total_pages = int(total_pages_match.group(1)) if total_pages_match else 1
        for loan_id in dict.fromkeys(re.findall(r'id="p2p_btn_loan_information_(\d+)"', resp.text)):
            status = re.search(rf'id="p2p_loan_type_{loan_id}"[^>]*>[^<]*</td>\s*<td[^>]*>([^<]*)</td>', resp.text)
            statuses.setdefault(loan_id, status.group(1).strip() if status else "")
        page_num += 1
    return statuses


def fetch_investment_loan_ids(session: requests.Session, session_token: str) -> list:
    """IDs of every loan held, read from the "My investments" table."""
    return list(fetch_investment_statuses(session, session_token))


def _first_unpaid_due_date(html: str, today: date):
    """Due date of the oldest instalment not (fully) covered by the payments
    received, from the "Payment Schedule" table, or None if none is past
    due. Instalments are settled oldest first (verified live 2026-10-16:
    catch-up payments, e.g. 64.82 = 3 instalments, pay the oldest ones), so
    cumulative principal expected is compared with cumulative principal
    received; late-fee rows are ignored."""
    schedule = html[html.find("Payment Schedule"):]
    expected_rows = []
    received = 0.0
    for year, month, day, cells in re.findall(r"<tr>\s*<td>(\d{4})-(\d{2})-(\d{2})</td>(.*?)</tr>", schedule, flags=re.S):
        cols = [_parse_amount(c) for c in re.findall(r"<td[^>]*>([^<]*)</td>", cells)]
        cols += [None] * (4 - len(cols))
        expected_rows.append((date(int(year), int(month), int(day)), cols[0] or 0.0))
        received += cols[2] or 0.0
    expected = 0.0
    for due, principal in expected_rows:
        expected += principal
        if due < today and expected - received > 0.005:
            return due
    return None


def fetch_loan_details(session: requests.Session, session_token: str, loan_id: str, today: date = None) -> dict:
    """Originator, closing (= last scheduled payment, i.e. maturity) date, our
    share, status and (when late) the due date of the oldest unpaid
    instalment of one loan, read from its "Receivable Details" panel
    (verified live 2026-10-16; only served by /p2p-ui/app, not /v2/app).
    "Your share" equals the per-originator `value`s of the overview page
    (e.g. 405.14 = 32.99 + 85.90 + ...), unlike the table's rounded-down
    "Outstanding Principal" column. Status is "Current" or a delay bucket
    ("3-15"/"16-30"/"31-60"/"60+ days delay", the first three seen live
    2026-10-16) or "In recovery" (not seen, inferred from the table's
    filter)."""
    resp = _api_get(
        session, "/p2p-ui/app", session_token,
        params={"p0": "loan_information", "lang": "en_US", "loan_id": loan_id},
        headers={"Referer": "https://iuvo-group.com/en/dashboard/", "X-Requested-With": "XMLHttpRequest"},
    )
    resp.raise_for_status()
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", resp.text, flags=re.S)
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text).replace("&nbsp;", " "))
    originator = re.search(r"Loan originator (.+?) Loan score", text)
    closing = re.search(r"Closing date (\d{4})-(\d{2})-(\d{2})", text)
    issue = re.search(r"Issue date (\d{4})-(\d{2})-(\d{2})", text)
    share = re.search(r"Your share ([\d,]+\.\d+)", text)
    status = re.search(r"Status (.+?) Loan purpose", text)
    rate = re.search(r"Expected Annual Return \(%\) (\d+(?:\.\d+)?) %", text)  # already in percent (e.g. 15.04)
    return {
        "rate": float(rate.group(1)) if rate else None,
        "originator": originator.group(1).strip() if originator else "Unknown",
        "maturity": date(*(int(g) for g in closing.groups())) if closing else None,
        "issued": date(*(int(g) for g in issue.groups())) if issue else None,
        "amount": _parse_amount(share.group(1)) if share else None,
        "status": status.group(1).strip() if status else "",
        "unpaid_since": _first_unpaid_due_date(resp.text, today or date.today()),
    }


def aggregate_remaining_durations(session: requests.Session, session_token: str, today: date, rates=None) -> dict:
    """Group the loans held by loan originator, then by remaining term as of
    `today` (months, days): {originator: {(months, days): amount}}. Loans
    whose maturity or amount can't be determined are skipped (with a
    warning).

    A loan whose status isn't "Current" is late, or in default if "In
    recovery" (inferred: not seen live) or more than DEFAULT_AFTER_LATE_DAYS
    late (the platform's 100% buyback obligation, due at 60 days, is then
    still unpaid); it is grouped by how long ago its
    oldest unpaid instalment fell due (payment schedule; falling back to the
    table's "<N> Days delay"), otherwise it keeps its remaining term."""
    result = {}
    for loan_id, table_status in fetch_investment_statuses(session, session_token).items():
        try:
            details = fetch_loan_details(session, session_token, loan_id, today)
        except Exception:
            log.exception("Failed to fetch the details of loan %s.", loan_id)
            continue
        if details["maturity"] is None or details["amount"] is None:
            log.warning("No maturity date/amount found for loan %s (%s) - skipped.", loan_id, details["originator"])
            continue
        term = None
        status = details["status"] or table_status
        if status and status.lower() != "current":
            late_since = details["unpaid_since"]
            days_late = re.match(r"(\d+) Days? delay", table_status)
            if late_since is None and days_late:
                late_since = today - timedelta(days=int(days_late.group(1)))
            if late_since is not None:
                late_days = (today - late_since).days
                term = overdue_months_and_days(
                    today, late_since,
                    default="recovery" in f"{status} {table_status}".lower() or late_days > default_after_late_days("Iuvo", details["originator"]),
                )
        if term is None:
            term = remaining_months_and_days(today, details["maturity"])
        durations = result.setdefault(details["originator"], {})
        durations[term] = durations.get(term, 0.0) + details["amount"]
        if rates is not None:
            base_term = base_term_between(details["issued"], details["maturity"])
            if base_term is None:
                log.warning("No usable issue date for loan %s (%s) - excluded from the 'taux' sheet.", loan_id, details["originator"])
            rates.add(details["originator"], term, details["amount"], details["rate"], base_term=base_term)
    return result


def _find_investor_account_id(html: str) -> str:
    match = re.search(
        r'id="investor_account_id".*?<option value="(\d+)"\s*(?:\n\s*)?selected="selected"',
        html, re.S,
    )
    if not match:
        raise RuntimeError("Could not find the selected 'investor_account_id' option in the account-statement page.")
    return match.group(1)


def fetch_statement_summary(session: requests.Session, session_token: str, investor_account_id: str, start_date: date, end_date: date, quiet: bool = False) -> dict:
    """Fetch account_statement_grouped_page for an arbitrary [start_date,
    end_date] range - generalized 2026-08-14 (was fetch_current_month_interest(),
    hardcoded to the current calendar month - kept below as a thin wrapper)
    so run() can ALSO query this once per calendar month since account
    inception, needed to build XIRR's monthly-approximated cashflows/Cash
    drag reconstruction (see module docstring - this endpoint has no
    per-transaction dated ledger, only type-grouped totals for the queried
    range).

    Also parses the page's own real "Opening Balance"/"Closing Balance"
    row (verified live 2026-08-14: this is the account's UNINVESTED wallet
    balance - i.e. the same concept as `available_funds` in
    fetch_balance_and_originators(), not the whole account value - since a
    real 1000 EUR deposit + 1000 EUR auto-invest + 0.61 interest + 6.99
    principal repayment nets out to exactly the real closing "Available
    Funds" figure) - this makes it a direct drop-in for Cash drag's
    avg-idle-cash reconstruction, same idea as Lendermarket's own
    openingBalance/closingBalance.
    """
    date_from = start_date.isoformat()
    date_to = end_date.isoformat()
    log_level = logging.DEBUG if quiet else logging.INFO
    log.log(
        log_level, "Fetching Iuvo account-statement transactions (investor_account_id=%s, date range %s to %s)...",
        investor_account_id, date_from, date_to,
    )
    resp = _api_get(
        session, "/p2p-ui/v2/app", session_token,
        params={
            "p0": "account_statement_grouped_page",
            "investor_account_id": investor_account_id,
            "trans_category": "all",
            "date_from": date_from,
            "date_to": date_to,
            "lang": "en_US",
            "screen_width": 1280,
            "screen_height": 720,
        },
        headers={"Referer": "https://iuvo-group.com/en/account-statement/"},
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Iuvo filtered account_statement_grouped_page returned HTTP {resp.status_code}")
    html = resp.text

    rows = re.findall(
        r'<a class="btn p2p-trans" value="([a-zA-Z_]*)"[^>]*>.*?</a>\s*</td>\s*'
        r'<td class="(?:positive|negative)-turnover">(-?[\d.,]+)</td>',
        html, re.S,
    )
    log.log(log_level, "Raw account-statement transaction rows for %s to %s: %r", date_from, date_to, rows)

    opening_match = re.search(r'opening-balance-row">.*?<strong>[^<]*</strong>\s*</td>\s*<td class="head-cell"><strong>(-?[\d.,]+)</strong>', html, re.S)
    closing_match = re.search(r'closing-balance-row">.*?<strong>[^<]*</strong>\s*</td>\s*<td class="head-cell"><strong>(-?[\d.,]+)</strong>', html, re.S)
    opening_balance = _parse_amount(opening_match.group(1)) if opening_match else 0.0
    closing_balance = _parse_amount(closing_match.group(1)) if closing_match else 0.0

    gross_interest_received = 0.0
    bonus_cashback_contest = 0.0
    deposits = 0.0
    withdrawals = 0.0
    fees = 0.0
    unknown_types: dict = {}
    for trans_type, amount_text in rows:
        amount = _parse_amount(amount_text)
        if amount is None:
            continue
        if trans_type in INTEREST_TRANS_TYPES:
            gross_interest_received += amount
        elif trans_type in BONUS_TRANS_TYPES:
            bonus_cashback_contest += amount
        elif trans_type in DEPOSIT_TRANS_TYPES:
            deposits += amount
        elif trans_type in WITHDRAWAL_TRANS_TYPES:
            withdrawals += abs(amount)
        elif trans_type in FEE_TRANS_TYPES:
            fees += abs(amount)
        elif trans_type not in CAPITAL_TRANS_TYPES:
            unknown_types[trans_type] = f"{amount:+.2f} EUR sur {date_from} -> {date_to} - ignoré dans XIRR/rendement"
    report_unknown_flow_types("Iuvo", unknown_types)

    result = {
        "gross_interest_received": round(gross_interest_received, 2),
        "net_interest_received": round(gross_interest_received, 2),
        "withholding_tax": 0.0,
        "bonus_cashback_contest": round(bonus_cashback_contest, 2),
        "deposits": round(deposits, 2),
        "withdrawals": round(withdrawals, 2),
        "fees": round(fees, 2),
        "opening_balance": round(opening_balance or 0.0, 2),
        "closing_balance": round(closing_balance or 0.0, 2),
        # A range without any transaction row comes back with opening/closing = 0.0 (not the real wallet) -
        # only used by the day-by-day fetch, see fetch_daily_record().
        "has_rows": bool(rows),
    }
    log.log(log_level, "Parsed statement totals for %s to %s: %r", date_from, date_to, result)
    return result


def _fetch_investor_account_id(session: requests.Session, session_token: str) -> str:
    """Fetch the unfiltered account_statement_grouped_page just to scrape
    `investor_account_id` out of it (see module docstring)."""
    log.info("Fetching Iuvo account-statement page (to find investor_account_id)...")
    resp = _api_get(
        session, "/p2p-ui/v2/app", session_token,
        params={
            "p0": "account_statement_grouped_page", "lang": "en_US",
            "screen_width": 1280, "screen_height": 720,
        },
        headers={"Referer": "https://iuvo-group.com/en/account-statement/"},
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Iuvo account_statement_grouped_page returned HTTP {resp.status_code}")
    return _find_investor_account_id(resp.text)


def fetch_current_month_interest(session: requests.Session, session_token: str) -> dict:
    """Thin wrapper around fetch_statement_summary() for the current
    calendar month (1st of the month through today)."""
    now = get_report_now(REPORT_TIMEZONE)
    investor_account_id = _fetch_investor_account_id(session, session_token)
    return fetch_statement_summary(session, session_token, investor_account_id, now.replace(day=1).date(), now.date())


def _find_first_active_year(session: requests.Session, session_token: str, investor_account_id: str, today: date) -> int:
    """Find the account's real inception year via a short yearly scan (Jan
    1 through Dec 31, or today for the current year) starting at
    XIRR_HISTORY_FALLBACK_START_YEAR - returns the first year with a
    nonzero opening balance or deposit. Falls back to `today.year` (a
    young/brand-new account) if none is found - only runs ONCE (the very
    first time the cache file doesn't exist yet)."""
    for year in range(XIRR_HISTORY_FALLBACK_START_YEAR, today.year + 1):
        year_start = date(year, 1, 1)
        year_end = min(date(year, 12, 31), today)
        summary = fetch_statement_summary(session, session_token, investor_account_id, year_start, year_end)
        if summary["opening_balance"] or summary["deposits"] or summary["withdrawals"]:
            log.info("First active year found: %d.", year)
            return year
    log.info("No activity found back to %d - treating %d as the inception year.", XIRR_HISTORY_FALLBACK_START_YEAR, today.year)
    return today.year


def get_cached_monthly_summaries(session: requests.Session, session_token: str, investor_account_id: str, today: date) -> dict:
    """Return `{"YYYY-MM": {...fetch_statement_summary()'s dict..., "days_covered": N}}`
    since account inception, fetching from account_statement_grouped_page
    only the calendar months not already cached locally - same incremental
    idea as lendermarket_diversification.get_cached_monthly_summaries()."""
    state = load_state(XIRR_CASHFLOWS_STATE_FILE, XIRR_CASHFLOWS_STATE_DEFAULT)
    monthly_summaries = dict(state.get("monthly_summaries") or {})
    last_fetched_month = state.get("last_fetched_month")

    if last_fetched_month:
        start_year, start_month = (int(part) for part in last_fetched_month.split("-"))
    else:
        log.info("No cached monthly summaries found - scanning for the account's inception year...")
        start_year = _find_first_active_year(session, session_token, investor_account_id, today)
        start_month = 1

    log.info(
        "Found %d cached monthly summary(ies) (last fetched: %s) - fetching from %04d-%02d through %04d-%02d...",
        len(monthly_summaries), last_fetched_month, start_year, start_month, today.year, today.month,
    )

    year, month = start_year, start_month
    while (year, month) <= (today.year, today.month):
        month_start = date(year, month, 1)
        last_day_of_month = calendar.monthrange(year, month)[1]
        month_end = min(date(year, month, last_day_of_month), today)
        summary = fetch_statement_summary(session, session_token, investor_account_id, month_start, month_end)
        summary.pop("has_rows", None)
        summary["days_covered"] = (month_end - month_start).days + 1
        summary["end_date"] = month_end.strftime("%Y-%m-%d")
        monthly_summaries[f"{year:04d}-{month:02d}"] = summary

        if month == 12:
            year, month = year + 1, 1
        else:
            month += 1

    save_state(XIRR_CASHFLOWS_STATE_FILE, {
        "monthly_summaries": monthly_summaries,
        "last_fetched_month": f"{today.year:04d}-{today.month:02d}",
    })
    log.info("Monthly summaries cache now holds %d month(s).", len(monthly_summaries))
    return monthly_summaries


def _invested_balance_at_month_end(monthly_summaries: dict, live_total: float, month_key: str):
    """Reconstruct the real invested balance (P2P + iuvoSAVE receivables)
    at the END of the given "YYYY-MM" month, working BACKWARD from
    today's live total account value: every cached month strictly AFTER
    `month_key` is a real, already-known net external cashflow/earning
    (deposits - withdrawals + gross interest + bonus), so subtracting all
    of them from today's live total gives the real total account value at
    that month's end; invested balance then falls out as a remainder
    (that total minus the month's own real closing non-invested/wallet
    balance). Same backward-reconstruction idea already used in run() to
    get total_invested for a single backfilled reporting month - exposed
    here as a reusable helper so it can ALSO be applied to the month
    immediately BEFORE the reporting month, needed to build a genuine
    weighted-average "solde investi" (see run()'s avg_invested_balance
    block, added 2026-09-11). Returns None if `month_key` isn't cached."""
    if month_key not in monthly_summaries:
        return None
    # Before the first deposit nothing can be invested; the backward walk would otherwise leave a small
    # residual that blows up any ratio divided by it.
    net_deposited_through = sum(
        s["deposits"] - s["withdrawals"] for k, s in monthly_summaries.items() if k <= month_key
    )
    if net_deposited_through < 0.005:
        return 0.0
    value_change_since = sum(
        s["deposits"] - s["withdrawals"] + s["gross_interest_received"] + s["bonus_cashback_contest"] - s.get("fees", 0.0)
        for k, s in monthly_summaries.items() if k > month_key
    )
    total_account_value = live_total - value_change_since
    return total_account_value - monthly_summaries[month_key]["closing_balance"]


def compute_average_idle_cash(monthly_summaries: dict) -> float:
    """Day-weighted average of each cached month's own (opening+closing)/2
    balance, weighted by how many days that month's own query covered -
    same monthly-granularity approximation as
    lendermarket_diversification.compute_average_idle_cash() (Iuvo has no
    per-transaction dated ledger - see module docstring)."""
    total_weighted = 0.0
    total_days = 0
    for summary in monthly_summaries.values():
        days = summary.get("days_covered") or 0
        if days <= 0:
            continue
        midpoint = (summary["opening_balance"] + summary["closing_balance"]) / 2
        total_weighted += midpoint * days
        total_days += days
    if total_days == 0:
        return 0.0
    return total_weighted / total_days


def compute_average_invested(monthly_summaries_as_of: dict, monthly_summaries: dict, live_total: float):
    """Invested counterpart of compute_average_idle_cash(): day-weighted average of each month's
    (opening+closing)/2 invested balance, rebuilt backward from the live total. None if unavailable."""
    total_weighted = 0.0
    total_days = 0
    opening = 0.0
    for month_key in sorted(monthly_summaries_as_of):
        closing = _invested_balance_at_month_end(monthly_summaries, live_total, month_key)
        if closing is None:
            return None
        days = monthly_summaries_as_of[month_key].get("days_covered") or 0
        if days > 0:
            total_weighted += (opening + closing) / 2 * days
            total_days += days
        opening = closing
    return total_weighted / total_days if total_days else None


def fetch_daily_record(session: requests.Session, session_token: str, investor_account_id: str, day: date) -> dict:
    """One-day statement as a record for shared/daily_balances.py. A day without any row returns
    opening/closing = 0.0 although the real wallet is not empty: `wallet_close` is then None (forward-filled)."""
    s = fetch_statement_summary(session, session_token, investor_account_id, day, day, quiet=True)
    net_deposit = s["deposits"] - s["withdrawals"]
    return {
        "net_deposit": round(net_deposit, 2),
        "value_change": round(net_deposit + s["gross_interest_received"] + s["bonus_cashback_contest"] - s["fees"], 2),
        "wallet_open": s["opening_balance"] if s["has_rows"] else None,
        "wallet_close": s["closing_balance"] if s["has_rows"] else None,
    }


def get_daily_balances(
    session: requests.Session, session_token: str, investor_account_id: str, monthly_summaries: dict,
    live_total: float, real_today: date,
) -> DailyBalances | None:
    """Day-by-day total/wallet/invested series since the first active month (see shared/daily_balances.py)."""
    first_day = first_active_day(monthly_summaries)
    if first_day is None:
        return None
    days = refresh_daily_cache(
        DAILY_STATE_FILE, lambda day: fetch_daily_record(session, session_token, investor_account_id, day),
        first_day, real_today,
    )
    return build_daily_balances(days, real_today, live_total)


def run() -> None:
    if not IUVO_EMAIL or not IUVO_PASSWORD:
        log.error("IUVO_EMAIL and IUVO_PASSWORD environment variables are required.")
        sys.exit(1)

    log.info("Starting Iuvo diversification run.")

    session = requests.Session()
    try:
        balance_data, extra = get_or_refresh_session(
            session, SESSION_STATE_FILE,
            fetch_fn=lambda extra: fetch_balance_and_originators(session, extra["session_token"]),
            login_fn=lambda: (None, {"session_token": login(session)}),
            platform_name="Iuvo",
        )
        session_token = extra["session_token"]
    except Exception:
        log.exception("Failed to log in or fetch Iuvo's balance/loan-originator breakdown.")
        sys.exit(1)

    try:
        log.info("Fetching this month's interest received from the account statement...")
        interest_totals = retry_call(lambda: fetch_current_month_interest(session, session_token), "this month's interest received")
    except Exception:
        log.exception("Failed to fetch this month's interest received - aborting rather than writing 0 to the Sheet.")
        sys.exit(1)

    log.info(
        "Iuvo balance: total=%.2f EUR, receivables_in_p2p=%.2f EUR across %d loan originator(s):",
        balance_data["total"], balance_data["receivables_p2p"], len(balance_data["originators"]),
    )
    for o in balance_data["originators"]:
        log.info("  %s: %.2f EUR", o["name"], o["amount"])
    log.info("This month's interest received: %.2f EUR", interest_totals["gross_interest_received"])

    amounts = {
        "total": balance_data["total"],
        "gross_interest_received": interest_totals["gross_interest_received"],
        "net_interest_received": interest_totals["net_interest_received"],
        "withholding_tax": interest_totals["withholding_tax"],
        "bonus_cashback_contest": interest_totals["bonus_cashback_contest"],
        "receivables_p2p": balance_data["receivables_p2p"],
    }

    current_month = is_current_month()
    today_date = get_report_now(REPORT_TIMEZONE).date()
    real_today = date.today()  # always the actual current date - monthly summaries must be cached through here (not just today_date) so a backfilled month can subtract every later month's net cashflow/earnings from today's live total (see module docstring's 2026-09-07 backward-reconstruction note)

    # Since-inception XIRR (money-weighted return) + this month's Cash
    # drag + the XIRR Bonus/Cash drag/Taxes-Frais/Intérêts pie-chart shares
    # - same monthly-aggregate methodology as
    # lendermarket_diversification.py (Iuvo's statement endpoint only
    # returns type-grouped totals for a queried range, no per-transaction
    # dated ledger - see module docstring). total_invested here =
    # everything NOT sitting idle in the uninvested wallet (receivables in
    # P2P + iuvoSAVE), i.e. total minus available_funds.
    total_invested = balance_data["total"] - balance_data["available_funds"]
    xirr_value = None
    signed_cashflows = None
    total_account_value = None
    bonus_xirr_contribution = None
    cash_drag_brut_value = None
    cash_drag_net_value = None
    cash_drag_xirr_contribution = None
    taxes_xirr_contribution = 0.0  # Iuvo has no separate withholding-tax transaction type (see module docstring) - genuinely 0, not a placeholder.
    frais_xirr_contribution = 0.0  # Iuvo has no distinct platform-fee transaction type either - genuinely 0, not a placeholder.
    # XIRR Intérêts (added 2026-08-18, mirrors bienpreter_diversification.py's/
    # afranga_diversification.py's own XIRR Intérêts blocks): counterfactual
    # XIRR share attributable to real net interest received since inception.
    # Iuvo has no withholding tax at all (net == gross always - see module
    # docstring), so "lifetime net interest" here is just the sum of every
    # cached month's own gross_interest_received - computed below once
    # monthly_summaries is available.
    interest_xirr_contribution = None
    rendement_brut_value = None
    monthly_yield_shares: dict = {}
    monthly_summaries = None
    try:
        investor_account_id = _fetch_investor_account_id(session, session_token)
        log.info("Fetching the since-inception monthly statement summaries (cached where possible)...")
        monthly_summaries = get_cached_monthly_summaries(session, session_token, investor_account_id, real_today)
    except Exception:
        log.exception("Failed to fetch the monthly statement summary history - XIRR will not be updated.")
        monthly_summaries = None

    # Day-by-day balances/flows (real deposit dates, true daily averages); on any failure every figure below
    # silently falls back to the monthly approximation.
    daily_balances = None
    if monthly_summaries:
        try:
            daily_balances = get_daily_balances(
                session, session_token, investor_account_id, monthly_summaries, balance_data["total"], real_today,
            )
        except Exception:
            log.exception("Failed to build the daily balances - falling back to the monthly approximation.")
            daily_balances = None

    # Months after today_date's own month belong to a backfilled month's
    # future (real_today, not today_date) - excluded from every "as of
    # today_date" figure below via monthly_summaries_as_of; the full
    # unfiltered `monthly_summaries` is still needed for the backward
    # reconstruction just below, which specifically looks PAST that month.
    monthly_summaries_as_of = None
    today_month_key = f"{today_date.year:04d}-{today_date.month:02d}"
    if monthly_summaries:
        monthly_summaries_as_of = {k: v for k, v in monthly_summaries.items() if k <= today_month_key}

    if monthly_summaries_as_of:
        if current_month:
            total_account_value = balance_data["total"]
        else:
            # Backfilled month: reconstruct today_date's total account
            # value by subtracting today's live total every real net
            # deposit/withdrawal/interest/bonus from every month AFTER
            # today_date's own month, then derive total_invested as a
            # remainder (total minus that month's own real closing wallet
            # figure) - sidesteps ever needing a past outstanding-balance
            # history (see module docstring).
            value_change_since = sum(
                s["deposits"] - s["withdrawals"] + s["gross_interest_received"] + s["bonus_cashback_contest"] - s.get("fees", 0.0)
                for k, s in monthly_summaries.items() if k > today_month_key
            )
            total_account_value = balance_data["total"] - value_change_since
            closing_balance_as_of = monthly_summaries_as_of[today_month_key]["closing_balance"]
            total_invested = total_account_value - closing_balance_as_of
            log.info(
                "Backfilled month (%s): reconstructed total_account_value=%.2f EUR (live total %.2f EUR - "
                "%.2f EUR net change since then), closing_balance_as_of=%.2f EUR, total_invested=%.2f EUR.",
                today_date, total_account_value, balance_data["total"], value_change_since,
                closing_balance_as_of, total_invested,
            )

        # Real-dated flows when the daily balances are available, else the monthly approximation (loop below).
        signed_cashflows = daily_balances.cashflows(today_date) if daily_balances is not None else []
        monthly_flow_keys = [] if daily_balances is not None else sorted(monthly_summaries_as_of)
        for month_key in monthly_flow_keys:
            summary = monthly_summaries_as_of[month_key]
            net_deposit = summary["deposits"] - summary["withdrawals"]
            if abs(net_deposit) < 0.005:
                continue
            year, month = (int(part) for part in month_key.split("-"))
            try:
                month_end = datetime.strptime(summary["end_date"], "%Y-%m-%d").date()
            except (KeyError, ValueError):
                month_end = date(year, month, calendar.monthrange(year, month)[1])
            cashflow_day = min(15, month_end.day)
            signed_cashflows.append((date(year, month, cashflow_day), -net_deposit))

        signed_cashflows.append((today_date, total_account_value))

        xirr_value = compute_xirr(signed_cashflows)
        if xirr_value is None:
            log.warning("Could not compute XIRR from %d monthly cashflow(s) - XIRR row will not be updated.", len(signed_cashflows) - 1)
        else:
            log.info(
                "Computed since-inception XIRR: %.2f%% (%d monthly cashflow(s), current total value %.2f EUR).",
                xirr_value * 100, len(signed_cashflows) - 1, total_account_value,
            )

            lifetime_bonus_total = sum(s["bonus_cashback_contest"] for s in monthly_summaries_as_of.values())
            lifetime_fees_total = sum(s.get("fees", 0.0) for s in monthly_summaries_as_of.values())
            # XIRR Intérêts: lifetime net interest = lifetime gross
            # interest here (no withholding tax on Iuvo at all), summed
            # across every cached monthly summary. Actual waterfall call
            # (switched from Shapley 2026-09-09) happens jointly with
            # Cash drag further below, once missed_earnings is available.
            lifetime_gross_interest = sum(s["gross_interest_received"] for s in monthly_summaries_as_of.values())

    # Weighted-average invested/non-invested balances for the reporting
    # month (Sheet rows "solde investi"/"solde non investi"), rewritten
    # 2026-09-11: previously a plain point-in-time snapshot (see the
    # module-level label constants' docstring for why a real day-by-day
    # average isn't achievable) - now a genuine (opening + closing) / 2
    # month-long average for both sides. Computed BEFORE Cash drag below
    # (moved 2026-09-11) so Cash drag's own cash_weight/monthly_yield_rate
    # can reuse these two AVERAGES instead of mixing an averaged cash
    # figure with `total_invested` (a raw point-in-time value):
    #   - "non investi": the month's own real opening/closing wallet
    #     balance, straight from the account-statement endpoint (same
    #     figures reused for this month's Cash drag below).
    #   - "investi": the closing side is `total_invested` (already
    #     reconstructed/live above); the opening side is the invested
    #     balance at the END of the PREVIOUS cached month, reconstructed
    #     via the same backward-from-today's-live-total trick (see
    #     _invested_balance_at_month_end()) - or 0.0 if the reporting
    #     month IS the account's very first active month (nothing was
    #     invested before inception).
    avg_invested_balance = None
    avg_non_invested_balance = None
    if monthly_summaries and today_month_key in monthly_summaries:
        this_month_summary = monthly_summaries[today_month_key]
        avg_non_invested_balance = (this_month_summary["opening_balance"] + this_month_summary["closing_balance"]) / 2

        sorted_months = sorted(monthly_summaries)
        month_index = sorted_months.index(today_month_key)
        if month_index > 0:
            invested_opening = _invested_balance_at_month_end(monthly_summaries, balance_data["total"], sorted_months[month_index - 1])
        else:
            # Assumes this is the account's real inception month, not just the first month the cache
            # happens to cover - if the cache started later than the real account creation, this month's
            # avg_invested_balance would be slightly overstated (caveat, not fixed - no earlier data exists).
            invested_opening = 0.0
        avg_invested_balance = (invested_opening + total_invested) / 2
        log.info(
            "Solde moyen pondéré (mois %s) - investi: %.2f EUR (ouverture %.2f EUR -> clôture %.2f EUR), "
            "non investi: %.2f EUR (ouverture %.2f EUR -> clôture %.2f EUR).",
            today_month_key, avg_invested_balance, invested_opening, total_invested,
            avg_non_invested_balance, this_month_summary["opening_balance"], this_month_summary["closing_balance"],
        )
    elif monthly_summaries is not None:
        # Genuinely missing (not just "cache not built yet" - get_cached_monthly_summaries()
        # always fetches through real_today regardless of REPORT_DATE, so
        # by this point monthly_summaries already covers every month from
        # inception through today, cache or not) - only happens if the
        # reporting month predates the account's own real inception month
        # (e.g. a backfill target set before the account existed).
        log.warning("No monthly summary cached for %s (predates the account's own inception?) - 'solde investi'/'solde non investi' will not be updated.", today_month_key)

    if daily_balances is not None:
        month_start = today_date.replace(day=1)
        daily_invested = daily_balances.average("invested", month_start, today_date)
        daily_wallet = daily_balances.average("wallet", month_start, today_date)
        if daily_invested is not None and daily_wallet is not None:
            avg_invested_balance, avg_non_invested_balance = daily_invested, daily_wallet
            log.info(
                "Solde moyen pondéré journalier (%s -> %s) - investi: %.2f EUR, non investi: %.2f EUR.",
                month_start, today_date, avg_invested_balance, avg_non_invested_balance,
            )

    # Cash drag/Rendements % brut's DENOMINATOR uses the PREVIOUS calendar
    # month's average balances, not this month's - added 2026-09-15. Iuvo
    # pays interest with a one-month lag (a given month's accrued interest
    # is only credited/visible the FOLLOWING month), so the interest
    # actually received in the reporting month was earned by whatever
    # capital was invested during the PRIOR month, not this one. The
    # NUMERATOR (monthly_gross_interest/bonus below, both from the
    # reporting month's OWN summary) deliberately stays on THIS month.
    # Deliberately a SEPARATE pair of averages from avg_invested_balance/
    # avg_non_invested_balance above (which stays THIS month - it feeds
    # the standalone "solde investi"/"solde non investi" Sheet rows,
    # unrelated to this fix). Built the exact same (opening + closing) / 2
    # way, just shifted one month back: the previous month's own cached
    # summary gives its wallet opening/closing directly, and its invested
    # opening/closing are the reconstructed invested balances at the end
    # of the two months before the reporting one (see
    # _invested_balance_at_month_end()).
    avg_invested_prev_month = None
    avg_non_invested_prev_month = None
    if monthly_summaries and today_month_key in monthly_summaries:
        sorted_months = sorted(monthly_summaries)
        month_index = sorted_months.index(today_month_key)
        if month_index > 0:
            prev_month_key = sorted_months[month_index - 1]
            prev_summary = monthly_summaries[prev_month_key]
            avg_non_invested_prev_month = (prev_summary["opening_balance"] + prev_summary["closing_balance"]) / 2
            prev_invested_closing = _invested_balance_at_month_end(monthly_summaries, balance_data["total"], prev_month_key)
            if month_index > 1:
                prev_invested_opening = _invested_balance_at_month_end(monthly_summaries, balance_data["total"], sorted_months[month_index - 2])
            else:
                # The previous month IS the account's first cached (assumed inception) month - nothing was invested before it.
                prev_invested_opening = 0.0
            if prev_invested_closing is not None and prev_invested_opening is not None:
                avg_invested_prev_month = (prev_invested_opening + prev_invested_closing) / 2
                log.info(
                    "Solde moyen pondéré (mois N-1 %s, dénominateur du rendement) - investi: %.2f EUR "
                    "(ouverture %.2f EUR -> clôture %.2f EUR), non investi: %.2f EUR.",
                    prev_month_key, avg_invested_prev_month, prev_invested_opening, prev_invested_closing,
                    avg_non_invested_prev_month,
                )
        else:
            # The reporting month is the account's first cached month - there's no N-1 to divide by.
            log.warning(
                "No previous month cached before %s - Cash drag/'Rendements %% brut' will not be updated "
                "(they now divide by the PREVIOUS month's average balances, see comment above).",
                today_month_key,
            )

    if daily_balances is not None:
        prev_start, prev_end = previous_month_range(today_date)
        daily_invested_prev = daily_balances.average("invested", prev_start, prev_end)
        daily_wallet_prev = daily_balances.average("wallet", prev_start, prev_end)
        if daily_invested_prev is not None and daily_wallet_prev is not None:
            avg_invested_prev_month, avg_non_invested_prev_month = daily_invested_prev, daily_wallet_prev
            log.info(
                "Solde moyen pondéré journalier (mois N-1 %s -> %s, dénominateur du rendement) - investi: %.2f EUR, non investi: %.2f EUR.",
                prev_start, prev_end, avg_invested_prev_month, avg_non_invested_prev_month,
            )

    if avg_invested_prev_month is not None and (avg_invested_prev_month + avg_non_invested_prev_month) > 0:
        # Both averages are 0 for any backfilled month before the account's real inception (nothing invested/held yet) - guard against ZeroDivisionError there.
        cash_weight = avg_non_invested_prev_month / (avg_non_invested_prev_month + avg_invested_prev_month)
        monthly_gross_interest = (monthly_summaries_as_of.get(today_month_key) or {}).get("gross_interest_received", 0.0)
        monthly_yield_rate = (
            monthly_gross_interest / avg_invested_prev_month
            if avg_invested_prev_month > 0 else 0.0
        )
        cash_drag_brut_value = cash_weight * monthly_yield_rate
        # Iuvo has no withholding-tax transaction type at all (see module
        # docstring) - net interest always equals gross here, so "Cash
        # drag net" is identical to "Cash drag brut", not a placeholder.
        cash_drag_net_value = cash_drag_brut_value
        log.info(
            "Computed Cash drag: brut=net=%.2f%% (avg non-invested balance %.2f EUR, cash weight %.2f%%, monthly yield %.2f%%).",
            cash_drag_brut_value * 100, avg_non_invested_prev_month, cash_weight * 100, monthly_yield_rate * 100,
        )

        # Monthly gross-yield waterfall ("Rendements % brut" block, added
        # 2026-09-14) - the non-annualized, this-month-only sibling of the
        # since-inception XIRR waterfall below. See
        # shared/monthly_yield_waterfall.py's module docstring for why
        # this is a plain division (no IRR-solving needed). Iuvo has no
        # separate withholding-tax or platform-fee transaction type
        # (both brut % hardcoded 0.0, same reasoning as
        # taxes_xirr_contribution/frais_xirr_contribution above).
        monthly_bonus = (monthly_summaries_as_of.get(today_month_key) or {}).get("bonus_cashback_contest", 0.0)
        monthly_fees = (monthly_summaries_as_of.get(today_month_key) or {}).get("fees", 0.0)
        avg_total_balance_month = avg_invested_prev_month + avg_non_invested_prev_month
        missed_earnings_month = cash_drag_brut_value * avg_total_balance_month
        monthly_yield_steps = [
            ("Intérêts brut %", monthly_gross_interest + missed_earnings_month),
            ("Cash drag brut %", -missed_earnings_month),
            ("Bonus brut %", monthly_bonus),
            ("Frais brut %", -monthly_fees),
            ("Taxes brut %", 0.0),
        ]
        monthly_yield_shares = compute_monthly_yield_shares(
            avg_total_balance_month, monthly_yield_steps, log=log, log_context="Iuvo",
        )
        rendement_brut_value = sum(v for v in monthly_yield_shares.values() if v is not None)
        log.info(
            "Monthly gross-yield waterfall shares: Rendements %% brut=%.2f%% %r",
            rendement_brut_value * 100, {k: round(v * 100, 4) for k, v in monthly_yield_shares.items() if v is not None},
        )

    # Lifetime shares don't need the previous month's balances (first month of the account).
    if xirr_value is not None and signed_cashflows is not None and total_invested > 0:
        avg_idle_cash_lifetime = compute_average_idle_cash(monthly_summaries_as_of)
        # Time-weighted like the idle cash: end-of-period total_invested understates the yield on a fast-growing account.
        avg_invested_lifetime = compute_average_invested(monthly_summaries_as_of, monthly_summaries, balance_data["total"])
        if avg_invested_lifetime is None or avg_invested_lifetime <= 0:
            avg_invested_lifetime = total_invested
        if daily_balances is not None:
            daily_idle_lifetime = daily_balances.average("wallet", daily_balances.inception_day, today_date)
            daily_invested_lifetime = daily_balances.average("invested", daily_balances.inception_day, today_date)
            if daily_idle_lifetime is not None and daily_invested_lifetime is not None and daily_invested_lifetime > 0:
                avg_idle_cash_lifetime, avg_invested_lifetime = daily_idle_lifetime, daily_invested_lifetime
        cash_weight_lifetime = avg_idle_cash_lifetime / (avg_idle_cash_lifetime + avg_invested_lifetime)
        lifetime_interest_total = sum(s["gross_interest_received"] for s in monthly_summaries_as_of.values())
        lifetime_yield_rate = lifetime_interest_total / avg_invested_lifetime
        cash_drag_lifetime_total = cash_weight_lifetime * lifetime_yield_rate
        missed_earnings = cash_drag_lifetime_total * (avg_idle_cash_lifetime + avg_invested_lifetime)

        # Waterfall decomposition (switched from Shapley 2026-09-09,
        # see shared/xirr_waterfall.py's module docstring for why) -
        # Taxes excluded from the steps (hardcoded 0.0, Iuvo has no
        # withholding tax). No withholding tax
        # here, so lifetime_gross_interest already is the net figure.
        # Fees (FEE_TRANS_TYPES) are a real, if never seen yet, step.
        steps = [
            ("XIRR Intérêts", lifetime_gross_interest + missed_earnings),
            ("XIRR Cash drag", -missed_earnings),
            ("XIRR Bonus", lifetime_bonus_total),
            ("XIRR Frais", -lifetime_fees_total),
        ]
        waterfall_shares = compute_waterfall_xirr_shares(
            signed_cashflows[:-1], today_date, total_account_value, steps,
            log=log, log_context="Iuvo",
        )
        bonus_xirr_contribution = waterfall_shares.get("XIRR Bonus")
        frais_xirr_contribution = waterfall_shares.get("XIRR Frais") or 0.0
        cash_drag_xirr_contribution = waterfall_shares.get("XIRR Cash drag")
        interest_xirr_contribution = waterfall_shares.get("XIRR Intérêts")
        log.info(
            "XIRR Waterfall shares (since-inception, avg idle cash %.2f EUR, missed earnings ~%.2f EUR): %r",
            avg_idle_cash_lifetime, missed_earnings, {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
        )

    # literal, a LIVE-only snapshot; the date-filtered account-statement
    # endpoint has no balance field either (2026-08-06 investigation) -
    # skip total for a backfilled month.
    fill_current_month_amounts(platform="Iuvo", amounts=amounts, skip_total=not current_month)

    # "XIRR"/"Cash drag" and the XIRR Bonus/Cash drag/Taxes-Frais/Intérêts
    # pie-chart shares - only included when actually computed.
    # UPDATED 2026-08-18: "XIRR Intérêts" sits right after "XIRR
    # Taxes/Frais" (mirrors Bienprêter's/Afranga's own block layout) - this
    # pushes the block one row taller than it was before (platform_row+10
    # through +14 previously), so `max_rows` is bumped 15 -> 16 to keep the
    # search bounded before the next platform block. IMPORTANT: a "XIRR
    # Intérêts" row must exist in the Iuvo block on the sheet itself (right
    # after "XIRR Taxes/Frais") for this new value to actually land
    # somewhere - this script fills an existing row by label, it doesn't
    # insert new labelled rows into this block.
    bonus_breakdown = {"Bonus": interest_totals["bonus_cashback_contest"]}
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
    if xirr_value is not None:
        bonus_breakdown["XIRR Taxes"] = taxes_xirr_contribution
    if frais_xirr_contribution is not None:
        bonus_breakdown["XIRR Frais"] = frais_xirr_contribution
    if interest_xirr_contribution is not None:
        bonus_breakdown["XIRR Intérêts"] = interest_xirr_contribution
    if avg_invested_balance is not None:
        bonus_breakdown[INVESTED_BALANCE_LABEL] = avg_invested_balance
    if avg_non_invested_balance is not None:
        bonus_breakdown[NON_INVESTED_BALANCE_LABEL] = avg_non_invested_balance
    if bonus_breakdown:
        fill_current_month_bonus_breakdown(platform="Iuvo", breakdown=bonus_breakdown)

    if current_month:
        fill_geographic_repartition_amounts(with_countries(balance_data["originators"], fetch_originator_countries()), platform="Iuvo")
        fill_geographic_repartition_uninvested_amount("Iuvo", balance_data["available_funds"])

        # Own try/except: the "durée" tab is a secondary view, its failure
        # must not fail the whole run.
        try:
            rates = RateWeights()
            fill_remaining_duration_amounts(
                "Iuvo", aggregate_remaining_durations(session, session_token, today_date, rates=rates), rates=rates
            )
        except Exception:
            log.exception("Failed to update the 'durée' sheet for Iuvo.")
        else:
            # Only when the durations were fetched: an empty `rates` would wipe the base-term rows of "taux".
            try:
                fill_rate_amounts("Iuvo", rates)
            except Exception:
                log.exception("Failed to update the 'taux' sheet for Iuvo.")


if __name__ == "__main__":
    run()
    exit_if_login_failed()