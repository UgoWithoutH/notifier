"""Lendermarket portfolio diversification (by loan originator) fetcher.

Logs into Lendermarket (reusing lendermarket_invest_bot.login(): email/password
in a real Chrome, then TOTP 2FA - not duplicated here) and
fetches every active investment via the site's own "Mes investissements"
API, then groups them by loan originator ("fournisseur de crédit") and sums
the remaining principal ("capital restant") per originator. No email is
sent - the amounts are just logged and handed to fill_current_month_amounts()
(see google_sheet.py) so they can be filled into a Google Sheet, mirroring
peerberry_diversification.py.

API verified against the real account on 2026-07-09 (and re-verified via
pure HTTP on 2026-07-18):
`GET https://api.lendermarket.com/claims/v1/investor/getInvestorInvestments?activeInvestments=1&currency=EUR&page=N`
-> `{"data": [...], "meta": {"current_page", "last_page", ...}}`, one entry
per active investment:
`{"remainingPrincipal": "42.42", "lender": {"displayName": "Creditstar Sweden", ...}, "loan": {"lender": {...}, ...}, ...}`
(the top-level `lender` and `loan.lender` are the same originator, kept as a
fallback). Paginates via `meta.last_page` defensively. Requires the same
`x-xsrf-token` + `X-INVESTOR-ID` headers as every other authenticated
Lendermarket call (see lendermarket_invest_bot.py's module docstring for the
full auth flow).

Also fetches this calendar month's "Intérêts reçus" + "Intérêts de retard
reçus" (summed into one "interest received" figure, per explicit user
instructions) and "Primes promotionnelles et bonus" from the Account
Statement summary API - see fetch_current_month_statement_totals() below,
same idea as loanch_diversification.fetch_current_month_statement_totals()
/ swaper_diversification.fetch_current_month_interest_received() /
afranga_diversification.fetch_current_month_statement_totals() /
bienpreter_diversification.fetch_current_month_interest_totals(). Unlike
Bienpreter, Lendermarket has a clean, ready-made JSON summary endpoint for
this - no gross/net/tax reconstruction needed here.

Also computes a since-inception XIRR (money-weighted return) plus this
month's Cash drag and the XIRR Bonus / XIRR Cash drag / XIRR Taxes/Frais
pie-chart shares, mirroring afranga_diversification.py/
swaper_diversification.py's own XIRR block (see those modules' docstrings
for the full methodology) - with ONE real difference, confirmed live
2026-08-14: getInvestorAccountStatementSummary (the ONLY statement-history
endpoint Lendermarket exposes - verified live by probing a dozen
plausible per-transaction/"ledger"/"payments" endpoint names, all 404,
and by grepping the /fr/statement SPA's own loaded JS bundles for any
`/ledger|claims|payments|wallet/v*/...` path literal, none found) only
ever returns AGGREGATE totals for an arbitrary [startDate, endDate] range
(openingBalance/closingBalance/investorDepositsAmount/
investorWithdrawalsAmount/investorReceivedInterestsAmount/
investorReceivedDelayedInterestsAmount/investorBonusesAmount/
investorFeeAmount/...) - there is NO per-transaction dated ledger like
Afranga's "Details" table or Swaper's account-entries API. So instead of
real per-transaction dates, this queries the summary endpoint ONCE PER
CALENDAR MONTH since account inception (cached incrementally, see
get_cached_monthly_summaries()/lendermarket_xirr_cashflows_state.json
below) and:
  - builds ONE XIRR cashflow per month with a nonzero net
    deposit/withdrawal, dated on the 15th of that month (a deliberate
    mid-month approximation - the best available without real per-day
    dates - capped to the month's own queried end date so a still-open
    current month never gets a "future" cashflow date);
  - reconstructs "Cash drag" using each month's own (opening+closing)/2
    balance, day-weighted by how many days that month's query actually
    covered - a MONTHLY-granularity idle-cash average, not the day-by-day
    reconstruction Afranga/Swaper's Cash drag uses (their platforms expose
    a real per-transaction ledger, Lendermarket doesn't) - documented here
    as a known, deliberate approximation, not a bug;
  - sums each month's own real `investorBonusesAmount`/`investorFeeAmount`
    for the lifetime Bonus/Taxes-Frais XIRR counterfactual shares (same
    add-back-and-recompute-XIRR technique as Afranga) - `investorFeeAmount`
    is a REAL field (confirmed 0.00 on the live test account so far, same
    "genuinely zero, not a placeholder" convention as every other verified-
    but-currently-zero figure elsewhere in this repo).
The account's inception month is found via a short yearly-then-monthly
scan (see _find_first_active_year()) rather than assuming a fixed start
date, since Lendermarket accounts are typically much younger than e.g.
Swaper's - looping monthly from an arbitrarily old fixed date would waste
many empty-month API calls on the very first run.

Added 2026-08-18: XIRR Intérêts, the counterfactual XIRR share
attributable to real net interest received (mirrors
bienpreter_diversification.py's/afranga_diversification.py's/
iuvo_diversification.py's own XIRR Intérêts blocks). Lendermarket has no
separate gross/withholding-tax split on interest either (same convention
as `net_interest_received == gross_interest_received` used for `amounts`
above) - fees ("investorFeeAmount") are already isolated on their own as
"XIRR Taxes/Frais", so "lifetime net interest" here is simply the sum of
each cached month's own `interest_received` (Intérêts reçus + Intérêts de
retard reçus), with no further adjustment. This exists because "Intérêts"
was previously only ever a RESIDUAL on the spreadsheet/dashboard side
(XIRR - XIRR Bonus - XIRR Cash drag - XIRR Taxes/Frais), which can
legitimately go negative when the bonus's counterfactual XIRR share is
disproportionately large relative to the account's real underlying
(non-bonus) performance - that's not a bug, it's the correct signal that
the account's return is propped up almost entirely by the bonus. XIRR
Intérêts instead gives a genuine, independently-measured figure (same
category of computation as Bonus/Taxes, not a derived leftover), so the
two can be compared/sanity-checked against each other on the sheet/
dashboard side.

Added 2026-09-09: switched the XIRR Bonus/Cash drag/Frais/Intérêts shares
from isolated counterfactuals (cancel ONE factor, XIRR_real - XIRR_without
that factor) to a proper Shapley-value decomposition (see
shared/xirr_shapley.py's module docstring) - the old method left an
unexplained gap between XIRR and the sum of its "explaining" shares
because XIRR is non-linear in its cashflows (interaction effects between
factors were silently dropped). Shapley shares are additive by
construction: XIRR Bonus + XIRR Cash drag + XIRR Taxes + XIRR Frais + XIRR
Intérêts now sums back to XIRR real - XIRR with every factor neutralized
(checked at runtime, warns if off by more than 0.0001). Also split the old
single "XIRR Taxes/Frais" share: "investorFeeAmount" is a genuine, real
platform FEE (see above), NOT a withholding tax, so it's mapped to "XIRR
Frais" now - Lendermarket has no withholding-tax data source at all, so
"XIRR Taxes" is hardcoded to 0.0 instead.

UPDATE 2026-09-07 (implemented after all - backward reconstruction,
supersedes the "NOT IMPLEMENTED" finding below): forward-reconstructing
`total_invested` (a past active loan's remaining principal) is still
impossible for the reason below, but total_account_value at a past
`today_date` can instead be derived BACKWARD from TODAY's known live total
(`total_invested + available_balance`, always fetched live): every cached
month's own `deposits`/`withdrawals`/`interest_received`/`bonuses`/`fees`
already capture every real external cashflow/earning that occurred - so
subtracting the sum of those fields for every month AFTER `today_date`'s
own month from today's live total gives that month's real
total_account_value, with no need to ever know a past loan's principal at
all. `total_invested` at that date then falls out as a remainder (that
total minus the month's own real `closingBalance` wallet figure, already
cached). This is what now lets XIRR/Cash drag/the pie-chart shares be
computed for a backfilled month too (previously current-month-only) - see
run()'s `real_today`/`monthly_summaries_as_of` split. "total" itself (the
Crowdlending section's raw figures) still isn't written for a backfilled
month (still skip_total, unchanged).

ORIGINAL 2026-09-07 finding (still true, explains why FORWARD
reconstruction specifically doesn't work): `total_invested` is
`sum(l["remaining_principal"] for l in lenders)`, itself built from a LIVE
fetch of the account's currently-active loans (no date param exists for
that endpoint) - there is no way to know what the remaining principal on
each active loan actually WAS on some past date without a genuine
per-transaction dated ledger (which, per the whole paragraph above,
Lendermarket simply doesn't expose).

Required env vars:
    LENDERMARKET_EMAIL, LENDERMARKET_PASSWORD  -> Lendermarket credentials
Optional:
    LENDERMARKET_TOTP_SECRET                   -> base32 secret used to set up
                                                   Google Authenticator, needed
                                                   if 2FA is enabled on the account
    GOOGLE_SHEET_ID, GOOGLE_CREDENTIALS         -> used to write this month's
                                                   totals to the Google Sheet
                                                   via fill_current_month_amounts()
                                                   (see google_sheet.py)
"""

import calendar
import html
import logging
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

from shared.duration_status_history import BUYBACK_WINDOW_DAYS
from shared.google_sheet import (
    fill_current_month_amounts,
    fill_current_month_bonus_breakdown,
    fill_geographic_repartition_amounts,
    fill_geographic_repartition_uninvested_amount,
    fill_remaining_duration_amounts,
    buyback_days_for,
    default_after_late_days,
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
from shared.report_date import get_report_now, is_current_month
from shared.retry import retry_call
from shared.session_cache import get_or_refresh_session
from shared.state import load_state, save_state
from shared.weighted_average import INVESTED_BALANCE_LABEL, NON_INVESTED_BALANCE_LABEL
from shared.monthly_yield_waterfall import compute_monthly_yield_shares
from shared.xirr import compute_xirr
from shared.xirr_waterfall import compute_waterfall_xirr_shares
from shared.daily_balances import DailyBalances, build_daily_balances, first_active_day, previous_month_range, refresh_daily_cache

load_dotenv()

from monitors.lendermarket_invest_bot import (
    login, save_lendermarket_session, LENDERMARKET_EMAIL, LENDERMARKET_PASSWORD, _xsrf_headers,
    fetch_account_balance, fetch_account_pending_payments,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("lendermarket_diversification")

INVESTMENTS_API_URL = "https://api.lendermarket.com/claims/v1/investor/getInvestorInvestments"
STATEMENT_SUMMARY_API_URL = "https://api.lendermarket.com/ledger/v1/investor/getInvestorAccountStatementSummary"
# Lendermarket is a French-facing platform (app.lendermarket.com/fr/...);
# "this month" below means the current calendar month up to TODAY (1st of
# the month through today, NOT the full month) - same semantics as the
# equivalent quick filters on Swaper/Afranga/Bienpreter, matched here by
# reproducing the exact date range the page's own "Mois en cours" filter
# sends. Pinned explicitly rather than relying on the executing machine's
# local clock (e.g. UTC on a CI runner).
REPORT_TIMEZONE = ZoneInfo("Europe/Paris")

# Cache of one aggregate summary per calendar month since account
# inception (see get_cached_monthly_summaries() below) - same incremental-
# fetch idea as afranga_diversification.py's XIRR_CASHFLOWS_STATE_FILE,
# just keyed by month instead of by individual dated row (Lendermarket has
# no per-transaction ledger - see module docstring).
SESSION_STATE_FILE = Path(__file__).parent / "lendermarket_diversification_session_state.json"
XIRR_CASHFLOWS_STATE_FILE = Path(__file__).parent / "lendermarket_xirr_cashflows_state.json"
XIRR_CASHFLOWS_STATE_DEFAULT = {"monthly_summaries": {}, "last_fetched_month": None}
# One statement query per calendar day (real deposit dates, true daily balances) - see shared/daily_balances.py.
DAILY_STATE_FILE = Path(__file__).parent / "lendermarket_daily_state.json"
# Conservative floor for the one-time yearly scan used to find the
# account's real inception year (see _find_first_active_year()) - well
# before Lendermarket existed, just a safety bound on the scan length.
XIRR_HISTORY_FALLBACK_START_YEAR = 2015
# Summary "...Amount" fields read by fetch_statement_summary(); any other
# non-zero one (e.g. investorMigrationAmount, 0.00 today) is reported.
_HANDLED_SUMMARY_KEYS = {
    "investorDepositsAmount", "investorInvestmentAmount", "investorReceivedPrincipalAmount",
    "investorReceivedInterestsAmount", "investorReceivedDelayedInterestsAmount",
    "investorWithdrawalsAmount", "investorBonusesAmount", "investorFeeAmount",
}


def fetch_investments(session: requests.Session, investor_id: str) -> list:
    """Fetch every active investment across all pages of the investments API
    (see module docstring for the verified response shape)."""
    investments = []
    page_number = 1
    while True:
        log.info("Requesting investments API page %d...", page_number)
        r = session.get(
            INVESTMENTS_API_URL,
            params={"activeInvestments": 1, "currency": "EUR", "page": page_number},
            headers=_xsrf_headers(session, investor_id),
            timeout=20,
        )
        log.info("Investments API page %d response: status=%s", page_number, r.status_code)
        if not r.ok:
            raise RuntimeError(f"Investments API returned status {r.status_code} on page {page_number}")

        body = r.json() or {}
        page_investments = body.get("data") or []
        investments.extend(page_investments)
        log.info("Page %d: %d investment(s) found (running total: %d).", page_number, len(page_investments), len(investments))

        meta = body.get("meta") or {}
        if page_number >= (meta.get("last_page") or 1):
            break
        page_number += 1

    return investments


def fetch_finished_investments(session: requests.Session, investor_id: str) -> list:
    """Every finished investment (same endpoint and shape as fetch_investments() with `activeInvestments=0`; verified live
    2026-11-20: `finishedAt` and `loan.finalPaymentDate` are set, `repaidPrincipal` is what the loan paid back)."""
    investments = []
    page_number = 1
    while True:
        r = session.get(
            INVESTMENTS_API_URL,
            params={"activeInvestments": 0, "currency": "EUR", "page": page_number},
            headers=_xsrf_headers(session, investor_id),
            timeout=20,
        )
        if not r.ok:
            raise RuntimeError(f"Finished investments API returned status {r.status_code} on page {page_number}")
        body = r.json() or {}
        investments.extend(body.get("data") or [])
        if page_number >= ((body.get("meta") or {}).get("last_page") or 1):
            return investments
        page_number += 1


def _lender_name(inv: dict) -> str:
    return (
        (inv.get("lender") or {}).get("displayName")
        or ((inv.get("loan") or {}).get("lender") or {}).get("displayName")
        or "Fournisseur inconnu"
    )


def bought_back_amounts(finished: list, today: date) -> dict:
    """{lender: principal bought back over the last BUYBACK_WINDOW_DAYS days up to `today`} from the finished
    investments: a loan closed (`finishedAt`) at least the lender's buyback delay ("durée" tab) after its final maturity
    was paid by the buyback guarantee (checked 2026-11-20 on 404 finished investments: 9 Dineo loans were closed 60-61 days
    after maturity, the others at most 29 days after, the open loans in buyback stay open until then), and being
    closed it is no longer among the active investments. Only lenders with a buyback delay are considered."""
    window_start = today - timedelta(days=BUYBACK_WINDOW_DAYS - 1)
    result = {}
    for inv in finished:
        loan = inv.get("loan") or {}
        try:
            closed = date.fromisoformat(inv["finishedAt"][:10])
            maturity = date.fromisoformat(loan["finalPaymentDate"][:10])
            amount = float(inv.get("repaidPrincipal") or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
        if not window_start <= closed <= today:
            continue
        lender = _lender_name(inv)
        buyback_days = buyback_days_for("Lendermarket", lender)
        if buyback_days and (closed - maturity).days >= buyback_days:
            result[lender] = result.get(lender, 0.0) + amount
    return result


LOAN_ORIGINATORS_PAGE_URL = "https://lendermarket.com/loan-originators"
# The page lists each originator twice with the flag before the name (first block) or after it (parent group
# block, "Creditstar Spain"...), both are read.
_FLAG_THEN_NAME_RE = re.compile(
    r'data-country-code="\w+" alt="([^"]+)"[^>]*/></div><div class="loc-td"><span[^>]*></span>'
    r'<div data-loc-bind="name" class="loc-company-name">([^<]+)</div>'
)
_NAME_THEN_FLAG_RE = re.compile(
    r'class="loc-(?:company|sub)-name">([^<]+)</div></div><div class="loc-td loc-nowrap">'
    r'<img data-country-code="\w+" alt="([^"]+)"'
)


def fetch_originator_countries() -> dict:
    """{country_name_key(originator): country (French name)} from Lendermarket's public "Loan originators" page (no
    login; verified live 2026-12-01, e.g. Dineo -> Spain, Creditstar Sweden -> Sweden). Best effort: {} on any error."""
    try:
        r = requests.get(LOAN_ORIGINATORS_PAGE_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
        r.raise_for_status()
        page = r.text
    except Exception:
        log.exception("Could not fetch Lendermarket's public originators page.")
        return {}
    pairs = [(name, country) for country, name in _FLAG_THEN_NAME_RE.findall(page)] + _NAME_THEN_FLAG_RE.findall(page)
    countries = {}
    for name, raw_country in pairs:
        country = french_country_name(html.unescape(raw_country).strip())
        if country:
            countries[country_name_key(html.unescape(name))] = country
        else:
            log.warning("Unknown Lendermarket country %r for %s.", raw_country, name)
    return countries


def aggregate_by_lender(investments: list) -> list:
    """Group investments by loan originator (fournisseur de crédit) and sum
    the remaining principal (capital restant) for each - one entry per
    lender, sorted by remaining amount descending."""
    totals = {}
    for inv in investments:
        lender_name = (
            (inv.get("lender") or {}).get("displayName")
            or ((inv.get("loan") or {}).get("lender") or {}).get("displayName")
            or "Fournisseur inconnu"
        )
        try:
            remaining = float(inv.get("remainingPrincipal"))
        except (TypeError, ValueError):
            remaining = 0.0
        totals[lender_name] = totals.get(lender_name, 0.0) + remaining

    lenders = [{"lender": lender, "remaining_principal": amount} for lender, amount in totals.items()]
    lenders.sort(key=lambda l: l["remaining_principal"], reverse=True)
    return lenders


def _base_term(loan: dict):
    """Original term of a loan as (months, days): from `lenderIssueDate` to
    `initialDueDate` (the maturity before any extension), verified live
    2026-10-26 on 134 investments. `totalTermInDays` (= finalPaymentDate -
    lenderIssueDate) includes the extensions used so it's only the fallback
    when those dates are missing. None if undeterminable."""
    try:
        return base_term_between(date.fromisoformat(loan["lenderIssueDate"][:10]), date.fromisoformat(loan["initialDueDate"][:10]))
    except (KeyError, TypeError, ValueError):
        return base_term_from_days(loan.get("totalTermInDays"))


def aggregate_remaining_durations(investments: list, today: date, rates=None, buyback_terms=None) -> dict:
    """Group investments by loan originator (same key as aggregate_by_lender),
    then by remaining term as of `today` (months, days):
    {originator: {(months, days): remaining principal}}. The maturity date is
    the loan's `finalPaymentDate` (already in the investments API response,
    verified live 2026-10-16). Investments without it are skipped (with a
    warning).

    Late loans (`loan.loanOverdueDays` > 0, verified live 2026-10-16: 21 of
    128 active investments, all with `loan.status` still "ACTIVE" and
    `nextPaymentDate` = the missed due date = today - loanOverdueDays) are
    grouped by overdue_months_and_days() since that missed payment date
    instead, falling back to today - loanOverdueDays. Loans past their final
    (extended) maturity by at least the originator's buyback delay ("durée" tab) get the "buyback"
    key variant, those past it by more than that delay + the grace period
    (every loan has `hasBuybackGuarantee`, so the buyback is still unpaid) or with
    `loan.status` "DEFAULT"/"DEFAULTED" (INFERRED, no defaulted loan on the
    account to verify; active/finished investments only ever showed ACTIVE/
    FINISHED) the "default" one. Otherwise the remaining term
    above applies.

    `buyback_terms` (optional dict, filled in place): {originator: {term: {time left before the buyback
    (months, days): principal}}} for the late / buyback / default loans: the buyback delay counted from the final
    (extended) maturity, negative once passed - for the "Durée avant buyback" column."""
    result = {}
    for inv in investments:
        loan = inv.get("loan") or {}
        lender_name = (
            (inv.get("lender") or {}).get("displayName")
            or (loan.get("lender") or {}).get("displayName")
            or "Fournisseur inconnu"
        )
        try:
            remaining = float(inv.get("remainingPrincipal"))
        except (TypeError, ValueError):
            remaining = 0.0
        try:
            maturity = date.fromisoformat(loan["finalPaymentDate"][:10])
        except (KeyError, TypeError, ValueError):
            log.warning("No maturity date found for an investment of %s (%.2f EUR) - skipped.", lender_name, remaining)
            continue
        try:
            overdue_days = int(loan.get("loanOverdueDays") or 0)
        except (TypeError, ValueError):
            overdue_days = 0
        # The buyback guarantee activates N days after the FINAL maturity (`finalPaymentDate` already includes the
        # extensions used, verified live 2026-11-09), not N days after a missed instalment.
        past_maturity = (today - maturity).days
        buyback_days = buyback_days_for("Lendermarket", lender_name)
        is_default = (
            str(loan.get("status") or "").upper() in ("DEFAULT", "DEFAULTED")
            or past_maturity > default_after_late_days("Lendermarket", lender_name)
        )
        is_buyback = not is_default and bool(buyback_days) and past_maturity >= buyback_days
        term = None
        if overdue_days > 0 or is_default or is_buyback:
            try:
                missed_due_date = date.fromisoformat(inv["nextPaymentDate"][:10])
            except (KeyError, TypeError, ValueError):
                missed_due_date = None
            term = missed_due_date and overdue_months_and_days(today, missed_due_date, default=is_default)
            if term is None and overdue_days > 0:
                term = overdue_months_and_days(today, today - timedelta(days=overdue_days), default=is_default)
            if term is None and (is_default or is_buyback):
                term = overdue_months_and_days(today, maturity, default=is_default)
            if is_buyback and term is not None and len(term) == 2:
                term = (-term[0], -term[1], "buyback")
        if is_buyback or is_default:
            log.info(
                "[Lendermarket] %s - prêt %s : maturité finale %s (%d j de dépassement), échéance manquée %s, loanOverdueDays=%d, "
                "délai de buyback=%s, terme retenu=%s, encours=%.2f.",
                lender_name, "en défaut" if is_default else "en buyback", maturity, past_maturity,
                inv.get("nextPaymentDate"), overdue_days, buyback_days, term, remaining,
            )
        if term is None:
            term = remaining_months_and_days(today, maturity)
        elif buyback_terms is not None and buyback_days:
            # Délai de buyback ("durée" tab) compté depuis l'échéance finale (prolongée), comme le classement buyback
            # ci-dessus et les conditions de Lendermarket (et non depuis une échéance intermédiaire manquée).
            left = remaining_months_and_days(today, maturity + timedelta(days=buyback_days))
            by_left = buyback_terms.setdefault(lender_name, {}).setdefault(term, {})
            by_left[left] = by_left.get(left, 0.0) + remaining
        durations = result.setdefault(lender_name, {})
        durations[term] = durations.get(term, 0.0) + remaining
        if rates is not None:
            base_term = _base_term(loan)
            if base_term is None:
                log.warning("No base term found for an investment of %s (%.2f EUR) - excluded from the 'taux' sheet.", lender_name, remaining)
            rates.add(lender_name, term, remaining, loan.get("interestRate"), base_term=base_term)  # loan.interestRate is already in percent (e.g. "12.00")
    return result


def fetch_statement_summary(session: requests.Session, investor_id: str, start_date: date, end_date: date, quiet: bool = False) -> dict:
    """Fetch getInvestorAccountStatementSummary for an arbitrary
    [start_date, end_date] range - generalized 2026-08-14 (was
    fetch_current_month_statement_totals(), hardcoded to the current
    calendar month - kept below as a thin wrapper) so run() can ALSO query
    this once per calendar month since account inception, needed to build
    XIRR's monthly-approximated cashflows/Cash drag reconstruction (see
    module docstring - this endpoint has no per-transaction dated ledger).

    Verified against the real account on 2026-07-10/2026-08-14:

        GET .../ledger/v1/investor/getInvestorAccountStatementSummary?currency=EUR&startDate=...&endDate=...
        -> {"data": {"openingBalance": "0.00", "investorDepositsAmount": "6001.00",
                     "investorInvestmentAmount": "12385.57", "investorReceivedPrincipalAmount": "6200.35",
                     "investorReceivedInterestsAmount": "161.79", "investorReceivedDelayedInterestsAmount": "13.48",
                     "investorWithdrawalsAmount": "0.00", "investorBonusesAmount": "17.00",
                     "investorFeeAmount": "0.00", "closingBalance": "8.05", ...}}

    UPDATE 2026-12-16: the live payload also carries "investorMigrationAmount"
    (0.00 so far), never read before. Any "...Amount" field outside
    _HANDLED_SUMMARY_KEYS that is non-zero is now reported (log.warning +
    e-mail, see shared/flow_types.py).
    """
    start_str = start_date.strftime("%Y-%m-%d")
    end_str = end_date.strftime("%Y-%m-%d")
    log_level = logging.DEBUG if quiet else logging.INFO
    log.log(log_level, "Requesting account statement summary API for %s to %s...", start_str, end_str)

    r = session.get(
        STATEMENT_SUMMARY_API_URL,
        params={"currency": "EUR", "startDate": start_str, "endDate": end_str},
        headers=_xsrf_headers(session, investor_id),
        timeout=20,
    )
    log.log(log_level, "Account statement summary API response: status=%s", r.status_code)
    if not r.ok:
        raise RuntimeError(f"Account statement summary API returned status {r.status_code}")

    data = (r.json() or {}).get("data") or {}
    log.log(log_level, "Raw statement summary data: %r", data)

    def _amount(key):
        try:
            return float(data.get(key) or 0.0)
        except (TypeError, ValueError):
            log.warning("Could not parse %r %r - defaulting to 0.0.", key, data.get(key))
            return 0.0

    interest_received = _amount("investorReceivedInterestsAmount") + _amount("investorReceivedDelayedInterestsAmount")
    bonuses = _amount("investorBonusesAmount")
    fees = _amount("investorFeeAmount")
    # "investorProfitsReceivedAmount" is a subtotal of the above (2026-12: 61.09 = 51.86 + 9.23 delayed), not a flow of
    # its own: only reported if it stops adding up. Whether it counts the bonuses has not been seen yet.
    profits = _amount("investorProfitsReceivedAmount")
    handled_keys = set(_HANDLED_SUMMARY_KEYS)
    if any(abs(profits - total) < 0.005 for total in (interest_received, interest_received + bonuses)):
        handled_keys.add("investorProfitsReceivedAmount")
    unknown_amounts = {}
    for key in data:
        if key.endswith("Amount") and key not in handled_keys and abs(_amount(key)) >= 0.005:
            unknown_amounts[key] = f"{data.get(key)} EUR sur {start_str} -> {end_str} - ignoré dans XIRR/rendement"
    report_unknown_flow_types("Lendermarket", unknown_amounts)
    opening_balance = _amount("openingBalance")
    closing_balance = _amount("closingBalance")
    deposits = _amount("investorDepositsAmount")
    withdrawals = _amount("investorWithdrawalsAmount")
    # New capital invested into loans vs. principal repaid back to the
    # wallet during the period - added 2026-09-11 so avg_invested_balance
    # (see run()) can be a genuine (start+end)/2 average instead of a raw
    # current snapshot, matching the cash side's own approximation level.
    investment_amount = _amount("investorInvestmentAmount")
    received_principal_amount = _amount("investorReceivedPrincipalAmount")

    log.log(
        log_level,
        "Parsed statement totals: interest_received=%.2f, bonuses=%.2f, fees=%.2f, "
        "opening_balance=%.2f, closing_balance=%.2f, deposits=%.2f, withdrawals=%.2f, "
        "investment_amount=%.2f, received_principal_amount=%.2f",
        interest_received, bonuses, fees, opening_balance, closing_balance, deposits, withdrawals,
        investment_amount, received_principal_amount,
    )
    return {
        "interest_received": interest_received,
        "bonuses": bonuses,
        "fees": fees,
        "opening_balance": opening_balance,
        "closing_balance": closing_balance,
        "deposits": deposits,
        "withdrawals": withdrawals,
        "investment_amount": investment_amount,
        "received_principal_amount": received_principal_amount,
    }


def fetch_current_month_statement_totals(session: requests.Session, investor_id: str) -> dict:
    """Thin wrapper around fetch_statement_summary() for the current
    calendar month (1st of the month through today) - see that function's
    docstring for the endpoint/parsing details."""
    now = get_report_now(REPORT_TIMEZONE)
    return fetch_statement_summary(session, investor_id, now.replace(day=1).date(), now.date())


def _find_first_active_year(session: requests.Session, investor_id: str, today: date) -> int:
    """Find the account's real inception year via a short yearly scan
    (Jan 1 through Dec 31, or today for the current year) starting at
    XIRR_HISTORY_FALLBACK_START_YEAR - returns the first year with a
    nonzero opening balance, deposit, or withdrawal. Falls back to
    `today.year` (a young/brand-new account) if none is found - this only
    ever runs ONCE (the very first time the cache file doesn't exist yet),
    every later run reuses the cached `last_fetched_month` instead."""
    for year in range(XIRR_HISTORY_FALLBACK_START_YEAR, today.year + 1):
        year_start = date(year, 1, 1)
        year_end = min(date(year, 12, 31), today)
        summary = fetch_statement_summary(session, investor_id, year_start, year_end)
        if summary["opening_balance"] or summary["deposits"] or summary["withdrawals"]:
            log.info("First active year found: %d.", year)
            return year
    log.info("No activity found back to %d - treating %d as the inception year.", XIRR_HISTORY_FALLBACK_START_YEAR, today.year)
    return today.year


def get_cached_monthly_summaries(session: requests.Session, investor_id: str, today: date) -> dict:
    """Return `{"YYYY-MM": {...fetch_statement_summary()'s dict..., "days_covered": N}}`
    since account inception, fetching from getInvestorAccountStatementSummary
    only the calendar months not already cached locally (in
    XIRR_CASHFLOWS_STATE_FILE) - same incremental-fetch idea as
    afranga_diversification.get_cached_account_details(), just keyed by
    month instead of by individual dated row (see module docstring for
    why: Lendermarket has no per-transaction ledger, only range
    aggregates).

    Re-fetches starting from the cached `last_fetched_month` itself (not
    the month after) so a still-partial current month gets its totals
    refreshed on every run, not just newly-added months - overwrites that
    one cache entry rather than appending a duplicate.
    """
    state = load_state(XIRR_CASHFLOWS_STATE_FILE, XIRR_CASHFLOWS_STATE_DEFAULT)
    monthly_summaries = dict(state.get("monthly_summaries") or {})
    last_fetched_month = state.get("last_fetched_month")

    if last_fetched_month:
        start_year, start_month = (int(part) for part in last_fetched_month.split("-"))
    else:
        log.info("No cached monthly summaries found - scanning for the account's inception year...")
        start_year = _find_first_active_year(session, investor_id, today)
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
        summary = fetch_statement_summary(session, investor_id, month_start, month_end)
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


def compute_average_idle_cash(monthly_summaries: dict) -> float:
    """Day-weighted average of each cached month's own (opening+closing)/2
    balance, weighted by how many days that month's own query covered -
    the best idle-cash reconstruction available at Lendermarket's real
    data granularity (monthly aggregates only, no per-transaction ledger -
    see module docstring). NOT a day-by-day reconstruction like Afranga/
    Swaper's own compute_average_idle_cash() - deliberately documented
    here as a coarser approximation, not a bug."""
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


def _invested_balance_at_month_end(monthly_summaries: dict, live_total_account_value: float, month_key: str):
    """Reconstruct the real invested balance at the END of the given "YYYY-MM"
    month, working BACKWARD from today's live total account value: every
    cached month strictly AFTER `month_key` is a real, already-known net
    external cashflow/earning (deposits - withdrawals + interest + bonuses -
    fees), so subtracting all of them from today's live total gives the real
    total account value at that month's end; invested balance then falls out
    as a remainder (that total minus the month's own real closing wallet
    balance). Same backward-reconstruction idea already used in run() to get
    total_invested for a backfilled reporting month - exposed here as a
    reusable helper so it can ALSO be applied to the month immediately BEFORE
    the reporting month, needed to build a genuine weighted-average "solde
    investi" without relying on this month's own investment/received-principal
    fields (which can't distinguish a real repayment from a default/write-off).
    Returns None if `month_key` isn't cached."""
    if month_key not in monthly_summaries:
        return None
    # Before the first deposit nothing can be invested; the backward walk would otherwise leave a small
    # residual (pending payments, write-offs...) that blows up any ratio divided by it.
    net_deposited_through = sum(
        s["deposits"] - s["withdrawals"] for k, s in monthly_summaries.items() if k <= month_key
    )
    if net_deposited_through < 0.005:
        return 0.0
    value_change_since = sum(
        s["deposits"] - s["withdrawals"] + s["interest_received"] + s["bonuses"] - s["fees"]
        for k, s in monthly_summaries.items() if k > month_key
    )
    total_account_value = live_total_account_value - value_change_since
    return total_account_value - monthly_summaries[month_key]["closing_balance"]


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


def fetch_daily_record(session: requests.Session, investor_id: str, day: date) -> dict:
    """One-day statement as a record for shared/daily_balances.py (opening/closing wallet are real every day)."""
    s = fetch_statement_summary(session, investor_id, day, day, quiet=True)
    net_deposit = s["deposits"] - s["withdrawals"]
    return {
        "net_deposit": round(net_deposit, 2),
        "value_change": round(net_deposit + s["interest_received"] + s["bonuses"] - s["fees"], 2),
        "wallet_open": s["opening_balance"],
        "wallet_close": s["closing_balance"],
    }


def get_daily_balances(
    session: requests.Session, investor_id: str, monthly_summaries: dict, live_total: float, real_today: date,
) -> DailyBalances | None:
    """Day-by-day total/wallet/invested series since the first active month (see shared/daily_balances.py)."""
    first_day = first_active_day(monthly_summaries)
    if first_day is None:
        return None
    days = refresh_daily_cache(DAILY_STATE_FILE, lambda day: fetch_daily_record(session, investor_id, day), first_day, real_today)
    return build_daily_balances(days, real_today, live_total)


def run() -> None:
    if not LENDERMARKET_EMAIL or not LENDERMARKET_PASSWORD:
        log.error("LENDERMARKET_EMAIL and LENDERMARKET_PASSWORD environment variables are required.")
        sys.exit(1)

    # XIRR (like "total" elsewhere in this repo) is a LIVE-only snapshot
    # metric (needs TODAY's real total account value as its final
    # cashflow) - only ever computed/written for the real current month,
    # same convention as Afranga/Swaper.
    current_month = is_current_month()
    today_date = get_report_now(REPORT_TIMEZONE).date()
    real_today = date.today()  # always the actual current date - monthly summaries must be cached through here (not just today_date) so a backfilled month can subtract every later month's net cashflow/earnings from today's live total (see module docstring's 2026-09-07 backward-reconstruction note)

    log.info("Starting Lendermarket diversification run (pure HTTP, no browser).")

    session = requests.Session()
    try:
        investments, extra = get_or_refresh_session(
            session, SESSION_STATE_FILE,
            fetch_fn=lambda extra: fetch_investments(session, extra["investor_id"]),
            login_fn=lambda: (None, {"investor_id": login(session)}),
            platform_name="Lendermarket",
        )
        investor_id = extra["investor_id"]
    except Exception:
        log.exception("Failed to log in or fetch Lendermarket investments.")
        sys.exit(1)
    save_lendermarket_session(session, SESSION_STATE_FILE, investor_id)

    try:
        statement_totals = retry_call(
            lambda: fetch_current_month_statement_totals(session, investor_id), "this month's statement totals"
        )
    except Exception:
        log.exception("Failed to fetch this month's interest received/bonuses - aborting rather than writing 0 to the Sheet.")
        sys.exit(1)

    lenders = aggregate_by_lender(investments)
    log.info("Fetched %d active investment(s) across %d loan originator(s).", len(investments), len(lenders))
    for l in lenders:
        log.info("  %s: %.2f EUR", l["lender"], l["remaining_principal"])

    log.info(
        "This month's statement totals: interest_received=%.2f EUR, bonuses=%.2f EUR",
        statement_totals["interest_received"], statement_totals["bonuses"],
    )

    # Lendermarket's statement summary API has no gross/net/withholding-tax
    # breakdown (unlike Afranga/Bienpreter) - interest_received is mapped to
    # both gross_interest_received/net_interest_received since it's the
    # only real figure on hand, withholding_tax defaults to 0.0. Same
    # standardized dict shape as every other *_diversification.py, plus the
    # platform-specific interest_received/bonuses fields kept alongside it.
    # "bonuses" (investorBonusesAmount, "Primes promotionnelles et bonus")
    # was already fetched but only kept as a platform-specific extra field,
    # never surfaced under the standardized name - dissociated here too
    # via bonus_cashback_contest so it's ready to be written to its own
    # Sheet cell, separate from interest.
    total_invested = sum(l["remaining_principal"] for l in lenders)

    # Needed both for "total"/"non investi" AND as part of XIRR's final "as
    # if withdrawn today" total account value below - fetched once here,
    # ahead of all three uses.
    available_balance = fetch_account_balance(session, investor_id)
    if available_balance is None:
        log.warning("Could not fetch Lendermarket's available balance - 'total'/'non investi' and XIRR will not be updated.")
    # Snapshot of the LIVE (real_today) total account value, captured before `total_invested` is
    # potentially reassigned below for a backfilled month - reused both for that reconstruction and
    # for _invested_balance_at_month_end()'s own backward walk further down.
    # Pending payments (repaid but not yet credited) are part of the platform's own account value.
    pending_payments = fetch_account_pending_payments(session, investor_id)
    log.info("Pending payments (received, not yet credited): %.2f EUR.", pending_payments)
    live_total_account_value = (
        total_invested + available_balance + pending_payments if available_balance is not None else None
    )

    # "total" ("en cours") written to the Sheet is invested + uninvested,
    # per user request 2026-08-14 (matching Bienprêter/Iuvo/Bricks/Lande's
    # own convention) - falls back to invested-only if the available
    # balance couldn't be fetched. `total_invested` itself stays
    # invested-only, since it feeds the Cash drag/XIRR math below.
    amounts = {
        "total": total_invested + available_balance + pending_payments if available_balance is not None else total_invested,
        "gross_interest_received": statement_totals["interest_received"],
        "net_interest_received": statement_totals["interest_received"],
        "withholding_tax": 0.0,
        "bonus_cashback_contest": statement_totals["bonuses"],
        "interest_received": statement_totals["interest_received"],
        "bonuses": statement_totals["bonuses"],
    }

    # Since-inception XIRR (money-weighted return) + this month's Cash
    # drag + the XIRR Bonus/Cash drag/Taxes-Frais/Intérêts pie-chart shares
    # - see module docstring for the monthly-aggregate methodology
    # (Lendermarket has no per-transaction dated ledger, unlike Afranga/
    # Swaper).
    monthly_summaries = None
    try:
        log.info("Fetching the since-inception monthly statement summaries (cached where possible)...")
        monthly_summaries = get_cached_monthly_summaries(session, investor_id, real_today)
    except Exception:
        log.exception("Failed to fetch the monthly statement summary history - XIRR will not be updated.")
        monthly_summaries = None

    # Day-by-day balances/flows (real deposit dates, true daily averages); on any failure every figure below
    # silently falls back to the monthly approximation.
    daily_balances = None
    if monthly_summaries and live_total_account_value is not None:
        try:
            daily_balances = get_daily_balances(session, investor_id, monthly_summaries, live_total_account_value, real_today)
        except Exception:
            log.exception("Failed to build the daily balances - falling back to the monthly approximation.")
            daily_balances = None

    # Rows (months) after today_date's own month belong to a backfilled
    # month's future (real_today, not today_date) - excluded from every "as
    # of today_date" figure below via monthly_summaries_as_of; the full
    # unfiltered `monthly_summaries` is still needed for the backward
    # reconstruction just below, which specifically looks PAST that month.
    monthly_summaries_as_of = None
    today_month_key = f"{today_date.year:04d}-{today_date.month:02d}"
    if monthly_summaries:
        monthly_summaries_as_of = {k: v for k, v in monthly_summaries.items() if k <= today_month_key}

        # Before the account's first activity the backward reconstruction only leaves residual noise
        # (e.g. 0.28 EUR -> "solde moyen pondéré investi" 0.14), so skip the whole month.
        first_activity_key = min(
            (k for k, s in monthly_summaries.items()
             if s["deposits"] or s["withdrawals"] or s["opening_balance"] or s["closing_balance"]),
            default=None,
        )
        if not current_month and (first_activity_key is None or today_month_key < first_activity_key):
            log.info(
                "Account had no activity yet in %s (first activity: %s) - nothing written for this month.",
                today_month_key, first_activity_key,
            )
            return

    xirr_value = None
    signed_cashflows = None
    total_account_value = None
    bonus_xirr_contribution = None
    if monthly_summaries_as_of and available_balance is not None:
        if current_month:
            total_account_value = live_total_account_value
        else:
            # Backfilled month: reconstruct today_date's total account
            # value by subtracting today's live total every real net
            # deposit/withdrawal/interest/bonus/fee from every month AFTER
            # today_date's own month, then derive total_invested as a
            # remainder (total minus that month's own real "closingBalance"
            # wallet figure) - sidesteps ever needing a past per-loan
            # remaining-principal history (see module docstring).
            value_change_since = sum(
                s["deposits"] - s["withdrawals"] + s["interest_received"] + s["bonuses"] - s["fees"]
                for k, s in monthly_summaries.items() if k > today_month_key
            )
            total_account_value = live_total_account_value - value_change_since
            closing_balance_as_of = monthly_summaries_as_of[today_month_key]["closing_balance"]
            total_invested = total_account_value - closing_balance_as_of
            log.info(
                "Backfilled month (%s): reconstructed total_account_value=%.2f EUR (live total %.2f EUR - "
                "%.2f EUR net change since then), closing_balance_as_of=%.2f EUR, total_invested=%.2f EUR.",
                today_date, total_account_value, live_total_account_value,
                value_change_since, closing_balance_as_of, total_invested,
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

            lifetime_bonus_total = sum(s["bonuses"] for s in monthly_summaries_as_of.values())
            # bonus_xirr_contribution computed jointly with Cash drag/
            # Frais/Intérêts further below (Shapley game, added
            # 2026-09-09) once missed_earnings is known.

    cash_drag_brut_value = None
    cash_drag_net_value = None
    cash_drag_xirr_contribution = None
    taxes_xirr_contribution = 0.0  # Lendermarket has no withholding-tax data source, see module docstring - genuinely 0, not a placeholder.
    frais_xirr_contribution = None
    # XIRR Intérêts (added 2026-08-18, mirrors bienpreter_diversification.py's/
    # afranga_diversification.py's/iuvo_diversification.py's own XIRR
    # Intérêts blocks): counterfactual XIRR share attributable to real net
    # interest received since inception. Lendermarket has no separate
    # gross/withholding-tax split (fees are already isolated as their own
    # "Taxes/Frais" figure below), so "lifetime net interest" here is just
    # the sum of each cached month's own `interest_received` - computed
    # further down, once monthly_summaries/signed_cashflows are available.
    interest_xirr_contribution = None
    rendement_brut_value = None
    monthly_yield_shares: dict = {}
    # Day-weighted average invested/non-invested balances (Sheet rows
    # "solde moyen pondéré investi"/"non investi", added 2026-09-08) -
    # computed BEFORE Cash drag below so Cash drag's own cash_weight/
    # monthly_yield_rate can reuse these two AVERAGES instead of mixing an
    # averaged cash figure with `total_invested` (a raw point-in-time
    # value), matching afranga_diversification.py's/mintos_diversification.py's
    # own monthly Cash drag convention. Lendermarket has no per-transaction
    # dated ledger at all (see module docstring), so neither side can be
    # truly day-weighted like Mintos - both instead use the SAME coarse
    # (start-of-period+end-of-period)/2 two-point approximation (best
    # available at this platform's monthly-aggregate granularity, already
    # respecting REPORT_DATE for a backfilled month via `statement_totals`).
    # "non investi" uses the statement API's own opening/closing wallet
    # balance directly. "investi" (fixed 2026-09-11 - previously just
    # `total_invested`, a raw current snapshot with no averaging at all)
    # derives the period's start value via _invested_balance_at_month_end()
    # (the same backward-reconstruction trick as the backfill branch above,
    # generalized to the PREVIOUS cached month), falling back to net new
    # investment (investorInvestmentAmount - investorReceivedPrincipalAmount)
    # only if the monthly-summary cache is unavailable. For a backfilled
    # month, `total_invested` is only a trustworthy end-of-period value once
    # the backward reconstruction above actually ran (`total_account_value
    # is not None`) - otherwise it's still today's LIVE total, which would
    # silently mix today's real invested amount with this backfilled
    # month's own statement_totals below.
    avg_invested_balance = None
    avg_non_invested_balance = None
    total_invested_is_reliable = current_month or total_account_value is not None
    if total_invested > 0 and total_invested_is_reliable:
        # Always computed (even on the preferred path below) purely for the log line - net_new_investment
        # itself only actually drives invested_at_period_start on the fallback path.
        net_new_investment = statement_totals["investment_amount"] - statement_totals["received_principal_amount"]
        if monthly_summaries and today_month_key in monthly_summaries and live_total_account_value is not None:
            # Preferred path (2026-09-11): reuse the same monthly-summary cache already fetched for
            # XIRR to reconstruct the PREVIOUS month's real closing invested balance, instead of
            # inferring it from this month's own investment/received-principal fields (which can't
            # tell a real repayment apart from a default/write-off).
            sorted_months = sorted(monthly_summaries)
            month_index = sorted_months.index(today_month_key)
            if month_index > 0:
                invested_at_period_start = _invested_balance_at_month_end(monthly_summaries, live_total_account_value, sorted_months[month_index - 1])
            else:
                invested_at_period_start = 0.0  # first cached month - assumes it's the account's real inception (same caveat as Iuvo).
        else:
            # Fallback (monthly-summary cache unavailable/this month not cached yet): back out the
            # period start from this month's own net new investment - doesn't handle defaults/write-offs.
            invested_at_period_start = total_invested - net_new_investment
        avg_invested_balance = (invested_at_period_start + total_invested) / 2
        avg_non_invested_balance = (statement_totals["opening_balance"] + statement_totals["closing_balance"]) / 2
        log.info(
            "Solde moyen pondéré - investi: %.2f EUR (start %.2f EUR, end %.2f EUR, net new investment %.2f EUR), "
            "non investi: %.2f EUR (approximation bipoint mensuelle).",
            avg_invested_balance, invested_at_period_start, total_invested, net_new_investment, avg_non_invested_balance,
        )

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
    # month's average balances, not this month's - added 2026-09-15.
    # Lendermarket pays interest with a one-month lag (a given month's
    # accrued interest is only credited/visible the FOLLOWING month), so
    # the interest actually received in the reporting month was earned by
    # whatever capital was invested during the PRIOR month, not this one.
    # The NUMERATOR (statement_totals["interest_received"]/bonuses/fees
    # below, all from the reporting month's OWN statement) deliberately
    # stays on THIS month. Deliberately a SEPARATE pair of averages from
    # avg_invested_balance/avg_non_invested_balance above (which stays
    # THIS month - it feeds the standalone "solde moyen pondéré" Sheet
    # rows, unrelated to this fix). Built the same coarse
    # (opening+closing)/2 way, just shifted one month back: the previous
    # month's own cached summary gives its wallet opening/closing
    # directly, and its invested opening/closing are the reconstructed
    # invested balances at the end of the two months before the reporting
    # one (see _invested_balance_at_month_end()). Only available on the
    # monthly-summary-cache path - the net-new-investment fallback above
    # has no N-1 equivalent.
    avg_invested_prev_month = None
    avg_non_invested_prev_month = None
    if monthly_summaries and today_month_key in monthly_summaries and live_total_account_value is not None:
        sorted_months = sorted(monthly_summaries)
        month_index = sorted_months.index(today_month_key)
        if month_index > 0:
            prev_month_key = sorted_months[month_index - 1]
            prev_summary = monthly_summaries[prev_month_key]
            avg_non_invested_prev_month = (prev_summary["opening_balance"] + prev_summary["closing_balance"]) / 2
            prev_invested_closing = _invested_balance_at_month_end(monthly_summaries, live_total_account_value, prev_month_key)
            if month_index > 1:
                prev_invested_opening = _invested_balance_at_month_end(monthly_summaries, live_total_account_value, sorted_months[month_index - 2])
            else:
                prev_invested_opening = 0.0  # the previous month is the first cached month - assumes it's the account's real inception (same caveat as above).
            if prev_invested_closing is not None and prev_invested_opening is not None:
                avg_invested_prev_month = (prev_invested_opening + prev_invested_closing) / 2
                log.info(
                    "Solde moyen pondéré (mois N-1 %s, dénominateur du rendement) - investi: %.2f EUR "
                    "(start %.2f EUR, end %.2f EUR), non investi: %.2f EUR.",
                    prev_month_key, avg_invested_prev_month, prev_invested_opening, prev_invested_closing,
                    avg_non_invested_prev_month,
                )
        else:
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

    if avg_invested_prev_month is not None and avg_invested_prev_month > 0:
        cash_weight = avg_non_invested_prev_month / (avg_non_invested_prev_month + avg_invested_prev_month)
        monthly_yield_rate = statement_totals["interest_received"] / avg_invested_prev_month
        cash_drag_brut_value = cash_weight * monthly_yield_rate
        # Lendermarket has no withholding-tax data source (see module
        # docstring) - net interest equals gross here, so "Cash drag net"
        # is identical to "Cash drag brut", not a placeholder.
        cash_drag_net_value = cash_drag_brut_value
        log.info(
            "Computed Cash drag: brut=net=%.2f%% (avg idle cash %.2f EUR, cash weight %.2f%%, monthly yield %.2f%%).",
            cash_drag_brut_value * 100, avg_non_invested_prev_month, cash_weight * 100, monthly_yield_rate * 100,
        )

        # Monthly gross-yield waterfall ("Rendements % brut" block, added
        # 2026-09-14) - the non-annualized, this-month-only sibling of the
        # since-inception XIRR waterfall below. See
        # shared/monthly_yield_waterfall.py's module docstring for why
        # this is a plain division (no IRR-solving needed). Lendermarket
        # has no withholding-tax data source (Taxes brut % hardcoded 0.0,
        # same reasoning as taxes_xirr_contribution above); "fees" is a
        # genuine, distinct platform fee (same as "XIRR Frais" below).
        avg_total_balance_month = avg_invested_prev_month + avg_non_invested_prev_month
        missed_earnings_month = cash_drag_brut_value * avg_total_balance_month
        monthly_yield_steps = [
            ("Intérêts brut %", statement_totals["interest_received"] + missed_earnings_month),
            ("Cash drag brut %", -missed_earnings_month),
            ("Bonus brut %", statement_totals["bonuses"]),
            ("Frais brut %", -statement_totals["fees"]),
            ("Taxes brut %", 0.0),
        ]
        monthly_yield_shares = compute_monthly_yield_shares(
            avg_total_balance_month, monthly_yield_steps, log=log, log_context="Lendermarket",
        )
        rendement_brut_value = sum(v for v in monthly_yield_shares.values() if v is not None)
        log.info(
            "Monthly gross-yield waterfall shares: Rendements %% brut=%.2f%% %r",
            rendement_brut_value * 100, {k: round(v * 100, 4) for k, v in monthly_yield_shares.items() if v is not None},
        )

    # Lifetime shares don't need the previous month's balances (first month of the account).
    if xirr_value is not None and signed_cashflows is not None and monthly_summaries_as_of and total_invested > 0:
        avg_idle_cash_lifetime = compute_average_idle_cash(monthly_summaries_as_of)
        # Time-weighted like the idle cash: end-of-period total_invested understates the yield on a fast-growing account.
        avg_invested_lifetime = compute_average_invested(monthly_summaries_as_of, monthly_summaries, live_total_account_value)
        if avg_invested_lifetime is None or avg_invested_lifetime <= 0:
            avg_invested_lifetime = total_invested
        if daily_balances is not None:
            daily_idle_lifetime = daily_balances.average("wallet", daily_balances.inception_day, today_date)
            daily_invested_lifetime = daily_balances.average("invested", daily_balances.inception_day, today_date)
            if daily_idle_lifetime is not None and daily_invested_lifetime is not None and daily_invested_lifetime > 0:
                avg_idle_cash_lifetime, avg_invested_lifetime = daily_idle_lifetime, daily_invested_lifetime
        cash_weight_lifetime = avg_idle_cash_lifetime / (avg_idle_cash_lifetime + avg_invested_lifetime)
        lifetime_gross_interest_total = sum(s["interest_received"] for s in monthly_summaries_as_of.values())
        lifetime_yield_rate = lifetime_gross_interest_total / avg_invested_lifetime
        cash_drag_lifetime_total = cash_weight_lifetime * lifetime_yield_rate
        missed_earnings = cash_drag_lifetime_total * (avg_idle_cash_lifetime + avg_invested_lifetime)
        lifetime_fees_total = sum(s["fees"] for s in monthly_summaries_as_of.values())
        # Interest inside pending payments is in the account value but not yet in the statement.
        ledger_value = sum(
            s["deposits"] - s["withdrawals"] + s["interest_received"] + s["bonuses"] - s["fees"]
            for s in monthly_summaries_as_of.values()
        )
        pending_interest = max(0.0, total_account_value - ledger_value)
        # Waterfall decomposition (switched from Shapley 2026-09-09,
        # see shared/xirr_waterfall.py's module docstring for why) -
        # walks a true 0%-return baseline up to total_account_value in
        # the fixed order Intérêts -> Cash drag -> Bonus -> Frais (no
        # Taxes step - Lendermarket has no withholding-tax data source
        # at all, hardcoded 0.0 instead, see module docstring).
        # "investorFeeAmount" is a genuine, distinct platform FEE (not
        # a tax) - mapped to "XIRR Frais" here.
        steps = [
            ("XIRR Intérêts", lifetime_gross_interest_total + pending_interest + missed_earnings),
            ("XIRR Cash drag", -missed_earnings),
            ("XIRR Bonus", lifetime_bonus_total),
            ("XIRR Frais", -lifetime_fees_total),
        ]
        waterfall_shares = compute_waterfall_xirr_shares(
            signed_cashflows[:-1], today_date, total_account_value, steps,
            log=log, log_context="Lendermarket",
        )
        bonus_xirr_contribution = waterfall_shares.get("XIRR Bonus")
        cash_drag_xirr_contribution = waterfall_shares.get("XIRR Cash drag")
        frais_xirr_contribution = waterfall_shares.get("XIRR Frais")
        interest_xirr_contribution = waterfall_shares.get("XIRR Intérêts")
        log.info(
            "XIRR Waterfall shares (since-inception, avg idle cash %.2f EUR, missed earnings ~%.2f EUR): %r",
            avg_idle_cash_lifetime, missed_earnings, {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
        )

    # "total" comes from a live balance call/summed active investments plus
    # the available (uninvested) balance, and
    # getInvestorAccountStatementSummary (the date-ranged statement API) has
    # no balance field (2026-08-06 investigation) - skip total for a
    # backfilled month.
    fill_current_month_amounts(
        platform="Lendermarket",
        amounts=amounts,
        skip_total=not current_month,
    )

    # Lendermarket's "investorBonusesAmount" IS literally labelled "Primes
    # promotionnelles et bonus" on the platform itself - written directly
    # to the "Bonus" row (no more prime/cashback/concours sub-rows).
    # "XIRR"/"Cash drag" and the XIRR Bonus/Cash drag/Taxes-Frais/Intérêts
    # pie-chart shares sit further below - only included when actually
    # computed. The search below the platform's row is bounded dynamically
    # (stops at the next platform's own row), no more hardcoded `max_rows`
    # to bump whenever a row is inserted. IMPORTANT: a "XIRR Intérêts" row
    # must exist in the Lendermarket block on the sheet itself (right after
    # "XIRR Taxes/Frais") for this new value to actually land somewhere -
    # this script fills an existing row by label, it doesn't insert new
    # labelled rows into this block.
    bonus_breakdown = {"Bonus": statement_totals["bonuses"]}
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
        platform="Lendermarket",
        breakdown=bonus_breakdown,
    )

    loan_originators = [
        {"name": l["lender"], "amount": l["remaining_principal"]}
        for l in lenders
    ]

    if current_month:
        fill_geographic_repartition_amounts(with_countries(loan_originators, fetch_originator_countries()), platform="Lendermarket")

        # "non investi" row (added 2026-08-10): reuses
        # lendermarket_invest_bot.fetch_account_balance() (investorAvailableBalanceAmount),
        # already relied on elsewhere in this repo to gate the invest bot.
        if available_balance is not None:
            fill_geographic_repartition_uninvested_amount("Lendermarket", available_balance)

        # Own try/except: the "durée" tab is a secondary view, its failure
        # must not fail the whole run.
        try:
            rates = RateWeights()
            # A failure here only leaves the bought-back loans out (as before), it must not skip the sheet update.
            try:
                bought_back = bought_back_amounts(fetch_finished_investments(session, investor_id), today_date)
            except Exception:
                log.exception("Failed to compute Lendermarket's bought-back amounts - ignored.")
                bought_back = {}
            buyback_terms = {}
            durations = aggregate_remaining_durations(investments, today_date, rates=rates, buyback_terms=buyback_terms)
            fill_remaining_duration_amounts(
                "Lendermarket", durations, rates=rates, reclassify_buyback=False, bought_back=bought_back,
                buyback_terms=buyback_terms,
            )
        except Exception:
            log.exception("Failed to update the 'durée' sheet for Lendermarket.")
        else:
            # Only when the durations were fetched: an empty `rates` would wipe the base-term rows of "taux".
            try:
                fill_rate_amounts("Lendermarket", rates)
            except Exception:
                log.exception("Failed to update the 'taux' sheet for Lendermarket.")


if __name__ == "__main__":
    run()