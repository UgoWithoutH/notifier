"""Swaper portfolio "loan originator breakdown" fetcher.

Same family as afranga_diversification.py / peerberry_diversification.py /
lendermarket_diversification.py / loanch_diversification.py: logs into
swaper.com (reusing swaper_invest_bot.login(), which already handles
email/password + TOTP 2FA - not duplicated here) and reads the "Loan
Originator Breakdown" widget on the Open Investments page
(https://swaper.com/en/investments/open-investments), which shows one
percentage per loan originator (e.g. "Wandoo Finance Group 14.44%", "SW
Finance 85.56%") plus the total currently allocated/invested amount (e.g.
"5076.18 €"). The per-originator EUR amount isn't shown directly, so it's
computed as `total_invested * percentage / 100`, per the user's own
instructions. No email is sent - the amounts are just logged and handed to
fill_current_month_amounts() (see google_sheet.py) so they can
be filled into a Google Sheet, mirroring the other *_diversification.py
scripts.

Widget markup verified against the real account on 2026-07-09 (a Recharts
pie chart + legend, both under `.statistics-pie-card`):
- The card whose `.title` is "Loan Originator Breakdown" contains a
  `.statistics-pie-bottom-container` with one `.statistics-legend-container`
  per originator: `<div class="statistics-pill-container">...<pill/>Wandoo
  Finance Group</div><div>14.44%</div>` - the originator name is the
  `.statistics-pill-container`'s own text (after the empty colored-pill
  div), the percentage is the container's second child `<div>`.
- The total invested amount is in a separate `.statistics-value-container`
  widget: `<div class="amount-text">5076.18 €</div><div
  class="value-text">Currently Allocated</div>` - found via the
  `.value-text` div whose text is "Currently Allocated", value read from
  its previous sibling `.amount-text`.

Also fetches this calendar month's "Interest Received" from the Account
Statement page (https://swaper.com/en/investments/account-statement) - see
fetch_current_month_interest_received() below, same idea as
loanch_diversification.fetch_current_month_statement_totals().

Also computes a since-inception XIRR (money-weighted return) plus this
month's Cash drag and the XIRR Bonus / XIRR Cash drag / XIRR Taxes/Frais /
XIRR Intérêts pie-chart shares (see run() below, and
afranga_diversification.py's own docstring for the full since-inception
XIRR methodology, shared across every *_diversification.py that computes
it).

Added 2026-08-19: XIRR Intérêts, the counterfactual XIRR share
attributable to real net interest received since inception (mirrors
afranga_diversification.py's/peerberry_diversification.py's own XIRR
Intérêts block exactly - same counterfactual-XIRR pattern as Bonus/Cash
drag/Taxes above). Like PeerBerry (and unlike Afranga, which has a real
gross/withholding-tax split to subtract), Swaper's account-entries API has
no withholding-tax data at all (taxes_xirr_contribution is hardcoded to
0.0 above for the same reason) - so `lifetime_statement_totals["earned_interest"]`
already IS the lifetime net interest figure, used directly as
`lifetime_net_interest`, no extra fetch/subtraction needed. As with
Afranga/PeerBerry, a "XIRR Intérêts" row must already exist in the Swaper
block on the sheet itself (right after "XIRR Taxes/Frais") for this new
value to land anywhere - fill_current_month_bonus_breakdown() fills an
existing row by label, it doesn't insert new labelled rows. `max_rows` is
bumped 18 -> 19 to keep the search bounded past this now-taller block.

Added 2026-09-07: this whole XIRR/Cash drag block can now also be computed
for a BACKFILLED (past) REPORT_DATE month, not just the real current
month - mirrors afranga_diversification.py's own
reconstruct_outstanding()/compute_xirr_block_as_of() pattern: outstanding
("Currently Allocated") is reconstructed for an arbitrary past end_date by
replaying every account-entries row's effect on invested principal
(reconstruct_outstanding()/_outstanding_delta_for_entry()), and the
terminal value is that reconstructed outstanding + the account-entries
API's own closing_balance for that date. Updated 2026-12-16: the referral
bonus now appears in account-entries as `REFER_FRIEND_BONUS` (+20 EUR on
2026-11-23, a cash credit, not interest - the API's `earnedInterest`
excludes it), so "XIRR Bonus" / "Bonus brut %" are computed from those dated
ledger rows for any month, and the bonus page figure is only a fallback /
cross-check.

Added 2026-09-09: switched the XIRR Bonus/Cash drag/Intérêts shares from
isolated counterfactuals (cancel ONE factor, XIRR_real - XIRR_without that
factor) to a proper Shapley-value decomposition (see
shared/xirr_shapley.py's module docstring) - the old method left an
unexplained gap between XIRR and the sum of its "explaining" shares
because XIRR is non-linear in its cashflows (interaction effects between
factors were silently dropped). Shapley shares are additive by
construction. Also split the old single "XIRR Taxes/Frais" share into
"XIRR Taxes" and "XIRR Frais" - Swaper has neither withholding tax nor a
distinct fee concept at all, so BOTH are hardcoded to 0.0 (not computed
via Shapley, never part of the game).

Required env vars:
    SWAPER_EMAIL, SWAPER_PASSWORD      -> Swaper account credentials (shared
                                           with swaper_invest_bot.py)
Optional:
    SWAPER_TOTP_SECRET                  -> base32 secret used to set up
                                            Google Authenticator, needed if
                                            2FA is enabled on the account
    GOOGLE_SHEET_ID, GOOGLE_CREDENTIALS  -> used to write this month's totals
                                            to the Google Sheet via
                                            fill_current_month_amounts() (see
                                            google_sheet.py)
"""

import re
import logging
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

from shared.duration_status_history import BUYBACK_WINDOW_DAYS
from shared.flow_types import report_unknown_flow_types
from shared.google_sheet import (
    buyback_days_for,
    country_name_key,
    fill_current_month_amounts,
    fill_current_month_bonus_breakdown,
    fill_geographic_repartition_amounts,
    fill_geographic_repartition_uninvested_amount,
    fill_remaining_duration_amounts,
    french_country_name,
    with_countries,
)
from shared.rate_sheet import fill_rate_amounts
from shared.remaining_duration import RateWeights, base_term_between, base_term_from_days, overdue_months_and_days, remaining_months_and_days
from shared.report_date import get_report_now, is_current_month
from shared.retry import retry_call
from shared.state import load_state, save_state
from shared.weighted_average import INVESTED_BALANCE_LABEL, NON_INVESTED_BALANCE_LABEL, compute_time_weighted_average
from shared.monthly_yield_waterfall import compute_monthly_yield_shares
from shared.xirr import compute_xirr
from shared.xirr_waterfall import compute_waterfall_xirr_shares

load_dotenv()

from playwright.sync_api import sync_playwright

from shared.browser_stealth import get_context_options, get_launch_options, apply_stealth
from monitors.swaper_invest_bot import login, SWAPER_EMAIL, SWAPER_PASSWORD, fetch_loans, extract_balance

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("swaper_diversification")

OPEN_INVESTMENTS_URL = "https://swaper.com/en/investments/open-investments"
STATEMENT_PAGE_URL = "https://swaper.com/en/investments/account-statement"
ACCOUNT_ENTRIES_API_URL = "https://swaper.com/rest/public/profile/account-entries"
REFERRAL_BONUS_PAGE_URL = "https://swaper.com/en/bonuses/refer-friends"
OPEN_INVESTMENTS_API_URL = "https://swaper.com/rest/public/profile/invests"
CMS_URL = "https://swaper.com/rest/public/cms"
# Name used in the loan-originators CMS page -> name of the originator in the account breakdown (the CMS
# uses the legal name, the breakdown the display name).
CMS_ORIGINATOR_ALIASES = {
    "wandoo-pe": "Wandoo Peru",
    "one-leasing": "One Leasing DOOEL Skopje",
    "sw-finance": "SW Finance",
}
# Part of the multi-country Wandoo Finance Group, which the account breakdown reports as one originator.
CMS_IGNORED_SLUGS = {"wandoo-pl"}
OPEN_INVESTMENTS_PAGE_SIZE = 100
# (loanStatus, loanStatusDetail) filters of the invests API whose union is
# every open investment: a DELAYED (late) loan is NOT returned by
# loanStatus="OPEN" (verified live 2026-10-16), only by loanStatusDetail
# "DELAYED". "EXTENDED" is the API's third progress status (the enum is
# [EXTENDED, DELAYED, CURRENT]); it had no rows on 2026-10-16.
OPEN_INVESTMENTS_FILTERS = (("OPEN", None), (None, "DELAYED"), (None, "EXTENDED"))
STORAGE_STATE_FILE = Path(__file__).parent / "swaper_diversification_storage_state.json"
# Cache of every deposit/withdrawal cashflow ever fetched for the XIRR
# calculation (see get_cached_account_cashflows() below) - avoids
# re-fetching the account's ENTIRE history from the account-entries API on
# every monthly run; only entries since the last run's cutoff are fetched
# and merged in. The XIRR itself is still recomputed from scratch (see
# compute_xirr()) over the FULL merged list every run - XIRR is a root of a
# non-linear equation over all historical cashflows, it cannot be derived
# from last month's XIRR value plus just this month's new flows.
XIRR_CASHFLOWS_STATE_FILE = Path(__file__).parent / "swaper_xirr_cashflows_state.json"
# "all_entries" (every transactionType, unfiltered) is cached alongside
# "cashflows" (FUNDING/WITHDRAW*-only, for XIRR) so compute_average_idle_cash()'s
# Cash drag reconstruction reuses the SAME incremental fetch instead of
# re-fetching the whole history every run - see get_cached_account_cashflows().
XIRR_CASHFLOWS_STATE_DEFAULT = {"cashflows": [], "all_entries": [], "last_fetched_date": None}
# Rows can be posted days after their own date, so re-fetch this many days before the cache frontier.
XIRR_CACHE_OVERLAP_DAYS = 30
# Verified live 2026-08-14 (full-history probe): pageSize=1000 returned this
# account's entire history (352 records) in one page - a larger pageSize
# (5000) was REJECTED by the API with HTTP 400 (undocumented server-side
# cap). Kept as a generous page size/safety net for accounts with more
# history than this one.
XIRR_PAGE_SIZE = 1000
# XIRR is a since-inception money-weighted return (not per-month) - this
# start date is early enough to cover any real account's full history.
XIRR_HISTORY_START_DATE = "2000-01-01"
# Swaper's own "This Month" quick filter (verified 2026-07-10 by capturing its
# request) uses the CURRENT calendar month up to TODAY (bookingDateFrom = 1st
# of the month, bookingDateTo = today) - not the full month like Loanch's
# equivalent filter. Pin the timezone explicitly (rather than relying on the
# executing machine's local clock, e.g. UTC on a CI runner) so "today"/"this
# month" are computed in the account's own local time.
REPORT_TIMEZONE = ZoneInfo("Europe/Paris")


def _parse_amount(text: str):
    """Parse a currency-formatted amount (e.g. "5076.18 €", "5 076.18 €")
    into a float, without assuming a fixed locale - whichever of ',' or '.'
    appears last is treated as the decimal separator, the other (or
    repeats of it) as thousands separators."""
    if not text:
        return None
    cleaned = text.replace("\xa0", " ").strip()
    cleaned = re.sub(r"[^\d.,\s-]", "", cleaned).replace(" ", "")
    if not cleaned:
        return None

    has_comma, has_dot = "," in cleaned, "." in cleaned
    if has_comma and has_dot:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif has_comma:
        last_part = cleaned.rsplit(",", 1)[-1]
        if len(last_part) == 2:
            cleaned = cleaned.replace(",", "", cleaned.count(",") - 1).replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")

    try:
        return float(cleaned)
    except ValueError:
        return None


def fetch_originator_countries() -> dict:
    """{country_name_key(originator): country (French name)} from Swaper's public CMS (the data of the "Loan
    originators" page, no login; verified live 2026-12-01: each `loan-originators.<slug>` entry is
    "legal name; website; founded; country; employees; ..."). An originator active in several countries
    (Wandoo Finance Group: Latvia, Spain) is left out so that it is reported instead of getting a wrong country.
    Best effort: {} on any error."""
    try:
        r = requests.get(
            CMS_URL,
            params={"language": "EN", "platform": "WEB", "types": "APP_TRANSLATION"},
            # The API only answers 200 to this exact Accept header (406 with plain application/json) and the
            # site answers 403 to a bare "Mozilla/5.0" user agent.
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
            },
            timeout=30,
        )
        r.raise_for_status()
        entries = r.json()["APP_TRANSLATION"]["entries"]["loan-originators"]
    except Exception:
        log.exception("Could not fetch Swaper's public loan originators data.")
        return {}
    countries = {}
    for slug, value in entries.items():
        fields = [part.strip() for part in value.split(";")] if isinstance(value, str) else []
        if len(fields) < 4 or not fields[0] or slug in CMS_IGNORED_SLUGS:
            continue
        names = [fields[0], CMS_ORIGINATOR_ALIASES.get(slug)]
        parts = [part.strip() for part in fields[3].split(",") if part.strip()]
        found = {french_country_name(part) for part in parts}
        if len(found) != 1 or None in found:
            continue
        for name in names:
            if name:
                countries[country_name_key(name)] = next(iter(found))
    return countries


def fetch_breakdown(page) -> dict:
    """Navigate to the Open Investments page and read the "Loan Originator
    Breakdown" widget (per-originator percentages) and the "Currently
    Allocated" total invested amount. See module docstring for the
    verified selectors."""
    page.goto(OPEN_INVESTMENTS_URL, wait_until="networkidle")
    page.wait_for_selector(".statistics-pie-bottom-container", timeout=30000)
    page.wait_for_timeout(1000)  # let the chart/legend finish rendering

    raw = page.evaluate(
        """
        () => {
            const cards = Array.from(document.querySelectorAll('.statistics-pie-card'));
            const card = cards.find((c) => c.querySelector('.title') && c.querySelector('.title').textContent.includes('Loan Originator Breakdown'));
            const originators = [];
            if (card) {
                const legends = card.querySelectorAll('.statistics-pie-bottom-container .statistics-legend-container');
                legends.forEach((legend) => {
                    const nameEl = legend.querySelector('.statistics-pill-container');
                    const percentEl = nameEl ? nameEl.nextElementSibling : null;
                    if (nameEl && percentEl) {
                        originators.push({ name: nameEl.textContent.trim(), percentage: percentEl.textContent.trim() });
                    }
                });
            }

            let totalInvested = null;
            const valueText = Array.from(document.querySelectorAll('.value-text')).find((el) => el.textContent.trim() === 'Currently Allocated');
            if (valueText) {
                const amountEl = valueText.previousElementSibling;
                totalInvested = amountEl ? amountEl.textContent.trim() : null;
            }

            return { originators, totalInvested };
        }
        """
    )

    log.info("Raw values read from the Open Investments page: %r", raw)

    if not raw.get("originators"):
        raise RuntimeError("Could not find the 'Loan Originator Breakdown' widget on the Open Investments page.")
    if not raw.get("totalInvested"):
        raise RuntimeError("Could not find 'Currently Allocated' on the Open Investments page.")

    total_invested = _parse_amount(raw["totalInvested"])
    if total_invested is None:
        raise RuntimeError(f"Could not parse the total invested amount out of {raw['totalInvested']!r}.")

    originators = []
    for o in raw["originators"]:
        percentage = _parse_amount(o["percentage"])
        if percentage is None:
            raise RuntimeError(f"Could not parse the percentage out of {o['percentage']!r} for {o['name']!r}.")
        originators.append({"originator": o["name"], "percentage": percentage})

    return {"total_invested": total_invested, "originators": originators}


def fetch_open_investments(page) -> list:
    """Every open investment from `POST /rest/public/profile/invests` (the
    Open Investments page's own list; verified live 2026-10-16), paginated,
    merged over OPEN_INVESTMENTS_FILTERS (deduplicated by row "id").
    Each row has "group" (the loan originator, same name as the breakdown
    widget), "dueDate" (exact maturity, "YYYY-MM-DD"), "ownAmount" (the
    investor's outstanding amount), "nextPaymentDate" and
    "progressStatusDetail" (CURRENT / DELAYED / EXTENDED; DELAYED = late,
    see aggregate_remaining_durations()). Rows whose "status" isn't "OPEN"
    are dropped."""
    investments = []
    seen_ids = set()
    for loan_status, status_detail in OPEN_INVESTMENTS_FILTERS:
        page_number = 1
        fetched = 0
        while True:
            result = page.evaluate(
                """
                async ([url, pageNumber, pageSize, loanStatus, loanStatusDetail]) => {
                    const raw = localStorage.getItem('X-XSRF-TOKEN');
                    const token = raw ? JSON.parse(raw) : null;
                    const res = await fetch(url, {
                        method: 'POST',
                        credentials: 'include',
                        headers: { 'content-type': 'application/json;charset=UTF-8', 'x-xsrf-token': token },
                        body: JSON.stringify({
                            page: pageNumber, pageSize: pageSize, loanStatusDetail: loanStatusDetail, loanStatus: loanStatus,
                            amountFrom: null, amountTo: null, groups: [], productTypes: [],
                        }),
                    });
                    return { ok: res.ok, status: res.status, body: await res.json().catch(() => null) };
                }
                """,
                [OPEN_INVESTMENTS_API_URL, page_number, OPEN_INVESTMENTS_PAGE_SIZE, loan_status, status_detail],
            )
            if not result.get("ok"):
                raise RuntimeError(f"Open investments API returned status {result.get('status')} (page {page_number})")

            body = result.get("body") or {}
            results = body.get("results") or []
            fetched += len(results)
            for row in results:
                if row.get("status") == "OPEN" and row.get("id") not in seen_ids:
                    seen_ids.add(row.get("id"))
                    investments.append(row)
            total_records = body.get("totalRecords")
            if not results or total_records is None or fetched >= total_records:
                break
            page_number += 1

    return investments


def _parse_iso_date(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _missed_payment_date(inv: dict):
    """Due date of the payment a late investment missed: its
    "nextPaymentDate", else the earliest unpaid ("OPEN") schedule item's
    "dueDate". None if neither is usable."""
    due = _parse_iso_date(inv.get("nextPaymentDate"))
    if due is not None:
        return due
    unpaid = [
        _parse_iso_date(item.get("dueDate")) for item in inv.get("scheduleItems") or []
        if item.get("status") == "OPEN"
    ]
    unpaid = [d for d in unpaid if d is not None]
    return min(unpaid) if unpaid else None


def _base_term(inv: dict):
    """Original term of an investment as (months, days) for the "taux" tab, or None. Swaper's rows carry
    "loanTerm": {"unit": "MONTHS"|"DAYS", "value": N} (verified live 2026-10-26: 24 or 12 months for the long-term
    loans, 30 days for a short-term one, equal to startDate -> dueDate); falls back to "startDate" ->
    "dueDate" when it is missing or in another unit."""
    term = inv.get("loanTerm")
    if isinstance(term, dict):
        unit = str(term.get("unit") or "").upper()
        value = term.get("value")
        if unit == "DAYS":
            result = base_term_from_days(value)
            if result is not None:
                return result
        elif unit == "MONTHS" and isinstance(value, int) and value > 0:
            return (value, 0)
    return base_term_between(_parse_iso_date(inv.get("startDate")), _parse_iso_date(inv.get("dueDate")))


def aggregate_remaining_durations(investments: list, today: date, rates: RateWeights | None = None) -> dict:
    """Group open investments by loan originator, then by remaining term as
    of `today` (months, days): {originator: {(months, days): outstanding}}.
    Investments without a parseable due date, or with nothing outstanding
    (late loans already bought back have ownAmount 0), are skipped.

    Swaper's only late signal is `progressStatusDetail` == "DELAYED" (the
    enum is CURRENT / DELAYED / EXTENDED; verified live 2026-10-16 on 2
    DELAYED loans, which `loanStatus="OPEN"` does not return). Such a loan is
    grouped by how long ago its missed payment was due (`nextPaymentDate`,
    else the earliest unpaid schedule item) when that date is in the past,
    otherwise it keeps its remaining term. Swaper exposes no default status
    (its loans are bought back by the originator), so none is flagged.

    `rates` (optional RateWeights) collects each investment's
    `interestRatePerYear` (already in percent, e.g. 14 or 12) and its original
    term (see _base_term(), None excludes it from the "taux" tab)."""
    result = {}
    for inv in investments:
        originator = (inv.get("group") or "Unknown").strip()
        amount = float(inv.get("ownAmount") or 0.0)
        maturity = _parse_iso_date(inv.get("dueDate"))
        if maturity is None:
            log.warning("No usable due date for an investment of %s (%.2f EUR) - skipped.", originator, amount)
            continue
        if amount <= 0:
            continue
        term = None
        if inv.get("progressStatusDetail") == "DELAYED":
            missed = _missed_payment_date(inv)
            if missed is not None:
                term = overdue_months_and_days(today, missed)
        if term is None:
            term = remaining_months_and_days(today, maturity)
        durations = result.setdefault(originator, {})
        durations[term] = durations.get(term, 0.0) + amount
        if rates is not None:
            base_term = _base_term(inv)
            if base_term is None:
                log.warning("No base term found for an investment of %s (%.2f EUR) - excluded from the 'taux' sheet.", originator, amount)
            rates.add(originator, term, amount, inv.get("interestRatePerYear"), base_term=base_term)
    return result


def bought_back_amounts(entries: list, today: date) -> dict:
    """{originator: principal bought back by its originator over the last BUYBACK_WINDOW_DAYS days up to `today`},
    from the account entries (BUYBACK_PRINCIPAL rows, the loan is then closed so it is no longer in the open
    investments). Only originators with a buyback delay in the "durée" tab are considered (no delay = no buyback).
    Swaper also buys back loans that were not late (verified 2026-11-19: over half of the 27 buybacks of the
    account came 1-29 days after the investment), and the entries carry no due date: a buyback only counts when it
    happens at least the originator's buyback delay after the loan's first investment (a loan can't be late for the
    delay before that)."""
    window_start = today - timedelta(days=BUYBACK_WINDOW_DAYS - 1)
    first_invested = {}
    for entry in entries or []:
        invested = _parse_iso_date(entry.get("bookingDate"))
        if entry.get("transactionType") == "INVESTMENT" and invested is not None:
            loan_id = entry.get("loanId")
            first_invested[loan_id] = min(invested, first_invested.get(loan_id, invested))
    result = {}
    for entry in entries or []:
        if entry.get("transactionType") != "BUYBACK_PRINCIPAL":
            continue
        booked = _parse_iso_date(entry.get("bookingDate"))
        originator = (entry.get("loanOriginator") or "Unknown").strip()
        if booked is None or not window_start <= booked <= today:
            continue
        buyback_days = buyback_days_for("Swaper", originator)
        invested = first_invested.get(entry.get("loanId"))
        if not buyback_days or (invested is not None and (booked - invested).days < buyback_days):
            continue
        result[originator] = result.get(originator, 0.0) + float(entry.get("amount") or 0.0)
    return result


def compute_amounts(breakdown: dict) -> list:
    """Compute each originator's invested amount as
    `total_invested * percentage / 100`, sorted by amount descending."""
    total_invested = breakdown["total_invested"]
    amounts = [
        {"originator": o["originator"], "outstanding": round(total_invested * o["percentage"] / 100, 2)}
        for o in breakdown["originators"]
    ]
    amounts.sort(key=lambda o: o["outstanding"], reverse=True)
    return amounts


def fetch_current_month_interest_received(page) -> dict:
    """Fetch this calendar month's "Interest Received" total, as shown on
    the Account Statement page's transactions summary
    (https://swaper.com/en/investments/account-statement), via the same
    `account-entries` API the page's own "This Month" quick filter uses.

    Verified against the real account on 2026-07-10:

    1. Clicking the "This Month" quick filter on the Account Statement tab
       sends `POST https://swaper.com/rest/public/profile/account-entries`
       with a JSON body including `bookingDateFrom`/`bookingDateTo` set to
       the 1st of the current month through TODAY (not the full calendar
       month like Loanch's equivalent filter) - reproduced here the same
       way. "Last Month" was also captured for comparison and confirmed to
       use the full previous month's first/last day instead.
    2. The response's `earnedInterest` field (12.19 for July 2026) matched
       the "Interest Received" figure shown in the summary card exactly
       (the other cards - "Bought Loans", "Sold Loans", "Deducted Taxes" -
       map to the response's `investments`/`soldInvestments`/`taxes` fields
       respectively, not used here since only Interest Received was asked
       for).
    3. This endpoint is CSRF-protected (plain `fetch(..., {credentials:
       'include'})` alone gets HTTP 403 "Forbidden") - unlike every other
       *_diversification.py's API calls so far. The required
       `X-XSRF-TOKEN` header value is NOT in a readable cookie (it's not
       exposed via `document.cookie` at all despite the header's name) -
       it's mirrored into `localStorage['X-XSRF-TOKEN']` (a JSON-quoted
       string) by the site's own JS, read from there instead.

    Also returns this SAME response's `openingBalance`/`closingBalance`
    fields (verified live 2026-08-14: `closingBalance` for a range ending
    today matches the live uninvested "non investi" balance exactly, e.g.
    8.19 EUR both ways) - the real uninvested-cash balance at the start/end
    of the queried range, needed by run() to compute the "Cash drag" row
    (average idle cash this month x the yield the invested capital earned
    this month).
    """
    now = get_report_now(REPORT_TIMEZONE)
    start_date = now.replace(day=1).strftime("%Y-%m-%d")
    end_date = now.strftime("%Y-%m-%d")
    return fetch_statement_totals(page, start_date, end_date)


def fetch_statement_totals(page, start_date: str, end_date: str) -> dict:
    """Same account-entries API call as fetch_current_month_interest_received()
    (see that function's docstring for the endpoint/auth/field details),
    generalized to an arbitrary [start_date, end_date] range (both
    "YYYY-MM-DD") - used by run() to fetch SINCE-INCEPTION opening/closing
    balance + earned interest (needed for a genuine since-inception "Cash
    drag" share of XIRR), not just the current calendar month.
    """
    log.info("Requesting account-entries API for booking dates %s to %s...", start_date, end_date)

    result = page.evaluate(
        """
        async ([url, startDate, endDate]) => {
            const raw = localStorage.getItem('X-XSRF-TOKEN');
            const token = raw ? JSON.parse(raw) : null;
            const res = await fetch(url, {
                method: 'POST',
                credentials: 'include',
                headers: { 'content-type': 'application/json;charset=UTF-8', 'x-xsrf-token': token },
                body: JSON.stringify({
                    page: 1, pageSize: 9, sortOption: null,
                    interestRateFrom: null, interestRateTo: null,
                    remainingTermMonthsFrom: null, remainingTermMonthsTo: null,
                    availableInvestmentAmountFrom: null, availableInvestmentAmountTo: null,
                    countryCodes: [], amountFrom: null, amountTo: null, filtered: false,
                    transactionTypes: [], bookingDateFrom: startDate, bookingDateTo: endDate,
                }),
            });
            return { ok: res.ok, status: res.status, body: await res.json().catch(() => null) };
        }
        """,
        [ACCOUNT_ENTRIES_API_URL, start_date, end_date],
    )
    log.info("Account entries API response: ok=%s status=%s", result.get("ok"), result.get("status"))
    if not result.get("ok"):
        raise RuntimeError(f"Account entries API returned status {result.get('status')}")

    body = result.get("body") or {}
    raw_value = body.get("earnedInterest")
    log.info("Raw 'earnedInterest' value from the account entries API: %r", raw_value)
    try:
        earned_interest = float(raw_value or 0.0)
    except (TypeError, ValueError):
        log.warning("Could not parse 'earnedInterest' value %r as a float - defaulting to 0.0.", raw_value)
        earned_interest = 0.0

    try:
        opening_balance = float(body.get("openingBalance") or 0.0)
        closing_balance = float(body.get("closingBalance") or 0.0)
    except (TypeError, ValueError):
        log.warning("Could not parse openingBalance/closingBalance %r/%r - defaulting to 0.0.", body.get("openingBalance"), body.get("closingBalance"))
        opening_balance = closing_balance = 0.0

    return {"earned_interest": earned_interest, "opening_balance": opening_balance, "closing_balance": closing_balance}


def _fetch_account_entries_pages(page, start_date: str, end_date: str) -> list:
    """Fetch EVERY raw account-entries row within [start_date, end_date]
    (no type filtering at all), paginated via XIRR_PAGE_SIZE.
    Shared by _split_cashflows_from_entries() (which keeps only FUNDING/WITHDRAW*
    rows for the XIRR cashflow list) and compute_average_idle_cash()'s
    caller in run() (which needs EVERY row - INVESTMENT/REPAYMENT_*/
    BUYBACK_*/EXTENSION_INTEREST too - to reconstruct the day-by-day
    uninvested-cash balance for "Cash drag").
    """
    entries = []
    page_number = 1
    total_records = None
    while True:
        result = page.evaluate(
            """
            async ([url, startDate, endDate, pageNumber, pageSize]) => {
                const raw = localStorage.getItem('X-XSRF-TOKEN');
                const token = raw ? JSON.parse(raw) : null;
                const res = await fetch(url, {
                    method: 'POST',
                    credentials: 'include',
                    headers: { 'content-type': 'application/json;charset=UTF-8', 'x-xsrf-token': token },
                    body: JSON.stringify({
                        page: pageNumber, pageSize: pageSize, sortOption: null,
                        interestRateFrom: null, interestRateTo: null,
                        remainingTermMonthsFrom: null, remainingTermMonthsTo: null,
                        availableInvestmentAmountFrom: null, availableInvestmentAmountTo: null,
                        countryCodes: [], amountFrom: null, amountTo: null, filtered: false,
                        transactionTypes: [], bookingDateFrom: startDate, bookingDateTo: endDate,
                    }),
                });
                return { ok: res.ok, status: res.status, body: await res.json().catch(() => null) };
            }
            """,
            [ACCOUNT_ENTRIES_API_URL, start_date, end_date, page_number, XIRR_PAGE_SIZE],
        )
        if not result.get("ok"):
            raise RuntimeError(f"Account entries API returned status {result.get('status')} (page {page_number})")

        body = result.get("body") or {}
        data = body.get("data") or {}
        results = data.get("results") or []
        total_records = data.get("totalRecords")
        log.info("Page %d: %d entrie(s) found (totalRecords=%s).", page_number, len(results), total_records)
        entries.extend(results)

        if total_records is None or len(results) == 0:
            break
        # Compared with the rows actually received (not page_number * page size)
        # so a server-side cap on the page size can't end the loop early.
        if len(entries) >= total_records:
            break
        page_number += 1

    return entries


def _split_cashflows_from_entries(raw_entries: list) -> list:
    """Filter raw (unfiltered) account-entries rows down to just the real
    EXTERNAL cashflows (FUNDING deposits / WITHDRAW* withdrawals) needed
    for the XIRR calculation - every other transactionType (`INVESTMENT`,
    `REPAYMENT_PRINCIPAL`, `REPAYMENT_INTEREST`, `BUYBACK_PRINCIPAL`,
    `BUYBACK_INTEREST`, `EXTENSION_INTEREST`, ...) just moves money between
    "uninvested cash" and "invested in a loan" WITHIN the account, so must
    NOT be counted as a separate XIRR cashflow (the account's final total
    value already reflects their net effect). `amount` is always the
    ABSOLUTE value (the caller decides the sign based on `transactionType`).
    """
    cashflows = []
    for entry in raw_entries:
        transaction_type = (entry.get("transactionType") or "").strip()
        raw_date = entry.get("bookingDate")
        raw_amount = entry.get("amount")
        is_deposit = transaction_type.upper() == "FUNDING"
        is_withdrawal = "WITHDRAW" in transaction_type.upper()
        if not (is_deposit or is_withdrawal) or not raw_date or raw_amount is None:
            continue
        cashflows.append({
            "date": raw_date,
            "amount": abs(float(raw_amount)),
            "transactionType": transaction_type,
        })
    return cashflows


# transactionTypes that DEBIT the uninvested-cash balance (money leaving cash
# to fund a loan) - WITHDRAW*-type rows are also a debit, matched separately
# via a substring check since Swaper's own casing/exact label isn't fixed.
_CASH_DEBIT_TRANSACTION_TYPES = {"INVESTMENT"}
# transactionTypes that CREDIT the uninvested-cash balance (money returning
# from a loan, or a deposit) - verified real types from the account's full
# history (see _split_cashflows_from_entries()'s docstring).
_CASH_CREDIT_TRANSACTION_TYPES = {
    "FUNDING", "REPAYMENT_PRINCIPAL", "REPAYMENT_INTEREST",
    "BUYBACK_PRINCIPAL", "BUYBACK_INTEREST", "EXTENSION_INTEREST",
    # Secondary-market sale of a loan share: cash comes back in (see _OUTSTANDING_DECREASE_TYPES).
    "INVESTMENT_SELL",
    # Referral bonus credited to the wallet (seen 2026-11-23, +20 EUR).
    "REFER_FRIEND_BONUS",
}
# Credits that are bonus income (not interest, not an external deposit).
_BONUS_TRANSACTION_TYPES = {"REFER_FRIEND_BONUS"}


def _bonus_in_range(entries: list, start_date, end_date) -> float:
    """Sum of the bonus rows (see _BONUS_TRANSACTION_TYPES) booked in
    [start_date, end_date] (`date` objects; `start_date=None` = since inception)."""
    total = 0.0
    for entry in entries:
        if (entry.get("transactionType") or "").strip().upper() not in _BONUS_TRANSACTION_TYPES:
            continue
        try:
            entry_date = datetime.strptime(entry["bookingDate"], "%Y-%m-%d").date()
            amount = float(entry["amount"])
        except (KeyError, TypeError, ValueError):
            continue
        if (start_date is None or entry_date >= start_date) and entry_date <= end_date:
            total += abs(amount)
    return total


def _report_unknown_transaction_types(entries: list) -> None:
    """Alert (log + e-mail) on transactionTypes the cash/outstanding/XIRR
    classifiers above don't know - they would be silently treated as cash-neutral."""
    known = _CASH_CREDIT_TRANSACTION_TYPES | _CASH_DEBIT_TRANSACTION_TYPES
    unknown: dict = {}
    for entry in entries:
        transaction_type = (entry.get("transactionType") or "").strip()
        upper = transaction_type.upper()
        if not transaction_type or upper in known or "WITHDRAW" in upper:
            continue
        count, total = unknown.get(transaction_type, (0, 0.0))
        try:
            total += float(entry.get("amount") or 0.0)
        except (TypeError, ValueError):
            pass
        unknown[transaction_type] = (count + 1, total)
    report_unknown_flow_types("Swaper", {
        t: f"{count} ligne(s), {total:+.2f} EUR - traité(s) comme neutres pour le cash" for t, (count, total) in unknown.items()
    })


def _cash_delta_for_entry(transaction_type: str, amount: float) -> float:
    """Signed change to the uninvested-cash balance a single account-entries
    row represents - an unrecognized/future transactionType is treated as
    cash-neutral (logged) rather than guessed at.
    """
    upper = transaction_type.strip().upper()
    if "WITHDRAW" in upper or upper in _CASH_DEBIT_TRANSACTION_TYPES:
        return -abs(amount)
    if upper in _CASH_CREDIT_TRANSACTION_TYPES:
        return abs(amount)
    log.warning(
        "Unrecognized account-entries transactionType %r while reconstructing the daily cash balance - treating as cash-neutral (0 impact).",
        transaction_type,
    )
    return 0.0


def compute_average_idle_cash(entries: list, opening_balance: float, closing_balance: float, start_date: str, end_date: str) -> float:
    """Reconstruct the uninvested-cash balance for EVERY day in
    [start_date, end_date] from the raw account-entries rows (every
    transaction type - INVESTMENT/REPAYMENT_*/BUYBACK_*/EXTENSION_INTEREST
    too, not just FUNDING/WITHDRAWAL) and return the day-weighted average.

    This replaces a naive `(opening_balance + closing_balance) / 2` average,
    which can badly understate "Cash drag" whenever idle cash both
    APPEARS and gets invested INSIDE the period (e.g. a deposit that sits
    uninvested for a real day mid-month before being invested - opening AND
    closing balance can both be ~0 even though cash genuinely sat idle for
    a day in between). Per explicit user request 2026-08-14.

    Each day's entries are assumed to settle by end of that day (matching
    how the API's own closing_balance for a range already reflects the
    last day's own transactions). Falls back to the simple 2-point average
    if `entries` is empty (e.g. the unfiltered fetch failed) or the dates
    can't be parsed - never raises.
    """
    if not entries:
        return (opening_balance + closing_balance) / 2

    try:
        start = datetime.strptime(start_date, "%Y-%m-%d").date()
        end = datetime.strptime(end_date, "%Y-%m-%d").date()
    except ValueError:
        return (opening_balance + closing_balance) / 2

    daily_deltas: dict = {}
    for entry in entries:
        raw_date = entry.get("bookingDate")
        raw_amount = entry.get("amount")
        transaction_type = entry.get("transactionType")
        if not raw_date or raw_amount is None or not transaction_type:
            continue
        try:
            amount = float(raw_amount)
        except (TypeError, ValueError):
            continue
        daily_deltas[raw_date] = daily_deltas.get(raw_date, 0.0) + _cash_delta_for_entry(transaction_type, amount)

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

    # Per-entry amounts are rounded to cents, so ~0.1 EUR of drift over hundreds of entries is expected.
    if abs(running_balance - closing_balance) > 0.10:
        log.warning(
            "Reconstructed closing balance (%.2f EUR) from all account-entries types doesn't match the API's own closing_balance (%.2f EUR) - "
            "an unmapped transactionType may exist; the average idle cash below may be slightly off.",
            running_balance, closing_balance,
        )

    return total_balance / day_count


def get_cached_account_cashflows(page, end_date: str) -> tuple:
    """Return `(cashflows, all_entries)` since account inception, fetching
    from the account-entries API only the entries NOT already cached
    locally (in XIRR_CASHFLOWS_STATE_FILE), instead of re-fetching the
    account's full history on every run. `cashflows` = FUNDING/WITHDRAW*-only
    (for XIRR, unchanged shape). `all_entries` = EVERY raw row regardless of
    type (INVESTMENT/REPAYMENT_*/BUYBACK_*/EXTENSION_INTEREST included),
    needed by compute_average_idle_cash() for "Cash drag" - both come from
    the SAME single incremental fetch/cache, so adding the Cash drag
    reconstruction didn't cost a second full-history API call per run.

    IMPORTANT: this only optimizes AWAY the redundant API calls - the XIRR
    itself must still be computed from the FULL merged list every time
    (see compute_xirr()). XIRR is the root of a non-linear equation over
    every historical cashflow's own date/amount; there is no way to derive
    a new XIRR from last month's XIRR value plus just this month's new
    cashflows without silently dropping the date-weighting of every past
    cashflow, which would produce a wrong number.

    Re-fetches starting from the cached `last_fetched_date` itself (not the
    day after) so an entry booked on that same day, added on Swaper's side
    after the previous run already fetched it, isn't missed - duplicates
    are then dropped by de-duplicating on (date, amount, transactionType)
    for cashflows, and on transactionId (falling back to a date/type/amount
    tuple if absent) for all_entries.
    """
    state = load_state(XIRR_CASHFLOWS_STATE_FILE, XIRR_CASHFLOWS_STATE_DEFAULT)
    cached_cashflows = state["cashflows"]
    cached_all_entries = state.get("all_entries", [])
    last_fetched_date = state["last_fetched_date"]
    start_date = (
        max(XIRR_HISTORY_START_DATE, (datetime.strptime(last_fetched_date, "%Y-%m-%d") - timedelta(days=XIRR_CACHE_OVERLAP_DAYS)).strftime("%Y-%m-%d"))
        if last_fetched_date else XIRR_HISTORY_START_DATE
    )
    if not cached_all_entries and cached_cashflows and start_date != XIRR_HISTORY_START_DATE:
        # Migration from a pre-"all_entries" cache file: last_fetched_date is
        # already advanced but all_entries was never populated - force ONE
        # full-history re-fetch this run so Cash drag's day-by-day
        # reconstruction isn't missing years of INVESTMENT/REPAYMENT_*/etc.
        # entries (cashflows would just re-merge harmlessly, already deduped).
        log.info("Cached 'all_entries' is empty despite existing cashflows - backfilling the full history once.")
        start_date = XIRR_HISTORY_START_DATE

    if start_date > end_date:
        # Cache already covers past end_date (e.g. a live run advanced it,
        # then a backfill run asked for an earlier REPORT_DATE) - skip the
        # fetch instead of sending an inverted start>end range to the API.
        log.info(
            "Cache already covers up to %s (requested end date %s) - skipping fetch, using cached data only.",
            start_date, end_date,
        )
        return cached_cashflows, cached_all_entries

    log.info(
        "Found %d cached XIRR cashflow(s) (last fetched up to %s) - fetching only new entries from %s to %s...",
        len(cached_cashflows), state["last_fetched_date"], start_date, end_date,
    )
    new_raw_entries = _fetch_account_entries_pages(page, start_date, end_date)
    new_cashflows = _split_cashflows_from_entries(new_raw_entries)

    seen = set()
    merged_cashflows = []
    for entry in cached_cashflows + new_cashflows:
        key = (entry["date"], entry["amount"], entry["transactionType"])
        if key in seen:
            continue
        seen.add(key)
        merged_cashflows.append(entry)

    seen_entries = set()
    merged_all_entries = []
    for entry in cached_all_entries + new_raw_entries:
        key = entry.get("transactionId") or (entry.get("bookingDate"), entry.get("transactionType"), entry.get("amount"))
        if key in seen_entries:
            continue
        seen_entries.add(key)
        merged_all_entries.append(entry)

    save_state(XIRR_CASHFLOWS_STATE_FILE, {"cashflows": merged_cashflows, "all_entries": merged_all_entries, "last_fetched_date": max(end_date, last_fetched_date or end_date)})
    log.info(
        "XIRR cashflow cache now holds %d cashflow(s)/%d total entrie(s) (was %d/%d before this run).",
        len(merged_cashflows), len(merged_all_entries), len(cached_cashflows), len(cached_all_entries),
    )
    return merged_cashflows, merged_all_entries


def fetch_referral_bonus_earned(page) -> float:
    """Fetch the "Earned from referral" figure shown on the Refer Friends
    bonus page (https://swaper.com/en/bonuses/refer-friends).

    Verified against the real account on 2026-07-17: a deeper nav-link
    crawl (going beyond just the account-entries API previously checked)
    found this dedicated page, entirely missed before. The page shows
    "Earned from referral" immediately followed by "0.00 €" as two
    adjacent text nodes (confirmed via a TreeWalker text-node scan) - no
    HTML element/class ties them together, so a TreeWalker is used here
    too, same technique. There is a separate "Loyalty Bonus" feature on
    this page, but it's an interest-RATE boost (+2% p.a. on Wandoo
    Finance/SW Finance loan claims once >=25000 EUR is deposited for 3
    consecutive months) - not a distinct cash figure, so it's not scraped
    here; it's already reflected in the interest rate itself, folded into
    Interest Received.

    IMPORTANT CAVEAT: unlike the interest/statement figures elsewhere in
    this file, this page shows a LIFETIME cumulative total ("Earned from
    referral"), not a "this calendar month" figure. Since 2026-11-23 the
    referral bonus also shows up in account-entries as `REFER_FRIEND_BONUS`
    (dated), which run() now uses for the monthly/as-of bonus; this page
    value is kept as the fallback and as a cross-check of the ledger.
    """
    log.info("Reading 'Earned from referral' off the Refer Friends bonus page...")
    read_script = """
        () => {
            const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
            const texts = [];
            let node;
            while ((node = walker.nextNode())) {
                const t = node.textContent.trim();
                if (t) texts.push(t);
            }
            const idx = texts.findIndex((t) => t === 'Earned from referral');
            return idx !== -1 && idx + 1 < texts.length ? texts[idx + 1] : null;
        }
    """
    # The figure is rendered client-side: right after domcontentloaded it can
    # still be a placeholder (e.g. '.'), which used to be silently read as 0.0
    # (wiping a real 20 EUR bonus). Wait for a digit-bearing value that stays
    # unchanged across two consecutive reads, and raise (-> retry_call) if it
    # never appears rather than defaulting to 0.
    raw_value = None
    previous = None
    for _ in range(20):
        raw_value = page.evaluate(read_script)
        if raw_value and re.search(r"\d", raw_value) and raw_value == previous:
            break
        previous = raw_value
        page.wait_for_timeout(500)
    else:
        raise RuntimeError(f"'Earned from referral' never settled on a numeric value (last raw text: {raw_value!r}).")
    log.info("Raw 'Earned from referral' text: %r", raw_value)
    value = _parse_amount(raw_value)
    if value is None:
        raise RuntimeError(f"Could not parse 'Earned from referral' text {raw_value!r}.")
    return value


# transactionTypes that INCREASE the invested principal ("outstanding",
# same figure fetch_breakdown()'s live "Currently Allocated" widget shows
# for the account's CURRENT total) - used by reconstruct_outstanding()
# below to compute this figure for an arbitrary PAST end_date, mirroring
# afranga_diversification.reconstruct_outstanding()/_outstanding_delta_for_label().
_OUTSTANDING_INCREASE_TYPES = {"INVESTMENT"}
# INVESTMENT_SELL = loan share sold on the secondary market; credited at par (verified exact vs the live outstanding, 2026-10).
_OUTSTANDING_DECREASE_TYPES = {"REPAYMENT_PRINCIPAL", "BUYBACK_PRINCIPAL", "INVESTMENT_SELL"}


def _outstanding_delta_for_entry(transaction_type: str, amount: float) -> float:
    """Signed change to the invested principal ("outstanding") one
    account-entries row represents - see _OUTSTANDING_INCREASE_TYPES/
    _OUTSTANDING_DECREASE_TYPES above. Every OTHER known type
    (FUNDING/REPAYMENT_INTEREST/BUYBACK_INTEREST/EXTENSION_INTEREST/
    WITHDRAW*) only ever touches the uninvested-cash balance, never the
    invested principal, per _cash_delta_for_entry()'s own already-verified
    classification - an unrecognized/future type is logged and treated as
    0 (never guessed), same convention as _cash_delta_for_entry().
    """
    upper = (transaction_type or "").strip().upper()
    if upper in _OUTSTANDING_INCREASE_TYPES:
        return abs(amount)
    if upper in _OUTSTANDING_DECREASE_TYPES:
        return -abs(amount)
    if upper in _CASH_CREDIT_TRANSACTION_TYPES or "WITHDRAW" in upper or upper in _CASH_DEBIT_TRANSACTION_TYPES:
        return 0.0
    log.warning(
        "Unrecognized account-entries transactionType %r while reconstructing invested principal (outstanding) - "
        "treating it as having NO effect. If this actually moves capital into/out of a loan, any outstanding "
        "reconstruction covering a period containing this row will be WRONG.",
        transaction_type,
    )
    return 0.0


def reconstruct_outstanding(all_entries: list, end_date) -> float:
    """Reconstruct the invested principal ("outstanding") as of an
    arbitrary past `end_date` (a `date` object), by replaying every
    account-entries row (from `all_entries`, expected to cover the
    account's FULL history via the existing incremental cache) dated on or
    before that date - mirrors afranga_diversification.reconstruct_outstanding().
    """
    outstanding = 0.0
    for entry in all_entries:
        raw_date = entry.get("bookingDate")
        raw_amount = entry.get("amount")
        transaction_type = entry.get("transactionType")
        if not raw_date or raw_amount is None or not transaction_type:
            continue
        try:
            entry_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            continue
        if entry_date > end_date:
            continue
        try:
            amount = float(raw_amount)
        except (TypeError, ValueError):
            continue
        outstanding += _outstanding_delta_for_entry(transaction_type, amount)
    return outstanding


def compute_average_balances(all_entries: list, start_date, end_date, non_invested_opening_balance: float = None) -> tuple:
    """Day-weighted average INVESTED ("outstanding") and NON-INVESTED
    (wallet cash) balances over [start_date, end_date] (`date` objects) -
    for the "solde moyen pondéré investi"/"solde moyen pondéré non
    investi" Sheet rows (added 2026-09-08). Reuses the SAME per-entry
    classifiers as reconstruct_outstanding()/compute_average_idle_cash()
    above (_outstanding_delta_for_entry/_cash_delta_for_entry), just fed
    into the generic shared day-weighted-average helper.

    `non_invested_opening_balance`: when given, anchors the cash side to
    this REAL known balance at `start_date` (the account-entries API's
    own `openingBalance` for this exact range, see fetch_statement_totals())
    instead of replaying every cash delta from account inception
    (opening_balance=0.0) - the same anchoring compute_average_idle_cash()
    already uses for Cash drag. Without this, any unmapped/misclassified
    transactionType anywhere in years of history accumulates into a
    persistent drift of a few cents (e.g. a small negative "non investi"
    average even though the real wallet balance never went negative) -
    only entries dated on/after `start_date` are then replayed on top of
    the anchor, to avoid double-counting. The invested side has no
    equivalent live anchor available, so it still replays the full
    history from 0.0 - `all_entries` is expected to cover the account's
    FULL history (see get_cached_account_cashflows()) for that side."""
    invested_events = []
    non_invested_events = []
    for entry in all_entries:
        raw_date = entry.get("bookingDate")
        raw_amount = entry.get("amount")
        transaction_type = entry.get("transactionType")
        if not raw_date or raw_amount is None or not transaction_type:
            continue
        try:
            entry_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
            amount = float(raw_amount)
        except (TypeError, ValueError):
            continue
        invested_events.append((entry_date, _outstanding_delta_for_entry(transaction_type, amount)))
        if non_invested_opening_balance is None or entry_date >= start_date:
            non_invested_events.append((entry_date, _cash_delta_for_entry(transaction_type, amount)))

    avg_invested = compute_time_weighted_average(invested_events, start_date, end_date)
    avg_non_invested = compute_time_weighted_average(
        non_invested_events, start_date, end_date,
        opening_balance=non_invested_opening_balance if non_invested_opening_balance is not None else 0.0,
    )
    return avg_invested, avg_non_invested


def _build_since_inception_cashflows_as_of(xirr_cashflow_entries: list, end_date) -> list:
    """Real FUNDING/WITHDRAW* cashflows, signed and dated, filtered to
    date<=end_date - shared by every XIRR-as-of computation below (no
    terminal value appended yet). Mirrors
    afranga_diversification._build_since_inception_cashflows_as_of()."""
    signed_cashflows = []
    for entry in xirr_cashflow_entries:
        try:
            entry_date = datetime.strptime(entry["date"], "%Y-%m-%d").date()
        except ValueError:
            log.warning("Skipping an XIRR cashflow entry with an unparseable date: %r", entry)
            continue
        if entry_date > end_date:
            continue
        is_deposit = entry["transactionType"].strip().upper() == "FUNDING"
        signed_amount = -entry["amount"] if is_deposit else entry["amount"]
        signed_cashflows.append((entry_date, signed_amount))
    return signed_cashflows


def _warn_if_wallet_balance_mismatch(all_entries: list, end_date, closing_balance_as_of: float) -> None:
    """Cross-check: independently reconstruct the uninvested-cash balance
    (via the SAME per-entry _cash_delta_for_entry() deltas
    compute_average_idle_cash() uses) up to end_date and warn if it
    diverges >0.05 EUR from the API's own closing_balance for that date -
    mirrors afranga_diversification._warn_if_wallet_balance_mismatch()."""
    reconstructed = 0.0
    for entry in all_entries:
        raw_date = entry.get("bookingDate")
        raw_amount = entry.get("amount")
        transaction_type = entry.get("transactionType")
        if not raw_date or raw_amount is None or not transaction_type:
            continue
        try:
            entry_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            continue
        if entry_date > end_date:
            continue
        try:
            amount = float(raw_amount)
        except (TypeError, ValueError):
            continue
        reconstructed += _cash_delta_for_entry(transaction_type, amount)
    if abs(reconstructed - closing_balance_as_of) > 0.10:
        log.warning(
            "Reconstructed uninvested-cash balance (%.2f EUR) as of %s doesn't match the API's own closing_balance "
            "(%.2f EUR) for the same date - the terminal value used for this XIRR-as-of computation may be wrong.",
            reconstructed, end_date, closing_balance_as_of,
        )


def compute_xirr_block_as_of(page, all_entries: list, xirr_cashflow_entries: list, end_date) -> dict:
    """Compute the XIRR pie-chart block (XIRR, Cash drag, XIRR Cash drag,
    XIRR Taxes, XIRR Frais, XIRR Intérêts) for a BACKFILLED (non-current)
    month, as of that month's own `end_date` - mirrors
    afranga_diversification.compute_xirr_block_as_of()'s methodology: Cash
    drag/Intérêts are computed over THIS backfilled month's/since-inception
    ranges (through end_date, not through today), not today's live totals.
    XIRR Cash drag/XIRR Intérêts are a 2-factor Shapley decomposition (see
    shared/xirr_shapley.py) - additive by construction.

    Bonus ("Bonus brut %" / "XIRR Bonus") comes from the ledger's own
    REFER_FRIEND_BONUS rows (see _BONUS_TRANSACTION_TYPES), which are dated -
    so, unlike the lifetime-only fetch_referral_bonus_earned() page figure,
    it is correct for any past end_date. "XIRR Taxes" and "XIRR
    Frais" are both hardcoded 0.0 (Swaper has never had any withholding
    tax nor a distinct fee concept, same as the live/current-month path).

    Returns a dict with any subset of {"XIRR", "Cash drag", "XIRR Cash
    drag", "XIRR Taxes", "XIRR Frais", "XIRR Intérêts"} that could
    actually be computed - soft-fail, same convention as everywhere else
    in this repo.
    """
    result: dict = {}
    end_date_str = end_date.strftime("%Y-%m-%d")

    # The closing-balance-as-of lookup below used to query from
    # XIRR_HISTORY_START_DATE ("2000-01-01") - a ~26-year-wide range that
    # Swaper's account-entries API reliably times out on (504) - fixed
    # 2026-09-16. closing_balance is a point-in-time snapshot AT end_date
    # (same assumption already relied on by the since-inception fetches
    # further below in this same function), so narrowing the query's start
    # to the account's REAL earliest funding date - not an arbitrary cutoff
    # like 2024 - is both safe and exactly what those other calls already
    # do successfully. Computed from xirr_cashflow_entries (no extra
    # network call).
    funding_dates_before_end = [
        e["date"] for e in xirr_cashflow_entries
        if e["transactionType"].strip().upper() == "FUNDING" and e["date"] <= end_date_str
    ]
    if not funding_dates_before_end:
        return result
    since_inception_date_early = min(funding_dates_before_end)

    outstanding_as_of = reconstruct_outstanding(all_entries, end_date)
    closing_balance_as_of = fetch_statement_totals(page, since_inception_date_early, end_date_str)["closing_balance"]
    _warn_if_wallet_balance_mismatch(all_entries, end_date, closing_balance_as_of)
    total_value_as_of = outstanding_as_of + closing_balance_as_of

    base_cashflows = _build_since_inception_cashflows_as_of(xirr_cashflow_entries, end_date)
    xirr_value = compute_xirr(base_cashflows + [(end_date, total_value_as_of)])
    if xirr_value is None:
        log.warning("Could not compute XIRR as of %s (backfilled month) from the reconstructed cashflows.", end_date)
        return result
    result["XIRR"] = xirr_value
    result["XIRR Taxes"] = 0.0
    result["XIRR Frais"] = 0.0
    log.info("Computed XIRR as of %s (backfilled month): %.2f%%.", end_date, xirr_value * 100)

    if outstanding_as_of <= 0:
        return result

    month_start_date = end_date.replace(day=1)
    month_statement_totals = fetch_statement_totals(page, month_start_date.strftime("%Y-%m-%d"), end_date_str)
    # Exposed (private, not written to the Sheet) so run() can anchor
    # compute_average_balances()'s non-invested average the same way, for
    # a backfilled month, without an extra account-entries API call.
    result["_month_opening_balance"] = month_statement_totals["opening_balance"]
    # Cash drag now derived from compute_average_balances() (both sides
    # period-averaged) instead of mixing avg_idle_cash (a period average)
    # with outstanding_as_of (a point-in-time snapshot) - fixed 2026-09-11
    # to match the live current-month path (this function's own docstring
    # already claimed this was fixed - it wasn't, this call was the gap).
    # Cash drag/Rendements % brut's DENOMINATOR uses the PREVIOUS calendar
    # month's average balances, not this month's - added 2026-09-15. Swaper
    # pays interest with a one-month lag (a given month's accrued interest
    # is only credited/visible the FOLLOWING month), so the interest
    # actually received in end_date's month was earned by whatever capital
    # was invested during the PRIOR month, not this one. The NUMERATOR
    # (month_statement_totals[...] below, from end_date's OWN month)
    # deliberately stays on THIS month. A second statement-totals fetch is
    # needed here purely for the previous month's own opening balance (the
    # anchor the non-invested side replays forward from). This is separate
    # from the "solde moyen pondéré" Sheet rows (still this month, computed
    # in run()).
    prev_month_end_date = month_start_date - timedelta(days=1)
    prev_month_start_date = prev_month_end_date.replace(day=1)
    prev_month_statement_totals = fetch_statement_totals(
        page, prev_month_start_date.strftime("%Y-%m-%d"), prev_month_end_date.strftime("%Y-%m-%d"),
    )
    avg_invested_month, avg_non_invested_month = compute_average_balances(
        all_entries, prev_month_start_date, prev_month_end_date, prev_month_statement_totals["opening_balance"],
    )
    if avg_invested_month > 0:
        cash_weight = avg_non_invested_month / (avg_non_invested_month + avg_invested_month)
        monthly_yield_rate = month_statement_totals["earned_interest"] / avg_invested_month
        result["Cash drag brut"] = cash_weight * monthly_yield_rate
        # Swaper has no gross/net/withholding-tax breakdown (see amounts
        # dict further below in run()) - net interest equals gross here,
        # so "Cash drag net" is identical to "Cash drag brut", not a
        # placeholder.
        result["Cash drag net"] = result["Cash drag brut"]
        log.info(
            "Computed Cash drag as of %s (backfilled month): brut=net=%.2f%% (avg non-invested balance %.2f EUR).",
            end_date, result["Cash drag brut"] * 100, avg_non_invested_month,
        )

        # Monthly gross-yield waterfall ("Rendements % brut" block, added
        # 2026-09-14) - the non-annualized, this-month-only sibling of the
        # since-inception XIRR waterfall below. See
        # shared/monthly_yield_waterfall.py's module docstring for why
        # this is a plain division (no IRR-solving needed). "Bonus brut
        # %" is the ledger's bonus rows (REFER_FRIEND_BONUS) booked this month.
        # Swaper has no withholding-tax or distinct
        # platform-fee concept (both brut % hardcoded 0.0 too).
        avg_total_balance_month = avg_invested_month + avg_non_invested_month
        missed_earnings_month = result["Cash drag brut"] * avg_total_balance_month
        monthly_yield_steps = [
            ("Intérêts brut %", month_statement_totals["earned_interest"] + missed_earnings_month),
            ("Cash drag brut %", -missed_earnings_month),
            ("Bonus brut %", _bonus_in_range(all_entries, month_start_date, end_date)),
            ("Frais brut %", 0.0),
            ("Taxes brut %", 0.0),
        ]
        monthly_yield_shares = compute_monthly_yield_shares(
            avg_total_balance_month, monthly_yield_steps, log=log, log_context=f"Swaper as of {end_date}",
        )
        result["Rendements % brut"] = sum(v for v in monthly_yield_shares.values() if v is not None)
        result.update({k: v for k, v in monthly_yield_shares.items() if v is not None})
        log.info(
            "Monthly gross-yield waterfall shares as of %s: Rendements %% brut=%.2f%% %r",
            end_date, result["Rendements % brut"] * 100, {k: round(v * 100, 4) for k, v in monthly_yield_shares.items() if v is not None},
        )

    funding_dates = [
        e["date"] for e in xirr_cashflow_entries
        if e["transactionType"].strip().upper() == "FUNDING" and e["date"] <= end_date_str
    ]
    if not funding_dates:
        return result
    since_inception_date = datetime.strptime(min(funding_dates), "%Y-%m-%d").date()
    lifetime_statement_totals_as_of = fetch_statement_totals(page, since_inception_date.strftime("%Y-%m-%d"), end_date_str)

    avg_idle_cash_lifetime = compute_average_idle_cash(
        all_entries, lifetime_statement_totals_as_of["opening_balance"], lifetime_statement_totals_as_of["closing_balance"],
        since_inception_date.strftime("%Y-%m-%d"), end_date_str,
    )
    # Time-weighted like the idle cash: end-of-period balance understates the yield on a fast-growing account.
    avg_invested_lifetime = compute_average_balances(all_entries, since_inception_date, end_date)[0]
    if avg_invested_lifetime is None or avg_invested_lifetime <= 0:
        avg_invested_lifetime = outstanding_as_of
    cash_weight_lifetime = avg_idle_cash_lifetime / (avg_idle_cash_lifetime + avg_invested_lifetime)
    lifetime_yield_rate = lifetime_statement_totals_as_of["earned_interest"] / avg_invested_lifetime
    cash_drag_lifetime_total = cash_weight_lifetime * lifetime_yield_rate
    missed_earnings = cash_drag_lifetime_total * (avg_idle_cash_lifetime + avg_invested_lifetime)
    lifetime_gross_interest = lifetime_statement_totals_as_of["earned_interest"]

    # Waterfall decomposition (switched from Shapley 2026-09-09, see
    # shared/xirr_waterfall.py's module docstring for why) - Bonus comes from
    # the ledger's REFER_FRIEND_BONUS rows up to end_date; no Taxes/Frais,
    # hardcoded 0.0 above - Swaper has neither withholding tax nor a
    # distinct fee concept.
    steps = [
        ("XIRR Intérêts", lifetime_gross_interest + missed_earnings),
        ("XIRR Cash drag", -missed_earnings),
        ("XIRR Bonus", _bonus_in_range(all_entries, None, end_date)),
    ]
    waterfall_shares = compute_waterfall_xirr_shares(
        base_cashflows, end_date, total_value_as_of, steps,
        log=log, log_context=f"Swaper as of {end_date}",
    )
    for name, value in waterfall_shares.items():
        if value is not None:
            result[name] = value
    log.info(
        "XIRR Waterfall shares as of %s (since-inception, missed earnings ~%.2f EUR): %r",
        end_date, missed_earnings, {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
    )

    return result


def run(headless: bool = True) -> None:
    if not SWAPER_EMAIL or not SWAPER_PASSWORD:
        log.error("SWAPER_EMAIL and SWAPER_PASSWORD environment variables are required.")
        sys.exit(1)

    # XIRR (like "total"/geographic repartition elsewhere in this repo) is a
    # LIVE-only snapshot metric (it needs TODAY's real total account value
    # as its final cashflow) - it can't be meaningfully backfilled for a
    # past REPORT_DATE month, so it's only ever computed/written for the
    # real current month, decided once up front.
    current_month = is_current_month()

    log.info("Starting Swaper diversification run (headless=%s, storage_state_exists=%s).", headless, STORAGE_STATE_FILE.exists())

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless, **get_launch_options())
        storage_state = str(STORAGE_STATE_FILE) if STORAGE_STATE_FILE.exists() else None
        context = browser.new_context(
            storage_state=storage_state,
            locale="en-US",
            timezone_id="Europe/Paris",
            **get_context_options(browser),
        )
        apply_stealth(context)
        page = context.new_page()

        try:
            login(page)
            breakdown = fetch_breakdown(page)
        except Exception:
            log.exception("Failed to log in or fetch Swaper's loan originator breakdown.")
            browser.close()
            sys.exit(1)

        def _fetch_interest_received():
            page.goto(STATEMENT_PAGE_URL, wait_until="domcontentloaded")
            return fetch_current_month_interest_received(page)

        try:
            log.info("Navigating to the account statement page to fetch this month's Interest Received...")
            statement_totals = retry_call(_fetch_interest_received, "this month's Interest Received")
            interest_received = statement_totals["earned_interest"]
        except Exception:
            log.exception("Failed to fetch this month's Interest Received - aborting rather than writing 0 to the Sheet.")
            browser.close()
            sys.exit(1)

        def _fetch_referral_bonus():
            page.goto(REFERRAL_BONUS_PAGE_URL, wait_until="domcontentloaded")
            page.wait_for_timeout(1000)
            return fetch_referral_bonus_earned(page)

        try:
            log.info("Navigating to the Refer Friends bonus page to fetch 'Earned from referral'...")
            referral_bonus_earned = retry_call(_fetch_referral_bonus, "the referral bonus earned")
        except Exception:
            log.exception("Failed to fetch the referral bonus earned - aborting rather than writing 0 to the Sheet.")
            browser.close()
            sys.exit(1)

        try:
            log.info("Navigating to the loans page to fetch the uninvested account balance ('non investi')...")
            loans_payload = fetch_loans(page, [])
            uninvested_balance = extract_balance(loans_payload)
        except Exception:
            log.exception("Failed to fetch the uninvested account balance - 'non investi' will not be updated.")
            uninvested_balance = None

        xirr_cashflow_entries = None
        # Since-inception opening/closing balance + earned interest (same
        # account-entries call as the monthly one above, just widened to
        # the account's real start date) - needed so "Cash drag"'s own
        # share of XIRR is computed over the SAME since-inception period as
        # XIRR itself, not just this month extrapolated.
        lifetime_statement_totals = None
        # Raw (unfiltered, every transactionType) account-entries rows for
        # the current month / since-inception, fetched here (still inside
        # the Playwright session) so compute_average_idle_cash() can
        # reconstruct a real day-by-day idle-cash balance further below,
        # instead of just interpolating opening/closing.
        all_account_entries = None
        # today_date is really "the date XIRR is computed as of" - respects
        # REPORT_DATE via get_report_now(), so a backfill run naturally
        # fetches/reconstructs up to that past date instead of always
        # today. The cashflow/all-entries fetch now happens for BOTH
        # current and backfilled months (was gated behind `if
        # current_month:` before) - only the lifetime_statement_totals
        # fetch below (needed just for the live pie-chart shares) stays
        # current-month-only.
        today_date = get_report_now(REPORT_TIMEZONE).strftime("%Y-%m-%d")
        try:
            log.info("Fetching the since-inception XIRR cashflows + all account entries (cached where possible)...")
            xirr_cashflow_entries, all_account_entries = get_cached_account_cashflows(page, today_date)
            _report_unknown_transaction_types(all_account_entries)
            if current_month:
                funding_dates = [
                    e["date"] for e in xirr_cashflow_entries
                    if e["transactionType"].strip().upper() == "FUNDING"
                ]
                if funding_dates:
                    since_inception_date = min(funding_dates)
                    log.info("Fetching since-inception statement totals (%s to %s)...", since_inception_date, today_date)
                    lifetime_statement_totals = fetch_statement_totals(page, since_inception_date, today_date)
        except Exception:
            log.exception("Failed to fetch the XIRR cashflow history - XIRR will not be updated.")
            xirr_cashflow_entries = None

        # Backfilled (past) month: there's no LIVE total account value for
        # that date, so reconstruct it instead of skipping the whole XIRR
        # block entirely - see compute_xirr_block_as_of()'s docstring for
        # the methodology. Must run HERE (still inside the Playwright
        # session) since it needs `page` for further fetch_statement_totals()
        # calls.
        xirr_backfill_block = None
        if not current_month and xirr_cashflow_entries is not None and all_account_entries is not None:
            try:
                end_date_for_backfill = get_report_now(REPORT_TIMEZONE).date()
                xirr_backfill_block = compute_xirr_block_as_of(page, all_account_entries, xirr_cashflow_entries, end_date_for_backfill)
            except Exception:
                log.exception("Failed to compute the XIRR block as of %s.", get_report_now(REPORT_TIMEZONE).date())
                xirr_backfill_block = {}

        # Live-only snapshot (like the geographic repartition): needs the
        # Playwright session, aggregated/written at the end of run().
        open_investments = None
        if current_month:
            try:
                open_investments = fetch_open_investments(page)
            except Exception:
                log.exception("Failed to fetch the open investments - the 'durée' sheet will not be updated.")

        # Persist cookies/local storage so the next run can skip login (and
        # 2FA) while the session remains valid.
        context.storage_state(path=str(STORAGE_STATE_FILE))
        browser.close()

    originators = compute_amounts(breakdown)
    log.info(
        "Total invested: %.2f EUR across %d loan originator(s):",
        breakdown["total_invested"], len(originators),
    )
    for o in originators:
        log.info("  %s: %.2f EUR", o["originator"], o["outstanding"])

    log.info("This month's Interest Received: %.2f EUR", interest_received)
    log.info("Referral bonus earned (lifetime total, from the bonus page): %.2f EUR", referral_bonus_earned)

    # The ledger (REFER_FRIEND_BONUS rows) is dated, so it gives this month's
    # bonus and the lifetime bonus as of the report date; the bonus page
    # (lifetime only) is the fallback if the ledger couldn't be fetched.
    month_bonus_earned = referral_bonus_earned
    lifetime_bonus_earned = referral_bonus_earned
    if all_account_entries is not None:
        bonus_end_date = get_report_now(REPORT_TIMEZONE).date()
        month_bonus_earned = _bonus_in_range(all_account_entries, bonus_end_date.replace(day=1), bonus_end_date)
        lifetime_bonus_earned = _bonus_in_range(all_account_entries, None, bonus_end_date)
        if current_month and abs(lifetime_bonus_earned - referral_bonus_earned) > 0.01:
            log.warning(
                "Lifetime referral bonus differs between the ledger (%.2f EUR) and the bonus page (%.2f EUR) - "
                "a bonus type may be missing from _BONUS_TRANSACTION_TYPES.",
                lifetime_bonus_earned, referral_bonus_earned,
            )
        log.info("Bonus from the ledger: %.2f EUR this month, %.2f EUR lifetime.", month_bonus_earned, lifetime_bonus_earned)

    # Swaper's account-entries API has no gross/net/withholding-tax
    # breakdown (unlike Afranga/Bienpreter) - interest_received is mapped to
    # both gross_interest_received/net_interest_received since it's the
    # only real figure on hand, withholding_tax defaults to 0.0. Same
    # standardized dict shape as every other *_diversification.py, plus the
    # platform-specific interest_received field kept alongside it.
    # bonus_cashback_contest is now genuinely fetched (see
    # fetch_referral_bonus_earned()) from the Refer Friends bonus page -
    # previously hardcoded to 0.0 based on an insufficiently thorough check
    # of account-entries transactionTypes only, which missed this page
    # entirely. See that function's docstring for the lifetime-vs-monthly
    # caveat.
    # "total" ("en cours") written to the Sheet is invested + uninvested,
    # per user request 2026-08-14 (matching Bienprêter/Iuvo/Bricks/Lande's
    # own convention) - falls back to invested-only if the uninvested
    # balance couldn't be fetched. `breakdown["total_invested"]` itself
    # stays invested-only, since it feeds the Cash drag/XIRR math below.
    amounts = {
        "total": breakdown["total_invested"] + uninvested_balance if uninvested_balance is not None else breakdown["total_invested"],
        "gross_interest_received": interest_received,
        "net_interest_received": interest_received,
        "withholding_tax": 0.0,
        "bonus_cashback_contest": month_bonus_earned,
        "interest_received": interest_received,
    }

    # XIRR is a since-inception money-weighted return: every real
    # deposit/withdrawal ever made (see _split_cashflows_from_entries()'s
    # docstring for why every OTHER transaction type is excluded) is a
    # signed cashflow at its real date, plus today's real total account
    # value as the final "as if withdrawn today" positive cashflow.
    xirr_value = None
    # Bonus's own share of XIRR (percentage points, same scale as xirr_value
    # itself) - isolated by recomputing XIRR with the lifetime referral bonus
    # (already baked into the account's live balance) subtracted from the
    # final "as if withdrawn today" cashflow; the difference vs. the real
    # XIRR is how many points came from the bonus. Feeds the pie-chart
    # breakdown requested alongside "Cash drag"/"XIRR" below.
    bonus_xirr_contribution = None
    if current_month and xirr_cashflow_entries is not None and uninvested_balance is not None:
        total_account_value = breakdown["total_invested"] + uninvested_balance
        signed_cashflows = []
        for entry in xirr_cashflow_entries:
            try:
                entry_date = datetime.strptime(entry["date"], "%Y-%m-%d").date()
            except ValueError:
                log.warning("Skipping an XIRR cashflow entry with an unparseable date: %r", entry)
                continue
            is_deposit = entry["transactionType"].strip().upper() == "FUNDING"
            signed_amount = -entry["amount"] if is_deposit else entry["amount"]
            signed_cashflows.append((entry_date, signed_amount))

        today_date = get_report_now(REPORT_TIMEZONE).date()
        signed_cashflows.append((today_date, total_account_value))

        xirr_value = compute_xirr(signed_cashflows)
        if xirr_value is None:
            log.warning("Could not compute XIRR from %d cashflow(s) - XIRR row will not be updated.", len(signed_cashflows))
        else:
            log.info(
                "Computed since-inception XIRR: %.2f%% (%d deposit/withdrawal cashflow(s), current total value %.2f EUR).",
                xirr_value * 100, len(xirr_cashflow_entries), total_account_value,
            )
            # bonus_xirr_contribution computed jointly with Cash
            # drag/Intérêts further below (Shapley game, added 2026-09-09)
            # once missed_earnings is known.
    elif not current_month and xirr_backfill_block is not None:
        # Backfilled (past) month: xirr_backfill_block was already computed
        # above (inside the Playwright session) by compute_xirr_block_as_of() -
        # just read the values out of it here ("XIRR Bonus" comes from the
        # ledger's dated bonus rows, see that function's docstring).
        xirr_value = xirr_backfill_block.get("XIRR")
        bonus_xirr_contribution = xirr_backfill_block.get("XIRR Bonus")
        if xirr_value is None:
            log.warning("Could not compute XIRR as of the report date from the reconstructed cashflows.")

    # Day-weighted average invested/non-invested balances (new Sheet rows
    # "solde moyen pondéré investi"/"non investi", added 2026-09-08) -
    # computed whenever all_account_entries is available, independent of
    # current_month, so this also works for a REPORT_DATE-backfilled past
    # month. Uses the REAL number of days in the period, never a
    # hardcoded 30. Uses its own local date variables (not `today_date`,
    # which is reused above as either a string or a date depending on
    # branch) to avoid any ambiguity. Moved ahead of Cash drag below
    # (2026-09-11) so Cash drag can be computed FROM these same two
    # averages instead of a live breakdown["total_invested"] snapshot.
    avg_invested_balance = None
    avg_non_invested_balance = None
    if all_account_entries is not None:
        report_end_date = get_report_now(REPORT_TIMEZONE).date()
        report_start_date = report_end_date.replace(day=1)
        # Real opening balance for report_start_date (from the account-
        # entries API itself) - anchors the non-invested average, avoiding
        # any since-inception drift accumulated from a full-history replay
        # (see compute_average_balances()'s own docstring). Already
        # fetched as part of this month's statement totals for a live
        # run, or exposed by compute_xirr_block_as_of() for a backfilled
        # one - no extra API call needed either way.
        non_invested_opening_balance = None
        if current_month and statement_totals is not None:
            non_invested_opening_balance = statement_totals["opening_balance"]
        elif not current_month and xirr_backfill_block is not None:
            non_invested_opening_balance = xirr_backfill_block.get("_month_opening_balance")
        avg_invested_balance, avg_non_invested_balance = compute_average_balances(
            all_account_entries, report_start_date, report_end_date, non_invested_opening_balance
        )
        log.info(
            "Solde moyen pondéré - investi: %.2f EUR, non investi: %.2f EUR (%s to %s).",
            avg_invested_balance, avg_non_invested_balance, report_start_date, report_end_date,
        )

    # Cash drag: how much this month's return was diluted by cash sitting
    # idle (not invested) instead of earning interest. Defined here as
    # `cash_weight * monthly_yield_rate` (both non-annualized, THIS month
    # only, per the user's own definition - "l'impact sur le mois des sous
    # non investi"):
    #   cash_weight        = avg_non_invested_prev_month / (avg_non_invested_prev_month + avg_invested_prev_month)
    #   monthly_yield_rate = gross_interest_received_this_month / avg_invested_prev_month
    # (both averages now the PREVIOUS month's - see the note just below.)
    # i.e. the number of percentage points THIS MONTH's return was reduced
    # by, assuming the idle cash would otherwise have earned the same rate
    # as the capital that WAS invested this month. Uses the same
    # avg_invested_balance/avg_non_invested_balance as the "solde moyen
    # pondéré" Sheet rows above (fixed 2026-09-11, previously divided by
    # the live breakdown["total_invested"] snapshot instead), so this % is
    # exactly reconstructible from those two Sheet rows.
    cash_drag_brut_value = xirr_backfill_block.get("Cash drag brut") if (not current_month and xirr_backfill_block) else None
    cash_drag_net_value = xirr_backfill_block.get("Cash drag net") if (not current_month and xirr_backfill_block) else None
    rendement_brut_value = xirr_backfill_block.get("Rendements % brut") if (not current_month and xirr_backfill_block) else None
    monthly_yield_shares: dict = (
        {k: xirr_backfill_block[k] for k in ("Intérêts brut %", "Cash drag brut %", "Bonus brut %", "Frais brut %", "Taxes brut %") if k in xirr_backfill_block}
        if (not current_month and xirr_backfill_block) else {}
    )
    # Cash drag/taxes' own share of XIRR, on the same since-inception,
    # annualized percentage-point scale as XIRR itself (unlike "Cash drag"
    # above, which is a monthly-only figure) - computed from
    # lifetime_statement_totals (same account-entries call, widened to the
    # account's real start date, fetched earlier in run()) instead of
    # extrapolating this month x12, so it decomposes the SAME real XIRR
    # value rather than a hypothetical "if every month looked like this
    # one". Feeds the pie-chart breakdown requested alongside
    # bonus_xirr_contribution.
    cash_drag_xirr_contribution = xirr_backfill_block.get("XIRR Cash drag") if (not current_month and xirr_backfill_block) else None
    # Swaper has no withholding-tax data at all (never charged on this
    # platform, see amounts["withholding_tax"] above) - always 0, since-
    # inception or not, so no lifetime reconstruction is needed here.
    taxes_xirr_contribution = 0.0 if current_month else (xirr_backfill_block.get("XIRR Taxes") if xirr_backfill_block else None)
    frais_xirr_contribution = 0.0 if current_month else (xirr_backfill_block.get("XIRR Frais") if xirr_backfill_block else None)
    # XIRR Intérêts (added 2026-08-19, mirrors afranga_diversification.py's/
    # peerberry_diversification.py's own XIRR Intérêts block - see module
    # docstring for the full rationale): counterfactual XIRR share
    # attributable to real net interest received since inception. Like
    # PeerBerry (and unlike Afranga, which has to subtract a real
    # withholding tax), Swaper has no withholding-tax data at all, so
    # lifetime_statement_totals["earned_interest"] already IS the lifetime
    # net interest figure, used directly.
    interest_xirr_contribution = xirr_backfill_block.get("XIRR Intérêts") if (not current_month and xirr_backfill_block) else None
    # Cash drag/Rendements % brut's DENOMINATOR uses the PREVIOUS calendar
    # month's average balances, not this month's - added 2026-09-15. See
    # the matching comment in compute_xirr_block_as_of() above for why
    # (Swaper's one-month interest-crediting lag). Deliberately a SEPARATE
    # pair of averages from avg_invested_balance/avg_non_invested_balance
    # above (which stays THIS month - it feeds the standalone "solde moyen
    # pondéré" Sheet rows, unrelated to this fix). No opening-balance
    # anchor is available for the previous month without an extra API call
    # on the live path, so the non-invested side falls back to the
    # since-inception replay here.
    avg_invested_prev_month = None
    avg_non_invested_prev_month = None
    if all_account_entries is not None:
        prev_month_end_date = report_start_date - timedelta(days=1)
        prev_month_start_date = prev_month_end_date.replace(day=1)
        avg_invested_prev_month, avg_non_invested_prev_month = compute_average_balances(
            all_account_entries, prev_month_start_date, prev_month_end_date,
        )
        log.info(
            "Solde moyen pondéré (mois N-1, dénominateur du rendement) - investi: %.2f EUR, non investi: %.2f EUR (%s to %s).",
            avg_invested_prev_month, avg_non_invested_prev_month, prev_month_start_date, prev_month_end_date,
        )

    if current_month and avg_invested_prev_month is not None and avg_invested_prev_month > 0:
        cash_weight = avg_non_invested_prev_month / (avg_non_invested_prev_month + avg_invested_prev_month)
        monthly_yield_rate = interest_received / avg_invested_prev_month
        cash_drag_brut_value = cash_weight * monthly_yield_rate
        # Swaper has no withholding-tax data at all (see amounts
        # ["withholding_tax"] above) - net interest equals gross here, so
        # "Cash drag net" is identical to "Cash drag brut", not a
        # placeholder.
        cash_drag_net_value = cash_drag_brut_value
        log.info(
            "Computed Cash drag: brut=net=%.2f%% (avg non-invested balance %.2f EUR, cash weight %.2f%%, monthly yield %.2f%%).",
            cash_drag_brut_value * 100, avg_non_invested_prev_month, cash_weight * 100, monthly_yield_rate * 100,
        )

        # Monthly gross-yield waterfall ("Rendements % brut" block, added
        # 2026-09-14) - the non-annualized, this-month-only sibling of the
        # since-inception XIRR waterfall below. See
        # shared/monthly_yield_waterfall.py's module docstring for why
        # this is a plain division (no IRR-solving needed). "Bonus brut
        # %" is the ledger's bonus (REFER_FRIEND_BONUS) booked this month
        # (month_bonus_earned) - not the lifetime page figure. Swaper has
        # no withholding-tax or distinct fee concept (both brut
        # % hardcoded 0.0 too).
        avg_total_balance_month = avg_invested_prev_month + avg_non_invested_prev_month
        missed_earnings_month = cash_drag_brut_value * avg_total_balance_month
        monthly_yield_steps = [
            ("Intérêts brut %", interest_received + missed_earnings_month),
            ("Cash drag brut %", -missed_earnings_month),
            ("Bonus brut %", month_bonus_earned),
            ("Frais brut %", 0.0),
            ("Taxes brut %", 0.0),
        ]
        monthly_yield_shares = compute_monthly_yield_shares(
            avg_total_balance_month, monthly_yield_steps, log=log, log_context="Swaper",
        )
        rendement_brut_value = sum(v for v in monthly_yield_shares.values() if v is not None)
        log.info(
            "Monthly gross-yield waterfall shares: Rendements %% brut=%.2f%% %r",
            rendement_brut_value * 100, {k: round(v * 100, 4) for k, v in monthly_yield_shares.items() if v is not None},
        )

        if lifetime_statement_totals is not None and xirr_cashflow_entries and breakdown["total_invested"] > 0:
            funding_dates = [
                e["date"] for e in xirr_cashflow_entries
                if e["transactionType"].strip().upper() == "FUNDING"
            ]
            if funding_dates:
                since_inception_date = datetime.strptime(min(funding_dates), "%Y-%m-%d").date()
                years_elapsed = max((get_report_now(REPORT_TIMEZONE).date() - since_inception_date).days / 365.25, 1 / 365.25)
                avg_idle_cash_lifetime = compute_average_idle_cash(
                    all_account_entries or [], lifetime_statement_totals["opening_balance"], lifetime_statement_totals["closing_balance"],
                    since_inception_date.strftime("%Y-%m-%d"), get_report_now(REPORT_TIMEZONE).strftime("%Y-%m-%d"),
                )
                # Time-weighted like the idle cash: end-of-period balance understates the yield on a fast-growing account.
                avg_invested_lifetime = compute_average_balances(all_account_entries or [], since_inception_date, get_report_now(REPORT_TIMEZONE).date())[0]
                if avg_invested_lifetime is None or avg_invested_lifetime <= 0:
                    avg_invested_lifetime = breakdown["total_invested"]
                cash_weight_lifetime = avg_idle_cash_lifetime / (avg_idle_cash_lifetime + avg_invested_lifetime)
                lifetime_yield_rate = lifetime_statement_totals["earned_interest"] / avg_invested_lifetime
                cash_drag_lifetime_total = cash_weight_lifetime * lifetime_yield_rate
                # Same counterfactual-XIRR technique as bonus_xirr_contribution
                # above, instead of linearly dividing cash_drag_lifetime_total by
                # years_elapsed: XIRR compounds (compute_xirr() solves a non-linear
                # equation over real dates), so a plain division mixes a cumulative
                # % with an annualized (compounding) one. Here: convert the
                # cumulative drag into the EUR amount the idle cash would have
                # earned at the SAME yield as the rest of the portfolio, add it
                # back to today's final value, recompute XIRR on that higher
                # counterfactual value, and diff vs. the real XIRR - same scale/
                # methodology as xirr_value itself.
                if xirr_value is not None:
                    missed_earnings = cash_drag_lifetime_total * (avg_idle_cash_lifetime + avg_invested_lifetime)
                    lifetime_gross_interest = lifetime_statement_totals["earned_interest"]

                    # Waterfall decomposition (switched from Shapley
                    # 2026-09-09, see shared/xirr_waterfall.py's module
                    # docstring for why) - walks a true 0%-return baseline
                    # up to total_account_value in the fixed order
                    # Intérêts -> Cash drag -> Bonus. "XIRR Taxes"/"XIRR
                    # Frais" stay hardcoded 0.0 (Swaper has neither
                    # withholding tax nor a distinct fee concept) - not
                    # part of the steps.
                    steps = [
                        ("XIRR Intérêts", lifetime_gross_interest + missed_earnings),
                        ("XIRR Cash drag", -missed_earnings),
                        ("XIRR Bonus", lifetime_bonus_earned),
                    ]
                    waterfall_shares = compute_waterfall_xirr_shares(
                        signed_cashflows[:-1], today_date, total_account_value, steps,
                        log=log, log_context="Swaper",
                    )
                    bonus_xirr_contribution = waterfall_shares.get("XIRR Bonus")
                    cash_drag_xirr_contribution = waterfall_shares.get("XIRR Cash drag")
                    interest_xirr_contribution = waterfall_shares.get("XIRR Intérêts")
                    log.info(
                        "XIRR Waterfall shares (since-inception, %.2f years, missed earnings ~%.2f EUR): %r",
                        years_elapsed, missed_earnings, {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
                    )

    # "total" comes from the "Currently Allocated" DOM widget plus the
    # uninvested balance (see above), a LIVE-only snapshot with no date
    # param, and account-entries (the date-ranged interest API) has no
    # balance field (2026-08-06 investigation) - skip total for a
    # backfilled month.
    fill_current_month_amounts(
        platform="Swaper",
        amounts=amounts,
        skip_total=not current_month,
    )

    # Swaper's referral bonus is written directly to the "Bonus" row (no
    # more prime/cashback/concours sub-rows).
    # "Cash drag"/"XIRR" are written alongside it, further down the same
    # block - the search below the platform's row is bounded dynamically
    # (stops at the next platform's own row), no more hardcoded `max_rows`
    # to bump whenever a row is inserted - only included when actually
    # computed, so a failed/skipped computation leaves the existing cell
    # untouched rather than overwriting it with a wrong/zero value.
    # IMPORTANT: a "XIRR Intérêts" row must
    # exist in the Swaper block on the sheet itself (right after "XIRR
    # Taxes/Frais") for this new value to actually land somewhere - this
    # script fills an existing row by label, it doesn't insert new
    # labelled rows into this block.
    bonus_breakdown = {"Bonus": month_bonus_earned}
    if xirr_value is not None:
        bonus_breakdown["XIRR"] = xirr_value
    if rendement_brut_value is not None:
        bonus_breakdown["Rendements % brut"] = rendement_brut_value
    for step_name in ("Intérêts brut %", "Cash drag brut %", "Bonus brut %", "Frais brut %", "Taxes brut %"):
        step_value = monthly_yield_shares.get(step_name)
        if step_value is not None:
            bonus_breakdown[step_name] = step_value
    # Pie-chart source data (percentage points, same scale as XIRR): each
    # component's own share of the since-inception XIRR - written to new
    # sub-rows only if the user has added them to the Sheet (soft-fail
    # label lookup, same as every other key in this dict).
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
        platform="Swaper",
        breakdown=bonus_breakdown,
    )

    loan_originators = with_countries(
        [{"name": o["originator"], "amount": o["outstanding"]} for o in originators],
        fetch_originator_countries(),
    )

    if current_month:
        fill_geographic_repartition_amounts(loan_originators, platform="Swaper")
        if uninvested_balance is not None:
            fill_geographic_repartition_uninvested_amount("Swaper", uninvested_balance)

        # Own try/except: the "durée" tab is a secondary view, its failure
        # must not fail the whole run.
        if open_investments is not None:
            try:
                rates = RateWeights()
                report_date = get_report_now(REPORT_TIMEZONE).date()
                fill_remaining_duration_amounts(
                    "Swaper",
                    aggregate_remaining_durations(open_investments, report_date, rates),
                    rates=rates,
                    bought_back=bought_back_amounts(all_account_entries, report_date),
                )
            except Exception:
                log.exception("Failed to update the 'durée' sheet for Swaper.")

            # Own try/except too: the "taux" tab is independent of the "durée" one.
            try:
                fill_rate_amounts("Swaper", rates)
            except Exception:
                log.exception("Failed to update the 'taux' sheet for Swaper.")


if __name__ == "__main__":
    # Set headless=False locally (e.g. via `python swaper_diversification.py --show`)
    # to watch the browser and debug the login flow if selectors need adjusting.
    run(headless="--show" not in sys.argv)