"""Go & Grow (Bondora's savings product, https://app.goandgrow.eu/en/gogrow)
balance and statement fetcher.

Same overall data flow/Sheet-writing conventions as monefit_diversification.py
("Crowdlending savings" is a single savings product, no per-loan-originator
split), but a fundamentally different LOGIN TECHNIQUE: Go & Grow's Cloudflare
bot-management blocks Playwright/CDP-driven navigation unconditionally (every
request gets an empty `content-length: 0` response), even with a valid,
authenticated session cookie already seeded into a fresh context - confirmed
reproducible across the bundled Chromium, `channel="chrome"` and
`channel="msedge"`. A plain, non-CDP HTTP client (Python's `requests`) is NOT
blocked at all - neither for the initial GET nor for the POST/form-submission
login requests - so this script logs in via a pure-HTTP replay of the site's
Keycloak/OIDC login flow instead of using Playwright, which also happens to
satisfy running unattended in GitHub Actions trivially (no browser/Chromium
install needed at all, just `requests`).

Login flow (Keycloak/OIDC, `response_mode=form_post`), verified end-to-end
against the real account on 2026-07-17:
    1. `GET https://app.goandgrow.eu/en/gogrow` redirects (via
       `sso.bondora.com`) to a real Keycloak login page with a `<form>`
       whose `action` URL and hidden inputs (`session_code`, `execution`,
       `client_id`, `tab_id`, `client_data`, `credentialId`, ...) must be
       replayed verbatim - only `username`/`password` need to be filled in.
    2. POSTing that form returns a page containing a SECOND hidden
       auto-submit `<form>` (OIDC callback: `code`, `iss`, `id_token`,
       `state`, `session_state`, `continue`) targeting
       `https://app.goandgrow.eu/signin-oidc`.
    3. POSTing THAT form lands on the real, authenticated dashboard HTML
       with a full session cookie jar (`AppAuthCookie`, `accessToken`,
       `bsid`, Keycloak session cookies, etc.) - no JS execution needed
       anywhere in this exchange.
No 2FA/TOTP step was observed on this account.

The dashboard/statements HTML pages are just an SPA shell (data is rendered
client-side by a React app loaded via an iframe) with no server-rendered
balance/statement figures - the real data comes from a separate JSON API
discovered by grepping that SPA's JS bundle for the string "api.prd.goandgrow":
    - `GET https://api.prd.goandgrow.eu/investor/api/v2/gogrow` -> a JSON
      array of "goals" (this account currently has exactly one, named
      "Go & Grow" itself, since no custom sub-goal was created), each with
      `ClientValue` (current balance), `TotalDeposits`, `TotalEarnings`,
      `AnnualTargetReturnRate`.
    - `GET https://api.prd.goandgrow.eu/investor/api/v2/statements` -> a
      JSON array of ledger entries: `{"Type": "Deposit"|"Return"|..., ...,
      "Amount": <float>, "Date": <ISO datetime>, "Balance": <float>}`.
      "Return" entries are Go & Grow's daily interest accrual ("Go & Grow
      returns"); "Deposit" AND any "Withdraw"/"Withdrawal"-labelled entry
      (matched case-insensitively by substring, e.g. found live 2026-08-14
      on a real withdrawal) are capital movements, not income - both are
      excluded from every bucket below. IMPORTANT: confirmed 2026-08-14
      there is NO separate "fee"-labelled Type/entry for the flat 1 EUR
      fee Go & Grow charges on every withdrawal - it's silently deducted,
      never itemized in the statement - so "fees" is instead INFERRED as
      `(number of Withdraw*-Type entries this month) * WITHDRAWAL_FEE_EUR`
      and written to the Sheet's "frais" sub-row. No bonus/cashback/
      contest-labelled entry TYPE has been observed yet on this account -
      any entry whose Type is neither Deposit/Return nor Withdraw* is
      treated as bonus/cashback/contest income by default (see
      fetch_current_month_statement_totals() below), so a real one will be
      picked up automatically once it occurs; its exact Type label should
      be double-checked against the log output at that point.
    Both endpoints accept the plain `requests.Session()`'s cookies with no
    extra bearer-token/CORS workaround needed (same as most other
    *_diversification.py's directly-called JSON APIs).

UPDATE 2026-12-16 (verified live): `GET .../statements` now only returns the
latest 10 rows, all zero-amount "Return"s (`pageSize` capped at 10,
`pageNumber>1` -> HTTP 422, no date/index filter has any effect), so it can no
longer give the history. The full history is only available as a spreadsheet:
    - `GET .../statements/file?startDate=YYYY-MM-DD&endDate=YYYY-MM-DD
      &fileType=spreadSheet&reportType=accountStatement` -> an .xlsx
      ("All Goals" sheet; columns Date (M/D/YYYY), Payment type, In, Out,
      Balance), parsed by `_parse_statement_xlsx()` into the same entry shape
      as the JSON API (`Type`, `Amount`, `Date`, `Balance`). Payment types
      seen: "SEPA payment" (= Deposit), "Go & Grow returns" (= Return),
      "Withdrawal to bank account" (= Withdrawal). Days with a 0.00 return
      are not listed. The JSON endpoint is kept as a fallback only.
    Any Type/label not recognised by `_classify_entry_type()` is reported
    (log.warning + e-mail, see shared/flow_types.py).

Added 2026-09-09: switched the XIRR Bonus/Frais/Intérêts shares from
isolated counterfactuals (cancel ONE factor, XIRR_real - XIRR_without that
factor) to a proper Shapley-value decomposition (see
shared/xirr_shapley.py's module docstring) - the old method left an
unexplained gap between XIRR and the sum of its "explaining" shares
because XIRR is non-linear in its cashflows (interaction effects between
factors were silently dropped). Shapley shares are additive by
construction: XIRR Bonus + XIRR Frais + XIRR Intérêts now sums back to
XIRR real - XIRR with every factor neutralized (Cash drag/Taxes are
always exactly 0.0 on this platform, see below, so they don't need to be
part of the game - checked at runtime, warns if off by more than 0.0001).
IMPORTANT sign-flip vs every other platform: Go & Grow has NO withholding
tax at all (statements API has no tax breakdown), so "XIRR Taxes" is
hardcoded to 0.0 - but it DOES have a real, distinct platform fee (the
flat withdrawal fee above), so "XIRR Frais" is the one genuinely computed
via Shapley here (the OLD code mislabelled this exact same fee-based
counterfactual as "taxes_xirr_contribution"/"XIRR Taxes/Frais" - now
correctly attributed to Frais only).

Required env vars:
    GOANDGROW_EMAIL, GOANDGROW_PASSWORD  -> Go & Grow account credentials
                                             (falls back to the legacy
                                             GOANDGROW_EMAIL/GOANDGROW_PASSWORD
                                             names if the new ones aren't set)
Optional:
    GOOGLE_SHEET_ID, GOOGLE_CREDENTIALS   -> used to write this month's totals
                                              to the Google Sheet via
                                              fill_current_month_amounts() /
                                              fill_current_month_bonus_breakdown()
                                              (see shared/google_sheet.py)

Added 2026-09-11: DOES now persist the session (cookies) across runs via
`SESSION_STATE_FILE`/`shared.session_cache` - avoids a fresh login for
every month of a `run_diversification_for_month_range.sh` backfill, only
logging in again if the persisted session stops working.
"""

import os
import re
import sys
import io
import zipfile
import logging
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

load_dotenv()

from shared.google_sheet import fill_current_month_amounts, fill_current_month_bonus_breakdown, fill_geographic_repartition_amounts, fill_remaining_duration_amounts
from shared.flow_types import report_unknown_flow_types
from shared.remaining_duration import RateWeights
from shared.rate_sheet import fill_rate_amounts
from shared.report_date import get_report_now, is_current_month
from shared.retry import retry_call
from shared.session_cache import get_or_refresh_session
from shared.weighted_average import INVESTED_BALANCE_LABEL, NON_INVESTED_BALANCE_LABEL, compute_time_weighted_average
from shared.monthly_yield_waterfall import compute_monthly_yield_shares
from shared.xirr import compute_xirr
from shared.xirr_waterfall import compute_waterfall_xirr_shares

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("goandgrow_diversification")

LOGIN_URL = "https://app.goandgrow.eu/en/gogrow"
GOALS_API_URL = "https://api.prd.goandgrow.eu/investor/api/v2/gogrow"
STATEMENTS_API_URL = "https://api.prd.goandgrow.eu/investor/api/v2/statements"
STATEMENTS_FILE_URL = STATEMENTS_API_URL + "/file"
STATEMENTS_FILE_START_DATE = "2015-01-01"
# Payment type labels of the xlsx account statement -> Type of the JSON API.
XLSX_PAYMENT_TYPES = {
    "SEPA payment": "Deposit",
    "Withdrawal to bank account": "Withdrawal",
    "Go & Grow returns": "Return",
}
INTERNAL_TYPES = {"internaltransfer", "goaltransferdeposit", "goaltransferwithdrawal"}
SESSION_STATE_FILE = Path(__file__).parent / "goandgrow_diversification_session_state.json"
PLATFORM_LABEL = "Go & Grow"
REPORT_TIMEZONE = ZoneInfo("Europe/Paris")

GOANDGROW_EMAIL = os.environ.get("GOANDGROW_EMAIL") or os.environ.get("GOANDGROW_EMAIL")
GOANDGROW_PASSWORD = os.environ.get("GOANDGROW_PASSWORD") or os.environ.get("GOANDGROW_PASSWORD")

# Go & Grow charges a flat 1 EUR fee on every withdrawal - NOT its own
# statement entry/Type (confirmed 2026-08-14: no "fee"-labelled Type exists
# in the statements API), so it can't be read directly and must be inferred
# as (number of withdrawals this month) * WITHDRAWAL_FEE_EUR instead.
WITHDRAWAL_FEE_EUR = 1.0


class _LoginFormParser(HTMLParser):
    """Extracts the first `<form>`'s `action` plus all of its `<input>`
    name/value pairs (including hidden fields like `session_code`,
    `execution`, `credentialId`, `code`, `id_token`, ...) - both login
    steps' forms need to be replayed verbatim, only overriding
    username/password on the first one."""

    def __init__(self):
        super().__init__()
        self.action = None
        self.inputs = {}
        self._in_form = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form" and self.action is None:
            self._in_form = True
            self.action = attrs.get("action")
        elif tag == "input" and self._in_form:
            name = attrs.get("name")
            if name:
                self.inputs[name] = attrs.get("value", "")


def _describe_page(resp: requests.Response) -> str:
    """Short, secret-free description of a response (status, final URL,
    <title>, first visible text) for diagnosing unexpected login pages."""
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", resp.text)
    title = re.search(r"(?is)<title[^>]*>(.*?)</title>", text)
    title_text = re.sub(r"\s+", " ", title.group(1)).strip() if title else None
    visible = re.sub(r"\s+", " ", re.sub(r"(?s)<[^>]+>", " ", text)).strip()
    return (
        f"status={resp.status_code}, url={resp.url.split('?')[0]}, length={len(resp.text)}, "
        f"title={title_text!r}, text={visible[:300]!r}"
    )


def _find_form(html: str, resp: requests.Response | None = None):
    parser = _LoginFormParser()
    parser.feed(html)
    if not parser.action:
        details = f" Page: {_describe_page(resp)}" if resp is not None else ""
        raise RuntimeError(f"No <form> found in the page - the login flow may have changed.{details}")
    return parser.action, parser.inputs


def login(session: requests.Session) -> None:
    """Log in to Go & Grow via a pure-HTTP replay of its Keycloak/OIDC
    `response_mode=form_post` flow - see module docstring for the full
    3-step exchange. No browser/Playwright involved at all."""
    log.info("Starting Go & Grow login (pure HTTP, no browser - see module docstring)...")

    # A persisted-but-rejected session leaves stale Keycloak/app cookies in
    # the jar, which derail the fresh login flow below - always start clean.
    session.cookies.clear()

    resp = session.get(LOGIN_URL, timeout=30)
    resp.raise_for_status()
    action, inputs = _find_form(resp.text, resp)
    inputs["username"] = GOANDGROW_EMAIL
    inputs["password"] = GOANDGROW_PASSWORD
    log.info("Submitting credentials to the Keycloak login form...")
    resp2 = session.post(action, data=inputs, timeout=30)
    resp2.raise_for_status()

    action2, inputs2 = _find_form(resp2.text, resp2)
    log.info("Submitting the OIDC callback form...")
    resp3 = session.post(action2, data=inputs2, timeout=30)
    resp3.raise_for_status()

    if len(resp3.text) < 5000:
        raise RuntimeError(
            f"Login likely failed - unexpectedly short final page "
            f"(url={resp3.url}, length={len(resp3.text)})."
        )
    log.info("Logged in successfully, dashboard length: %d", len(resp3.text))


def fetch_goals(session: requests.Session) -> list:
    """GET the account's Go & Grow goal(s) - a JSON array, each entry
    having at least `ClientValue` (current balance), `TotalDeposits` and
    `TotalEarnings`. Most accounts only have the single default goal
    (named "Go & Grow" itself), but this sums across ALL of them so a
    multi-goal account's total balance is still correct."""
    resp = session.get(GOALS_API_URL, timeout=30, headers={"Accept": "application/json"})
    resp.raise_for_status()
    goals = resp.json() or []
    log.info("Fetched %d Go & Grow goal(s): %r", len(goals), goals)
    return goals


def fetch_total_balance(goals: list) -> float:
    total = sum(float(g.get("ClientValue") or 0.0) for g in goals)
    return round(total, 2)


def _classify_entry_type(entry_type: str) -> str:
    """"deposit" | "withdrawal" | "interest" | "bonus" | "internal" | "unknown"."""
    lowered = (entry_type or "").strip().lower()
    if lowered in INTERNAL_TYPES:
        return "internal"
    if lowered == "deposit":
        return "deposit"
    if lowered == "return":
        return "interest"
    if lowered == "bonus":
        return "bonus"
    if "withdraw" in lowered:
        return "withdrawal"
    return "unknown"


def _parse_statement_xlsx(content: bytes) -> list:
    """Parse the `reportType=accountStatement` spreadsheet (see module
    docstring) into JSON-API-shaped entries. Entries get a time-of-day equal
    to their row order so same-day rows keep the file's (chronological)
    order downstream."""
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    root = ET.fromstring(zipfile.ZipFile(io.BytesIO(content)).read("xl/worksheets/sheet1.xml"))
    entries = []
    for row in root.iter(ns + "row"):
        cells = {}
        for cell in row.findall(ns + "c"):
            column = re.match(r"[A-Z]+", cell.get("r")).group()
            text = cell.find(f"{ns}is/{ns}t")
            value = cell.find(ns + "v")
            cells[column] = (text.text if text is not None else value.text if value is not None else "") or ""
        if not re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", cells.get("A", "")):
            continue
        entry_date = datetime.strptime(cells["A"], "%m/%d/%Y")
        label = cells.get("B", "").strip()
        amount_in = float(cells.get("C") or 0.0)
        amount_out = float(cells.get("D") or 0.0)
        entries.append({
            "Type": XLSX_PAYMENT_TYPES.get(label, label),
            "Amount": amount_in - amount_out,
            "Date": (entry_date + timedelta(seconds=len(entries))).isoformat(),
            "Balance": float(cells["E"]) if cells.get("E") else None,
        })
    return entries


def _report_unknown_entry_types(entries: list) -> None:
    unknown = {}
    for entry in entries:
        entry_type = (entry.get("Type") or "").strip()
        if _classify_entry_type(entry_type) != "unknown":
            continue
        count, total = unknown.get(entry_type, (0, 0.0))
        unknown[entry_type] = (count + 1, total + float(entry.get("Amount") or 0.0))
    report_unknown_flow_types(PLATFORM_LABEL, {
        entry_type: f"{count} ligne(s), {total:+.2f} EUR - compté(s) comme bonus"
        for entry_type, (count, total) in unknown.items()
    })


def fetch_all_statement_entries(session: requests.Session) -> list:
    """Fetch the FULL statement ledger once, so both the current-month
    totals AND the since-inception XIRR block below can share the same
    single fetch instead of re-requesting it twice. The history comes from
    the xlsx export (see module docstring); the JSON endpoint, which now only
    returns the latest 10 zero-amount rows, is a degraded fallback."""
    log.info("Requesting the account statement spreadsheet...")
    try:
        resp = session.get(
            STATEMENTS_FILE_URL,
            params={
                "startDate": STATEMENTS_FILE_START_DATE,
                "endDate": datetime.now(REPORT_TIMEZONE).date().isoformat(),
                "fileType": "spreadSheet",
                "reportType": "accountStatement",
            },
            timeout=60,
        )
        resp.raise_for_status()
        entries = _parse_statement_xlsx(resp.content)
    except (requests.RequestException, zipfile.BadZipFile, KeyError, ET.ParseError, ValueError, AttributeError):
        log.exception("Could not get the statement spreadsheet - falling back to the JSON API, "
                      "which only returns the latest 10 entries: XIRR and lifetime totals will be incomplete!")
        resp = session.get(STATEMENTS_API_URL, timeout=30, headers={"Accept": "application/json"})
        resp.raise_for_status()
        entries = resp.json() or []
    log.info("Fetched %d statement entr(y/ies).", len(entries))
    _report_unknown_entry_types(entries)
    return entries


def fetch_current_month_statement_totals(session: requests.Session, entries: list | None = None) -> dict:
    """Fetch this calendar month's interest ("Return"-type entries) and
    bonus/cashback/contest totals from the statements API (see module
    docstring), filtering entries by date in Python since this endpoint
    doesn't take a date-range query param (unlike most other platforms'
    equivalents) - it returns the full history, so REPORT_DATE-driven
    "this month" filtering happens locally here. `entries` can be passed in
    (already fetched via fetch_all_statement_entries()) to avoid a second
    HTTP call - fetched fresh if omitted.

    Also returns "closing_balance": each entry's own running `Balance`
    field (see module docstring) as of the LATEST entry dated on or before
    `end_date` - since the full history is already fetched here regardless
    of REPORT_DATE, a month-range backfill run for a PAST month can reuse
    this to fill in that month's real end-of-month total balance (instead
    of only ever having a live current balance available), the same way
    `ClientValue` reflects the live total today - `None` if no entry at or
    before `end_date` was found.
    """
    now = get_report_now(REPORT_TIMEZONE)
    start_date = now.replace(day=1).date()
    end_date = now.date()
    log.info("Filtering statement entries locally for %s to %s...", start_date, end_date)

    if entries is None:
        entries = fetch_all_statement_entries(session)

    interest_received = 0.0
    bonus_cashback_contest = 0.0
    withdrawal_count = 0
    unknown_types = set()
    latest_dt_at_or_before_end = None
    closing_balance = None

    for entry in entries:
        raw_date = entry.get("Date")
        try:
            entry_dt = datetime.fromisoformat(raw_date)
        except (TypeError, ValueError):
            log.warning("Could not parse statement entry date %r - skipping this entry.", raw_date)
            continue
        entry_date = entry_dt.date()

        if entry_date <= end_date and (latest_dt_at_or_before_end is None or entry_dt > latest_dt_at_or_before_end):
            latest_dt_at_or_before_end = entry_dt
            try:
                closing_balance = round(float(entry["Balance"]), 2) if entry.get("Balance") is not None else None
            except (TypeError, ValueError):
                closing_balance = None

        if not (start_date <= entry_date <= end_date):
            continue

        entry_type = (entry.get("Type") or "").strip()
        try:
            amount = float(entry.get("Amount") or 0.0)
        except (TypeError, ValueError):
            amount = 0.0

        flow_kind = _classify_entry_type(entry_type)
        if flow_kind == "interest":
            interest_received += amount
        elif flow_kind == "deposit":
            continue  # capital movement, not income
        elif flow_kind == "withdrawal":
            withdrawal_count += 1
            continue  # capital movement, not income (fee handled separately below)
        elif flow_kind == "internal":
            continue  # transfer between goals, cash-neutral for the account total
        else:
            # "Bonus", or an unrecognised Type (already reported by
            # _report_unknown_entry_types()) - counted as bonus by default.
            bonus_cashback_contest += amount
            unknown_types.add(entry_type)

    if unknown_types:
        log.info(
            "Statement entry Type(s) treated as bonus/cashback/contest this run: %s",
            unknown_types,
        )

    interest_received = round(interest_received, 2)
    bonus_cashback_contest = round(bonus_cashback_contest, 2)
    fees = round(withdrawal_count * WITHDRAWAL_FEE_EUR, 2)
    log.info(
        "This month's (%s to %s) totals: interest_received=%.2f, bonus_cashback_contest=%.2f, withdrawals=%d, fees=%.2f, closing_balance=%s",
        start_date, end_date, interest_received, bonus_cashback_contest, withdrawal_count, fees, closing_balance,
    )
    return {
        "interest_received": interest_received,
        "bonus_cashback_contest": bonus_cashback_contest,
        "fees": fees,
        "closing_balance": closing_balance,
    }


def build_xirr_cashflows(entries: list, end_date: date | None = None) -> dict:
    """Build the since-inception XIRR cashflow list + lifetime bonus/fee/
    interest totals from the REAL per-transaction, per-DATED statements
    ledger (see module docstring) - unlike Iuvo/Lendermarket/Monefit, Go &
    Grow's statements API already gives a genuine dated ledger with a real
    running `Balance` per entry, so this can use REAL cashflow dates (no
    monthly midpoint approximation needed), same tier of accuracy as
    Afranga/Swaper's own XIRR blocks.

    "Deposit"-type entries become NEGATIVE cashflows (money the investor
    put in); any entry whose Type contains "withdraw" becomes a POSITIVE
    cashflow (money returned) MINUS the flat WITHDRAWAL_FEE_EUR fee (the
    fee is silently deducted by Go & Grow, never itemized - see module
    docstring - so it must be subtracted here to keep the reconstructed
    cashflow consistent with what the investor actually received).
    "Return" entries are interest, not an external cashflow (summed into
    `lifetime_interest` instead). Everything else is bonus/cashback/contest
    income (internal, not an external cashflow either).

    `end_date` (added 2026-09-07, for a BACKFILLED past REPORT_DATE month):
    when given, entries dated AFTER it are excluded entirely - needed
    since `entries` is always the account's FULL history (this API has no
    date-range param), so a backfill run's real "today" would otherwise
    leak future-dated entries into a past month's lifetime totals.

    Returns `{"cashflows": [(date, amount), ...], "lifetime_bonus":
    float, "lifetime_fees": float, "lifetime_interest": float,
    "inception_date": date | None}`.
    """
    cashflows = []
    lifetime_bonus = 0.0
    lifetime_interest = 0.0
    withdrawal_count = 0
    inception_date = None

    for entry in entries:
        raw_date = entry.get("Date")
        try:
            entry_date = datetime.fromisoformat(raw_date).date()
        except (TypeError, ValueError):
            continue
        if end_date is not None and entry_date > end_date:
            continue
        if inception_date is None or entry_date < inception_date:
            inception_date = entry_date

        entry_type = (entry.get("Type") or "").strip()
        try:
            amount = float(entry.get("Amount") or 0.0)
        except (TypeError, ValueError):
            amount = 0.0

        flow_kind = _classify_entry_type(entry_type)
        if flow_kind == "deposit":
            cashflows.append((entry_date, -amount))
        elif flow_kind == "withdrawal":
            withdrawal_count += 1
            cashflows.append((entry_date, abs(amount) - WITHDRAWAL_FEE_EUR))
        elif flow_kind == "interest":
            lifetime_interest += amount
        elif flow_kind == "internal":
            continue  # transfer between goals, cash-neutral for the account total
        else:
            lifetime_bonus += amount

    return {
        "cashflows": cashflows,
        "lifetime_bonus": round(lifetime_bonus, 2),
        "lifetime_fees": round(withdrawal_count * WITHDRAWAL_FEE_EUR, 2),
        "lifetime_interest": round(lifetime_interest, 2),
        "inception_date": inception_date,
    }


def compute_average_balance(entries: list, start_date: date, end_date: date) -> float:
    """Day-weighted average of the account's single-goal `Balance` over
    [start_date, end_date] (new Sheet row "solde moyen pondéré investi",
    added 2026-09-08) - the ENTIRE balance counts as "invested" here (see
    module docstring: Go & Grow has no separate uninvested/idle-cash
    wallet, unlike Iuvo/Lendermarket), so "non investi" is always 0.0,
    hardcoded, same convention already used for Cash drag above.

    Unlike Iuvo/Lendermarket/Monefit's coarse monthly-midpoint
    approximation, Go & Grow's statements API already gives a REAL running
    `Balance` per dated entry (see build_xirr_cashflows()'s docstring) - so
    this converts that forward-fill balance into `(date, delta)` events
    (same technique as mintos_diversification.py's cash-side conversion)
    and feeds them into the shared, generic
    compute_time_weighted_average() - a true day-weighted average, not an
    approximation."""
    sortable_entries = []
    for entry in entries:
        raw_date = entry.get("Date")
        try:
            entry_date = datetime.fromisoformat(raw_date).date()
        except (TypeError, ValueError):
            continue
        try:
            balance = round(float(entry["Balance"]), 2) if entry.get("Balance") is not None else None
        except (TypeError, ValueError):
            balance = None
        if balance is None:
            continue
        sortable_entries.append((entry_date, balance))
    sortable_entries.sort(key=lambda pair: pair[0])

    events = []
    running_balance = 0.0
    for entry_date, balance in sortable_entries:
        delta = balance - running_balance
        events.append((entry_date, delta))
        running_balance = balance

    return compute_time_weighted_average(events, start_date, end_date, opening_balance=0.0)


def run() -> None:
    if not GOANDGROW_EMAIL or not GOANDGROW_PASSWORD:
        log.error("GOANDGROW_EMAIL and GOANDGROW_PASSWORD environment variables are required.")
        sys.exit(1)

    log.info("Starting Go & Grow diversification run (pure HTTP, no browser).")

    session = requests.Session()
    # Deliberately no browser-like User-Agent spoofing here: besides being
    # unnecessary (Cloudflare doesn't block this pure-HTTP client, see
    # module docstring), a spoofed Chrome UA has been observed to trip up
    # an unrelated LOCAL corporate proxy's obsolete-browser block when
    # testing on that network.
    session.headers.update({
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })

    try:
        goals, _ = get_or_refresh_session(
            session, SESSION_STATE_FILE,
            fetch_fn=lambda extra: fetch_goals(session),
            login_fn=lambda: (login(session), {}),
            platform_name="Go & Grow",
        )
        balance = fetch_total_balance(goals)
    except Exception:
        log.exception("Failed to log in or fetch the Go & Grow balance.")
        sys.exit(1)

    try:
        entries = retry_call(lambda: fetch_all_statement_entries(session), "statement entries")
        statement_totals = retry_call(
            lambda: fetch_current_month_statement_totals(session, entries=entries), "this month's statement totals"
        )
    except Exception:
        log.exception("Failed to fetch this month's statement totals - aborting rather than writing 0 to the Sheet.")
        sys.exit(1)

    log.info("Go & Grow balance: %.2f EUR", balance)
    log.info(
        "This month's interest: %.2f EUR, bonus/cashback/contest: %.2f EUR, fees: %.2f EUR",
        statement_totals["interest_received"], statement_totals["bonus_cashback_contest"], statement_totals["fees"],
    )

    current_month = is_current_month()
    today_date = get_report_now(REPORT_TIMEZONE).date()
    closing_balance = statement_totals.get("closing_balance")
    # For the real current month, always use the live goal balance
    # (fetch_total_balance()). For a backfilled past month (a month-range
    # run), the statements API's own running "Balance" as of that month's
    # end IS the real historical total - use it instead of skipping the
    # total entirely, falling back to skip_total only if no entry could be
    # found/parsed for that date.
    total = balance if current_month else (closing_balance if closing_balance is not None else balance)
    skip_total = not current_month and closing_balance is None

    # Day-weighted average invested/non-invested balances (new Sheet rows
    # "solde moyen pondéré investi"/"non investi", added 2026-09-08) - see
    # compute_average_balance()'s docstring: "non investi" is always 0.0,
    # this account has no separate uninvested cash wallet.
    avg_invested_balance = None
    avg_non_invested_balance = None
    if entries:
        month_start_date = today_date.replace(day=1)
        avg_invested_balance = compute_average_balance(entries, month_start_date, today_date)
        avg_non_invested_balance = 0.0
        log.info(
            "Solde moyen pondéré - investi: %.2f EUR (%s to %s), non investi: 0.00 EUR (pas de solde non investi séparé).",
            avg_invested_balance, month_start_date, today_date,
        )

    # Go & Grow's statements API has no gross/net/withholding-tax
    # breakdown - "interest_received" (summed "Return"-type entries) is
    # mapped to both gross_interest_received/net_interest_received,
    # withholding_tax defaults to 0.0. Same standardized dict shape as
    # every other *_diversification.py.
    amounts = {
        "total": total,
        "gross_interest_received": statement_totals["interest_received"],
        "net_interest_received": statement_totals["interest_received"],
        "withholding_tax": 0.0,
        "bonus_cashback_contest": statement_totals["bonus_cashback_contest"],
    }

    fill_current_month_amounts(
        platform=PLATFORM_LABEL,
        amounts=amounts,
        section="Crowdlending savings",
        skip_total=skip_total,
    )

    # Monthly gross-yield waterfall ("Rendements % brut" block, added
    # 2026-09-14) - the non-annualized, this-month-only sibling of the
    # since-inception XIRR waterfall below. See
    # shared/monthly_yield_waterfall.py's module docstring for why this
    # is a plain division (no IRR-solving needed). "Cash drag brut %" is
    # ALWAYS hardcoded 0.0 (same reasoning as "Cash drag"/"XIRR Cash
    # drag" above - no idle-cash wallet exists on this account) and
    # "Taxes brut %" stays 0.0 too (no withholding tax on this platform).
    rendement_brut_value = None
    monthly_yield_shares: dict = {}
    # Denominator is the PREVIOUS month's average balance (like the other platforms), so an account's first month has no yield.
    avg_invested_prev_month = None
    if entries:
        prev_month_end_date = today_date.replace(day=1) - timedelta(days=1)
        avg_invested_prev_month = compute_average_balance(entries, prev_month_end_date.replace(day=1), prev_month_end_date)
    if avg_invested_prev_month is not None and avg_invested_prev_month > 0:
        monthly_yield_steps = [
            ("Intérêts brut %", statement_totals["interest_received"]),
            ("Cash drag brut %", 0.0),
            ("Bonus brut %", statement_totals["bonus_cashback_contest"]),
            ("Frais brut %", -statement_totals["fees"]),
            ("Taxes brut %", 0.0),
        ]
        monthly_yield_shares = compute_monthly_yield_shares(
            avg_invested_prev_month, monthly_yield_steps, log=log, log_context="Go & Grow",
        )
        rendement_brut_value = sum(v for v in monthly_yield_shares.values() if v is not None)
        log.info(
            "Monthly gross-yield waterfall shares: Rendements %% brut=%.2f%% %r",
            rendement_brut_value * 100, {k: round(v * 100, 4) for k, v in monthly_yield_shares.items() if v is not None},
        )

    # Since-inception XIRR (money-weighted return) + the XIRR Bonus/Cash
    # drag/Taxes-Frais/Intérêts pie-chart shares - unlike Iuvo/Lendermarket/
    # Monefit, Go & Grow's statements API already gives a REAL per-
    # transaction dated ledger (see build_xirr_cashflows()'s docstring), so
    # real dates are used directly, no monthly midpoint approximation
    # needed. "Cash drag"/"XIRR Cash drag" are ALWAYS hardcoded 0.0 (a
    # real, verified figure, not a placeholder, regardless of current vs.
    # backfilled month): this account has a single goal whose ENTIRE
    # balance earns Go & Grow's daily return from day one - there is no
    # separate uninvested/idle-cash wallet in this data model (unlike
    # Iuvo's real available_funds vs receivables_p2p split), so there is
    # nothing for a cash-drag calculation to measure.
    #
    # Added 2026-09-07: this block can now ALSO be computed for a
    # BACKFILLED (past) REPORT_DATE month, not just the real current month
    # - unlike most other platforms, this doesn't need a separate
    # reconstruct_outstanding()-style helper at all, since `entries`
    # already is the account's FULL history (no date-range param exists on
    # this API) and each entry carries its own real running `Balance` -
    # the terminal value for a backfilled month is simply `closing_balance`
    # (already computed above by fetch_current_month_statement_totals() as
    # the latest entry's Balance at/before `today_date`, which for a
    # month-range backfill run IS that month's own end date via
    # REPORT_DATE). `build_xirr_cashflows(entries, end_date=today_date)`
    # excludes any entry dated AFTER `today_date` so a backfill run's real
    # "today" doesn't leak future cashflows/bonus/interest into a past
    # month's totals.
    xirr_value = None
    bonus_xirr_contribution = None
    frais_xirr_contribution = None
    interest_xirr_contribution = None
    terminal_value = balance if current_month else closing_balance
    if entries and terminal_value is not None:
        xirr_data = build_xirr_cashflows(entries, end_date=today_date)
        signed_cashflows = list(xirr_data["cashflows"])
        signed_cashflows.append((today_date, terminal_value))

        xirr_value = compute_xirr(signed_cashflows)
        if xirr_value is None:
            log.warning("Could not compute XIRR from %d real cashflow(s) - XIRR row will not be updated.", len(signed_cashflows) - 1)
        else:
            log.info(
                "Computed since-inception XIRR as of %s: %.2f%% (%d real cashflow(s), total value %.2f EUR).",
                today_date, xirr_value * 100, len(signed_cashflows) - 1, terminal_value,
            )

            lifetime_bonus_total = xirr_data["lifetime_bonus"]
            lifetime_fees_total = xirr_data["lifetime_fees"]
            # XIRR Intérêts: counterfactual XIRR share attributable to real
            # interest received since inception ("Return"-type entries, no
            # withholding tax on this platform, so lifetime_interest
            # already IS the gross/net figure - no Cash drag data source
            # exists here either, see module docstring, so no missed-
            # earnings step is needed).
            lifetime_gross_interest = xirr_data["lifetime_interest"]

            # Waterfall decomposition (switched from Shapley 2026-09-09,
            # see shared/xirr_waterfall.py's module docstring for why):
            # walks a true 0%-return baseline up to terminal_value in the
            # fixed order Intérêts -> Bonus -> Frais (no Cash drag/Taxes
            # steps - Go & Grow has neither an idle-cash wallet nor
            # withholding tax, see module docstring) - each euro counted
            # exactly once, so the shares sum EXACTLY to XIRR real
            # (checked at runtime via a warning log).
            steps = [
                ("XIRR Intérêts", lifetime_gross_interest),
                ("XIRR Bonus", lifetime_bonus_total),
                ("XIRR Frais", -lifetime_fees_total),
            ]
            waterfall_shares = compute_waterfall_xirr_shares(
                signed_cashflows[:-1], today_date, terminal_value, steps,
                log=log, log_context="Go & Grow",
            )
            bonus_xirr_contribution = waterfall_shares.get("XIRR Bonus")
            frais_xirr_contribution = waterfall_shares.get("XIRR Frais")
            interest_xirr_contribution = waterfall_shares.get("XIRR Intérêts")
            log.info(
                "XIRR Waterfall shares (since-inception): %r",
                {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
            )

    # No bonus/cashback/contest statement entry Type has been observed yet
    # on this account (see module docstring) - everything currently
    # defaults into "Bonus", same catch-all convention used by
    # monefit_diversification.py until a real one shows up and its exact
    # Type label can be mapped to the right sub-row. "frais" is a real,
    # confirmed fee bucket (see module docstring) - written on the
    # existing "frais" sub-row under the Go & Grow block. "XIRR"/"Cash
    # drag" and the XIRR Bonus/Cash drag/Taxes-Frais/Intérêts pie-chart
    # shares are only included when actually computed. "XIRR Intérêts"
    # (added 2026-09-07) sits right after "XIRR Taxes/Frais" - this pushes
    # the block one row taller than it was verified at 2026-08-14, so
    # `max_rows` is bumped 15 -> 16 to keep the search bounded before the
    # next platform block. IMPORTANT: a "XIRR Intérêts" row must exist in
    # the Go & Grow block on the sheet itself (right after "XIRR
    # Taxes/Frais") for this new value to actually land somewhere - this
    # script fills an existing row by label, it doesn't insert new
    # labelled rows into this block.
    bonus_breakdown = {"Bonus": statement_totals["bonus_cashback_contest"], "frais": statement_totals["fees"]}
    if rendement_brut_value is not None:
        bonus_breakdown["Rendements % brut"] = rendement_brut_value
    for step_name in ("Intérêts brut %", "Cash drag brut %", "Bonus brut %", "Frais brut %", "Taxes brut %"):
        step_value = monthly_yield_shares.get(step_name)
        if step_value is not None:
            bonus_breakdown[step_name] = step_value
    if xirr_value is not None:
        bonus_breakdown["XIRR"] = xirr_value
        bonus_breakdown["XIRR Cash drag"] = 0.0
        bonus_breakdown["XIRR Taxes"] = 0.0
    if bonus_xirr_contribution is not None:
        bonus_breakdown["XIRR Bonus"] = bonus_xirr_contribution
    if frais_xirr_contribution is not None:
        bonus_breakdown["XIRR Frais"] = frais_xirr_contribution
    if interest_xirr_contribution is not None:
        bonus_breakdown["XIRR Intérêts"] = interest_xirr_contribution
    if avg_invested_balance is not None:
        bonus_breakdown[INVESTED_BALANCE_LABEL] = avg_invested_balance
    if avg_non_invested_balance is not None:
        bonus_breakdown[NON_INVESTED_BALANCE_LABEL] = avg_non_invested_balance
    fill_current_month_bonus_breakdown(
        platform=PLATFORM_LABEL,
        breakdown=bonus_breakdown,
        section="Crowdlending savings",
    )

    if current_month:
        fill_geographic_repartition_amounts([{"name": PLATFORM_LABEL, "amount": balance}])

        # Go & Grow has no vaults/terms - the whole balance is withdrawable
        # at any time, i.e. a remaining term of 0 days. Own try/except: the
        # "durée" tab is a secondary view, its failure must not fail the run.
        rates = RateWeights()
        try:
            durations = {PLATFORM_LABEL: {(0, 0): round(balance, 2)}} if round(balance, 2) > 0 else {}
            # `AnnualTargetReturnRate` is a fraction (0.06 = 6 %). The goal exposes no loan term (`TargetDate` is
            # the saver's own target, null here): base_term stays None, so Go & Grow is left out of the "taux" tab.
            for goal in goals:
                if goal.get("AnnualTargetReturnRate") is not None:
                    log.warning("No base term exposed by Go & Grow for its goal - excluded from the 'taux' sheet.")
                    rates.add(PLATFORM_LABEL, (0, 0), goal.get("ClientValue"), float(goal["AnnualTargetReturnRate"]) * 100, base_term=None)
            fill_remaining_duration_amounts(PLATFORM_LABEL, durations, platform_level=True, rates=rates)
        except Exception:
            log.exception("Failed to update the 'durée' sheet for Go & Grow.")
        else:
            # Only when the durations were filled: a half-built `rates` would wipe the base-term rows of "taux".
            try:
                fill_rate_amounts(PLATFORM_LABEL, rates, platform_level=True)
            except Exception:
                log.exception("Failed to update the 'taux' sheet for Go & Grow.")


if __name__ == "__main__":
    run()