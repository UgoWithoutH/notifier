"""Afranga portfolio diversification (by loan originator) fetcher.

Logs into afranga.com via pure HTTP (email/password + a single-field Google
Authenticator TOTP code, form-urlencoded POSTs against a Laravel CSRF `_token`
- unlike Swaper/Lendermarket/PeerBerry's JSON APIs) and fetches every active
investment from the "My investments" (https://afranga.com/profile/my-investments)
page, then groups them by loan originator and sums the outstanding
(remaining) investment amount per originator. No email is sent - the
amounts are just logged and handed to fill_current_month_amounts() (see
google_sheet.py) so they can be filled into a Google Sheet, mirroring
peerberry_diversification.py / lendermarket_diversification.py.

Auth flow verified 2026-07-18 via a real browser network capture:
  1. GET https://afranga.com/login -> parse the `_token` hidden input value
     out of the HTML form (regex only - no bs4 installed, same approach as
     bienpreter_diversification.py).
  2. POST https://afranga.com/login  form-urlencoded body
     `_token=<token>&email=<email>&password=<password>` -> 200, same URL
     (a normal Laravel form re-render, not a redirect) if 2FA is required
     next.
  3. If 2FA is enabled, parse a (possibly different) `_token` out of the
     2FA page's HTML, then POST https://afranga.com/2fa/verify
     form-urlencoded body `_token=<token>&one_time_password=<TOTP code>` ->
     200, redirects to https://afranga.com/profile/overview on success.
  4. From then on the session's cookies (a Laravel `XSRF-TOKEN` + session
     cookie pair, handled transparently by `requests.Session()`) are enough
     for every subsequent authenticated GET - no bearer token, no extra
     headers needed.

Investments come from the redesigned "My investments" page's JSON API
(verified live 2026-10-12; the old HTML `/refresh` fragment now 404s):
`GET https://afranga.com/profile/my-investments/api/rows?limit=<10|25|50>&page=N`
returns `{cards: [...], last_page}` - each card has `originator.name` and
`invested.value` (the outstanding/still-invested capital, cross-checked
against the overview's "Invested Funds"). Any other `limit` value returns
HTTP 400, so pages are walked until `last_page`. No CSRF token needed.

Also fetches this calendar month's "Gross interest received" and
"Withholding Tax" from the Account Statement page
(https://afranga.com/profile/account-statement) - see
fetch_current_month_statement_totals() below, same idea as
swaper_diversification.fetch_current_month_interest_received() /
loanch_diversification.fetch_current_month_statement_totals().

(Update 2026-12-03: the overview page was redesigned - the balance is now the
`<span class="db-number">` of the `data-role="db-card-uninvested"` card; the
Livewire `walletUninvestedLiveWire` id below is kept only as a fallback.)

Also fetches the account's uninvested wallet balance ("non investi" row
added 2026-08-10 under Afranga's block in "Répartition géographique") -
found live 2026-08-10 on the /profile/overview page (the same page
login() lands on): a Livewire component
`id="walletUninvestedLiveWire"` renders "€ 4.60" right next to a
"Balance:" label (also mirrored, same value, in the mobile nav menu) -
see fetch_uninvested_balance() below. Cross-checked against the same
page's "Account Balance" figure (invested total + this uninvested
balance, confirmed to match exactly: 6015.24 + 4.60 = 6019.84).

Also computes a since-inception XIRR (money-weighted return) plus this
month's Cash drag and the XIRR Bonus / XIRR Cash drag / XIRR Taxes/Frais
pie-chart shares, mirroring swaper_diversification.py's own XIRR block -
see that module's docstring for the full methodology. Afranga's own
Account Statement page's "Details" panel (fetched here via the same
`/profile/account-statement/refresh` HTML-fragment endpoint as the
"Transaction Summary" panel, just paginated with a wide date range) gives
every individual dated transaction (with a "direction-in"/"direction-out"
CSS class per row - "in" = debits the uninvested wallet, "out" = credits
it, verified 2026-08-14 against a real account: "Investments in loans"/
"Withdrawn funds" are "in", everything else - "Deposited funds", "Interest
received", "Bonus received", "Cashback bonus", "Registration Bonus",
"Interest/Principal received from early repayment" - is "out"), which
plays the same role here as Swaper's account-entries API rows: the
"Deposited funds"/"Withdrawn funds" rows become the XIRR cashflow list,
and EVERY row (any label) feeds compute_average_idle_cash()'s day-by-day
uninvested-cash reconstruction. Unlike Swaper, Afranga DOES have real
withholding tax (see fetch_statement_totals()'s "withholding_tax" field),
so taxes_xirr_contribution is genuinely computed here (not hardcoded to
0.0) via the same counterfactual-XIRR technique as Cash drag/Bonus: add
back the lifetime withholding tax to today's final value, recompute XIRR,
`taxes_xirr_contribution = xirr_real - xirr_with_taxes_cancelled` - a
NEGATIVE value (same sign convention as Cash drag: a cost already baked
into xirr_real, not a hypothetical gain).

Added 2026-08-18: XIRR Intérêts, the counterfactual XIRR share
attributable to real net interest received since inception (mirrors
bienpreter_diversification.py's own XIRR Intérêts block exactly - same
counterfactual-XIRR pattern as Bonus/Cash drag/Taxes above, just with the
lifetime net interest total - lifetime gross interest received minus
lifetime withholding tax, both already available on
`lifetime_statement_totals` here, no extra fetch needed - subtracted from
today's total account value instead of the lifetime bonus total). This
exists because "Intérêts" was previously only ever a RESIDUAL on the
spreadsheet/dashboard side (XIRR - XIRR Bonus - XIRR Cash drag - XIRR
Taxes/Frais), which can legitimately go negative when the bonus's
counterfactual XIRR share is disproportionately large relative to the
account's real underlying (non-bonus) performance - that's not a bug,
it's the correct signal that the account's return is propped up almost
entirely by the bonus. XIRR Intérêts instead gives a genuine,
independently-measured figure (same category of computation as
Bonus/Taxes, not a derived leftover), so the two can be compared/sanity-
checked against each other on the sheet/dashboard side. As with
Bienprêter, a "XIRR Intérêts" row must already exist in the Afranga block
on the sheet itself (right after "XIRR Taxes/Frais") for this new value to
land anywhere - fill_current_month_bonus_breakdown() fills an existing row
by label, it doesn't insert new labelled rows. `max_rows` is bumped
18 -> 19 to keep the search bounded past this now-taller block.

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
single "XIRR Taxes/Frais" share into "XIRR Taxes" (withholding tax only)
and "XIRR Frais" - Afranga has NO platform-fee concept distinct from
withholding tax (no such data source exists on this platform), so "XIRR
Frais" is hardcoded to 0.0 here, not computed via Shapley. Note "XIRR Cash
drag" here is the LIFETIME (since-inception) share, distinct from the
plain monthly "Cash drag" row above, which is unchanged.

UPDATE 2026-12-16 (live audit, 110 Details rows + the lifetime summary):
every label seen is classified (see _OUTSTANDING_NEUTRAL_LABELS and
_SUMMARY_NEUTRAL_LABELS). A Details or Transaction Summary label that is not
(e.g. "Cancellation fee", a fee, a new bonus type) is now reported (log.warning
+ e-mail, see shared/flow_types.py) instead of being silently dropped.

Required env vars:
    AFRANGA_EMAIL, AFRANGA_PASSWORD    -> Afranga account credentials
Optional:
    AFRANGA_TOTP_SECRET                -> base32 secret used to set up
                                           Google Authenticator, needed if
                                           2FA is enabled on the account
    GOOGLE_SHEET_ID, GOOGLE_CREDENTIALS -> used to write this month's totals to
                                           the Google Sheet via
                                           fill_current_month_amounts() (see
                                           google_sheet.py)
"""

import os
import re
import html
import sys
import logging
import time
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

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
from shared.html_forms import extract_hidden_inputs
from shared.remaining_duration import (
    RateWeights,
    base_term_between,
    base_term_from_days,
    overdue_months_and_days,
    remaining_months_and_days,
)
from shared.report_date import get_report_now, is_current_month
from shared.retry import retry_call
from shared.session_cache import get_or_refresh_session
from shared.state import load_state, save_state
from shared.weighted_average import INVESTED_BALANCE_LABEL, NON_INVESTED_BALANCE_LABEL, compute_time_weighted_average
from shared.monthly_yield_waterfall import compute_monthly_yield_shares
from shared.xirr import compute_xirr
from shared.xirr_waterfall import compute_waterfall_xirr_shares

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("afranga_diversification")

LOGIN_URL = "https://afranga.com/login"
TWO_FA_URL = "https://afranga.com/2fa/verify"
# Page shown when logins from new devices are suspended after several wrong passwords / codes.
SUSPENDED_URL = "https://afranga.com/login/open"
PROFILE_OVERVIEW_URL = "https://afranga.com/profile/overview"
MY_INVESTMENTS_URL = "https://afranga.com/profile/my-investments"
ROWS_API_URL = "https://afranga.com/profile/my-investments/api/rows"
ROWS_API_LIMIT = 50  # largest accepted value (10/25/50); others return 400
STATEMENT_PAGE_URL = "https://afranga.com/profile/account-statement"
STATEMENT_DATA_URL = "https://afranga.com/profile/account-statement/data"
BONUS_CASHBACK_HISTORY_URL = "https://afranga.com/profile/bonus-cashback/history"
MAX_LIMIT = 100  # largest per_page offered by the page's own dropdown (10/25/50/100; others redirect to HTML)
# Cache of every Account Statement "Details" row ever fetched (see
# get_cached_account_details() below) - same incremental-fetch idea as
# swaper_diversification.XIRR_CASHFLOWS_STATE_FILE, avoids re-fetching the
# account's entire history on every monthly run.
SESSION_STATE_FILE = Path(__file__).parent / "afranga_diversification_session_state.json"
XIRR_CASHFLOWS_STATE_FILE = Path(__file__).parent / "afranga_xirr_cashflows_state.json"
XIRR_CASHFLOWS_STATE_DEFAULT = {"cashflows": [], "all_entries": [], "last_fetched_date": None}
# Rows can be posted days after their own date, so re-fetch this many days before the cache frontier.
XIRR_CACHE_OVERLAP_DAYS = 30
# XIRR is a since-inception money-weighted return (not per-month) - this
# start date is early enough to cover any real account's full history.
XIRR_HISTORY_START_DATE = date(2000, 1, 1)
# Afranga's own "Current Month" quick filter on the Account Statement page
# (verified 2026-07-10 by capturing its request) uses the CURRENT calendar
# month up to TODAY (createdAt[from] = 1st of the month, createdAt[to] =
# today) - same "this month, not the full month" semantics as Swaper's
# equivalent filter. Pin the timezone explicitly (rather than relying on the
# executing machine's local clock, e.g. UTC on a CI runner) so "today"/"this
# month" are computed in the account's own local time.
REPORT_TIMEZONE = ZoneInfo("Europe/Paris")

AFRANGA_EMAIL = os.environ.get("AFRANGA_EMAIL")
AFRANGA_PASSWORD = os.environ.get("AFRANGA_PASSWORD")
AFRANGA_TOTP_SECRET = os.environ.get("AFRANGA_TOTP_SECRET")

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
}

def _extract_csrf_token(html: str) -> str:
    token = extract_hidden_inputs(html).get("_token")
    if not token:
        raise RuntimeError("Could not find the CSRF _token in the page HTML.")
    return token


def _check_not_suspended(response: requests.Response) -> None:
    if response.url.rstrip("/") == SUSPENDED_URL:
        raise RuntimeError(
            "Afranga has suspended logins from new devices after several wrong passwords or codes: check "
            f"AFRANGA_PASSWORD / AFRANGA_TOTP_SECRET, then ask for the e-mail link on {SUSPENDED_URL}."
        )


def login(session: requests.Session) -> None:
    """Log in to Afranga using AFRANGA_EMAIL/PASSWORD (and
    AFRANGA_TOTP_SECRET if 2FA is enabled). See the module docstring for
    the full flow, verified 2026-07-18 via a real browser network capture.
    """
    log.info("Fetching the login page for a fresh CSRF token...")
    r = session.get(LOGIN_URL, headers=_HEADERS, timeout=20)
    r.raise_for_status()
    token = _extract_csrf_token(r.text)

    log.info("Submitting credentials...")
    r = session.post(
        LOGIN_URL,
        data={"_token": token, "email": AFRANGA_EMAIL, "password": AFRANGA_PASSWORD},
        headers={**_HEADERS, "Referer": LOGIN_URL, "Origin": "https://afranga.com"},
        timeout=20,
    )
    r.raise_for_status()
    _check_not_suspended(r)

    if r.url.rstrip("/") != LOGIN_URL.rstrip("/"):
        log.info("Logged in successfully (no 2FA prompt), current URL: %s", r.url)
        return

    if "one_time_password" not in r.text:
        raise RuntimeError(f"Still on the login page after submitting credentials, and no 2FA prompt found: {r.url}")

    if not AFRANGA_TOTP_SECRET:
        raise RuntimeError(
            "Afranga is asking for a 2FA code but AFRANGA_TOTP_SECRET is not set. "
            "Set it to the base32 secret used to configure Google Authenticator."
        )

    log.info("2FA prompt detected, generating and submitting TOTP code...")
    token = _extract_csrf_token(r.text)
    totp = pyotp.TOTP(AFRANGA_TOTP_SECRET)

    # Diagnostic only (no secret/code values logged): compare Afranga's
    # server-reported clock (Date response header) to our local clock. A
    # real GitHub Actions run rejected the code AND its immediate retry
    # (< 1s apart, i.e. same 30s window both times - see repo memory for
    # details), proving this wasn't a boundary-rollover flake but either a
    # wrong AFRANGA_TOTP_SECRET or clock skew between us and the server.
    server_date_header = r.headers.get("Date")
    if server_date_header:
        try:
            server_time = parsedate_to_datetime(server_date_header)
            skew = (datetime.now(timezone.utc) - server_time).total_seconds()
            log.info("Clock check: local vs. Afranga server Date header skew = %.1fs", skew)
        except Exception:
            pass

    # Try the current 30s window first, then the previous and next ones.
    # A same-window retry is a no-op (proven by the GH Actions log above),
    # so genuine resilience against clock skew requires trying adjacent
    # windows with distinct code values, not re-calling totp.now().
    now = time.time()
    candidates = [totp.at(now), totp.at(now - 30), totp.at(now + 30)]
    r = None
    for attempt, code in enumerate(candidates, start=1):
        r = session.post(
            TWO_FA_URL,
            data={"_token": token, "one_time_password": code},
            headers={**_HEADERS, "Referer": LOGIN_URL, "Origin": "https://afranga.com"},
            timeout=20,
        )
        r.raise_for_status()
        _check_not_suspended(r)
        # A rejected code stays on the 2FA page; success redirects to the profile.
        if r.url.rstrip("/") not in (LOGIN_URL.rstrip("/"), TWO_FA_URL.rstrip("/")):
            break
        log.info("TOTP code rejected (attempt %d/%d)...", attempt, len(candidates))
        # Laravel re-renders the 2FA form on every rejected submission with
        # a FRESH `_token` - reusing the stale one on the next attempt would
        # get rejected regardless of whether the TOTP code itself is right
        # (confirmed root cause of a real GitHub Actions failure where all 3
        # distinct candidate codes were rejected). Re-extract it before the
        # next attempt, if there is one.
        if attempt < len(candidates):
            try:
                token = _extract_csrf_token(r.text)
            except RuntimeError:
                log.warning("Could not refresh the CSRF _token after a rejected TOTP attempt; reusing the previous one.")
    else:
        raise RuntimeError("Afranga rejected the TOTP code (still on the login / 2FA page).")

    log.info("Logged in successfully, current URL: %s", r.url)


_MATURITY_RE = re.compile(r"Maturity\s+(\d{2})\.(\d{2})\.(\d{4})")
_LISTING_DATE_RE = re.compile(r"Listing date\s+(\d{2})\.(\d{2})\.(\d{4})")
_LOAN_TERM_RE = re.compile(r"Loan Term\s+(\d+)\s*([md])\b", re.IGNORECASE)  # "Loan Term 36m."
# One payment-schedule row of the panel: "Due Date dd.mm.yyyy ... Status <X>"
# (X is "Paid" or "Scheduled" in everything seen live; the Status word is
# followed by "Payment Date" or the next "Due Date").
_SCHEDULE_ROW_RE = re.compile(
    r"Due Date\s+(\d{2})\.(\d{2})\.(\d{4})\b.*?\bStatus\s+([A-Za-z][A-Za-z ]*?)\s+(?:Payment Date|Due Date|The proceeds|KIIS|$)"
)
_CARD_RATE_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*%")  # "16% · 32m left" (annual interest rate, in percent)
_MONTHS = {m: i for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), start=1)}
_CARD_DATE_RE = re.compile(r"(\d{1,2})\s+([A-Za-z]{3})[a-z]*\.?\s+(\d{4})")


def _parse_card_date(text: str | None) -> date | None:
    """Parse the card's "15 Nov 2026" next-payment date (English locale)."""
    match = _CARD_DATE_RE.search(text or "")
    if not match or match.group(2).title() not in _MONTHS:
        return None
    return date(int(match.group(3)), _MONTHS[match.group(2).title()], int(match.group(1)))


def fetch_loan_dates(session: requests.Session, panel_url: str, today: date) -> tuple:
    """(maturity, earliest_unpaid_due, base_term) of a loan, read from its
    investment panel (dates are date | None; base_term is the loan's original
    (months, days) term, see _panel_base_term). Maturity is the "Maturity dd.mm.yyyy" field
    (verified live 2026-10-16) - the card's own "32m left" label only has
    month precision. earliest_unpaid_due is the oldest payment-schedule row
    already due before `today` whose Status isn't "Paid" (None when there is
    none; only "Paid"/"Scheduled" rows were seen live, so the late status
    wording itself is not verified)."""
    r = session.get(
        panel_url,
        headers={**_HEADERS, "X-Requested-With": "XMLHttpRequest"},
        timeout=20,
    )
    r.raise_for_status()
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r.text))
    maturity = None
    match = _MATURITY_RE.search(text)
    if match:
        day, month, year = (int(g) for g in match.groups())
        maturity = date(year, month, day)
    unpaid_dues = [
        date(int(y), int(mo), int(d))
        for d, mo, y, status in _SCHEDULE_ROW_RE.findall(text)
        if status.strip().lower() != "paid" and date(int(y), int(mo), int(d)) < today
    ]
    return maturity, min(unpaid_dues, default=None), _panel_base_term(text, maturity)


def _panel_base_term(text: str, maturity: date | None) -> tuple | None:
    """Original term of a loan from its panel text: the "Loan Term 36m." field
    (months, or days if suffixed "d"), else "Listing date" -> "Maturity"."""
    match = _LOAN_TERM_RE.search(text)
    if match:
        value = int(match.group(1))
        return (value, 0) if match.group(2).lower() == "m" else base_term_from_days(value)
    match = _LISTING_DATE_RE.search(text)
    if match and maturity is not None:
        day, month, year = (int(g) for g in match.groups())
        return base_term_between(date(year, month, day), maturity)
    return None


def fetch_investments(session: requests.Session) -> list:
    """Fetch every active investment from the "My investments" JSON API
    (redesign verified live 2026-10-12: the old HTML `/refresh` fragment
    now 404s). Returns a list of {"originator", "outstanding", "loan_id",
    "panel_url", "status", "overdue", "next_payment_date", "rate"} dicts
    ("rate" = annual interest rate in percent from the card's "16% · 32m
    left" label, None if absent).

    Late/default signals (verified live 2026-10-16 on a portfolio with only
    current loans, so the late/default values themselves are inferred from
    the page's own template/filters): `status.label` ("Current" for all
    three loans; the page filters on Current / 1-15 / 16-30 / 31-60 / 60+
    days late), `next_payment.overdue` (bool; the page then displays
    "Overdue since <next_payment.date>"), and `next_payment.date` ("15 Nov
    2026"). No default status is exposed by the list - a "default" word in
    `status.label` is the (unverified) assumption used for it.
    """
    investments = []
    page = 1
    while True:
        log.info("Requesting My investments rows API (page %d)...", page)
        r = session.get(
            ROWS_API_URL,
            params={"limit": str(ROWS_API_LIMIT), "page": str(page)},
            headers={**_HEADERS, "Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
            timeout=20,
        )
        log.info("My investments rows API response: status=%s", r.status_code)
        if not r.ok:
            raise RuntimeError(f"My investments rows API returned status {r.status_code}")

        payload = r.json()
        for card in payload.get("cards") or []:
            invested = card.get("invested") or {}
            next_payment = card.get("next_payment") or {}
            rate_match = _CARD_RATE_RE.search(invested.get("meta") or "")
            investments.append(
                {
                    "originator": (card.get("originator") or {}).get("name") or "Unknown",
                    "outstanding": float(invested.get("value") or 0.0),
                    "loan_id": card.get("loan_id"),
                    "panel_url": card.get("panel_url"),
                    "status": (card.get("status") or {}).get("label") or "",
                    "overdue": bool(next_payment.get("overdue")),
                    "next_payment_date": _parse_card_date(next_payment.get("date")),
                    "rate": float(rate_match.group(1).replace(",", ".")) if rate_match else None,
                }
            )

        if page >= int(payload.get("last_page") or 1):
            break
        page += 1

    log.info("Fetched %d active investment(s) from the My investments rows API.", len(investments))
    return investments


def _parse_amount(text: str) -> float:
    """Parse a "€ 1 234.56"-formatted amount into a float."""
    if not text:
        return 0.0
    cleaned = text.replace("€", "").replace("\xa0", "").replace(" ", "").strip()
    cleaned = re.sub(r"[^\d.]", "", cleaned)
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def fetch_uninvested_balance(session: requests.Session) -> float:
    """Fetch the wallet's uninvested balance ("non investi") from the
    /profile/overview page's Livewire component. See module docstring."""
    r = session.get(PROFILE_OVERVIEW_URL, headers=_HEADERS, timeout=20)
    r.raise_for_status()

    # Redesigned overview (verified live 2026-12-03): an "Uninvested funds" KPI card
    # (data-role="db-card-uninvested") holding `<span class="db-number">€ 0.00</span>`.
    match = re.search(
        r'data-role="db-card-uninvested".*?class="db-number"[^>]*>\s*€\s*([\d\s\xa0.,]+?)\s*<',
        r.text,
        re.DOTALL,
    ) or re.search(r'id="walletUninvestedLiveWire"[^>]*>\s*€\s*([\d\s\xa0.,]+?)\s*<', r.text)
    if not match:
        raise RuntimeError("Could not find the uninvested wallet balance ('db-card-uninvested') on the profile overview page.")
    return _parse_amount(match.group(1))


def _clean_originator_name(name: str) -> str:
    return re.sub(r"\s*logo$", "", name or "Unknown", flags=re.IGNORECASE).strip()


ORIGINATORS_PAGE_URL = "https://go.afranga.com/loan-originators?lang=en"
ORIGINATOR_COUNTRY_RE = re.compile(
    r'alt="([^"]+?) logo"[^>]*>\s*</div><div class="mp-td mp-td-muted is--col-country">([^<]+)<'
)


def _fetch_originator_rows() -> list:
    """(originator, country) of Afranga's public "Loan originators" page (no login; verified live 2026-12-01: the
    logo's alt text is "<originator> logo", followed by a "Country" cell). Best effort: [] on any error."""
    try:
        r = requests.get(ORIGINATORS_PAGE_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
        r.raise_for_status()
    except Exception:
        log.exception("Could not fetch Afranga's public originators page.")
        return []
    return [(html.unescape(name), html.unescape(country).strip())
            for name, country in ORIGINATOR_COUNTRY_RE.findall(r.text)]


def fetch_originator_names() -> list:
    """All originators of the platform, whether they currently have loans or not ([] on any error)."""
    return [name for name, _country in _fetch_originator_rows()]


def fetch_originator_countries() -> dict:
    """{country_name_key(originator): country (French name)}, e.g. Credirect -> Bulgarie. {} on any error."""
    countries = {}
    for name, raw_country in _fetch_originator_rows():
        country = french_country_name(raw_country)
        if country:
            countries[country_name_key(name)] = country
        else:
            log.warning("Unknown Afranga country %r for %s.", raw_country, name)
    return countries


def aggregate_remaining_durations(session: requests.Session, investments: list, today: date, rates=None) -> dict:
    """Group investments by loan originator, then by remaining term as of
    `today` (months, days): {originator: {term: outstanding}}. The panel
    dates are fetched once per loan; investments whose maturity can't be
    determined are skipped (with a warning).

    A late investment (card `next_payment.overdue`) is grouped by how long
    ago its payment was missed instead: the card's "Overdue since" date,
    else the earliest unpaid past-due row of the loan's payment schedule;
    one whose `status.label` mentions "default"/"recovery" (assumed, never
    seen live) is grouped as defaulted. Without any usable past date it
    keeps its remaining term."""
    panel_dates = {}
    result = {}
    for inv in investments:
        originator = _clean_originator_name(inv.get("originator"))
        loan_key = inv.get("loan_id") or inv.get("panel_url")

        def loan_dates():
            if loan_key not in panel_dates:
                try:
                    panel_dates[loan_key] = fetch_loan_dates(session, inv["panel_url"], today)
                except Exception:
                    log.exception("Failed to fetch the panel dates of loan %s.", loan_key)
                    panel_dates[loan_key] = (None, None, None)
            return panel_dates[loan_key]

        status = (inv.get("status") or "").lower()
        is_default = "default" in status or "recovery" in status
        term = None
        if inv.get("overdue") or is_default:
            due = inv.get("next_payment_date") if inv.get("overdue") else None
            if due is None or due >= today:
                due = loan_dates()[1]
            if due is not None:
                term = overdue_months_and_days(today, due, default=is_default)
        if term is None:
            maturity = loan_dates()[0]
            if maturity is None:
                log.warning("No maturity date found for an investment of %s (%.2f EUR) - skipped.", originator, inv.get("outstanding", 0.0))
                continue
            term = remaining_months_and_days(today, maturity)
        durations = result.setdefault(originator, {})
        durations[term] = durations.get(term, 0.0) + inv.get("outstanding", 0.0)
        if rates is not None:
            base_term = loan_dates()[2]
            if base_term is None:
                log.warning("No base term found for an investment of %s (%.2f EUR) - excluded from the 'taux' sheet.", originator, inv.get("outstanding", 0.0))
            rates.add(originator, term, inv.get("outstanding", 0.0), inv.get("rate"), base_term=base_term)
    return result


def aggregate_by_originator(investments: list) -> list:
    """Group investments by loan originator and sum the outstanding
    (remaining) investment amount for each - one entry per originator,
    sorted by amount descending."""
    totals = {}
    for inv in investments:
        originator = _clean_originator_name(inv.get("originator"))
        totals[originator] = totals.get(originator, 0.0) + inv.get("outstanding", 0.0)

    originators = [{"originator": name, "outstanding": amount} for name, amount in totals.items()]
    originators.sort(key=lambda o: o["outstanding"], reverse=True)
    return originators


def _fetch_statement_data(session: requests.Session, start_date: date, end_date: date, page: int, per_page: int) -> dict:
    """One page of the redesigned Account Statement page's JSON endpoint
    (`/profile/account-statement/data`, verified live 2026-11-11; the old
    HTML `/refresh` fragment now 404s). Returns {summary: {opening, rows,
    closing}, rows, total, lastPage, ...}. `per_page` must be 10/25/50/100,
    any other value makes the endpoint redirect to an HTML page."""
    log.info("Requesting Account statement data for %s to %s (page %d)...", start_date, end_date, page)
    r = session.get(
        STATEMENT_DATA_URL,
        params={
            "period": "custom", "from": start_date.isoformat(), "to": end_date.isoformat(),
            "page": str(page), "per_page": str(per_page),
        },
        headers={**_HEADERS, "Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        timeout=20,
    )
    log.info("Account statement data endpoint response: status=%s", r.status_code)
    if not r.ok:
        raise RuntimeError(f"Account statement data endpoint returned status {r.status_code}")
    try:
        return r.json()
    except ValueError as exc:
        raise RuntimeError("Account statement data endpoint did not return JSON (session expired or bad params?).") from exc


def fetch_statement_totals(session: requests.Session, start_date: date, end_date: date) -> dict:
    """Fetch the "Transaction Summary" panel of the Account Statement page
    (https://afranga.com/profile/account-statement) for an arbitrary
    [start_date, end_date] range, via the same HTML-fragment endpoint the
    page's own "Current Month" quick filter uses (same idea as
    swaper_diversification.fetch_statement_totals()). Generalized
    2026-08-14 (was fetch_current_month_statement_totals(), hardcoded to
    the current calendar month - kept below as a thin wrapper) so run()
    can ALSO fetch since-inception ("lifetime") totals, needed to compute
    the XIRR Bonus / XIRR Taxes/Frais / XIRR Intérêts counterfactual
    shares over the SAME since-inception period as XIRR itself.

    Verified against the real account on 2026-07-10 (and re-verified via
    pure HTTP on 2026-07-18):

    1. Clicking "Current Month" on the Account Statement page sends
       `GET https://afranga.com/profile/account-statement/refresh?_token=...&createdAt[from]=<1st of month, dd.mm.yyyy>&createdAt[to]=<today, dd.mm.yyyy>`
       - reproduced here the same way (needs the same `_token` CSRF param
       as fetch_investments(), read from the same `input[name='_token']`
       field, present on this page too).
    2. The response is an HTML fragment (like the my-investments refresh
       endpoint) whose "Transaction Summary" panel has one `<div
       class="row">` per summary line, each with a `.text-18-400-gray`
       label `<div>` and a sibling `.text-18-400` value `<div>` (e.g.
       "Deposited funds" / "€ 500.00"). The "Gross interest received" row's
       label actually reads "Gross interest received (net € X.XX)" (the net
       amount is baked into the label itself) - matched here by stripping
       the "(net ...)" suffix rather than an exact string. "Withholding
       Tax" matches exactly. Confirmed against June 2026 data: Gross
       interest received = 5.51 EUR, Withholding Tax = 0.57 EUR.
    3. Rows are only rendered when non-zero (e.g. they were entirely
       absent when fetching the empty first-10-days-of-July range during
       exploration) - a missing row is treated as 0.0, not an error.
    4. Also parses "Opening balance <date>"/"Closing balance <date>" (the
       first/last summary rows, no "(net ...)" suffix to strip) - the real
       uninvested-cash balance at the start/end of the queried range,
       needed by run() for compute_average_idle_cash()'s "Cash drag"
       reconstruction (same role as Swaper's openingBalance/closingBalance
       API fields). And "Bonus received"/"Cashback bonus"/"Registration
       Bonus" (summed into "bonus_total") - queried over the account's
       full history, this gives the LIFETIME bonus total needed to isolate
       bonus_xirr_contribution the same way as
       swaper_diversification.py's referral_bonus_earned, without having
       to re-sum the (paginated) Details rows for it.
    """
    summary = _fetch_statement_data(session, start_date, end_date, page=1, per_page=10)["summary"] or {}

    parsed_rows = [
        {"label": re.split(r"\(net", row.get("label") or "")[0].strip(), "value": row.get("value")}
        for row in summary.get("rows") or []
    ]
    for key in ("opening", "closing"):
        if summary.get(key):
            parsed_rows.append({"label": summary[key].get("label") or "", "value": summary[key].get("value")})

    log.info("Found %d summary row(s) in the Transaction Summary panel: %r", len(parsed_rows), [r["label"] for r in parsed_rows])

    gross_interest_received = 0.0
    withholding_tax = 0.0
    opening_balance = 0.0
    closing_balance = 0.0
    bonus_total = 0.0
    unknown_labels: dict = {}
    for row in parsed_rows:
        label = row.get("label") or ""
        if label.startswith("Gross interest received"):
            gross_interest_received += _parse_amount(row.get("value"))
        elif label == "Interest received from early repayment":
            gross_interest_received += _parse_amount(row.get("value"))
        elif label == "Withholding Tax":
            withholding_tax = _parse_amount(row.get("value"))
        elif label.startswith("Opening balance"):
            opening_balance = _parse_amount(row.get("value"))
        elif label.startswith("Closing balance"):
            closing_balance = _parse_amount(row.get("value"))
        elif label in ("Bonus received", "Cashback bonus", "Registration Bonus"):
            bonus_total += _parse_amount(row.get("value"))
        elif label not in _SUMMARY_NEUTRAL_LABELS and abs(_parse_amount(row.get("value"))) >= 0.005:
            unknown_labels[label] = f"{row.get('value')} sur {start_date} -> {end_date} - ignoré dans XIRR/rendement"
    report_unknown_flow_types("Afranga", unknown_labels)

    log.info(
        "Parsed statement totals: gross_interest_received=%.2f, withholding_tax=%.2f, "
        "opening_balance=%.2f, closing_balance=%.2f, bonus_total=%.2f",
        gross_interest_received, withholding_tax, opening_balance, closing_balance, bonus_total,
    )
    return {
        "gross_interest_received": gross_interest_received,
        "withholding_tax": withholding_tax,
        "opening_balance": opening_balance,
        "closing_balance": closing_balance,
        "bonus_total": bonus_total,
    }


def fetch_current_month_statement_totals(session: requests.Session) -> dict:
    """Thin wrapper around fetch_statement_totals() for the current
    calendar month (1st of the month through today) - see that function's
    docstring for the endpoint/parsing details."""
    now = get_report_now(REPORT_TIMEZONE)
    return fetch_statement_totals(session, now.replace(day=1).date(), now.date())


def fetch_current_month_bonus_cashback(session: requests.Session) -> float:
    """Fetch this calendar month's paid Bonus Cashback total, by scraping
    the "Recent Completed Campaigns" table on
    https://afranga.com/profile/bonus-cashback/history and summing the
    "Bonus Paid" amount of every row whose "Payout Date" falls within the
    current calendar month (1st of the month through today).

    Discovered on 2026-07-17 via a deeper nav-link crawl (going beyond the
    Account Statement page previously checked) - completely missed before:
    a dedicated "Bonus Cashback Campaigns" page (linked from the profile
    overview page), with lifetime totals ("Total Earned"/"Total Paid"/
    "Pending") plus a per-campaign history table. No JSON API backs this
    page (only marketing/analytics beacons were seen in a network capture)
    - it's server-rendered HTML, so the table itself is scraped here, same
    general approach as the Transaction Summary panel above.

    Table column layout re-verified via pure HTTP on 2026-07-18 by dumping
    the raw `<td>` cells of a real row: Campaign(0), Period(1), Bonus
    Rate(2), Investments(3), Total Invested(4), Bonus Earned(5), Bonus
    Paid(6), Payout Date(7), Action(8) - note this is one column to the
    LEFT of what the `<thead><th>` text list alone would suggest (it has a
    leading blank/icon header with no corresponding data cell), so the
    indices are hardcoded here rather than derived from the header text.

    Unlike Swaper's referral bonus page (a single lifetime total with no
    per-event date), each completed campaign here DOES have its own real
    "Payout Date" (e.g. "2025-09-24"), so a genuine "this month" figure can
    be computed by filtering on it - no lifetime-vs-monthly ambiguity here.
    Verified against the real account on 2026-07-17 (and re-verified via
    pure HTTP on 2026-07-18): only one completed campaign exists so far
    (Lendivo, paid out 2025-09-24, 5.00 EUR), so this month's total is
    correctly 0.00 - a real computed result, not a hardcoded assumption.
    """
    BONUS_PAID_IDX = 6
    PAYOUT_DATE_IDX = 7

    now = get_report_now(REPORT_TIMEZONE)
    start_date = now.replace(day=1).date()
    end_date = now.date()
    log.info("Requesting Bonus Cashback history page to sum this month's (%s to %s) paid bonuses...", start_date, end_date)

    r = session.get(BONUS_CASHBACK_HISTORY_URL, headers=_HEADERS, timeout=20)
    r.raise_for_status()

    table_m = re.search(r"<table[^>]*>(.*?)</table>", r.text, re.DOTALL)
    table_html = table_m.group(1) if table_m else ""
    tbody_m = re.search(r"<tbody[^>]*>(.*?)</tbody>", table_html, re.DOTALL)
    tbody_html = tbody_m.group(1) if tbody_m else ""
    raw_rows = re.findall(r"<tr[^>]*>(.*?)</tr>", tbody_html, re.DOTALL)

    rows = []
    for row_html in raw_rows:
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row_html, re.DOTALL)
        if len(cells) <= max(BONUS_PAID_IDX, PAYOUT_DATE_IDX):
            continue
        bonus_paid_text = re.sub(r"<[^>]+>", " ", cells[BONUS_PAID_IDX])
        bonus_paid_text = re.sub(r"\s+", " ", bonus_paid_text).strip()
        payout_date_text = re.sub(r"<[^>]+>", " ", cells[PAYOUT_DATE_IDX])
        payout_date_text = re.sub(r"\s+", " ", payout_date_text).strip()
        rows.append({"bonusPaid": bonus_paid_text, "payoutDate": payout_date_text})

    log.info("Found %d completed campaign row(s) in the Bonus Cashback history table: %r", len(rows), rows)

    total = 0.0
    for row in rows:
        payout_date_match = re.search(r"\d{4}-\d{2}-\d{2}", row.get("payoutDate") or "")
        if not payout_date_match:
            continue
        payout_date = datetime.strptime(payout_date_match.group(), "%Y-%m-%d").date()
        if start_date <= payout_date <= end_date:
            total += _parse_amount(row.get("bonusPaid"))

    log.info("This month's paid Bonus Cashback total: %.2f EUR", total)
    return total


def _parse_statement_details_rows(data_rows: list) -> list:
    """Convert the `rows` of one /account-statement/data page into
    {"transaction_id", "date" ("YYYY-MM-DD"), "label", "net_amount",
    "direction"} dicts. "label" = the row's `type` ("Deposited funds",
    "Interest received", ...). "direction" is "out" for a row credited to
    the uninvested wallet (`positive`), "in" for one debited from it (same
    convention as the old HTML "direction-in"/"direction-out" CSS class,
    verified 2026-08-14). Cancelled rows are skipped."""
    rows = []
    for row in data_rows:
        if row.get("cancelled"):
            continue
        row_date = _parse_card_date(row.get("date"))
        if row_date is None:
            continue
        rows.append({
            "transaction_id": str(row["transaction_id"]) if row.get("transaction_id") else None,
            "date": row_date.strftime("%Y-%m-%d"),
            "label": row.get("type") or "Unknown",
            "net_amount": _parse_amount(row.get("amount")),
            "direction": "out" if row.get("positive") else "in",
        })
    return rows


def fetch_account_statement_details(session: requests.Session, start_date: date, end_date: date) -> list:
    """Fetch EVERY row of the Account Statement page's transaction list
    within [start_date, end_date], paginated via MAX_LIMIT until the last page -
    same role as swaper_diversification._fetch_account_entries_pages().
    """
    all_rows = []
    page_number = 1
    while True:
        body = _fetch_statement_data(session, start_date, end_date, page=page_number, per_page=MAX_LIMIT)
        page_rows = _parse_statement_details_rows(body.get("rows") or [])
        all_rows.extend(page_rows)
        last_page = int(body.get("lastPage") or 1)
        log.info("Details page %d/%d: %d row(s) found (total=%s).", page_number, last_page, len(page_rows), body.get("total"))
        if page_number >= last_page:
            break
        page_number += 1

    return all_rows


def _cash_delta_for_detail_row(row: dict) -> float:
    """Signed change to the uninvested-cash balance a single Details row
    represents, based on its "in"/"out" direction (see
    _parse_statement_details_rows()) - a row with neither is treated as
    cash-neutral (logged) rather than guessed at."""
    if row["direction"] == "in":
        return -abs(row["net_amount"] or 0.0)
    if row["direction"] == "out":
        return abs(row["net_amount"] or 0.0)
    log.warning("Details row with no direction-in/out class (label=%r) - treating as cash-neutral (0 impact).", row.get("label"))
    return 0.0


def compute_average_idle_cash(rows: list, opening_balance: float, closing_balance: float, start_date: str, end_date: str) -> float:
    """Reconstruct the uninvested-cash balance for EVERY day in
    [start_date, end_date] ("YYYY-MM-DD" strings) from the raw Details rows
    (every transaction label, not just Deposited/Withdrawn funds) and
    return the day-weighted average - same technique and rationale as
    swaper_diversification.compute_average_idle_cash() (see its docstring).
    Falls back to the simple 2-point average if `rows` is empty or the
    dates can't be parsed - never raises.
    """
    if not rows:
        return (opening_balance + closing_balance) / 2

    try:
        start = datetime.strptime(start_date, "%Y-%m-%d").date()
        end = datetime.strptime(end_date, "%Y-%m-%d").date()
    except ValueError:
        return (opening_balance + closing_balance) / 2

    daily_deltas: dict = {}
    for row in rows:
        raw_date = row.get("date")
        if not raw_date:
            continue
        daily_deltas[raw_date] = daily_deltas.get(raw_date, 0.0) + _cash_delta_for_detail_row(row)

    running_balance = opening_balance
    total_balance = 0.0
    day_count = 0
    current = start
    while current <= end:
        running_balance += daily_deltas.get(current.strftime("%Y-%m-%d"), 0.0)
        total_balance += running_balance
        day_count += 1
        current += timedelta(days=1)

    if day_count == 0:
        return (opening_balance + closing_balance) / 2

    if abs(running_balance - closing_balance) > 0.05:
        log.warning(
            "Reconstructed closing balance (%.2f EUR) from all Details rows doesn't match the Summary panel's own "
            "closing balance (%.2f EUR) - the average idle cash below may be slightly off.",
            running_balance, closing_balance,
        )

    return total_balance / day_count


def get_cached_account_details(session: requests.Session, end_date: date) -> tuple:
    """Return `(cashflows, all_rows)` since account inception, fetching
    from the Account Statement "Details" table only the rows NOT already
    cached locally (in XIRR_CASHFLOWS_STATE_FILE) - same incremental-fetch
    idea as swaper_diversification.get_cached_account_cashflows() (see its
    docstring for the full rationale). `cashflows` = "Deposited funds"/
    "Withdrawn funds"-only (for XIRR). `all_rows` = every Details row
    regardless of label, needed by compute_average_idle_cash().

    Re-fetches starting from the cached `last_fetched_date` itself (not the
    day after) so a row booked on that same day, added on Afranga's side
    after the previous run already fetched it, isn't missed - duplicates
    are dropped by de-duplicating on (transaction_id, label, date,
    net_amount): transaction_id ALONE is not a unique row key here (e.g.
    the separate Principal/Interest/Bonus rows of one early repayment all
    share the same transaction_id), so label must be part of the key too.
    """
    state = load_state(XIRR_CASHFLOWS_STATE_FILE, XIRR_CASHFLOWS_STATE_DEFAULT)
    cached_cashflows = state["cashflows"]
    cached_all_rows = state.get("all_entries", [])
    last_fetched_date = (
        datetime.strptime(state["last_fetched_date"], "%Y-%m-%d").date() if state["last_fetched_date"] else None
    )
    start_date = (
        max(XIRR_HISTORY_START_DATE, last_fetched_date - timedelta(days=XIRR_CACHE_OVERLAP_DAYS))
        if last_fetched_date else XIRR_HISTORY_START_DATE
    )

    if start_date > end_date:
        # Cache already covers past end_date (e.g. a live run advanced it,
        # then a backfill run asked for an earlier REPORT_DATE) - skip the
        # fetch instead of sending an inverted start>end range to the API.
        log.info(
            "Cache already covers up to %s (requested end date %s) - skipping fetch, using cached data only.",
            start_date, end_date,
        )
        return cached_cashflows, cached_all_rows

    log.info(
        "Found %d cached XIRR cashflow(s) (last fetched up to %s) - fetching only new Details rows from %s to %s...",
        len(cached_cashflows), state["last_fetched_date"], start_date, end_date,
    )
    new_rows = fetch_account_statement_details(session, start_date, end_date)
    new_cashflows = [row for row in new_rows if row["label"] in ("Deposited funds", "Withdrawn funds")]

    # A single transaction_id can legitimately cover several DISTINCT rows
    # (e.g. an early repayment splits into separate "Principal received from
    # early repayment"/"Interest received from early repayment"/"Bonus
    # received" rows, all sharing one transaction_id) - the label must be
    # part of the dedup key too, or genuinely different rows collapse into
    # one (confirmed live 2026-08-14: reconstructed lifetime closing balance
    # was off by ~350 EUR before this fix).
    seen = set()
    merged_cashflows = []
    for entry in cached_cashflows + new_cashflows:
        key = (entry.get("transaction_id"), entry["label"], entry["date"], entry["net_amount"])
        if key in seen:
            continue
        seen.add(key)
        merged_cashflows.append(entry)

    seen_rows = set()
    merged_all_rows = []
    for row in cached_all_rows + new_rows:
        key = (row.get("transaction_id"), row["label"], row["date"], row["net_amount"])
        if key in seen_rows:
            continue
        seen_rows.add(key)
        merged_all_rows.append(row)

    save_state(XIRR_CASHFLOWS_STATE_FILE, {
        "cashflows": merged_cashflows, "all_entries": merged_all_rows,
        "last_fetched_date": max(end_date, last_fetched_date or end_date).strftime("%Y-%m-%d"),
    })
    log.info(
        "XIRR cashflow cache now holds %d cashflow(s)/%d total row(s) (was %d/%d before this run).",
        len(merged_cashflows), len(merged_all_rows), len(cached_cashflows), len(cached_all_rows),
    )
    return merged_cashflows, merged_all_rows


# Labels whose net_amount moves money FROM the uninvested wallet INTO an
# active loan investment (increases the invested principal, "outstanding").
# Confirmed 2026-08-14 (see the direction-in/out comment above): this is the
# ONLY "in"-direction label that represents a real new investment (the
# other "in" label, "Withdrawn funds", is a cash withdrawal to the bank,
# not an investment).
_OUTSTANDING_INCREASE_LABELS = {"Investments in loans"}
# Labels CONFIRMED to only ever touch the uninvested wallet balance, never
# the invested principal - interest/tax/fees/deposits-withdrawals-to-bank/
# bonuses. Used below to distinguish "known safe to ignore" from "unknown,
# could secretly be a repayment type". DELIBERATELY does NOT include
# "Cancellation fee" - the Transaction Summary panel shows "Interest
# refund/Principal refund from investment cancellation" as one combined
# label, but it's UNVERIFIED whether the Details table always renders a
# SEPARATE "Principal refund..." row alongside "Cancellation fee" for a
# real cancellation, or whether "Cancellation fee" is sometimes the ONLY
# row representing that event - if the latter, silently treating it as
# neutral would leave a cancelled investment's capital stuck in the
# reconstructed outstanding forever, with no warning since it'd be in this
# "known" set. Leaving it OUT so it falls through to the explicit
# unrecognized-label warning below until a real cancellation's Details rows
# are inspected live and this can be classified with confidence.
_OUTSTANDING_NEUTRAL_LABELS = {
    "Deposited funds", "Withdrawn funds", "Withholding Tax",
    "Interest received", "Interest received from early repayment", "Bonus received", "Cashback bonus",
    "Registration Bonus",
}
# Summary-panel labels (after stripping the "(net ...)" suffix) that only move
# capital or cash and therefore don't enter the interest/tax/bonus totals.
_SUMMARY_NEUTRAL_LABELS = {
    "Deposited funds", "Withdrawn funds", "Investments in loans", "Secondary market sales",
    "Principal received", "Principal received from early repayment",
}


def _outstanding_delta_for_label(label: str, net_amount: float) -> float:
    """Signed change to the INVESTED principal ("outstanding", the same
    figure fetch_investments()'s live my-investments table sums for the
    account's CURRENT active investments) that one Details row represents.

    - "Investments in loans" -> +amount (money moves wallet -> loans).
    - Any OTHER label containing "principal" (case-insensitive, e.g.
      "Principal received from early repayment", "Principal refund from
      investment cancellation", or a plain/regular-repayment "Principal
      received" if that exact label is ever seen) -> -amount (money moves
      loans -> wallet) - matched by substring rather than an exhaustive
      exact-label list, since Afranga's own naming convention consistently
      puts the word "Principal" in every principal-moving label seen so
      far, and this is meant to catch a repayment TYPE that hasn't been
      individually observed/hardcoded yet (per the explicit "cover ALL
      repayment types, not just early repayment" requirement).
    - Any label containing "savesmart" (case-insensitive, e.g. "SaveSmart
      early withdrawal(+fee)") -> -amount too - an early exit from an
      invested SaveSmart product also returns capital to the wallet.
    - A label already confirmed to be wallet-only (interest, tax, fees,
      deposits/withdrawals to the bank, bonuses) -> 0 (no effect).
    - Anything else is UNKNOWN - rather than silently treating it as 0 (which
      could silently corrupt a past-date outstanding reconstruction if it
      actually represents an investment/repayment), this logs an explicit
      warning so a genuinely new label gets noticed and classified above.
    """
    if label in _OUTSTANDING_INCREASE_LABELS:
        return abs(net_amount or 0.0)
    lowered = label.lower()
    # "<id> Loan <id> [<originator>] Secondary Market Sale": loan sold on the secondary market, principal leaves the invested balance (cash received at par, verified exact vs live outstanding 2026-10).
    if "principal" in lowered or "savesmart" in lowered or "secondary market sale" in lowered:
        return -abs(net_amount or 0.0)
    if label in _OUTSTANDING_NEUTRAL_LABELS:
        return 0.0
    report_unknown_flow_types(
        "Afranga",
        {label: f"ligne du détail du relevé, {net_amount} EUR - sans effet supposé sur l'encours investi"},
    )
    return 0.0


def reconstruct_outstanding(all_detail_rows: list, end_date: date) -> float:
    """Reconstruct the INVESTED principal ("outstanding") as of an
    arbitrary past `end_date`, by replaying every Details row dated on or
    before that date (in `all_detail_rows`, expected to cover the account's
    FULL history - guaranteed by get_cached_account_details()'s
    incremental cache starting from XIRR_HISTORY_START_DATE) and applying
    _outstanding_delta_for_label() to each. Starts from 0 (before the
    account's first-ever transaction, outstanding is necessarily 0) and
    accumulates forward chronologically (row order in `all_detail_rows`
    doesn't matter - every row's own date is checked individually).
    """
    outstanding = 0.0
    for row in all_detail_rows:
        raw_date = row.get("date")
        if not raw_date:
            continue
        try:
            row_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            continue
        if row_date > end_date:
            continue
        outstanding += _outstanding_delta_for_label(row.get("label") or "", row.get("net_amount"))
    return outstanding


def compute_average_balances(
    all_detail_rows: list, start_date: date, end_date: date,
    invested_closing_anchor: float = None, non_invested_opening_anchor: float = None,
) -> tuple:
    """Day-weighted average INVESTED ("outstanding") and NON-INVESTED
    (wallet cash) balances over [start_date, end_date] - for the "solde
    moyen pondéré investi"/"solde moyen pondéré non investi" Sheet rows
    (added 2026-09-08). Reuses the SAME per-row classifiers as
    reconstruct_outstanding()/compute_average_idle_cash() above
    (_outstanding_delta_for_label/_cash_delta_for_detail_row), just fed
    into the generic shared day-weighted-average helper.

    Without an anchor, the running balance is rebuilt from EVERY event
    since account inception (opening_balance=0.0) - any transaction-label
    misclassification (an unrecognized label, or "Cancellation fee",
    deliberately left unclassified - see _outstanding_delta_for_label's
    docstring) then silently drifts the average forever, never
    self-correcting. When a real anchor IS available, it's used instead to
    bound that drift risk to just THIS period's own events instead of the
    account's entire history:
    - `invested_closing_anchor`: the real LIVE total outstanding as of
      `end_date` (fetch_investments()'s own sum, unrelated to the Details
      ledger) - only meaningful for the real CURRENT month (Afranga has no
      historical equivalent for a past month's invested total). The
      period's own invested events are replayed BACKWARDS from it (opening
      = anchor - net change over the period), so the period's last day is
      always exactly right and only the days before it depend on this
      period's own (much smaller) classification risk.
    - `non_invested_opening_anchor`: the real wallet balance as of
      `start_date` (Account Statement's own "Opening balance" row, same
      value compute_average_idle_cash() anchors "Cash drag" on) - this
      figure IS available for a REPORT_DATE-backfilled past month too (the
      Account Statement endpoint accepts any date range), so callers
      should normally always pass this one. The period's own cash events
      are then replayed FORWARDS from it, exactly like
      compute_average_idle_cash() does.
    Falls back to the old inception-anchored reconstruction wherever an
    anchor isn't passed (None).
    """
    invested_events = []
    non_invested_events = []
    for row in all_detail_rows:
        raw_date = row.get("date")
        if not raw_date:
            continue
        try:
            row_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            continue
        label = row.get("label") or ""
        invested_events.append((row_date, _outstanding_delta_for_label(label, row.get("net_amount"))))
        non_invested_events.append((row_date, _cash_delta_for_detail_row(row)))

    if invested_closing_anchor is not None:
        period_invested_events = [(d, amt) for d, amt in invested_events if start_date <= d <= end_date]
        net_period_change = sum(amt for _, amt in period_invested_events)
        avg_invested = compute_time_weighted_average(
            period_invested_events, start_date, end_date, opening_balance=invested_closing_anchor - net_period_change,
        )
    else:
        avg_invested = compute_time_weighted_average(invested_events, start_date, end_date)

    if non_invested_opening_anchor is not None:
        period_non_invested_events = [(d, amt) for d, amt in non_invested_events if start_date <= d <= end_date]
        avg_non_invested = compute_time_weighted_average(
            period_non_invested_events, start_date, end_date, opening_balance=non_invested_opening_anchor,
        )
    else:
        avg_non_invested = compute_time_weighted_average(non_invested_events, start_date, end_date)

    return avg_invested, avg_non_invested


def _build_since_inception_cashflows_as_of(xirr_cashflow_rows: list, end_date: date) -> list:
    """Real Deposited/Withdrawn funds cashflows, signed and dated, filtered
    to date<=end_date - the shared "real external cashflows so far" list
    used by every XIRR-as-of computation below (no terminal value
    appended yet).
    """
    signed_cashflows = []
    for row in xirr_cashflow_rows:
        try:
            row_date = datetime.strptime(row["date"], "%Y-%m-%d").date()
        except ValueError:
            log.warning("Skipping an XIRR cashflow row with an unparseable date: %r", row)
            continue
        if row_date > end_date:
            continue
        is_deposit = row["label"] == "Deposited funds"
        signed_amount = -row["net_amount"] if is_deposit else row["net_amount"]
        signed_cashflows.append((row_date, signed_amount))
    return signed_cashflows


def _warn_if_wallet_balance_mismatch(all_detail_rows: list, end_date: date, closing_balance_as_of: float) -> None:
    """Cross-check: independently reconstruct the wallet's own cash balance
    (via the SAME per-row direction-in/out deltas compute_average_idle_cash()
    uses) and warn if it diverges >0.05 EUR from Afranga's own reported
    closing_balance_as_of - either a classification gap here or a display
    issue on Afranga's side, so any XIRR-as-of figure built from that
    terminal value shouldn't be trusted blindly.
    """
    reconstructed_wallet_balance = 0.0
    for row in all_detail_rows:
        raw_date = row.get("date")
        if not raw_date:
            continue
        try:
            row_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            continue
        if row_date > end_date:
            continue
        reconstructed_wallet_balance += _cash_delta_for_detail_row(row)
    if abs(reconstructed_wallet_balance - closing_balance_as_of) > 0.05:
        log.warning(
            "Reconstructed wallet balance from all Details rows (%.2f EUR) as of %s doesn't match Afranga's own "
            "reported closing balance (%.2f EUR) for the same date - the terminal value used for this XIRR-as-of "
            "computation may be wrong (missing/misclassified transaction label, or a Summary-panel display issue "
            "on Afranga's side) - don't trust this figure without investigating further.",
            reconstructed_wallet_balance, end_date, closing_balance_as_of,
        )


def compute_xirr_as_of(session: requests.Session, all_detail_rows: list, xirr_cashflow_rows: list, end_date: date):
    """Compute the since-inception XIRR as of an arbitrary past `end_date`
    instead of always "today" - see compute_xirr_block_as_of() below for
    the full pie-chart-breakdown equivalent; this is just the plain XIRR
    figure, kept as its own function for any caller that only needs that.
    Terminal value = reconstruct_outstanding(end_date) + closing balance at
    end_date (via the existing date-range-aware fetch_statement_totals()).
    Returns None if compute_xirr() can't find a solution.
    """
    # closing_balance_as_of used to query from XIRR_HISTORY_START_DATE
    # (2000-01-01) - a multi-decade-wide range that can time out on
    # Afranga's Account Statement endpoint for older backfilled months
    # (same 504 root cause fixed for Swaper on 2026-09-16). closing_balance
    # is a point-in-time snapshot AT end_date, so narrowing the query's
    # start to the account's REAL earliest deposit date (not an arbitrary
    # cutoff) is safe and avoids the multi-decade query.
    deposit_dates_before_end = [
        row["date"] for row in xirr_cashflow_rows
        if row["label"] == "Deposited funds" and row["date"] <= end_date.strftime("%Y-%m-%d")
    ]
    history_start_date = (
        datetime.strptime(min(deposit_dates_before_end), "%Y-%m-%d").date()
        if deposit_dates_before_end else XIRR_HISTORY_START_DATE
    )

    outstanding_as_of = reconstruct_outstanding(all_detail_rows, end_date)
    closing_balance_as_of = fetch_statement_totals(session, history_start_date, end_date)["closing_balance"]
    _warn_if_wallet_balance_mismatch(all_detail_rows, end_date, closing_balance_as_of)

    total_value_as_of = outstanding_as_of + closing_balance_as_of
    signed_cashflows = _build_since_inception_cashflows_as_of(xirr_cashflow_rows, end_date)
    signed_cashflows.append((end_date, total_value_as_of))

    log.info(
        "XIRR as of %s: reconstructed outstanding=%.2f EUR, closing balance=%.2f EUR, total value=%.2f EUR, %d cashflow(s).",
        end_date, outstanding_as_of, closing_balance_as_of, total_value_as_of, len(signed_cashflows),
    )
    return compute_xirr(signed_cashflows)


def compute_xirr_block_as_of(session: requests.Session, all_detail_rows: list, xirr_cashflow_rows: list, end_date: date) -> dict:
    """Compute the FULL XIRR pie-chart block (XIRR, Cash drag, XIRR Bonus,
    XIRR Cash drag, XIRR Taxes, XIRR Frais, XIRR Intérêts) for a BACKFILLED
    (non-current) month, as of that month's own `end_date` - the historical
    equivalent of run()'s live-today block below. Two different time
    scales are used, mirroring the current-month logic exactly:

    - "Cash drag" is a MONTHLY figure (this backfilled month alone, 1st of
      the month through end_date) - its own opening/closing balance and
      gross interest come from fetch_statement_totals() over that monthly
      range, not a lifetime one.
    - Everything else is SINCE-INCEPTION through end_date (same scale as
      XIRR itself), via a Shapley decomposition (see
      shared/xirr_shapley.py) over the same lifetime bonus/cash-drag
      (lifetime version, not the monthly one above)/withholding-tax/net-
      interest neutralizing deltas the old isolated counterfactual code
      used to compute one at a time - all recomputed over inception ->
      end_date, NOT inception -> today. The terminal reference value is
      the same reconstructed-outstanding + closing-balance total
      compute_xirr_as_of() uses, not today's live total.

    Returns a dict with any subset of {"XIRR", "Cash drag", "XIRR Bonus",
    "XIRR Cash drag", "XIRR Taxes", "XIRR Frais", "XIRR Intérêts"} that
    could actually be computed - a missing key means "couldn't be
    computed", same soft-fail convention as everywhere else in this module
    (an existing Sheet cell is left untouched rather than overwritten with
    a wrong/0 value).
    """
    result: dict = {}
    # closing_balance_as_of used to query from XIRR_HISTORY_START_DATE
    # (2000-01-01) - a multi-decade-wide range that can time out on
    # Afranga's Account Statement endpoint for older backfilled months
    # (same 504 root cause fixed for Swaper on 2026-09-16). closing_balance
    # is a point-in-time snapshot AT end_date, so narrowing the query's
    # start to the account's REAL earliest deposit date (not an arbitrary
    # cutoff) is safe and avoids the multi-decade query.
    deposit_dates_before_end = [
        row["date"] for row in xirr_cashflow_rows
        if row["label"] == "Deposited funds" and row["date"] <= end_date.strftime("%Y-%m-%d")
    ]
    history_start_date = (
        datetime.strptime(min(deposit_dates_before_end), "%Y-%m-%d").date()
        if deposit_dates_before_end else XIRR_HISTORY_START_DATE
    )

    outstanding_as_of = reconstruct_outstanding(all_detail_rows, end_date)
    closing_balance_as_of = fetch_statement_totals(session, history_start_date, end_date)["closing_balance"]
    _warn_if_wallet_balance_mismatch(all_detail_rows, end_date, closing_balance_as_of)
    total_value_as_of = outstanding_as_of + closing_balance_as_of

    base_cashflows = _build_since_inception_cashflows_as_of(xirr_cashflow_rows, end_date)
    xirr_value = compute_xirr(base_cashflows + [(end_date, total_value_as_of)])
    if xirr_value is None:
        log.warning("Could not compute XIRR as of %s (backfilled month) from the reconstructed cashflows.", end_date)
        return result
    result["XIRR"] = xirr_value
    log.info("Computed XIRR as of %s (backfilled month): %.2f%%.", end_date, xirr_value * 100)

    if outstanding_as_of <= 0:
        # Nothing invested at end_date - Cash drag/the pie shares below all
        # divide by the invested amount, same guard as the current-month
        # block's own "if current_month and total_invested > 0" check.
        return result

    month_start_date = end_date.replace(day=1)
    month_statement_totals = fetch_statement_totals(session, month_start_date, end_date)
    # Cash drag/Rendements % brut's DENOMINATOR (average balances) uses the
    # PREVIOUS calendar month, not this one - added 2026-09-15. Afranga
    # pays interest with a one-month lag (a given month's accrued interest
    # is only credited/visible the FOLLOWING month), so the interest
    # actually received in `end_date`'s month was earned by whatever
    # capital was invested during the PRIOR month, not this one. The
    # NUMERATOR (month_statement_totals - interest/bonus/withholding tax)
    # deliberately stays on THIS month below (it's the real money that
    # moved this month). This is separate from the "solde moyen pondéré
    # investi/non investi" Sheet rows (still this month, computed
    # elsewhere in run()) - those describe this month's own balances as a
    # metric in their own right, unrelated to this interest-lag fix.
    prev_month_end_date = month_start_date - timedelta(days=1)
    prev_month_start_date = prev_month_end_date.replace(day=1)
    prev_month_statement_totals = fetch_statement_totals(session, prev_month_start_date, prev_month_end_date)
    # No invested_closing_anchor is passed: there's no real historical
    # "ground truth" invested total for a past month to anchor against, so
    # the invested side falls back to the inception-anchored
    # reconstruction (same as the "solde moyen pondéré investi" Sheet row
    # for any other backfilled month).
    avg_invested_month, avg_non_invested_month = compute_average_balances(
        all_detail_rows, prev_month_start_date, prev_month_end_date,
        non_invested_opening_anchor=prev_month_statement_totals["opening_balance"],
    )
    if avg_invested_month > 0:
        cash_weight = avg_non_invested_month / (avg_non_invested_month + avg_invested_month)
        month_net_interest = month_statement_totals["gross_interest_received"] - month_statement_totals["withholding_tax"]
        monthly_yield_rate_brut = month_statement_totals["gross_interest_received"] / avg_invested_month
        monthly_yield_rate_net = month_net_interest / avg_invested_month
        result["Cash drag brut"] = cash_weight * monthly_yield_rate_brut
        result["Cash drag net"] = cash_weight * monthly_yield_rate_net
        log.info(
            "Computed Cash drag as of %s (backfilled month): brut=%.2f%% net=%.2f%% (avg non-invested balance %.2f EUR, cash weight %.2f%%).",
            end_date, result["Cash drag brut"] * 100, result["Cash drag net"] * 100, avg_non_invested_month, cash_weight * 100,
        )

        # Monthly gross-yield waterfall ("Rendements % brut" block, added
        # 2026-09-14) - the non-annualized, this-month-only sibling of the
        # since-inception XIRR waterfall below. See
        # shared/monthly_yield_waterfall.py's module docstring for why
        # this is a plain division (no IRR-solving needed). Afranga has
        # no platform-fee concept distinct from withholding tax (same
        # reasoning as "XIRR Frais" below).
        avg_total_balance_month = avg_invested_month + avg_non_invested_month
        missed_earnings_month = result["Cash drag brut"] * avg_total_balance_month
        monthly_yield_steps = [
            ("Intérêts brut %", month_statement_totals["gross_interest_received"] + missed_earnings_month),
            ("Cash drag brut %", -missed_earnings_month),
            ("Bonus brut %", month_statement_totals["bonus_total"]),
            ("Frais brut %", 0.0),
            ("Taxes brut %", -month_statement_totals["withholding_tax"]),
        ]
        monthly_yield_shares = compute_monthly_yield_shares(
            avg_total_balance_month, monthly_yield_steps, log=log, log_context=f"Afranga as of {end_date}",
        )
        result["Rendements % brut"] = sum(v for v in monthly_yield_shares.values() if v is not None)
        result.update({k: v for k, v in monthly_yield_shares.items() if v is not None})
        log.info(
            "Monthly gross-yield waterfall shares as of %s: Rendements %% brut=%.2f%% %r",
            end_date, result["Rendements % brut"] * 100, {k: round(v * 100, 4) for k, v in monthly_yield_shares.items() if v is not None},
        )

    deposit_dates = [
        row["date"] for row in xirr_cashflow_rows
        if row["label"] == "Deposited funds" and row["date"] <= end_date.strftime("%Y-%m-%d")
    ]
    if not deposit_dates:
        return result
    since_inception_date = datetime.strptime(min(deposit_dates), "%Y-%m-%d").date()
    lifetime_statement_totals_as_of = fetch_statement_totals(session, since_inception_date, end_date)

    lifetime_bonus_total = lifetime_statement_totals_as_of["bonus_total"]

    years_elapsed = max((end_date - since_inception_date).days / 365.25, 1 / 365.25)
    avg_idle_cash_lifetime = compute_average_idle_cash(
        all_detail_rows, lifetime_statement_totals_as_of["opening_balance"], lifetime_statement_totals_as_of["closing_balance"],
        since_inception_date.strftime("%Y-%m-%d"), end_date.strftime("%Y-%m-%d"),
    )
    # Time-weighted like the idle cash: end-of-period balance understates the yield on a fast-growing account.
    avg_invested_lifetime = compute_average_balances(all_detail_rows, since_inception_date, end_date)[0]
    if avg_invested_lifetime is None or avg_invested_lifetime <= 0:
        avg_invested_lifetime = outstanding_as_of
    cash_weight_lifetime = avg_idle_cash_lifetime / (avg_idle_cash_lifetime + avg_invested_lifetime)
    lifetime_yield_rate = lifetime_statement_totals_as_of["gross_interest_received"] / avg_invested_lifetime
    cash_drag_lifetime_total = cash_weight_lifetime * lifetime_yield_rate
    missed_earnings = cash_drag_lifetime_total * (avg_idle_cash_lifetime + avg_invested_lifetime)

    lifetime_withholding_tax = lifetime_statement_totals_as_of["withholding_tax"]
    lifetime_gross_interest = lifetime_statement_totals_as_of["gross_interest_received"]

    # Waterfall decomposition (switched from Shapley 2026-09-09, see
    # shared/xirr_waterfall.py's module docstring for why): walks a true
    # 0%-return baseline up to total_value_as_of in the fixed order
    # Intérêts -> Cash drag -> Bonus -> Frais -> Taxes, using GROSS
    # interest (not net) at the Intérêts step and subtracting
    # missed_earnings right after - each euro counted exactly once, so
    # the shares sum EXACTLY to XIRR real (checked at runtime - see the
    # warning log inside compute_waterfall_xirr_shares). Afranga has no
    # platform-fee concept distinct from withholding tax (no "frais"
    # data source was ever found on this platform) - "XIRR Frais" is
    # hardcoded to 0.0 rather than duplicating/inventing a value, and is
    # skipped from the steps below (a 0.0 step wouldn't change any other
    # share anyway).
    steps = [
        ("XIRR Intérêts", lifetime_gross_interest + missed_earnings),
        ("XIRR Cash drag", -missed_earnings),
        ("XIRR Bonus", lifetime_bonus_total),
        ("XIRR Taxes", -lifetime_withholding_tax),
    ]
    waterfall_shares = compute_waterfall_xirr_shares(
        base_cashflows, end_date, total_value_as_of, steps,
        log=log, log_context=f"Afranga as of {end_date}",
    )
    for name, value in waterfall_shares.items():
        if value is not None:
            result[name] = value
    result["XIRR Frais"] = 0.0
    log.info(
        "XIRR Waterfall shares as of %s (since-inception, %.2f years, missed earnings ~%.2f EUR): %r",
        end_date, years_elapsed, missed_earnings, {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
    )

    return result


def run() -> None:
    if not AFRANGA_EMAIL or not AFRANGA_PASSWORD:
        log.error("AFRANGA_EMAIL and AFRANGA_PASSWORD environment variables are required.")
        sys.exit(1)

    # XIRR (like "total" elsewhere in this repo) is a LIVE-only snapshot
    # metric (it needs TODAY's real total account value as its final
    # cashflow) - it can't be meaningfully backfilled for a past REPORT_DATE
    # month, so it's only ever computed/written for the real current month.
    current_month = is_current_month()

    log.info("Starting Afranga diversification run (pure HTTP, no browser).")

    session = requests.Session()
    try:
        investments, _ = get_or_refresh_session(
            session, SESSION_STATE_FILE,
            fetch_fn=lambda extra: fetch_investments(session),
            login_fn=lambda: (login(session), {}),
            platform_name="Afranga",
        )
    except Exception:
        log.exception("Failed to log in or fetch Afranga investments.")
        sys.exit(1)

    try:
        statement_totals = retry_call(lambda: fetch_current_month_statement_totals(session), "this month's statement totals")
    except Exception:
        log.exception("Failed to fetch this month's Gross interest received/Withholding Tax - aborting rather than writing 0 to the Sheet.")
        sys.exit(1)

    try:
        uninvested_balance = fetch_uninvested_balance(session)
    except Exception:
        log.exception("Failed to fetch the uninvested wallet balance - 'non investi' will not be updated.")
        uninvested_balance = None

    originators = aggregate_by_originator(investments)
    log.info("Fetched %d active investment(s) across %d loan originator(s).", len(investments), len(originators))
    for o in originators:
        log.info("  %s: %.2f EUR", o["originator"], o["outstanding"])

    total_invested = sum(o["outstanding"] for o in originators)
    # "total" ("en cours") written to the Sheet is invested + uninvested,
    # per user request 2026-08-14 (matching Bienprêter/Iuvo/Bricks/Lande's
    # own convention) - falls back to invested-only if the uninvested
    # balance couldn't be fetched. `total_invested` itself stays
    # invested-only below, since it feeds the Cash drag/XIRR math.
    statement_totals["total"] = total_invested + uninvested_balance if uninvested_balance is not None else total_invested
    statement_totals["net_interest_received"] = (
        statement_totals["gross_interest_received"] - statement_totals["withholding_tax"]
    )
    # Ledger total (Bonus received/Cashback bonus/Registration Bonus) is a superset of the Bonus Cashback campaign page's payouts.
    statement_totals["bonus_cashback_contest"] = statement_totals["bonus_total"]
    log.info(
        "This month's statement totals: total=%.2f EUR, gross_interest_received=%.2f EUR, "
        "net_interest_received=%.2f EUR, withholding_tax=%.2f EUR",
        statement_totals["total"], statement_totals["gross_interest_received"],
        statement_totals["net_interest_received"], statement_totals["withholding_tax"],
    )

    # Since-inception "Deposited funds"/"Withdrawn funds" cashflows (for
    # XIRR) + every Details row (for compute_average_idle_cash()'s Cash
    # drag reconstruction), cached incrementally - same idea as
    # swaper_diversification.py's own XIRR block (see that module's
    # docstring for the full methodology).
    xirr_cashflow_rows = None
    lifetime_statement_totals = None
    all_detail_rows = None
    # today_date is actually "the date XIRR is computed as of" - respects
    # REPORT_DATE, so during a month-range backfill run this is the END of
    # whichever past month is being processed, not the real calendar today.
    today_date = get_report_now(REPORT_TIMEZONE).date()
    try:
        log.info("Fetching the since-inception XIRR cashflows + all Details rows (cached where possible)...")
        xirr_cashflow_rows, all_detail_rows = get_cached_account_details(session, today_date)

        # The lifetime Bonus/Cash drag/Taxes/Intérêts pie-chart shares still
        # only make sense for the real current month (they lean on THIS
        # month's own live-fetched statement_totals) - only fetch this for
        # current_month, a backfilled month only needs xirr_cashflow_rows/
        # all_detail_rows for the plain XIRR-as-of computation below.
        if current_month:
            deposit_dates = [row["date"] for row in xirr_cashflow_rows if row["label"] == "Deposited funds"]
            if deposit_dates:
                since_inception_date = datetime.strptime(min(deposit_dates), "%Y-%m-%d").date()
                log.info("Fetching since-inception statement totals (%s to %s)...", since_inception_date, today_date)
                lifetime_statement_totals = fetch_statement_totals(session, since_inception_date, today_date)
    except Exception:
        log.exception("Failed to fetch the XIRR cashflow history - XIRR will not be updated.")
        xirr_cashflow_rows = None

    # XIRR is a since-inception money-weighted return: every real
    # deposit/withdrawal ever made is a signed cashflow at its real date,
    # plus today's real total account value as the final "as if withdrawn
    # today" positive cashflow.
    xirr_value = None
    signed_cashflows = None
    total_account_value = None
    # Declared here (not just inside the current-month "Cash drag" section
    # further below) so the backfill branch right below can also populate
    # them via compute_xirr_block_as_of().
    cash_drag_brut_value = None
    cash_drag_net_value = None
    bonus_xirr_contribution = None
    cash_drag_xirr_contribution = None
    taxes_xirr_contribution = None
    frais_xirr_contribution = None
    interest_xirr_contribution = None
    rendement_brut_value = None
    monthly_yield_shares: dict = {}
    if current_month and xirr_cashflow_rows is not None and uninvested_balance is not None:
        total_account_value = total_invested + uninvested_balance
        signed_cashflows = []
        for row in xirr_cashflow_rows:
            try:
                row_date = datetime.strptime(row["date"], "%Y-%m-%d").date()
            except ValueError:
                log.warning("Skipping an XIRR cashflow row with an unparseable date: %r", row)
                continue
            is_deposit = row["label"] == "Deposited funds"
            signed_amount = -row["net_amount"] if is_deposit else row["net_amount"]
            signed_cashflows.append((row_date, signed_amount))

        signed_cashflows.append((today_date, total_account_value))

        xirr_value = compute_xirr(signed_cashflows)
        if xirr_value is None:
            log.warning("Could not compute XIRR from %d cashflow(s) - XIRR row will not be updated.", len(signed_cashflows))
        else:
            log.info(
                "Computed since-inception XIRR: %.2f%% (%d deposit/withdrawal cashflow(s), current total value %.2f EUR).",
                xirr_value * 100, len(xirr_cashflow_rows), total_account_value,
            )
            # Bonus/Cash drag/Taxes/Intérêts Shapley shares are all computed
            # together further below (Cash drag section) - they need the
            # same lifetime figures (missed_earnings/withholding tax/net
            # interest) computed there, and Shapley requires evaluating all
            # factors jointly (not one at a time) for its additivity
            # guarantee to hold - see shared/xirr_shapley.py.
    elif not current_month and xirr_cashflow_rows is not None and all_detail_rows is not None:
        # Backfilled (past) month: there's no LIVE total account value for
        # that date, so reconstruct it instead of skipping the whole XIRR
        # block entirely - see compute_xirr_block_as_of()'s docstring for
        # the full methodology (Cash drag on this month's own scale,
        # everything else since-inception through this month's end_date).
        try:
            xirr_block = compute_xirr_block_as_of(session, all_detail_rows, xirr_cashflow_rows, today_date)
        except Exception:
            log.exception("Failed to compute the XIRR block as of %s.", today_date)
            xirr_block = {}
        xirr_value = xirr_block.get("XIRR")
        cash_drag_brut_value = xirr_block.get("Cash drag brut")
        cash_drag_net_value = xirr_block.get("Cash drag net")
        rendement_brut_value = xirr_block.get("Rendements % brut")
        monthly_yield_shares = {
            k: xirr_block[k] for k in ("Intérêts brut %", "Cash drag brut %", "Bonus brut %", "Frais brut %", "Taxes brut %")
            if k in xirr_block
        }
        bonus_xirr_contribution = xirr_block.get("XIRR Bonus")
        cash_drag_xirr_contribution = xirr_block.get("XIRR Cash drag")
        taxes_xirr_contribution = xirr_block.get("XIRR Taxes")
        frais_xirr_contribution = xirr_block.get("XIRR Frais")
        interest_xirr_contribution = xirr_block.get("XIRR Intérêts")
        if xirr_value is None:
            log.warning("Could not compute XIRR as of %s from the reconstructed cashflows.", today_date)

    # Day-weighted average invested/non-invested balances (new Sheet rows
    # "solde moyen pondéré investi"/"non investi", added 2026-09-08) -
    # computed whenever all_detail_rows is available, independent of
    # current_month/Cash drag/XIRR above, so this also works for a
    # REPORT_DATE-backfilled past month. Uses the REAL number of days in
    # the reporting period (see compute_time_weighted_average()), never a
    # hardcoded 30. non_invested_opening_anchor is passed UNCONDITIONALLY
    # (not just for current_month): statement_totals["opening_balance"]
    # comes from the Account Statement page's own "Opening balance <date>"
    # row, which get_report_now()/fetch_current_month_statement_totals()
    # already fetch for whichever month REPORT_DATE points at - a real
    # historical figure, not a live-only one, unlike invested_closing_anchor
    # (fetch_investments()'s live total, only meaningful for the real
    # current month - no historical equivalent exists on Afranga for a
    # past month's invested total). See compute_average_balances()'s
    # docstring for why anchoring bounds drift risk to just this month
    # instead of the account's whole history. Moved ahead of Cash drag
    # below (2026-09-11) so Cash drag can be computed FROM these same two
    # averages instead of duplicating the reconstruction.
    avg_invested_balance = None
    avg_non_invested_balance = None
    if all_detail_rows is not None:
        month_start_date = today_date.replace(day=1)
        avg_invested_balance, avg_non_invested_balance = compute_average_balances(
            all_detail_rows, month_start_date, today_date,
            invested_closing_anchor=total_invested if current_month else None,
            non_invested_opening_anchor=statement_totals.get("opening_balance"),
        )
        log.info(
            "Solde moyen pondéré - investi: %.2f EUR, non investi: %.2f EUR (%s to %s).",
            avg_invested_balance, avg_non_invested_balance, month_start_date, today_date,
        )

    # Cash drag: how much this month's return was diluted by cash sitting
    # idle (not invested) instead of earning interest. cash_weight/
    # monthly_yield_rate are based on the month's AVERAGE invested balance
    # (avg_invested_balance, the same figure as the "solde moyen pondéré
    # investi" Sheet row above) rather than today's live snapshot
    # (total_invested) - fixed 2026-09-11 so this %, once expanded, is
    # exactly reconstructible from the two "solde moyen pondéré" Sheet
    # rows instead of silently mixing a period-average non-invested
    # balance with a point-in-time invested snapshot:
    #   cash_weight        = avg_non_invested_prev_month / (avg_non_invested_prev_month + avg_invested_prev_month)
    #   monthly_yield_rate = gross_interest_received_this_month / avg_invested_prev_month
    # (both averages now the PREVIOUS month's - see the note just below.)
    # Cash drag/Rendements % brut's DENOMINATOR uses the PREVIOUS calendar
    # month's average balances, not this month's - added 2026-09-15. See
    # the matching comment in compute_xirr_block_as_of() above for why
    # (Afranga's one-month interest-crediting lag). Deliberately a
    # SEPARATE pair of averages from avg_invested_balance/
    # avg_non_invested_balance above (which stays THIS month - it feeds
    # the standalone "solde moyen pondéré" Sheet rows, unrelated to this
    # fix). No invested_closing_anchor: the live invested total
    # (total_invested) is only a valid anchor for TODAY, not for the end
    # of the previous month.
    avg_invested_prev_month = None
    avg_non_invested_prev_month = None
    if current_month and all_detail_rows is not None:
        prev_month_end_date = month_start_date - timedelta(days=1)
        prev_month_start_date = prev_month_end_date.replace(day=1)
        prev_month_statement_totals = fetch_statement_totals(session, prev_month_start_date, prev_month_end_date)
        avg_invested_prev_month, avg_non_invested_prev_month = compute_average_balances(
            all_detail_rows, prev_month_start_date, prev_month_end_date,
            non_invested_opening_anchor=prev_month_statement_totals["opening_balance"],
        )

    if current_month and avg_invested_prev_month is not None and avg_invested_prev_month > 0:
        today_date_str = today_date.strftime("%Y-%m-%d")
        cash_weight = avg_non_invested_prev_month / (avg_non_invested_prev_month + avg_invested_prev_month)
        monthly_yield_rate_brut = statement_totals["gross_interest_received"] / avg_invested_prev_month
        monthly_yield_rate_net = statement_totals["net_interest_received"] / avg_invested_prev_month
        cash_drag_brut_value = cash_weight * monthly_yield_rate_brut
        cash_drag_net_value = cash_weight * monthly_yield_rate_net
        log.info(
            "Computed Cash drag: brut=%.2f%% net=%.2f%% (avg non-invested balance %.2f EUR, cash weight %.2f%%).",
            cash_drag_brut_value * 100, cash_drag_net_value * 100, avg_non_invested_prev_month, cash_weight * 100,
        )

        # Monthly gross-yield waterfall ("Rendements % brut" block, added
        # 2026-09-14) - the non-annualized, this-month-only sibling of the
        # since-inception XIRR waterfall below. See
        # shared/monthly_yield_waterfall.py's module docstring for why
        # this is a plain division (no IRR-solving needed). Afranga has
        # no platform-fee concept distinct from withholding tax (same
        # reasoning as "XIRR Frais" below).
        avg_total_balance_month = avg_invested_prev_month + avg_non_invested_prev_month
        missed_earnings_month = cash_drag_brut_value * avg_total_balance_month
        monthly_yield_steps = [
            ("Intérêts brut %", statement_totals["gross_interest_received"] + missed_earnings_month),
            ("Cash drag brut %", -missed_earnings_month),
            ("Bonus brut %", statement_totals["bonus_total"]),
            ("Frais brut %", 0.0),
            ("Taxes brut %", -statement_totals["withholding_tax"]),
        ]
        monthly_yield_shares = compute_monthly_yield_shares(
            avg_total_balance_month, monthly_yield_steps, log=log, log_context="Afranga",
        )
        rendement_brut_value = sum(v for v in monthly_yield_shares.values() if v is not None)
        log.info(
            "Monthly gross-yield waterfall shares: Rendements %% brut=%.2f%% %r",
            rendement_brut_value * 100, {k: round(v * 100, 4) for k, v in monthly_yield_shares.items() if v is not None},
        )

        if xirr_value is not None and signed_cashflows is not None and lifetime_statement_totals is not None and xirr_cashflow_rows:
            deposit_dates = [row["date"] for row in xirr_cashflow_rows if row["label"] == "Deposited funds"]
            if deposit_dates:
                since_inception_date = datetime.strptime(min(deposit_dates), "%Y-%m-%d").date()
                years_elapsed = max((today_date - since_inception_date).days / 365.25, 1 / 365.25)
                # Lifetime shares use their own since-inception averages
                # (avg_invested_lifetime below), not this month's avg_invested_balance.
                avg_idle_cash_lifetime = compute_average_idle_cash(
                    all_detail_rows or [], lifetime_statement_totals["opening_balance"], lifetime_statement_totals["closing_balance"],
                    since_inception_date.strftime("%Y-%m-%d"), today_date_str,
                )
                # Time-weighted like the idle cash: end-of-period balance understates the yield on a fast-growing account.
                avg_invested_lifetime = compute_average_balances(all_detail_rows or [], since_inception_date, today_date)[0]
                if avg_invested_lifetime is None or avg_invested_lifetime <= 0:
                    avg_invested_lifetime = total_invested
                cash_weight_lifetime = avg_idle_cash_lifetime / (avg_idle_cash_lifetime + avg_invested_lifetime)
                lifetime_yield_rate = lifetime_statement_totals["gross_interest_received"] / avg_invested_lifetime
                cash_drag_lifetime_total = cash_weight_lifetime * lifetime_yield_rate
                missed_earnings = cash_drag_lifetime_total * (avg_idle_cash_lifetime + avg_invested_lifetime)

                lifetime_bonus_total = lifetime_statement_totals["bonus_total"]
                lifetime_withholding_tax = lifetime_statement_totals["withholding_tax"]
                lifetime_gross_interest = lifetime_statement_totals["gross_interest_received"]

                # Waterfall decomposition (switched from Shapley
                # 2026-09-09, see shared/xirr_waterfall.py's module
                # docstring for why): walks a true 0%-return baseline up
                # to total_account_value in the fixed order Intérêts ->
                # Cash drag -> Bonus -> Frais -> Taxes, using GROSS
                # interest (not net) at the Intérêts step and subtracting
                # missed_earnings right after - each euro counted exactly
                # once, so the shares sum EXACTLY to XIRR real (checked at
                # runtime via a warning log). Afranga has no platform-fee
                # concept distinct from withholding tax (no "frais" data
                # source was ever found on this platform) - "XIRR Frais"
                # is hardcoded to 0.0 rather than duplicating/inventing a
                # value, and is skipped from the steps below.
                steps = [
                    ("XIRR Intérêts", lifetime_gross_interest + missed_earnings),
                    ("XIRR Cash drag", -missed_earnings),
                    ("XIRR Bonus", lifetime_bonus_total),
                    ("XIRR Taxes", -lifetime_withholding_tax),
                ]
                waterfall_shares = compute_waterfall_xirr_shares(
                    signed_cashflows[:-1], today_date, total_account_value, steps,
                    log=log, log_context="Afranga",
                )
                bonus_xirr_contribution = waterfall_shares.get("XIRR Bonus")
                cash_drag_xirr_contribution = waterfall_shares.get("XIRR Cash drag")
                taxes_xirr_contribution = waterfall_shares.get("XIRR Taxes")
                frais_xirr_contribution = 0.0
                interest_xirr_contribution = waterfall_shares.get("XIRR Intérêts")
                log.info(
                    "XIRR Waterfall shares (since-inception, %.2f years, missed earnings ~%.2f EUR): %r",
                    years_elapsed, missed_earnings, {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
                )

    # "total" is the LIVE sum of active investments' outstanding amounts
    # PLUS the uninvested wallet balance (see above) - no confirmed
    # historical/closing-balance equivalent for a past month (2026-08-06
    # investigation), so skip it for a backfilled month rather than write a
    # live-today figure under a past month's column.
    fill_current_month_amounts(
        platform="Afranga",
        amounts=statement_totals,
        skip_total=not current_month,
    )

    # Afranga's bonus feature is literally called "Bonus Cashback
    # Campaigns" - written directly to the "Bonus" row (no more
    # prime/cashback/concours sub-rows). "prélèvements" gets the real
    # withholding tax on gross interest, same as Bienprêter's equivalent row.
    # "XIRR"/"Cash drag" and the XIRR Bonus/Cash drag/Taxes-Frais/Intérêts
    # pie-chart shares sit further down the block - only included when
    # actually computed. The search below the platform's row is bounded
    # dynamically (stops at the next platform's own row), no more
    # hardcoded `max_rows` to bump whenever a row is inserted. IMPORTANT: a
    # "XIRR Intérêts" row must exist in
    # the Afranga block on the sheet itself (right after "XIRR
    # Taxes/Frais") for this new value to actually land somewhere - this
    # script fills an existing row by label, it doesn't insert new
    # labelled rows into this block. Since 2026-09-09, "XIRR Taxes"/
    # "XIRR Frais" replace the old single "XIRR Taxes/Frais" key -
    # "XIRR Taxes" still substring-matches an existing "XIRR Taxes/Frais"
    # Sheet cell (find_rows_by_texts_below is a case-insensitive substring
    # match), so no Sheet edit is required for it; "XIRR Frais" needs its
    # own new row to actually be written anywhere (Afranga's is always
    # 0.0 anyway - no platform-fee concept distinct from withholding tax
    # exists here, so no row is needed for this platform specifically).
    bonus_breakdown = {
        "Bonus": statement_totals["bonus_cashback_contest"],
        "prélèvements": statement_totals["withholding_tax"],
    }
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
        platform="Afranga",
        breakdown=bonus_breakdown,
    )

    loan_originators = [
        {"name": o["originator"], "amount": o["outstanding"]}
        for o in originators
    ]

    if current_month:
        fill_geographic_repartition_amounts(with_countries(loan_originators, fetch_originator_countries()), platform="Afranga")
        if uninvested_balance is not None:
            fill_geographic_repartition_uninvested_amount("Afranga", uninvested_balance)

        # Own try/except: the "durée" tab is a secondary view, its failure
        # must not fail the whole run.
        rates = RateWeights()
        try:
            fill_remaining_duration_amounts(
                "Afranga", aggregate_remaining_durations(session, investments, today_date, rates=rates), rates=rates
            )
        except Exception:
            log.exception("Failed to update the 'durée' sheet for Afranga.")
        else:
            try:
                fill_rate_amounts("Afranga", rates)
            except Exception:
                log.exception("Failed to update the 'taux' sheet for Afranga.")


if __name__ == "__main__":
    run()