"""PeerBerry portfolio "distribution by loan originators" fetcher.

Logs into peerberry.com via pure HTTP by reusing
monitors.peerberry_monitor.login() (not duplicated here - same dependency
direction as swaper/lendermarket: login() lives in the monitor module,
which has no google_sheet dependency, and this module imports from it, not
the other way around) and fetches the per-loan-originator investment
breakdown that's shown on the Overview page under Investments > "Loan
originators" (amount invested + % of the portfolio, one row per
originator). No email is sent - the amounts are just logged and handed to
fill_current_month_amounts() (see google_sheet.py) so they can be filled
into a Google Sheet. The "total" ("en cours") written for the live current
month is invested + uninvested (available_money) - added 2026-08-14, per
explicit user request - unlike most other platforms here whose "total" is
invested-only (uninvested cash tracked separately via
fill_geographic_repartition_uninvested_amount).

`GET https://api.peerberry.com/v1/investor/overview/originators` (using the
`access_token` returned by monitors.peerberry_monitor.login() as an
`Authorization: Bearer` header, same as every other authenticated call).
Verified against the real account on 2026-07-09 (and re-verified via pure
HTTP on 2026-07-18): response is a JSON array of
`{"originator": "Lendplus ZA", "originatorId": 56, "company": "Aventus Group",
"companyId": 1, "iso2": "ZA", "amount": "1091.02", "part": "10.90"}`.

Also fetches this calendar month's "Interest income" from the Account
Summary API - see fetch_statement_summary() below, same idea as
swaper_diversification.fetch_current_month_interest_received().

Also computes a since-inception XIRR (money-weighted return) plus this
month's Cash drag and the XIRR Bonus / XIRR Cash drag / XIRR Taxes/Frais
pie-chart shares, mirroring afranga_diversification.py/
swaper_diversification.py's own XIRR block (see those modules' docstrings
for the full methodology) - added 2026-08-14, per explicit user request.
Unlike Lendermarket (no per-transaction ledger at all - only date-range
aggregates), PeerBerry DOES expose a genuine per-transaction dated ledger,
found via a real browser network capture of the Transactions section on
https://peerberry.com/en/client/statement/account-summary:

    GET https://api.peerberry.com/v2/investor/transactions?period=&startDate=<d1>&endDate=<d2>&loanId=&offset=<N>&pageSize=<N>
    -> a raw JSON array (no pagination metadata/total-count - the caller
    just keeps paginating via offset until a page comes back shorter than
    pageSize), one entry per transaction:
    `{"id": 336378843, "postDate": "2026-08-14 06:37:59", "details": "INVESTMENT",
      "loanId": 27686563, "investorId": 128112, "currencyIso": "EUR",
      "type": "INVESTMENT", "amount": "-100.00"}`.
`details` is one of the 7 categories PeerBerry's own `/v1/globals` response
enumerates under `transactionTypes` (DEPOSIT/WITHDRAWAL/REPAYMENT_PRINCIPAL/
REPAYMENT_INTEREST/INVESTMENT/INVESTMENT_SALE_FEE/REFERRAL_FEE); `type` is a
more granular technical flavor of the same thing (e.g. "BUYBACK_INTEREST"/
"BUYBACK_PRINCIPAL" when a repayment came via the buyback guarantee instead
of a normal scheduled one) - not needed here, `details` alone is enough to
classify every row. IMPORTANT: `amount` is already SIGNED to match its real
impact on the account's uninvested cash/wallet balance (DEPOSIT/REPAYMENT_*
positive, INVESTMENT negative) - confirmed by reconciling a real
account-summary response: `openingBalance + sum(operations.values()) ==
closingBalance` down to the cent (297.70 - 4390.36 + 5579.16 + 52.81 ==
1539.31) - so, unlike Swaper's account-entries rows (which need a
per-transactionType sign lookup table), this endpoint's own `amount` can be
summed directly, no sign-guessing needed.

Verified 2026-08-14 (dumping this account's entire history, 595 rows, via
pure HTTP with pageSize=20000): this account has only ever seen
DEPOSIT/INVESTMENT/BUYBACK_INTEREST/BUYBACK_PRINCIPAL rows so far - no
WITHDRAWAL/INVESTMENT_SALE_FEE/REFERRAL_FEE row exists yet to confirm their
real sign against a live example; REFERRAL_FEE is treated as a bonus/prime
credit (mirroring Swaper's referral bonus) and INVESTMENT_SALE_FEE as a
Taxes/Frais-bucket cost, both via the same add-back-and-recompute-XIRR
counterfactual technique as every other platform's Bonus/Taxes-Frais share
(sign-agnostic: it just cancels out whatever the lifetime sum's REAL sign
turns out to be) - so this is safe even though currently untested at 0.00.

IMPORTANT correction (found 2026-08-14 while adding this): a PREVIOUS
version of this module's fetch_current_month_statement_totals() docstring
claimed the account-summary API's `closingBalance` "IS the account's real
total invested+cash balance" and used it as a fallback `total` for a
backfilled month - that was WRONG. The reconciliation above proves
opening/closingBalance track the UNINVESTED CASH/WALLET balance only (it
drops when INVESTMENT happens, which doesn't change total portfolio value)
- confirmed live: `closingBalance` (1539.31) exactly equalled
`/v1/investor/overview`'s own `availableMoney` (1539.31) at the same
instant, not its `totalBalance` (10105.70). Backfilled-month `total` now
correctly uses skip_total (no historical total data source exists for this
platform, same as Lendermarket) instead of silently writing the wallet
balance into the "total invested" cell.

Added 2026-08-19: XIRR Intérêts, the counterfactual XIRR share
attributable to real net interest received since inception (mirrors
afranga_diversification.py's own XIRR Intérêts block exactly - same
counterfactual-XIRR pattern as Bonus/Cash drag/Taxes above). Unlike
Afranga (which has a real gross/withholding-tax split and must subtract
the two to get a net figure), PeerBerry's account-summary API has no such
split - `interest_income` (from fetch_statement_summary(), queried here
over the since-inception range already fetched for Cash drag/Taxes-Frais,
no extra fetch needed) already IS the lifetime net interest figure, so it
is used directly as `lifetime_net_interest`. As with Afranga, a "XIRR
Intérêts" row must already exist in the PeerBerry block on the sheet
itself (right after "XIRR Taxes/Frais") for this new value to land
anywhere - fill_current_month_bonus_breakdown() fills an existing row by
label, it doesn't insert new labelled rows. `max_rows` is bumped 14 -> 15
to keep the search bounded past this now-taller block.

BUGFIX 2026-08-21: a backfill run (scripts/run_diversification_for_month_
range.sh, which simulates get_report_now() as an arbitrary day within a
target month) for the CURRENT calendar month was able to trigger the
XIRR/transactions block below, because is_current_month() only compares
the MONTH, not the exact simulated day. When the simulated day is in the
future relative to the real wall-clock day (e.g. a backfill run using
today_date=2026-08-31 while the real date is 2026-08-20), that future date
got passed into get_cached_transactions() and persisted as
last_fetched_date in XIRR_CASHFLOWS_STATE_FILE. The NEXT real run then
called the transactions API with startDate (2026-08-31) AFTER endDate
(2026-08-20) - an inverted range - which PeerBerry's API rejects with a
422, breaking XIRR/Cash drag/Taxes-Frais/Intérêts for that run. Fixed by
gating the transactions/XIRR block on a new `is_real_today` check (today_
date must equal the REAL wall-clock day in REPORT_TIMEZONE, not just be in
the current real month) in addition to `current_month`, and by making
fetch_all_transactions() refuse to call the API at all with an inverted
date range (defense in depth, in case a stale/poisoned cache slips through
some other way). No change to any XIRR/Cash drag/Taxes-Frais/Intérêts
calculation itself - only to when the fetch that feeds them is allowed to
run and persist its cache.

Added 2026-09-07: XIRR block support for a BACKFILLED (non-current) month,
mirroring the same correction already applied to
afranga_diversification.py (see its module docstring for the full
methodology) - previously the entire XIRR/Cash drag/Bonus/Taxes-Frais/
Intérêts block was silently skipped for any backfilled month. For a
backfilled month, the account's invested principal ("outstanding") as of
that month's own end_date is reconstructed by replaying every cached
transaction row's effect on it (reconstruct_outstanding(), classifying
each row via its `details` value - INVESTMENT/REPAYMENT_PRINCIPAL affect
outstanding, everything else is wallet-only) instead of using the LIVE
originator-distribution total, and the terminal account value is that
reconstructed outstanding plus the account-summary API's own
closingBalance as of end_date - see compute_xirr_block_as_of(). The
`is_real_today` BUGFIX above still applies unchanged: a backfilled month
never calls get_cached_transactions() (no fetch, no persisted
last_fetched_date) - it only reads whatever's already cached from a
previous REAL run and filters it down to its own end_date, so this
addition carries no risk of re-triggering the 2026-08-21 incident.

Added 2026-09-09: switched the XIRR Bonus/Cash drag/Taxes-Frais/Intérêts
shares from isolated counterfactuals (cancel ONE factor, XIRR_real -
XIRR_without that factor) to a proper Shapley-value decomposition (see
shared/xirr_shapley.py's module docstring) - the old method left an
unexplained gap between XIRR and the sum of its "explaining" shares
because XIRR is non-linear in its cashflows (interaction effects between
factors were silently dropped). Shapley shares are additive by
construction: XIRR Bonus + XIRR Cash drag + XIRR Taxes + XIRR Frais + XIRR
Intérêts now sums back to XIRR real - XIRR with every factor neutralized
(checked at runtime, warns if off by more than 0.0001). Also split the old
single "XIRR Taxes/Frais" share into "XIRR Taxes" and "XIRR Frais" -
INVESTMENT_SALE_FEE is confirmed a genuine platform FEE concept (never
observed to actually fire on the tested account, always 0.0 in practice),
now correctly mapped to "XIRR Frais" - "XIRR Taxes" is hardcoded to 0.0
(PeerBerry has no withholding-tax data source at all).

Required env vars:
    PEERBERRY_EMAIL, PEERBERRY_PASSWORD    -> PeerBerry account credentials
Optional:
    PEERBERRY_TOTP_SECRET                  -> base32 secret used to set up
                                               Google Authenticator, needed
                                               if 2FA is enabled on the account
    GOOGLE_SHEET_ID, GOOGLE_CREDENTIALS     -> used to write this month's
                                               totals to the Google Sheet via
                                               fill_current_month_amounts()
                                               (see google_sheet.py)
"""

import sys
import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

load_dotenv()

from shared.duration_status_history import BUYBACK_WINDOW_DAYS
from shared.google_sheet import (
    ISO2_TO_FRENCH_COUNTRY,
    buyback_days_for,
    fill_current_month_amounts,
    fill_current_month_bonus_breakdown,
    fill_geographic_repartition_amounts,
    fill_geographic_repartition_uninvested_amount,
    fill_remaining_duration_amounts,
    default_after_late_days,
)
from shared.rate_sheet import fill_rate_amounts
from shared.remaining_duration import RateWeights, base_term_between, base_term_from_days, overdue_months_and_days, remaining_months_and_days
from shared.report_date import get_report_now, is_current_month
from shared.retry import retry_call
from shared.session_cache import get_or_refresh_session, save_session_state
from shared.state import load_state, save_state
from shared.weighted_average import INVESTED_BALANCE_LABEL, NON_INVESTED_BALANCE_LABEL, compute_time_weighted_average
from shared.monthly_yield_waterfall import compute_monthly_yield_shares
from shared.xirr import compute_xirr
from shared.xirr_waterfall import compute_waterfall_xirr_shares
from monitors.peerberry_monitor import login, PEERBERRY_EMAIL, PEERBERRY_PASSWORD, _HEADERS, fetch_available_money

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("peerberry_diversification")

ORIGINATORS_API_URL = "https://api.peerberry.com/v1/investor/overview/originators"
ACCOUNT_SUMMARY_API_URL = "https://api.peerberry.com/v2/investor/account-summary"
TRANSACTIONS_API_URL = "https://api.peerberry.com/v2/investor/transactions"
INVESTMENTS_API_URL = "https://api.peerberry.com/v1/investor/investments"
LOANS_API_URL = "https://api.peerberry.com/v1/loans"
# Server caps pageSize at 40 (verified live 2026-10-16: 100 -> 422 "Page Size must be no greater than 40").
INVESTMENTS_PAGE_SIZE = 40
# PeerBerry only exposes CURRENT/LATE statuses (no default status): a loan late by more than the shared
# DEFAULT_AFTER_LATE_DAYS (buyback trigger + grace period) is treated as in default in the "durée" tab (inferred).
# The Account Summary page's default "This month" period (verified 2026-07-10
# by capturing its own request) = 1st of the current month through TODAY, not
# the full calendar month - same semantics as Swaper/Afranga/Lendermarket's
# equivalents. Pin the timezone explicitly rather than relying on the
# executing machine's local clock (e.g. UTC on a CI runner).
REPORT_TIMEZONE = ZoneInfo("Europe/Paris")
# Cache of every transaction row ever fetched (see get_cached_transactions()
# below) - same incremental-fetch idea as swaper_diversification's own
# XIRR_CASHFLOWS_STATE_FILE, avoids re-fetching the account's ENTIRE history
# on every monthly run. XIRR itself is still recomputed from scratch every
# run over the full merged list (a root of a non-linear equation over every
# historical cashflow - can't be derived from last month's XIRR value).
SESSION_STATE_FILE = Path(__file__).parent / "peerberry_diversification_session_state.json"
XIRR_CASHFLOWS_STATE_FILE = Path(__file__).parent / "peerberry_xirr_cashflows_state.json"
XIRR_CASHFLOWS_STATE_DEFAULT = {"all_entries": [], "last_fetched_date": None}
# Rows can be posted days after their own date, so re-fetch this many days before the cache frontier.
XIRR_CACHE_OVERLAP_DAYS = 30
# XIRR is a since-inception money-weighted return (not per-month) - this
# start date is early enough to cover any real account's full history
# (PeerBerry itself only launched in 2017).
XIRR_HISTORY_START_DATE = "2000-01-01"
# Verified live 2026-08-14: pageSize=20000 returned this account's entire
# 595-row history in one page with no error - kept as a generous page size/
# safety net (with real offset-based pagination below regardless) for
# accounts with more history than this one.
TRANSACTIONS_PAGE_SIZE = 1000


def fetch_originator_distribution(session: requests.Session) -> list:
    """Fetch the per-loan-originator investment breakdown via PeerBerry's own
    API (see module docstring)."""
    log.info("Requesting originators API...")
    r = session.get(ORIGINATORS_API_URL, headers=_HEADERS, timeout=20)
    log.info("Originators API response: status=%s", r.status_code)
    if not r.ok:
        raise RuntimeError(f"Originators API request failed (status={r.status_code})")

    body = r.json() or []
    log.info("Originators API returned %d raw entry(ies).", len(body))
    return body


def normalize_originators(payload: list) -> list:
    """Parse the raw API payload into {"originator", "company", "iso2",
    "amount", "part"} dicts with numeric amount/part, sorted by amount
    descending."""
    originators = []
    for entry in payload:
        try:
            amount = float(entry.get("amount"))
        except (TypeError, ValueError):
            amount = 0.0
        try:
            part = float(entry.get("part"))
        except (TypeError, ValueError):
            part = 0.0
        originators.append(
            {
                "originator": entry.get("originator") or "Unknown",
                "company": entry.get("company"),
                "iso2": entry.get("iso2"),
                "amount": amount,
                "part": part,
            }
        )
    originators.sort(key=lambda o: o["amount"], reverse=True)
    return originators


def _get_with_relogin(session: requests.Session, url: str, **kwargs) -> requests.Response:
    """GET `url`; on a 401 (token expired/invalidated mid-run) log in again once and retry."""
    r = session.get(url, headers=_HEADERS, timeout=20, **kwargs)
    if r.status_code == 401:
        log.warning("PeerBerry API returned 401 for %s - logging in again and retrying once.", url)
        login(session)
        save_session_state(session, SESSION_STATE_FILE)
        r = session.get(url, headers=_HEADERS, timeout=20, **kwargs)
    return r


def fetch_current_investments(session: requests.Session) -> list:
    """Fetch every current investment (the "My investments" list, `type=CURRENT`, late ones included).

    Verified live 2026-10-16: `GET /v1/investor/investments?type=CURRENT&offset=N&pageSize=40` ->
    `{"data": [...], "total": 99, ...}`, one entry per loan:
    `{"originatorTitle": "Smart credito ES", "remainingPrincipal": 100, "status": "CURRENT"|"LATE",
    "nextPaymentDate": "2026-10-16", "finalPaymentDate": "2026-10-12", ...}`. `type` only accepts CURRENT/FINISHED."""
    investments = []
    offset = 0
    page_number = 0
    while True:
        page_number += 1
        r = _get_with_relogin(
            session,
            INVESTMENTS_API_URL,
            params={"type": "CURRENT", "offset": offset, "pageSize": INVESTMENTS_PAGE_SIZE},
        )
        if not r.ok:
            raise RuntimeError(f"Investments API returned status {r.status_code} (offset={offset})")
        page = (r.json() or {}).get("data") or []
        log.info("Investments API page %d: %d investment(s) found.", page_number, len(page))
        investments.extend(page)
        if len(page) < INVESTMENTS_PAGE_SIZE:
            break
        offset += INVESTMENTS_PAGE_SIZE
    return investments


def _parse_iso_date(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def fetch_loan_base_terms(session: requests.Session, investments: list) -> dict:
    """Original term of each loan of `investments`, as {loanId: (months, days)} for the "taux" tab.

    The investments list only carries `term` (= REMAINING days, e.g. 1 for a loan due tomorrow) and
    `dateOfPurchase` (when the user bought it, not the issue date), so the original term comes from
    `GET /v1/loans/<loanId>` -> `{"loan": {"issuedDate": "2026-10-25", "finalPaymentDate": "2027-01-07",
    "initialTerm": 74, ...}}`; `initialTerm` is the loan's term in days (verified live 2026-10-26 on all 88 loans:
    always equal to finalPaymentDate - issuedDate, e.g. 15/30/31 days for CrediWise/Credito365, 65-124 for
    Credit365 AU). Falls back to issuedDate -> finalPaymentDate if `initialTerm` is missing. A loan whose
    lookup fails is left out (warned), it is then simply excluded from the "taux" tab."""
    terms = {}
    for loan_id in dict.fromkeys(inv.get("loanId") for inv in investments):
        if loan_id is None:
            continue
        try:
            r = _get_with_relogin(session, f"{LOANS_API_URL}/{loan_id}")
            r.raise_for_status()
            loan = (r.json() or {}).get("loan") or {}
            term = base_term_from_days(loan.get("initialTerm")) or base_term_between(
                _parse_iso_date(loan.get("issuedDate")), _parse_iso_date(loan.get("finalPaymentDate"))
            )
        except Exception as exc:
            log.warning("Could not fetch the base term of loan %s: %s", loan_id, exc)
            continue
        if term is None:
            log.warning("Loan %s exposes no usable initialTerm/issuedDate - no base term for the 'taux' sheet.", loan_id)
            continue
        terms[loan_id] = term
    return terms


def aggregate_remaining_durations(investments: list, today: date, rates: RateWeights | None = None, base_terms: dict | None = None) -> dict:
    """Group current investments by loan originator (`originatorTitle`, same
    key as the originators distribution), then by remaining term as of
    `today` (months, days): {originator: {(months, days): remainingPrincipal}}.
    The maturity date is `finalPaymentDate`; investments without a usable
    one are skipped (with a warning).

    Late loans (`status` "LATE", verified live 2026-10-16: 26 of 99, all
    short loans whose `finalPaymentDate` was already past while
    `nextPaymentDate` just rolled over to today) are grouped by
    overdue_months_and_days() since their missed due date (the earliest of
    `finalPaymentDate`/`nextPaymentDate` that is in the past). PeerBerry has
    no default status, so a loan more than DEFAULT_AFTER_LATE_DAYS late is
    INFERRED to be in default ("de défaut" instead of "de retard").

    `rates` (optional RateWeights) collects each investment's `interestRate`
    (already in percent, e.g. 9 or 10.5; identical to the `interest` field) and, for
    the "taux" tab, its original term from `base_terms` ({loanId: (months, days)},
    see fetch_loan_base_terms(); None excludes the investment from that tab)."""
    result = {}
    for inv in investments:
        originator = inv.get("originatorTitle") or "Unknown"
        try:
            amount = float(inv.get("remainingPrincipal"))
        except (TypeError, ValueError):
            amount = 0.0
        maturity = _parse_iso_date(inv.get("finalPaymentDate"))
        term = None
        if str(inv.get("status") or "").upper() == "LATE":
            due_dates = [d for d in (maturity, _parse_iso_date(inv.get("nextPaymentDate"))) if d and d < today]
            if due_dates:
                due = min(due_dates)
                term = overdue_months_and_days(today, due, default=(today - due).days > default_after_late_days("Peerberry", originator))
            else:
                log.warning("Late investment of %s (%.2f EUR) has no past due date - using its remaining term.", originator, amount)
        if term is None:
            if maturity is None:
                log.warning("No maturity date found for an investment of %s (%.2f EUR) - skipped.", originator, amount)
                continue
            term = remaining_months_and_days(today, maturity)
        durations = result.setdefault(originator, {})
        durations[term] = durations.get(term, 0.0) + amount
        if rates is not None:
            base_term = (base_terms or {}).get(inv.get("loanId"))
            rates.add(originator, term, amount, inv.get("interestRate"), base_term=base_term)
    return result


def fetch_loan_infos(session: requests.Session, loan_ids: set, current_investments: list) -> dict:
    """{loanId: (originatorTitle, finalPaymentDate)} of `loan_ids`, from the current investments and then from the
    finished ones (`type=FINISHED`, same shape as CURRENT; a bought-back loan is closed so it is only there),
    paginated until every loan is found."""
    infos = {}

    def collect(investments: list) -> None:
        for inv in investments:
            infos[inv.get("loanId")] = (inv.get("originatorTitle"), _parse_iso_date(inv.get("finalPaymentDate")))

    collect(current_investments)
    offset = 0
    while not loan_ids <= infos.keys():
        r = _get_with_relogin(session, INVESTMENTS_API_URL, params={"type": "FINISHED", "offset": offset, "pageSize": INVESTMENTS_PAGE_SIZE})
        if not r.ok:
            raise RuntimeError(f"Finished investments API returned status {r.status_code} (offset={offset})")
        page = (r.json() or {}).get("data") or []
        collect(page)
        if len(page) < INVESTMENTS_PAGE_SIZE:
            break
        offset += INVESTMENTS_PAGE_SIZE
    return infos


def bought_back_amounts(session: requests.Session, entries: list, current_investments: list, today: date) -> dict:
    """{originator: principal bought back by PeerBerry's guarantee over the last BUYBACK_WINDOW_DAYS days up to
    `today`}, from the transactions' BUYBACK_PRINCIPAL rows (the loan is then closed so it is no longer in the current
    investments). Verified live 2026-11-20: PeerBerry books EVERY repayment as BUYBACK_* (393 of 396 principal rows),
    even a loan paid 2-25 days after its due date, so a row only counts when it is booked at least the originator's
    buyback delay after the loan's final payment date (the investment date is no use: a long loan repaid on time is
    booked long after it). Only originators with a buyback delay in the "durée" tab are considered (no delay = no
    buyback)."""
    window_start = today - timedelta(days=BUYBACK_WINDOW_DAYS - 1)
    candidates = [
        entry for entry in entries or []
        if entry.get("type") == "BUYBACK_PRINCIPAL" and (booked := _entry_date(entry)) and window_start <= booked <= today
    ]
    if not candidates:
        return {}
    infos = fetch_loan_infos(session, {entry.get("loanId") for entry in candidates}, current_investments)
    result = {}
    for entry in candidates:
        originator, final_payment = infos.get(entry.get("loanId"), (None, None))
        if originator is None or final_payment is None:
            log.warning("Bought-back loan %s ignored (no originator/final payment date found).", entry.get("loanId"))
            continue
        buyback_days = buyback_days_for("Peerberry", originator)
        if buyback_days and (_entry_date(entry) - final_payment).days >= buyback_days:
            result[originator] = result.get(originator, 0.0) + _entry_amount(entry)
    return result


def fetch_statement_summary(session: requests.Session, start_date: str, end_date: str) -> dict:
    """Fetch getInvestorAccountStatementSummary-equivalent totals for an
    arbitrary [start_date, end_date] range (both "YYYY-MM-DD") - generalized
    2026-08-14 (was fetch_current_month_statement_totals(), hardcoded to the
    current calendar month - kept below as a thin wrapper) so run() can ALSO
    query this once for the account's full since-inception range, needed by
    the XIRR/Cash drag block (see module docstring).

    Verified against the real account on 2026-07-10 (and re-verified via
    pure HTTP on 2026-07-18/2026-08-14):
    `GET https://api.peerberry.com/v2/investor/account-summary?period=&startDate=<d1>&endDate=<d2>`
    -> `{"openingBalance": "297.70", "closingBalance": "1539.31",
    "operations": {"DEPOSIT": "5000.00", "INVESTMENT": "-6578.71",
    "INTEREST": "9.88", "PRINCIPAL": "1563.61"}}` - `operations.INTEREST`
    matched the page's displayed "Interest income +€9.88" exactly.

    IMPORTANT (corrected 2026-08-14, see module docstring for the full
    reconciliation proof): `openingBalance`/`closingBalance` are the
    account's UNINVESTED CASH/WALLET balance at the range's boundaries, NOT
    the total invested+cash portfolio value (a previous version of this
    docstring claimed the latter and was wrong) - so they're used here only
    for Cash drag's day-by-day idle-cash reconstruction, never as a
    substitute for "total".
    """
    log.info("Requesting account-summary API for %s to %s...", start_date, end_date)

    r = session.get(
        ACCOUNT_SUMMARY_API_URL,
        params={"period": "", "startDate": start_date, "endDate": end_date},
        headers=_HEADERS,
        timeout=20,
    )
    log.info("Account summary API response: status=%s", r.status_code)
    if not r.ok:
        raise RuntimeError(f"Account summary API request failed (status={r.status_code})")

    body = r.json() or {}
    operations = body.get("operations") or {}
    log.info("Raw account-summary API body: %r", body)
    try:
        interest_income = float(operations.get("INTEREST") or 0.0)
    except (TypeError, ValueError):
        log.warning("Could not parse 'INTEREST' value %r as a float - defaulting to 0.0.", operations.get("INTEREST"))
        interest_income = 0.0
    try:
        opening_balance = float(body.get("openingBalance") or 0.0)
        closing_balance = float(body.get("closingBalance") or 0.0)
    except (TypeError, ValueError):
        log.warning("Could not parse openingBalance/closingBalance %r/%r - defaulting to 0.0.", body.get("openingBalance"), body.get("closingBalance"))
        opening_balance = closing_balance = 0.0

    log.info(
        "Parsed statement totals: interest_income=%.2f EUR, opening_balance=%.2f EUR, closing_balance=%.2f EUR",
        interest_income, opening_balance, closing_balance,
    )
    return {"interest_income": interest_income, "opening_balance": opening_balance, "closing_balance": closing_balance}


def fetch_current_month_statement_totals(session: requests.Session) -> dict:
    """Thin wrapper around fetch_statement_summary() for the current
    calendar month (1st of the month through today) - see that function's
    docstring for the endpoint/parsing details."""
    now = get_report_now(REPORT_TIMEZONE)
    return fetch_statement_summary(session, now.replace(day=1).strftime("%Y-%m-%d"), now.strftime("%Y-%m-%d"))


def fetch_transactions_page(session: requests.Session, start_date: str, end_date: str, offset: int, page_size: int) -> list:
    """Fetch one page of the Transactions section's own API (see module
    docstring for the verified request/response shape) - a raw JSON array,
    one entry per transaction, no pagination metadata."""
    r = session.get(
        TRANSACTIONS_API_URL,
        params={"period": "", "startDate": start_date, "endDate": end_date, "loanId": "", "offset": offset, "pageSize": page_size},
        headers=_HEADERS,
        timeout=20,
    )
    if not r.ok:
        raise RuntimeError(f"Transactions API returned status {r.status_code} (offset={offset})")
    return r.json() or []


def fetch_all_transactions(session: requests.Session, start_date: str, end_date: str) -> list:
    """Fetch EVERY transaction row within [start_date, end_date], paginated
    via offsets - the endpoint has no
    total-count field, so pagination stops only when a page comes back empty
    (not when it is merely shorter than TRANSACTIONS_PAGE_SIZE, so a
    server-side cap on pageSize can't silently truncate the history).

    BUGFIX 2026-08-21: refuse to call the API at all when start_date is
    AFTER end_date - PeerBerry's API returns a 422 for an inverted range
    (see module docstring for how a poisoned/future last_fetched_date could
    end up here). Defense in depth on top of the is_real_today guard in
    run()/get_cached_transactions(): treated as "no new entries" rather
    than raising, so a stale cache can't hard-crash a real run.
    """
    if start_date > end_date:
        log.warning(
            "start_date %s is after end_date %s - skipping the transactions fetch "
            "(returning no new entries) instead of calling the API with an inverted range.",
            start_date, end_date,
        )
        return []

    entries = []
    offset = 0
    previous_page = None
    page_number = 0
    while True:
        page_number += 1
        log.info("Requesting transactions API at offset %d...", offset)
        page_entries = fetch_transactions_page(session, start_date, end_date, offset, TRANSACTIONS_PAGE_SIZE)
        log.info("Page %d: %d entrie(s) found.", page_number, len(page_entries))
        if not page_entries:
            break
        if page_entries == previous_page:
            raise RuntimeError(f"Transactions pagination is not advancing (offset {offset} repeats the previous page).")
        previous_page = page_entries
        entries.extend(page_entries)
        offset += len(page_entries)
    return entries


def get_cached_transactions(session: requests.Session, end_date: str) -> list:
    """Return every transaction row since account inception, fetching from
    the transactions API only the range NOT already cached locally (in
    XIRR_CASHFLOWS_STATE_FILE) - same incremental-fetch idea as
    swaper_diversification.get_cached_account_cashflows(), just simpler
    (one flat entry list, no separate cashflows-vs-all_entries split
    needed - see module docstring: `amount` is already signed for cash
    balance impact, and `details` alone is enough to pick out the
    DEPOSIT/WITHDRAWAL rows for XIRR when needed).

    Re-fetches starting from the cached `last_fetched_date` itself (not the
    day after) so a same-day transaction added after the previous run
    already fetched it isn't missed - duplicates are then dropped by
    de-duplicating on the row's own `id`.

    Callers must only invoke this with the REAL wall-clock day as
    `end_date` (see run()'s `is_real_today` guard) - `end_date` is
    persisted as the new `last_fetched_date` below, and a simulated/backfill
    date here would poison the cache for future real runs (see module
    docstring BUGFIX 2026-08-21).
    """
    state = load_state(XIRR_CASHFLOWS_STATE_FILE, XIRR_CASHFLOWS_STATE_DEFAULT)
    cached_entries = state.get("all_entries") or []
    last_fetched_date = state.get("last_fetched_date")
    start_date = (
        max(XIRR_HISTORY_START_DATE, (datetime.strptime(last_fetched_date, "%Y-%m-%d") - timedelta(days=XIRR_CACHE_OVERLAP_DAYS)).strftime("%Y-%m-%d"))
        if last_fetched_date else XIRR_HISTORY_START_DATE
    )

    log.info(
        "Found %d cached transaction(s) (last fetched up to %s) - fetching only new entries from %s to %s...",
        len(cached_entries), state.get("last_fetched_date"), start_date, end_date,
    )
    new_entries = fetch_all_transactions(session, start_date, end_date)

    seen = set()
    merged = []
    for entry in cached_entries + new_entries:
        key = entry.get("id")
        if key in seen:
            continue
        seen.add(key)
        merged.append(entry)

    save_state(XIRR_CASHFLOWS_STATE_FILE, {"all_entries": merged, "last_fetched_date": end_date})
    log.info("Transactions cache now holds %d entrie(s) (was %d before this run).", len(merged), len(cached_entries))
    return merged


def compute_average_idle_cash(entries: list, opening_balance: float, start_date: str, end_date: str) -> float:
    """Reconstruct the uninvested-cash/wallet balance for EVERY day in
    [start_date, end_date] from the raw transaction rows and return the
    day-weighted average - same day-by-day idea as
    swaper_diversification.compute_average_idle_cash(), simplified since
    every row's own `amount` is already signed for its real cash-balance
    impact (see module docstring - no per-`details` sign lookup needed
    here, unlike Swaper's `transactionType`-keyed table).

    Falls back to just `opening_balance` if `entries`/dates are missing or
    unparseable - never raises.
    """
    try:
        start = datetime.strptime(start_date, "%Y-%m-%d").date()
        end = datetime.strptime(end_date, "%Y-%m-%d").date()
    except ValueError:
        return opening_balance

    daily_deltas: dict = {}
    for entry in entries:
        raw_date = entry.get("postDate")
        raw_amount = entry.get("amount")
        if not raw_date or raw_amount is None:
            continue
        try:
            entry_date = datetime.strptime(raw_date[:10], "%Y-%m-%d").date()
        except ValueError:
            continue
        if not (start <= entry_date <= end):
            continue
        try:
            amount = float(raw_amount)
        except (TypeError, ValueError):
            continue
        daily_deltas[entry_date] = daily_deltas.get(entry_date, 0.0) + amount

    running_balance = opening_balance
    total_balance = 0.0
    day_count = 0
    current = start
    while current <= end:
        running_balance += daily_deltas.get(current, 0.0)
        total_balance += running_balance
        day_count += 1
        current += timedelta(days=1)

    if day_count == 0:
        return opening_balance
    return total_balance / day_count


def _entry_date(entry: dict):
    raw = entry.get("postDate")
    if not raw:
        return None
    try:
        return datetime.strptime(raw[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _entry_amount(entry: dict) -> float:
    try:
        return float(entry.get("amount") or 0.0)
    except (TypeError, ValueError):
        return 0.0


# The 7 categories PeerBerry's own /v1/globals response enumerates under
# transactionTypes (see module docstring) - used to classify each entry's
# effect on the INVESTED principal ("outstanding"), needed by
# reconstruct_outstanding()/compute_xirr_block_as_of() below to compute the
# XIRR block for a backfilled (past) month, where there's no live
# originator-distribution total to fall back on (added mirroring the same
# correction already applied to afranga_diversification.py).
_OUTSTANDING_AFFECTING_DETAILS = {"INVESTMENT", "REPAYMENT_PRINCIPAL"}
_KNOWN_TRANSACTION_DETAILS = {
    "DEPOSIT", "WITHDRAWAL", "REPAYMENT_PRINCIPAL", "REPAYMENT_INTEREST",
    "INVESTMENT", "INVESTMENT_SALE_FEE", "REFERRAL_FEE",
}


def _outstanding_delta_for_entry(entry: dict) -> float:
    """Signed change to the INVESTED principal ("outstanding") one
    transaction row represents. `amount` is already signed for its
    CASH-balance impact (see module docstring) - INVESTMENT debits the
    wallet to fund a loan (amount negative) and REPAYMENT_PRINCIPAL
    credits it back (amount positive), so in both cases the
    outstanding-principal effect is the exact MIRROR of the cash effect:
    delta_outstanding = -amount. Every other known category (DEPOSIT/
    WITHDRAWAL/REPAYMENT_INTEREST/INVESTMENT_SALE_FEE/REFERRAL_FEE) only
    ever touches the wallet, never outstanding -> 0. An unrecognized
    `details` value is treated as 0 too, but logged, so a genuinely new
    category gets noticed instead of silently corrupting a past-date
    reconstruction.
    """
    details = entry.get("details")
    if details in _OUTSTANDING_AFFECTING_DETAILS:
        return -_entry_amount(entry)
    if details not in _KNOWN_TRANSACTION_DETAILS:
        log.warning(
            "Unrecognized transaction 'details' value %r while reconstructing the invested-principal (outstanding) "
            "balance - treating it as having NO effect on outstanding. Verify and classify it explicitly above if "
            "this actually represents an investment or a principal repayment.",
            details,
        )
    return 0.0


def reconstruct_outstanding(all_entries: list, end_date: date) -> float:
    """Reconstruct the INVESTED principal ("outstanding") as of an
    arbitrary past `end_date`, by replaying every cached transaction row
    dated on or before that date and applying _outstanding_delta_for_entry()
    to each - same technique as afranga_diversification.reconstruct_outstanding().
    """
    outstanding = 0.0
    for entry in all_entries:
        entry_date = _entry_date(entry)
        if entry_date is None or entry_date > end_date:
            continue
        outstanding += _outstanding_delta_for_entry(entry)
    return outstanding


def compute_average_balances(
    all_entries: list, start_date: date, end_date: date,
    invested_closing_anchor: float = None, non_invested_opening_anchor: float = None,
) -> tuple:
    """Day-weighted average INVESTED ("outstanding") and NON-INVESTED
    (wallet cash) balances over [start_date, end_date] (`date` objects) -
    for the "solde moyen pondéré investi"/"solde moyen pondéré non
    investi" Sheet rows (added 2026-09-08). Reuses the SAME per-entry
    classifiers as reconstruct_outstanding()/compute_average_idle_cash()
    above (_outstanding_delta_for_entry/_entry_amount).

    Without an anchor, both averages are rebuilt from account inception
    (opening_balance=0.0) - despite `all_entries` covering the account's
    FULL history, this is NOT drift-free: an unrecognized transaction
    'details' value is treated as having no effect on outstanding (see
    _outstanding_delta_for_entry()'s own warning), so any such value
    anywhere in the account's history would silently bias this forever.
    - `non_invested_opening_anchor`: the real wallet balance as of
      `start_date` (account-summary API's own `openingBalance`, same
      value compute_average_idle_cash() anchors "Cash drag" on) - this is
      available for ANY period (current or REPORT_DATE-backfilled), so
      callers should normally always pass it.
    - `invested_closing_anchor`: the real LIVE total outstanding as of
      `end_date` (fetch_originator_distribution()'s own sum) - only
      meaningful for the real current month (no historical equivalent
      exists on PeerBerry).
    Falls back to the old inception-anchored reconstruction wherever an
    anchor isn't passed (None).
    """
    invested_events = []
    non_invested_events = []
    for entry in all_entries:
        entry_date = _entry_date(entry)
        if entry_date is None:
            continue
        invested_events.append((entry_date, _outstanding_delta_for_entry(entry)))
        non_invested_events.append((entry_date, _entry_amount(entry)))

    if invested_closing_anchor is not None:
        period_invested = [(d, v) for d, v in invested_events if start_date <= d <= end_date]
        avg_invested = compute_time_weighted_average(
            period_invested, start_date, end_date,
            opening_balance=invested_closing_anchor - sum(v for _, v in period_invested),
        )
    else:
        avg_invested = compute_time_weighted_average(invested_events, start_date, end_date)

    if non_invested_opening_anchor is not None:
        period_non_invested = [(d, v) for d, v in non_invested_events if start_date <= d <= end_date]
        avg_non_invested = compute_time_weighted_average(
            period_non_invested, start_date, end_date, opening_balance=non_invested_opening_anchor,
        )
    else:
        avg_non_invested = compute_time_weighted_average(non_invested_events, start_date, end_date)

    return avg_invested, avg_non_invested


def _build_since_inception_cashflows_as_of(all_entries: list, end_date: date) -> list:
    """Real DEPOSIT/WITHDRAWAL cashflows, signed and dated, filtered to
    date<=end_date - the shared "real external cashflows so far" list used
    by every XIRR-as-of computation below (no terminal value appended
    yet)."""
    signed_cashflows = []
    for entry in all_entries:
        entry_date = _entry_date(entry)
        if entry_date is None or entry_date > end_date or entry.get("details") not in ("DEPOSIT", "WITHDRAWAL"):
            continue
        signed_cashflows.append((entry_date, -_entry_amount(entry)))
    return signed_cashflows


def _warn_if_wallet_balance_mismatch(all_entries: list, end_date: date, closing_balance_as_of: float) -> None:
    """Cross-check: independently reconstruct the wallet's own cash balance
    (summing every entry's already-signed `amount` up to end_date) and warn
    if it diverges >0.05 EUR from PeerBerry's own reported
    closing_balance_as_of - same cross-check as afranga_diversification's
    equivalent."""
    reconstructed_wallet_balance = 0.0
    for entry in all_entries:
        entry_date = _entry_date(entry)
        if entry_date is None or entry_date > end_date:
            continue
        reconstructed_wallet_balance += _entry_amount(entry)
    if abs(reconstructed_wallet_balance - closing_balance_as_of) > 0.05:
        log.warning(
            "Reconstructed wallet balance from all transaction rows (%.2f EUR) as of %s doesn't match PeerBerry's "
            "own reported closing balance (%.2f EUR) for the same date - the terminal value used for this "
            "XIRR-as-of computation may be wrong - don't trust this figure without investigating further.",
            reconstructed_wallet_balance, end_date, closing_balance_as_of,
        )


def compute_xirr_block_as_of(session: requests.Session, all_entries: list, end_date: date) -> dict:
    """Compute the FULL XIRR pie-chart block (XIRR, Cash drag, XIRR Bonus,
    XIRR Cash drag, XIRR Taxes, XIRR Frais, XIRR Intérêts) for a
    BACKFILLED (non-current) month, as of that month's own `end_date` -
    mirrors afranga_diversification.compute_xirr_block_as_of() closely
    (see its docstring for the full methodology): Cash drag on this
    month's own scale, everything else a Shapley decomposition (see
    shared/xirr_shapley.py) of the since-inception XIRR gap through
    end_date, using the reconstructed outstanding + closing balance as the
    terminal value instead of today's live total.

    Returns a dict with any subset of {"XIRR", "Cash drag", "XIRR Bonus",
    "XIRR Cash drag", "XIRR Taxes", "XIRR Frais", "XIRR Intérêts"} that
    could actually be computed - a missing key means "couldn't be
    computed".
    """
    result: dict = {}
    end_date_str = end_date.strftime("%Y-%m-%d")

    # closing_balance_as_of used to query from XIRR_HISTORY_START_DATE
    # (2000-01-01) - a multi-decade-wide range that can time out on
    # PeerBerry's account-entries endpoint for older backfilled months
    # (same 504 root cause fixed for Swaper on 2026-09-16). closing_balance
    # is a point-in-time snapshot AT end_date, so narrowing the query's
    # start to the account's REAL earliest deposit date (not an arbitrary
    # cutoff) is safe and avoids the multi-decade query.
    deposit_dates_before_end = [
        d for e in all_entries
        if (d := _entry_date(e)) is not None and d <= end_date and e.get("details") == "DEPOSIT"
    ]
    history_start_date = min(deposit_dates_before_end).strftime("%Y-%m-%d") if deposit_dates_before_end else XIRR_HISTORY_START_DATE

    outstanding_as_of = reconstruct_outstanding(all_entries, end_date)
    closing_balance_as_of = fetch_statement_summary(session, history_start_date, end_date_str)["closing_balance"]
    _warn_if_wallet_balance_mismatch(all_entries, end_date, closing_balance_as_of)
    total_value_as_of = outstanding_as_of + closing_balance_as_of

    base_cashflows = _build_since_inception_cashflows_as_of(all_entries, end_date)
    xirr_value = compute_xirr(base_cashflows + [(end_date, total_value_as_of)])
    if xirr_value is None:
        log.warning("Could not compute XIRR as of %s (backfilled month) from the reconstructed cashflows.", end_date)
        return result
    result["XIRR"] = xirr_value
    log.info("Computed XIRR as of %s (backfilled month): %.2f%%.", end_date, xirr_value * 100)

    lifetime_referral_bonus = sum(
        _entry_amount(e) for e in all_entries
        if e.get("details") == "REFERRAL_FEE" and (_entry_date(e) or date.max) <= end_date
    )

    if outstanding_as_of <= 0:
        if lifetime_referral_bonus:
            xirr_without_bonus = compute_xirr(base_cashflows + [(end_date, total_value_as_of - lifetime_referral_bonus)])
            if xirr_without_bonus is not None:
                result["XIRR Bonus"] = xirr_value - xirr_without_bonus
        else:
            result["XIRR Bonus"] = 0.0
        return result

    month_start_date = end_date.replace(day=1)
    month_start_str = month_start_date.strftime("%Y-%m-%d")
    month_statement = fetch_statement_summary(session, month_start_str, end_date_str)
    # Cash drag now derived from compute_average_balances() (both sides
    # period-averaged) instead of mixing avg_idle_cash (a period average)
    # with outstanding_as_of (a point-in-time snapshot) - fixed 2026-09-11
    # to match the live current-month path. No invested_closing_anchor is
    # passed: there's no real historical "ground truth" invested total for
    # a backfilled month to anchor against, so the invested side falls
    # back to the inception-anchored reconstruction.
    # Cash drag/Rendements % brut's DENOMINATOR uses the PREVIOUS calendar
    # month's average balances, not this month's - added 2026-09-15.
    # PeerBerry pays interest with a one-month lag (a given month's accrued
    # interest is only credited/visible the FOLLOWING month), so the
    # interest actually received in end_date's month was earned by whatever
    # capital was invested during the PRIOR month, not this one. The
    # NUMERATOR (month_statement[...] below, from end_date's OWN month)
    # deliberately stays on THIS month. A second statement-summary fetch is
    # needed here purely for the previous month's own opening balance (the
    # anchor the non-invested side replays forward from). This is separate
    # from the "solde moyen pondéré" Sheet rows (still this month, computed
    # in run()).
    prev_month_end_date = month_start_date - timedelta(days=1)
    prev_month_start_date = prev_month_end_date.replace(day=1)
    prev_month_statement = fetch_statement_summary(
        session, prev_month_start_date.strftime("%Y-%m-%d"), prev_month_end_date.strftime("%Y-%m-%d"),
    )
    avg_invested_month, avg_non_invested_month = compute_average_balances(
        all_entries, prev_month_start_date, prev_month_end_date,
        non_invested_opening_anchor=prev_month_statement["opening_balance"],
    )
    if avg_invested_month > 0:
        cash_weight = avg_non_invested_month / (avg_non_invested_month + avg_invested_month)
        monthly_yield_rate = month_statement["interest_income"] / avg_invested_month
        result["Cash drag brut"] = cash_weight * monthly_yield_rate
        # PeerBerry's account-summary API has no gross/net/withholding-tax
        # breakdown (see amounts dict below in run()) - net interest
        # equals gross here, so "Cash drag net" is identical to "Cash drag
        # brut", not a placeholder.
        result["Cash drag net"] = result["Cash drag brut"]
        log.info(
            "Computed Cash drag as of %s (backfilled month): brut=net=%.2f%% (avg non-invested balance %.2f EUR, cash weight %.2f%%, monthly yield %.2f%%).",
            end_date, result["Cash drag brut"] * 100, avg_non_invested_month, cash_weight * 100, monthly_yield_rate * 100,
        )

        # Monthly gross-yield waterfall ("Rendements % brut" block) for
        # this BACKFILLED month - was missing entirely until 2026-09-16
        # (only the live/current-month path in run() ever populated
        # "Rendements % brut"/"Intérêts brut %"/"Cash drag brut %"/"Bonus
        # brut %"/"Frais brut %"/"Taxes brut %", so every backfilled month
        # left those six Sheet columns empty). Mirrors the live path's
        # steps exactly (see run() below), just scoped to
        # [month_start_date, end_date] instead of
        # [today_date.replace(day=1), today_date]. PeerBerry has no
        # withholding-tax data at all (Taxes brut % hardcoded 0.0, same
        # reasoning as "XIRR Taxes" below); INVESTMENT_SALE_FEE amounts
        # are already negative-signed (a real cost), so summed directly
        # (not negated) here.
        month_referral_bonus_backfill = sum(
            _entry_amount(e) for e in all_entries
            if e.get("details") == "REFERRAL_FEE" and (_entry_date(e) or date.max) >= month_start_date and (_entry_date(e) or date.min) <= end_date
        )
        month_sale_fees_backfill = sum(
            _entry_amount(e) for e in all_entries
            if e.get("details") == "INVESTMENT_SALE_FEE" and (_entry_date(e) or date.max) >= month_start_date and (_entry_date(e) or date.min) <= end_date
        )
        avg_total_balance_month = avg_invested_month + avg_non_invested_month
        missed_earnings_month = result["Cash drag brut"] * avg_total_balance_month
        monthly_yield_steps = [
            ("Intérêts brut %", month_statement["interest_income"] + missed_earnings_month),
            ("Cash drag brut %", -missed_earnings_month),
            ("Bonus brut %", month_referral_bonus_backfill),
            ("Frais brut %", month_sale_fees_backfill),
            ("Taxes brut %", 0.0),
        ]
        monthly_yield_shares = compute_monthly_yield_shares(
            avg_total_balance_month, monthly_yield_steps, log=log, log_context=f"PeerBerry as of {end_date}",
        )
        result["Rendements % brut"] = sum(v for v in monthly_yield_shares.values() if v is not None)
        result.update({k: v for k, v in monthly_yield_shares.items() if v is not None})
        log.info(
            "Monthly gross-yield waterfall shares as of %s (backfilled month): Rendements %% brut=%.2f%% %r",
            end_date, result["Rendements % brut"] * 100, {k: round(v * 100, 4) for k, v in monthly_yield_shares.items() if v is not None},
        )

    deposit_dates = [
        d for d in (_entry_date(e) for e in all_entries if e.get("details") == "DEPOSIT")
        if d is not None and d <= end_date
    ]
    if not deposit_dates:
        if lifetime_referral_bonus:
            xirr_without_bonus = compute_xirr(base_cashflows + [(end_date, total_value_as_of - lifetime_referral_bonus)])
            if xirr_without_bonus is not None:
                result["XIRR Bonus"] = xirr_value - xirr_without_bonus
        else:
            result["XIRR Bonus"] = 0.0
        return result
    since_inception_date = min(deposit_dates)
    since_inception_str = since_inception_date.strftime("%Y-%m-%d")
    lifetime_statement = fetch_statement_summary(session, since_inception_str, end_date_str)

    avg_idle_cash_lifetime = compute_average_idle_cash(all_entries, lifetime_statement["opening_balance"], since_inception_str, end_date_str)
    # Time-weighted like the idle cash: end-of-period balance understates the yield on a fast-growing account.
    avg_invested_lifetime = compute_average_balances(all_entries, since_inception_date, end_date)[0]
    if avg_invested_lifetime is None or avg_invested_lifetime <= 0:
        avg_invested_lifetime = outstanding_as_of
    cash_weight_lifetime = avg_idle_cash_lifetime / (avg_idle_cash_lifetime + avg_invested_lifetime)
    lifetime_yield_rate = lifetime_statement["interest_income"] / avg_invested_lifetime
    cash_drag_lifetime_total = cash_weight_lifetime * lifetime_yield_rate
    missed_earnings = cash_drag_lifetime_total * (avg_idle_cash_lifetime + avg_invested_lifetime)

    lifetime_sale_fees = sum(
        _entry_amount(e) for e in all_entries
        if e.get("details") == "INVESTMENT_SALE_FEE" and (_entry_date(e) or date.max) <= end_date
    )
    lifetime_gross_interest = lifetime_statement["interest_income"]

    # Waterfall decomposition (switched from Shapley 2026-09-09, see
    # shared/xirr_waterfall.py's module docstring for why) - walks a true
    # 0%-return baseline up to total_value_as_of in the fixed order
    # Intérêts -> Cash drag -> Bonus -> Frais, using GROSS interest (not
    # net) at the Intérêts step and subtracting missed_earnings right
    # after - each euro counted exactly once, so the shares sum EXACTLY
    # to XIRR real (checked at runtime via a warning log). PeerBerry's
    # INVESTMENT_SALE_FEE is a genuine, real platform FEE (never
    # confirmed to have occurred live, but the concept is a fee, not a
    # tax) - mapped to "XIRR Frais", NOT "XIRR Taxes" (which is hardcoded
    # 0.0 instead - PeerBerry has no withholding-tax data at all).
    # lifetime_sale_fees is already negative-signed (a real cost), so it
    # is added directly (not negated) here.
    steps = [
        ("XIRR Intérêts", lifetime_gross_interest + missed_earnings),
        ("XIRR Cash drag", -missed_earnings),
        ("XIRR Bonus", lifetime_referral_bonus),
        ("XIRR Frais", lifetime_sale_fees),
    ]
    waterfall_shares = compute_waterfall_xirr_shares(
        base_cashflows, end_date, total_value_as_of, steps,
        log=log, log_context=f"PeerBerry as of {end_date}",
    )
    for name, value in waterfall_shares.items():
        if value is not None:
            result[name] = value
    result["XIRR Taxes"] = 0.0
    log.info(
        "XIRR Waterfall shares as of %s (since-inception, missed earnings ~%.2f EUR, lifetime sale fees %.2f EUR): %r",
        end_date, missed_earnings, lifetime_sale_fees, {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
    )

    return result


def run() -> None:
    if not PEERBERRY_EMAIL or not PEERBERRY_PASSWORD:
        log.error("PEERBERRY_EMAIL and PEERBERRY_PASSWORD environment variables are required.")
        sys.exit(1)

    # XIRR (like "total" elsewhere in this repo) is a LIVE-only snapshot
    # metric (needs TODAY's real total account value as its final
    # cashflow) - only ever computed/written for the real current month,
    # same convention as Afranga/Swaper/Lendermarket.
    current_month = is_current_month()
    today_date = get_report_now(REPORT_TIMEZONE).date()
    # A backfill simulating the month's last day for the still-running month must compute "as of" the real day.
    if current_month:
        today_date = min(today_date, datetime.now(REPORT_TIMEZONE).date())
    # BUGFIX 2026-08-21: is_current_month() only compares the MONTH, not the
    # exact day - a backfill run (scripts/run_diversification_for_month_
    # range.sh) that simulates "now" as some other day within the current
    # real calendar month (e.g. the month's last day, in the future
    # relative to the real wall-clock day) would still satisfy
    # current_month=True. The transactions/XIRR block below must only run
    # against the REAL wall-clock day - get_cached_transactions() persists
    # today_date as last_fetched_date, and a simulated/future date there
    # poisons the cache for the next real run (inverted date range ->
    # transactions API 422). See module docstring for the full incident.
    is_real_today = today_date == datetime.now(REPORT_TIMEZONE).date()

    log.info("Starting PeerBerry diversification run (pure HTTP, no browser).")

    session = requests.Session()

    def _login_fn():
        # BUGFIX 2026-09-13: this must actually perform the login (for its
        # side effect of setting session.headers["Authorization"] to the
        # freshly returned access_token) rather than just returning
        # (None, {}) - a lambda that skips calling login(session) entirely
        # leaves the session unauthenticated, so the retried
        # fetch_originator_distribution() call below still 401s (see the
        # 2026-09-13 11:00 CI run for the resulting traceback).
        #
        # login()'s own return value (the access_token string) must NOT be
        # passed back as get_or_refresh_session's "result" either (that was
        # the ORIGINAL bug, fixed in commit b193421): login() doesn't return
        # the originator distribution, so treating its return value as the
        # already-computed result makes get_or_refresh_session skip the
        # fetch_fn() call that actually retrieves it - normalize_originators()
        # then ends up iterating over the individual characters of the JWT
        # string instead of a list of originator dicts.
        #
        # So: call login(session) for its side effect, discard its return
        # value, and return None so get_or_refresh_session goes on to call
        # fetch_fn(extra) with the now-authenticated session.
        login(session)
        return None, {}

    try:
        payload, _ = get_or_refresh_session(
            session, SESSION_STATE_FILE,
            fetch_fn=lambda extra: fetch_originator_distribution(session),
            login_fn=_login_fn,
            platform_name="PeerBerry",
        )
    except Exception:
        log.exception("Failed to log in or fetch the loan originator distribution.")
        sys.exit(1)

    try:
        statement_totals = retry_call(lambda: fetch_current_month_statement_totals(session), "this month's statement totals")
    except Exception:
        log.exception("Failed to fetch this month's Interest income - aborting rather than writing 0 to the Sheet.")
        sys.exit(1)
    interest_income = statement_totals["interest_income"]

    originators = normalize_originators(payload)
    log.info("Fetched distribution for %d loan originator(s).", len(originators))
    for o in originators:
        log.info("  %s (%s, %s): %.2f EUR (%.2f%%)", o["originator"], o["company"], o["iso2"], o["amount"], o["part"])

    log.info("This month's Interest income: %.2f EUR", interest_income)

    total_invested = sum(o["amount"] for o in originators)

    # Needed both for "non investi" (unchanged, existing feature) AND as
    # part of XIRR's final "as if withdrawn today" total account value
    # below - fetched once here, ahead of both uses.
    try:
        available_money = fetch_available_money(session)
    except Exception:
        log.exception("Failed to fetch PeerBerry's available-for-investment balance - 'non investi' and XIRR will not be updated.")
        available_money = None

    # Since-inception XIRR (money-weighted return) + this month's Cash drag
    # + the XIRR Bonus/Cash drag/Taxes-Frais/Intérêts pie-chart shares - see
    # module docstring for the real per-transaction ledger this is built
    # from (unlike Lendermarket, which has no such ledger and must
    # approximate monthly).
    all_entries = None
    if current_month and is_real_today:
        try:
            log.info("Fetching the since-inception transaction history (cached where possible)...")
            all_entries = get_cached_transactions(session, today_date.strftime("%Y-%m-%d"))
        except Exception:
            log.exception("Failed to fetch the transaction history - XIRR will not be updated.")
            all_entries = None
    elif not current_month:
        # Backfilled (past) month: never fetch/persist here (see module
        # docstring's 2026-08-21 BUGFIX - only a REAL wall-clock "today" run
        # is allowed to extend/persist XIRR_CASHFLOWS_STATE_FILE) - read
        # whatever's already cached from a previous real run instead
        # (read-only, no save_state), and let compute_xirr_block_as_of()
        # filter it down to this month's own end_date.
        try:
            all_entries = load_state(XIRR_CASHFLOWS_STATE_FILE, XIRR_CASHFLOWS_STATE_DEFAULT).get("all_entries") or None
        except Exception:
            log.exception("Failed to load the cached transaction history - XIRR will not be updated for this backfilled month.")
            all_entries = None
        # A stale cache (last real run older than the backfilled month's
        # end) silently drops every transaction in between and corrupts the
        # reconstructed wallet/outstanding (live audit 2026-10: cache stopped
        # at 2026-08-14, backfilled 08/2026 XIRR came out at -54.88%).
        # Refreshing up to the REAL wall-clock day is safe for the cache
        # (never a simulated/future date, see 2026-08-21 BUGFIX) - skipped
        # when the cache already covers the backfilled month's end.
        real_today = datetime.now(REPORT_TIMEZONE).date()
        cache_last_fetched = None
        try:
            raw_last_fetched = load_state(XIRR_CASHFLOWS_STATE_FILE, XIRR_CASHFLOWS_STATE_DEFAULT).get("last_fetched_date")
            cache_last_fetched = datetime.strptime(raw_last_fetched, "%Y-%m-%d").date() if raw_last_fetched else None
        except Exception:
            cache_last_fetched = None
        # Empty/missing cache (fresh CI runner) must be populated too, not just a stale one.
        if (cache_last_fetched is None or cache_last_fetched < today_date) and real_today >= today_date:
            try:
                log.info("Cached transactions only go up to %s - refreshing up to the real day %s before the backfill.", cache_last_fetched, real_today)
                all_entries = get_cached_transactions(session, real_today.strftime("%Y-%m-%d"))
            except Exception:
                log.exception("Failed to refresh the stale transaction cache - using the cached rows as-is (backfilled XIRR may be wrong).")

    xirr_value = None
    signed_cashflows = None
    total_account_value = None
    bonus_xirr_contribution = None
    monthly_referral_bonus = 0.0
    lifetime_referral_bonus = 0.0
    since_inception_date = None
    # Declared here (not just inside the current-month "Cash drag" section
    # further below) so the backfill branch right below can also populate
    # them via compute_xirr_block_as_of().
    cash_drag_brut_value = None
    cash_drag_net_value = None
    cash_drag_xirr_contribution = None
    taxes_xirr_contribution = None
    frais_xirr_contribution = None
    interest_xirr_contribution = None
    rendement_brut_value = None
    monthly_yield_shares: dict = {}
    monthly_sale_fees = 0.0
    if current_month and all_entries and available_money is not None:
        total_account_value = total_invested + available_money
        signed_cashflows = []
        deposit_dates = []
        for entry in all_entries:
            entry_date = _entry_date(entry)
            details = entry.get("details")
            if entry_date is None or details not in ("DEPOSIT", "WITHDRAWAL"):
                continue
            # `amount` is already signed for its cash-balance impact
            # (DEPOSIT positive, WITHDRAWAL negative) - negate it for XIRR's
            # own convention (money going INTO the platform is a negative
            # cashflow, money coming back OUT is positive) - see module
            # docstring.
            signed_cashflows.append((entry_date, -_entry_amount(entry)))
            if details == "DEPOSIT":
                deposit_dates.append(entry_date)

        since_inception_date = min(deposit_dates) if deposit_dates else None
        monthly_referral_bonus = sum(
            _entry_amount(e) for e in all_entries
            if e.get("details") == "REFERRAL_FEE" and (_entry_date(e) or date(1970, 1, 1)) >= today_date.replace(day=1)
        )
        lifetime_referral_bonus = sum(_entry_amount(e) for e in all_entries if e.get("details") == "REFERRAL_FEE")
        monthly_sale_fees = sum(
            _entry_amount(e) for e in all_entries
            if e.get("details") == "INVESTMENT_SALE_FEE" and (_entry_date(e) or date(1970, 1, 1)) >= today_date.replace(day=1)
        )

        signed_cashflows.append((today_date, total_account_value))

        xirr_value = compute_xirr(signed_cashflows)
        if xirr_value is None:
            log.warning("Could not compute XIRR from %d cashflow(s) - XIRR row will not be updated.", len(signed_cashflows) - 1)
        else:
            log.info(
                "Computed since-inception XIRR: %.2f%% (%d deposit/withdrawal cashflow(s), current total value %.2f EUR).",
                xirr_value * 100, len(signed_cashflows) - 1, total_account_value,
            )
            # bonus_xirr_contribution computed jointly with Cash
            # drag/Frais/Intérêts further below (Shapley game, added
            # 2026-09-09) once missed_earnings is known.
    elif not current_month and all_entries:
        # Backfilled (past) month: there's no LIVE total account value for
        # that date, so reconstruct it instead of skipping the whole XIRR
        # block entirely - see compute_xirr_block_as_of()'s docstring for
        # the full methodology (mirrors afranga_diversification.py's own
        # backfill branch).
        try:
            xirr_block = compute_xirr_block_as_of(session, all_entries, today_date)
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
    # computed whenever all_entries is available, independent of
    # current_month, so this also works for a REPORT_DATE-backfilled past
    # month. Uses the REAL number of days in the period, never a
    # hardcoded 30. Moved ahead of Cash drag below (2026-09-11) so Cash
    # drag can be computed FROM these same two averages.
    avg_invested_balance = None
    avg_non_invested_balance = None
    if all_entries is not None:
        month_start_date = today_date.replace(day=1)
        avg_invested_balance, avg_non_invested_balance = compute_average_balances(
            all_entries, month_start_date, today_date,
            invested_closing_anchor=total_invested if current_month else None,
            non_invested_opening_anchor=statement_totals.get("opening_balance"),
        )
        log.info(
            "Solde moyen pondéré - investi: %.2f EUR, non investi: %.2f EUR (%s to %s).",
            avg_invested_balance, avg_non_invested_balance, month_start_date, today_date,
        )

    # cash_weight/monthly_yield_rate use period AVERAGES rather than the
    # live total_invested snapshot (fixed 2026-09-11). The lifetime share
    # below still uses total_invested (no lifetime-average equivalent
    # exists).
    # Cash drag/Rendements % brut's DENOMINATOR uses the PREVIOUS calendar
    # month's average balances, not this month's - added 2026-09-15. See
    # the matching comment in compute_xirr_block_as_of() above for why
    # (PeerBerry's one-month interest-crediting lag). Deliberately a
    # SEPARATE pair of averages from avg_invested_balance/
    # avg_non_invested_balance above (which stays THIS month - it feeds the
    # standalone "solde moyen pondéré" Sheet rows, unrelated to this fix).
    # No invested_closing_anchor: the live invested total is only a valid
    # anchor for TODAY, not for the end of the previous month.
    avg_invested_prev_month = None
    avg_non_invested_prev_month = None
    if all_entries is not None:
        prev_month_end_date = month_start_date - timedelta(days=1)
        prev_month_start_date = prev_month_end_date.replace(day=1)
        prev_month_statement = fetch_statement_summary(
            session, prev_month_start_date.strftime("%Y-%m-%d"), prev_month_end_date.strftime("%Y-%m-%d"),
        )
        avg_invested_prev_month, avg_non_invested_prev_month = compute_average_balances(
            all_entries, prev_month_start_date, prev_month_end_date,
            non_invested_opening_anchor=prev_month_statement["opening_balance"],
        )
        log.info(
            "Solde moyen pondéré (mois N-1, dénominateur du rendement) - investi: %.2f EUR, non investi: %.2f EUR (%s to %s).",
            avg_invested_prev_month, avg_non_invested_prev_month, prev_month_start_date, prev_month_end_date,
        )

    if current_month and avg_invested_prev_month is not None and avg_invested_prev_month > 0 and all_entries is not None:
        today_str = today_date.strftime("%Y-%m-%d")
        cash_weight = avg_non_invested_prev_month / (avg_non_invested_prev_month + avg_invested_prev_month)
        monthly_yield_rate = interest_income / avg_invested_prev_month
        cash_drag_brut_value = cash_weight * monthly_yield_rate
        # PeerBerry has no gross/net/withholding-tax breakdown (see
        # amounts dict below) - net interest equals gross here, so "Cash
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
        # this is a plain division (no IRR-solving needed). PeerBerry has
        # no withholding-tax data at all (Taxes brut % hardcoded 0.0,
        # same reasoning as "XIRR Taxes" below); monthly_sale_fees is
        # already negative-signed (a real cost, see INVESTMENT_SALE_FEE
        # above), so it is added directly (not negated) here.
        avg_total_balance_month = avg_invested_prev_month + avg_non_invested_prev_month
        missed_earnings_month = cash_drag_brut_value * avg_total_balance_month
        monthly_yield_steps = [
            ("Intérêts brut %", interest_income + missed_earnings_month),
            ("Cash drag brut %", -missed_earnings_month),
            ("Bonus brut %", monthly_referral_bonus),
            ("Frais brut %", monthly_sale_fees),
            ("Taxes brut %", 0.0),
        ]
        monthly_yield_shares = compute_monthly_yield_shares(
            avg_total_balance_month, monthly_yield_steps, log=log, log_context="PeerBerry",
        )
        rendement_brut_value = sum(v for v in monthly_yield_shares.values() if v is not None)
        log.info(
            "Monthly gross-yield waterfall shares: Rendements %% brut=%.2f%% %r",
            rendement_brut_value * 100, {k: round(v * 100, 4) for k, v in monthly_yield_shares.items() if v is not None},
        )

        if xirr_value is not None and signed_cashflows is not None and since_inception_date is not None and total_invested > 0:
            try:
                lifetime_statement = fetch_statement_summary(session, since_inception_date.strftime("%Y-%m-%d"), today_str)
            except Exception:
                log.exception("Failed to fetch since-inception statement totals - Cash drag/Taxes-Frais/Intérêts XIRR shares will not be updated.")
                lifetime_statement = None

            if lifetime_statement is not None:
                avg_idle_cash_lifetime = compute_average_idle_cash(
                    all_entries, lifetime_statement["opening_balance"], since_inception_date.strftime("%Y-%m-%d"), today_str,
                )
                # Time-weighted like the idle cash: end-of-period balance understates the yield on a fast-growing account.
                avg_invested_lifetime = compute_average_balances(all_entries, since_inception_date, today_date)[0]
                if avg_invested_lifetime is None or avg_invested_lifetime <= 0:
                    avg_invested_lifetime = total_invested
                cash_weight_lifetime = avg_idle_cash_lifetime / (avg_idle_cash_lifetime + avg_invested_lifetime)
                lifetime_yield_rate = lifetime_statement["interest_income"] / avg_invested_lifetime
                cash_drag_lifetime_total = cash_weight_lifetime * lifetime_yield_rate
                missed_earnings = cash_drag_lifetime_total * (avg_idle_cash_lifetime + avg_invested_lifetime)

                lifetime_sale_fees = sum(_entry_amount(e) for e in all_entries if e.get("details") == "INVESTMENT_SALE_FEE")
                lifetime_gross_interest = lifetime_statement["interest_income"]

                # Waterfall decomposition (switched from Shapley
                # 2026-09-09, see shared/xirr_waterfall.py's module
                # docstring for why) - walks a true 0%-return baseline up
                # to total_account_value in the fixed order Intérêts ->
                # Cash drag -> Bonus -> Frais, using GROSS interest (not
                # net) at the Intérêts step and subtracting
                # missed_earnings right after - each euro counted exactly
                # once, so the shares sum EXACTLY to XIRR real (checked
                # at runtime via a warning log). PeerBerry's
                # INVESTMENT_SALE_FEE is a genuine, real platform FEE
                # (never confirmed to have occurred live, but the concept
                # is a fee, not a tax) - mapped to "XIRR Frais", NOT "XIRR
                # Taxes" (which is hardcoded 0.0 instead - PeerBerry has
                # no withholding-tax data at all). lifetime_sale_fees is
                # already negative-signed (a real cost), so it is added
                # directly (not negated) here.
                steps = [
                    ("XIRR Intérêts", lifetime_gross_interest + missed_earnings),
                    ("XIRR Cash drag", -missed_earnings),
                    ("XIRR Bonus", lifetime_referral_bonus),
                    ("XIRR Frais", lifetime_sale_fees),
                ]
                waterfall_shares = compute_waterfall_xirr_shares(
                    signed_cashflows[:-1], today_date, total_account_value, steps,
                    log=log, log_context="PeerBerry",
                )
                bonus_xirr_contribution = waterfall_shares.get("XIRR Bonus")
                cash_drag_xirr_contribution = waterfall_shares.get("XIRR Cash drag")
                frais_xirr_contribution = waterfall_shares.get("XIRR Frais")
                taxes_xirr_contribution = 0.0
                interest_xirr_contribution = waterfall_shares.get("XIRR Intérêts")
                log.info(
                    "XIRR Waterfall shares (since-inception, avg idle cash %.2f EUR, missed earnings ~%.2f EUR, lifetime sale fees %.2f EUR): %r",
                    avg_idle_cash_lifetime, missed_earnings, lifetime_sale_fees, {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
                )

    # PeerBerry's account-summary API has no gross/net/withholding-tax
    # breakdown (unlike Afranga/Bienpreter) - interest_income is mapped to
    # both gross_interest_received/net_interest_received since it's the
    # only real figure on hand, withholding_tax defaults to 0.0. Same
    # standardized dict shape as every other *_diversification.py, plus the
    # platform-specific interest_income field kept alongside it.
    # bonus_cashback_contest is now genuinely fetched (this month's
    # REFERRAL_FEE rows from the transactions ledger) instead of hardcoded
    # to 0.0 - see module docstring for why it's currently 0.00 on this
    # account (no REFERRAL_FEE row has ever occurred yet).
    # "total" ("en cours" in the Crowdlending table) is invested + uninvested
    # (available_money), per explicit user request 2026-08-14 - unlike most
    # other platforms here, whose "total" is invested-only (uninvested cash
    # is tracked separately via fill_geographic_repartition_uninvested_amount).
    # Falls back to invested-only if available_money couldn't be fetched.
    amounts = {
        "total": total_invested + available_money if available_money is not None else total_invested,
        "gross_interest_received": interest_income,
        "net_interest_received": interest_income,
        "withholding_tax": 0.0,
        "bonus_cashback_contest": monthly_referral_bonus,
        "interest_income": interest_income,
    }

    # "total" comes from the live originator-distribution total plus the
    # live available-money balance, and the account-summary API's
    # opening/closingBalance is the uninvested CASH balance, not a
    # historical total invested figure (see module docstring for the
    # 2026-08-14 correction) - always skip_total for a backfilled month,
    # same convention as Lendermarket.
    fill_current_month_amounts(
        platform="PeerBerry",
        amounts=amounts,
        skip_total=not current_month,
    )

    # PeerBerry's REFERRAL_FEE (referral reward) is written directly to
    # the "Bonus" row (no more prime/cashback/concours sub-rows).
    # "XIRR"/"Cash drag" and the XIRR
    # Bonus/Cash drag/Taxes-Frais/Intérêts pie-chart shares (rows already
    # added by the user, mirroring Afranga/Swaper/Lendermarket's own
    # blocks) sit further below - only included when actually computed.
    # The search below the platform's row is bounded dynamically (stops at
    # the next platform's own row), no more hardcoded `max_rows` to bump
    # whenever a row is inserted. IMPORTANT: a "XIRR
    # Intérêts" row must exist in the PeerBerry block on the sheet itself
    # (right after "XIRR Taxes/Frais") for this new value to actually land
    # somewhere - this script fills an existing row by label, it doesn't
    # insert new labelled rows into this block.
    bonus_breakdown = {"Bonus": monthly_referral_bonus}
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
        platform="PeerBerry",
        breakdown=bonus_breakdown,
    )

    unknown_countries = []
    for o in originators:
        iso2 = (o.get("iso2") or "").upper()
        if iso2 and iso2 not in ISO2_TO_FRENCH_COUNTRY:
            log.warning("Code pays Peerberry inconnu '%s' (%s) : à ajouter à ISO2_TO_FRENCH_COUNTRY.", iso2, o["originator"])
            unknown_countries.append(f"Code pays Peerberry inconnu '{iso2}' ({o['originator']}) : montant non reporté par pays, à ajouter à ISO2_TO_FRENCH_COUNTRY.")

    loan_originators = [
        {
            "name": o["originator"],
            "amount": o["amount"],
            "country": ISO2_TO_FRENCH_COUNTRY.get((o.get("iso2") or "").upper()),
        }
        for o in originators
    ]

    if current_month:
        if unknown_countries:
            try:
                from shared.notifier import send_geo_issues_email
                send_geo_issues_email(unknown_countries, "Peerberry")
            except Exception:
                log.exception("Failed to send the unknown-country email.")
        fill_geographic_repartition_amounts(loan_originators, platform="Peerberry")

        if available_money is not None:
            fill_geographic_repartition_uninvested_amount("Peerberry", available_money)

        # Own try/except: the "durée" tab is a secondary view, its failure
        # must not fail the whole run.
        try:
            rates = RateWeights()
            investments = fetch_current_investments(session)
            base_terms = fetch_loan_base_terms(session, investments)
            fill_remaining_duration_amounts(
                "Peerberry",
                aggregate_remaining_durations(investments, today_date, rates, base_terms),
                rates=rates,
                bought_back=bought_back_amounts(session, all_entries, investments, today_date),
            )
        except Exception:
            log.exception("Failed to update the 'durée' sheet for Peerberry.")
        else:
            # Only when the durations were fetched: an empty `rates` (e.g. API 401)
            # would make fill_rate_amounts wipe the base-term rows of "taux".
            try:
                fill_rate_amounts("Peerberry", rates)
            except Exception:
                log.exception("Failed to update the 'taux' sheet for Peerberry.")


if __name__ == "__main__":
    run()