"""Monefit (SmartSaver) account balance fetcher.

Same idea as afranga_diversification.py / peerberry_diversification.py /
lendermarket_diversification.py / loanch_diversification.py, but simpler:
Monefit SmartSaver is a single savings product (not a marketplace split
across many loan originators), so there's nothing to group/aggregate - this
just logs into https://smartsaver.monefit.com, reads the account's "Total
Wealth" balance, and hands it to fill_current_month_amounts() (see
google_sheet.py) as a single-entry list using "monefit" as the loan
originator label, mirroring the {"originator", "outstanding"} shape used by
afranga_diversification.py. No email is sent - same as the other
diversification scripts.

REWRITTEN 2026-07-18 to use plain `requests` instead of Playwright (no
browser at all), same technique as bricks_diversification.py /
goandgrow_diversification.py / bienpreter_diversification.py - much faster
in GitHub Actions. Verified live: Monefit's backend (a separate API host,
`api-smartsaver.monefit.com`) has NO Cloudflare/bot-protection at all and
returns the JWT directly in the login response body (no DOM-interception
trick needed like the old Playwright version had to use for the account
summary call).

Login mechanism (verified 2026-07-18): `POST
https://api-smartsaver.monefit.com/v1/auth/login` with JSON body
`{"identificator": <email>, "password": <password>}` (NOT `"email"` - that
field name returns a 401 "Incorrect e-mail or password" even with correct
credentials, `"identificator"` is the field the SPA actually uses) returns
`{"data": {"result": {"mfa": false, "token": "<JWT>", ...}}}` - the JWT is
used as a `Authorization: Bearer <token>` header on every subsequent API
call. `mfa` is `false` on this account (confirmed no 2FA/TOTP step exists,
consistent with the original 2026-07-09 Playwright build's observation).

Balance: `GET https://api-smartsaver.monefit.com/v1/vaults` returns
`{"data": {"total": "...", "totalWealth": "5194.02522602", "mainAccount":
"...", "result": [...per-vault details...]}}` - `totalWealth` matches the
summary endpoint's `closingBalance` (see below) and is the same figure
shown as "Total Wealth" on the summary page.

This month's stats: `GET
https://api-smartsaver.monefit.com/v1/account/summary?dateFrom=<1st of
month>&dateTo=<today>` returns `{"data": {"result": {"openingBalance":
..., "closingBalance": ..., "interestIncome": "0.00000408", "bonus":
"0.00000000", "maturedVaults": "0", ...}}}` - same fields/semantics as the
old Playwright version's `page.expect_response()` capture of this same
endpoint (the SPA calls it itself); "Current month" default window
(1st of the current month through TODAY).

Also computes a since-inception XIRR (money-weighted return) plus this
month's Cash drag and the XIRR Bonus / XIRR Cash drag / XIRR Taxes/Frais /
XIRR Intérêts pie-chart shares (see run() below) - same monthly-aggregate
methodology as lendermarket_diversification.py/iuvo_diversification.py
(Monefit's account/summary endpoint only returns aggregate totals for a
queried range, no per-transaction dated ledger, unlike
afranga/peerberry/swaper).

Added 2026-08-19: XIRR Intérêts, the counterfactual XIRR share
attributable to real net interest received since inception (mirrors
afranga_diversification.py's/peerberry_diversification.py's/
swaper_diversification.py's own XIRR Intérêts block exactly - same
counterfactual-XIRR pattern as Bonus/Cash drag/Taxes above, computed in
the same block as cash_drag_xirr_contribution, reusing the already-summed
`lifetime_interest_total` - no extra fetch needed). Like Swaper/PeerBerry
(and unlike Afranga, which has a real gross/withholding-tax split to
subtract), Monefit's account/summary API has no withholding-tax data at
all (withholding_tax defaults to 0.0 above) - so `lifetime_interest_total`
(the sum of each cached month's "daily_returns"/interestIncome) already IS
the lifetime net interest figure, used directly as `lifetime_net_interest`.
As with the other platforms, a "XIRR Intérêts" row must already exist in
the Monefit block on the sheet itself (right after "XIRR Taxes/Frais") for
this new value to land anywhere - fill_current_month_bonus_breakdown()
fills an existing row by label, it doesn't insert new labelled rows.
`max_rows` is bumped 14 -> 15 to keep the search bounded past this now-
taller block.

Added 2026-09-07: "XIRR"/"XIRR Bonus"/"XIRR Taxes/Frais"/"XIRR Intérêts"
can now ALSO be computed for a BACKFILLED (past) REPORT_DATE month, not
just the real current month - each cached monthly summary already carries
a real `closing_balance` (verified to match live "Total Wealth"), which IS
the terminal value for a backfilled month, so no reconstruction is needed
the way afranga_diversification.py's own backfill support needs
reconstruct_outstanding(). "Cash drag"/"XIRR Cash drag" STAY
current-month-only (genuinely infeasible to backfill): they need
`vaults["invested"]`/`vaults["main_account"]`, both LIVE-only snapshots
with no historical per-date equivalent anywhere on this platform (see the
comment above `avg_idle_cash`'s own docstring paragraph). "Solde moyen
pondéré non investi" stays current-month-only for the same reason, but
"investi" is backfillable (added 2026-09-11) using that same month's
`closing_balance` as a stand-in - SmartSaver auto-invests deposits into a
vault almost immediately, so idle cash (and thus real cash drag) is
normally negligible anyway, making closing_balance a good-enough proxy for
"investi" on a past month.

Added 2026-09-09: switched the XIRR Bonus/Cash drag/Frais/Intérêts shares
from isolated counterfactuals (cancel ONE factor, XIRR_real - XIRR_without
that factor) to a proper Shapley-value decomposition (see
shared/xirr_shapley.py's module docstring) - the old method left an
unexplained gap between XIRR and the sum of its "explaining" shares
because XIRR is non-linear in its cashflows (interaction effects between
factors were silently dropped). Shapley shares are additive by
construction: XIRR Bonus + XIRR Cash drag + XIRR Frais + XIRR Intérêts now
sums back to XIRR real - XIRR with every factor neutralized (checked at
runtime, warns if off by more than 0.0001). IMPORTANT sign-flip vs most
other platforms: Monefit has real, genuine platform fees ("fees" field,
see below) but NO withholding-tax data at all, so "XIRR Taxes" is
hardcoded to 0.0 - the old code mislabelled this exact same fee-based
counterfactual as "taxes_xirr_contribution"/"XIRR Taxes/Frais" (the
"taxes/frais" log message name was itself a hint this was ambiguous) - now
correctly attributed to "XIRR Frais" only.

Added 2026-10-04: vault interest. account/summary's interestIncome/bonus
only cover main-account interest and rewards - interest accruing inside
vaults (~39 EUR/month here) is in neither, yet is part of the "Total Wealth"
closing balance. fetch_statement_summary() derives it as `vault_interest` =
closing - opening - net deposits - interestIncome - bonus + fees (verified
against the sum of the vaults' own `earned` fields), and it is now added to
interest everywhere (Sheet "interets brut", XIRR waterfalls, Cash drag,
monthly yield waterfall). Old caches without it are refetched once.

Required env vars:
    MONEFIT_EMAIL, MONEFIT_PASSWORD    -> Monefit SmartSaver account credentials
Optional:
    GOOGLE_SHEET_ID, GOOGLE_CREDENTIALS  -> used to write this month's totals
                                            to the Google Sheet via
                                            fill_current_month_amounts() (see
                                            google_sheet.py)
"""

import os
import sys
import calendar
import logging
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

from shared.google_sheet import fill_current_month_amounts, fill_current_month_bonus_breakdown, fill_geographic_repartition_amounts, fill_remaining_duration_amounts
from shared.rate_sheet import fill_rate_amounts
from shared.flow_types import report_unknown_flow_types
from shared.remaining_duration import RateWeights, base_term_between, remaining_months_and_days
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

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("monefit_diversification")

API_BASE = "https://api-smartsaver.monefit.com"
LOGIN_URL = f"{API_BASE}/v1/auth/login"
VAULTS_URL = f"{API_BASE}/v1/vaults"
SUMMARY_URL = f"{API_BASE}/v1/account/summary"
LOAN_ORIGINATOR_LABEL = "monefit"
# Pin the timezone explicitly (rather than the executing machine's local
# clock, e.g. UTC on a CI runner) so "today"/"this month" - and, for a
# month-range backfill run, the REPORT_DATE-driven end-of-month date used
# below to look up a past month's real closing balance - are computed in
# the account's own local time, same pattern as every other
# *_diversification.py.
REPORT_TIMEZONE = ZoneInfo("Europe/Paris")

MONEFIT_EMAIL = os.environ.get("MONEFIT_EMAIL")
MONEFIT_PASSWORD = os.environ.get("MONEFIT_PASSWORD")

# Cache of one aggregate account/summary per calendar month since account
# inception (see get_cached_monthly_summaries() below) - Monefit's own
# account/summary endpoint only returns AGGREGATE totals for an arbitrary
# date range (openingBalance/closingBalance/depositSum/withdrawalSum/
# interestIncome/bonus/fees/...), no per-transaction dated ledger - same
# monthly-aggregate approximation already used for Lendermarket's/Iuvo's
# XIRR block (see lendermarket_diversification.py's module docstring for
# the full methodology this mirrors). IMPORTANT DIFFERENCE from those two:
# this endpoint's openingBalance/closingBalance is the WHOLE ACCOUNT value
# (verified live 2026-08-14: closingBalance over the account's full
# history matches "totalWealth" exactly), NOT an uninvested-wallet-only
# balance - so it is NOT used for Cash drag's avg-idle-cash reconstruction
# (see compute_average_idle_cash() below, which uses the live `mainAccount`
# snapshot instead).
SESSION_STATE_FILE = Path(__file__).parent / "monefit_diversification_session_state.json"
XIRR_CASHFLOWS_STATE_FILE = Path(__file__).parent / "monefit_xirr_cashflows_state.json"
XIRR_CASHFLOWS_STATE_DEFAULT = {"monthly_summaries": {}, "last_fetched_month": None}
# One account/summary query per calendar day: real deposit dates and the true whole-account value of
# every day (see shared/daily_balances.py).
DAILY_STATE_FILE = Path(__file__).parent / "monefit_daily_state.json"
XIRR_CACHE_SCHEMA_VERSION = 3
# Conservative floor for the one-time yearly scan used to find the
# account's real inception year (see _find_first_active_year()) - well
# before Monefit SmartSaver existed, just a safety bound on the scan length.
XIRR_HISTORY_FALLBACK_START_YEAR = 2015
# account/summary fields that are read, or are a duplicate/sub-total of one that is.
_HANDLED_SUMMARY_KEYS = {
    "from", "to", "openingBalance", "closingBalance", "depositSum", "withdrawalSum", "interestIncome",
    "bonus", "maturedVaults", "fees", "totalEarnings", "earnedInPeriod", "vaultEarnings", "taxableEarnings",
}

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Content-Type": "application/json",
    "Accept": "application/json",
    "Origin": "https://smartsaver.monefit.com",
    "Referer": "https://smartsaver.monefit.com/en/login",
}


def login(session: requests.Session) -> None:
    """Log in to Monefit SmartSaver using MONEFIT_EMAIL/MONEFIT_PASSWORD via
    a plain HTTP POST (no browser), and set the returned JWT as the
    session's Authorization header for subsequent calls.

    Raises RuntimeError if the account has 2FA enabled (not handled here -
    no 2FA was ever observed on this account, see module docstring) or if
    login otherwise fails.
    """
    log.info("POST %s (submitting credentials)...", LOGIN_URL)
    r = session.post(LOGIN_URL, json={"identificator": MONEFIT_EMAIL, "password": MONEFIT_PASSWORD}, timeout=30)
    log.info("POST login: status=%s", r.status_code)
    r.raise_for_status()

    result = (r.json() or {}).get("data", {}).get("result") or {}
    if result.get("mfa"):
        raise RuntimeError("Monefit is asking for a 2FA/MFA step, which this pure-HTTP script does not handle.")

    token = result.get("token")
    if not token:
        raise RuntimeError(f"Login response did not contain a token: {result!r}")

    session.headers.update({"Authorization": f"Bearer {token}"})
    log.info("Logged in successfully.")


def fetch_balance(session: requests.Session) -> float:
    """Fetch the account's "Total Wealth" balance via the vaults endpoint.
    See module docstring for the verified `totalWealth` field."""
    return fetch_vaults_breakdown(session)["total_wealth"]


def fetch_vaults_breakdown(session: requests.Session) -> dict:
    """Fetch the vaults endpoint's full balance breakdown: `total_wealth`
    (the whole account, same as fetch_balance()'s return value),
    `invested` (`total` field - sum of all vault balances, i.e. the money
    actually earning a vault's own rate), and `main_account` (cash sitting
    OUTSIDE any vault, not yet earning - verified live 2026-08-14:
    `total_wealth - main_account == invested` exactly). `main_account` is
    the real "idle cash" figure used by Cash drag below - typically tiny
    on this account (SmartSaver auto-allocates deposits into vaults almost
    immediately)."""
    log.info("GET %s (fetching balance breakdown)...", VAULTS_URL)
    r = session.get(VAULTS_URL, timeout=30)
    log.info("GET vaults: status=%s", r.status_code)
    r.raise_for_status()

    result = (r.json() or {}).get("data") or {}
    total_wealth = result.get("totalWealth")
    if total_wealth is None:
        raise RuntimeError(f"Could not find 'totalWealth' in the vaults response: {result!r}")
    try:
        total_wealth = float(total_wealth)
        invested = float(result.get("total") if result.get("total") is not None else total_wealth)
        main_account = float(result.get("mainAccount") or 0.0)
    except (TypeError, ValueError):
        raise RuntimeError(f"Could not parse vaults response: {result!r}")

    return {"total_wealth": total_wealth, "invested": invested, "main_account": main_account}


def fetch_remaining_durations(session: requests.Session, today: date, rates: RateWeights | None = None) -> dict:
    """Amount per remaining term as of `today`, in the shape expected by
    fill_remaining_duration_amounts(): {LOAN_ORIGINATOR_LABEL: {(months,
    days): amount}}. A vault's term runs until its `expiresAt` date (verified
    live 2026-10-16); cash in the main account has no term, i.e. 0 days.

    No late/default terms: SmartSaver exposes no loan-level data (verified
    live 2026-10-16: /v1/vaults and /v1/vaults/<id> carry no overdue, delay,
    recovery, default or next-payment-due field, other /v1/loans-style routes
    are 404, and all 50 vaults have status "active" - the only value ever
    seen, so no "late"/"default" status is known). Only a vault whose
    `expiresAt` is already past would show as late (negated term, same key
    as overdue_months_and_days(default=False)); a non-"active" status is
    logged but not treated as default.

    `rates` (optional RateWeights) collects each vault's yield in percent: its
    `nominal` field (the annual rate, e.g. "9.00"; `apy` is the compounded
    equivalent, 9.42). Cash in the main account earns nothing, so it has no rate.
    Each vault's base term (for the "taux" tab) runs from its `createdAt` to
    its `expiresAt` (both in /v1/vaults, verified live 2026-10-26, e.g.
    2026-02-13 -> 2027-02-13 = 12 months)."""
    r = session.get(VAULTS_URL, timeout=30)
    r.raise_for_status()
    data = (r.json() or {}).get("data") or {}

    durations = {}
    for vault in data.get("result") or []:
        if vault.get("status") != "active":
            log.warning("Vault %s has unexpected status %r.", vault.get("id"), vault.get("status"))
        expires_at = vault.get("expiresAt")
        if not expires_at:
            log.warning("Vault %s has no expiresAt - skipped.", vault.get("id"))
            continue
        term = remaining_months_and_days(today, date.fromisoformat(expires_at))
        balance = float(vault.get("balance") or 0.0)
        durations[term] = durations.get(term, 0.0) + balance
        if rates is not None:
            created_at = vault.get("createdAt")
            base_term = base_term_between(date.fromisoformat(created_at), date.fromisoformat(expires_at)) if created_at else None
            if base_term is None:
                log.warning("Vault %s has no usable createdAt/expiresAt - no base term for the 'taux' sheet.", vault.get("id"))
            rates.add(LOAN_ORIGINATOR_LABEL, term, balance, vault.get("nominal"), base_term=base_term)

    main_account = float(data.get("mainAccount") or 0.0)
    if round(main_account, 2) > 0:
        durations[(0, 0)] = durations.get((0, 0), 0.0) + main_account
    return {LOAN_ORIGINATOR_LABEL: durations} if durations else {}


def fetch_statement_summary(session: requests.Session, start_date: date, end_date: date, quiet: bool = False) -> dict:
    """Fetch account/summary for an arbitrary [start_date, end_date] range -
    generalized 2026-08-14 (was fetch_current_month_statement_totals(),
    hardcoded to the current calendar month - kept below as a thin
    wrapper) so run() can ALSO query this once per calendar month since
    account inception, needed to build XIRR's monthly-approximated
    cashflows (see module docstring). Also parses `depositSum`/
    `withdrawalSum`/`fees`/`openingBalance` - real fields, verified live
    2026-08-14 over a wide multi-year range (`depositSum=5000.00,
    withdrawalSum=38.42, fees=0`).

    UPDATE 2026-12-16 (live audit): `earnedInPeriod` = interestIncome + bonus +
    vaultEarnings exactly, and closing = opening + deposits - withdrawals +
    earnedInPeriod - fees. Fields never seen non-zero (monthlyPayoutVaults,
    pointsSum, forfeitedEarnings) or any new key, plus an `earnedInPeriod`
    that no longer equals that sum, are reported (log.warning + e-mail, see
    shared/flow_types.py) because the vault interest is derived as a residual
    and would otherwise silently absorb them.
    """
    params = {"dateFrom": start_date.isoformat(), "dateTo": end_date.isoformat()}
    log_level = logging.DEBUG if quiet else logging.INFO
    log.log(log_level, "GET %s (fetching statement totals for %s to %s)...", SUMMARY_URL, start_date, end_date)
    r = session.get(SUMMARY_URL, params=params, timeout=30)
    log.log(log_level, "GET account/summary: status=%s", r.status_code)
    r.raise_for_status()

    result = (r.json() or {}).get("data", {}).get("result") or {}
    log.log(log_level, "Raw account/summary result: %r", result)

    def _amount(key):
        try:
            return round(float(result.get(key) or 0.0), 2)
        except (TypeError, ValueError):
            log.warning("Could not parse %r %r - defaulting to 0.0.", key, result.get(key))
            return 0.0

    def _raw(key):
        try:
            return float(result.get(key) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    unknown_fields = {}
    for key, value in result.items():
        if key not in _HANDLED_SUMMARY_KEYS and abs(_raw(key)) >= 0.005:
            unknown_fields[key] = f"{value} EUR sur {start_date} -> {end_date} - non pris en compte dans XIRR/rendement"
    if "earnedInPeriod" in result:
        unexplained = _raw("earnedInPeriod") - _raw("interestIncome") - _raw("bonus") - _raw("vaultEarnings")
        if abs(unexplained) >= 0.02:
            unknown_fields["earnedInPeriod (écart avec interestIncome+bonus+vaultEarnings)"] = (
                f"{unexplained:.2f} EUR sur {start_date} -> {end_date}"
            )
    report_unknown_flow_types("Monefit", unknown_fields)

    # Vault interest accrues inside the vault balance and is absent from interestIncome/bonus -
    # derive it from the wealth change (maturities/payouts only move money between vaults and cash).
    vault_interest = 0.0
    if result.get("closingBalance") is not None:
        vault_interest = (
            _raw("closingBalance") - _raw("openingBalance") - (_raw("depositSum") - _raw("withdrawalSum"))
            - _raw("interestIncome") - _raw("bonus") + _raw("fees")
        )
        vault_interest = round(vault_interest, 2) if abs(vault_interest) >= 0.005 else 0.0
    else:
        log.warning("No 'closingBalance' - vault interest cannot be derived, defaulting to 0.0.")

    daily_returns = _amount("interestIncome")
    rewards_bonuses = _amount("bonus")
    matured_vaults = _amount("maturedVaults")
    deposits = _amount("depositSum")
    withdrawals = _amount("withdrawalSum")
    fees = _amount("fees")
    opening_balance = _amount("openingBalance")
    try:
        closing_balance = round(float(result["closingBalance"]), 2) if result.get("closingBalance") is not None else None
    except (TypeError, ValueError):
        log.warning("Could not parse 'closingBalance' %r.", result.get("closingBalance"))
        closing_balance = None

    # Live audit 2026-10: the endpoint's `interestIncome`/`totalEarnings`
    # are ~0 (e.g. 0.00000775 for a month in which the balance grew by
    # ~40 EUR) - SmartSaver compounds the vault interest inside the balance
    # and never reports it there. The ledger identity closing = opening +
    # deposits - withdrawals + interest + bonus - fees is exact, so the real
    # gross interest is derived from it whenever it clearly exceeds the
    # reported figure.
    if closing_balance is not None:
        ledger_interest = round(closing_balance - opening_balance - deposits + withdrawals - rewards_bonuses + fees, 2)
        if ledger_interest > daily_returns + 0.01:
            log.info(
                "account/summary interestIncome (%.2f EUR) is far below the balance-ledger interest (%.2f EUR) "
                "for %s to %s - using the ledger figure.",
                daily_returns, ledger_interest, start_date, end_date,
            )
            daily_returns = ledger_interest
            vault_interest = 0.0  # the ledger figure already includes vault interest

    log.log(
        log_level,
        "Parsed statement totals: daily_returns=%.2f, vault_interest=%.2f, rewards_bonuses=%.2f, matured_vaults=%.2f, "
        "deposits=%.2f, withdrawals=%.2f, fees=%.2f, opening_balance=%.2f, closing_balance=%s",
        daily_returns, vault_interest, rewards_bonuses, matured_vaults, deposits, withdrawals, fees, opening_balance, closing_balance,
    )
    return {
        "daily_returns": daily_returns,
        "vault_interest": vault_interest,
        "rewards_bonuses": rewards_bonuses,
        "matured_vaults": matured_vaults,
        "deposits": deposits,
        "withdrawals": withdrawals,
        "fees": fees,
        "opening_balance": opening_balance,
        "closing_balance": closing_balance,
    }


def _total_interest(summary: dict) -> float:
    """Main-account interest plus vault interest (absent from entries cached before vault support)."""
    return summary["daily_returns"] + summary.get("vault_interest", 0.0)


def _prev_month_avg_balance(monthly_summaries: dict | None, month_key: str) -> float | None:
    """Whole-account (opening+closing)/2 of the month before `month_key`, or None if it isn't cached."""
    earlier = sorted(k for k in (monthly_summaries or {}) if k < month_key)
    if not earlier or monthly_summaries[earlier[-1]].get("closing_balance") is None:
        return None
    prev = monthly_summaries[earlier[-1]]
    return (prev["opening_balance"] + prev["closing_balance"]) / 2


def fetch_current_month_statement_totals(session: requests.Session) -> dict:
    """Thin wrapper around fetch_statement_summary() for the current
    calendar month (1st of the month through today)."""
    end_date = get_report_now(REPORT_TIMEZONE).date()
    return fetch_statement_summary(session, end_date.replace(day=1), end_date)


def _find_first_active_year(session: requests.Session, today: date) -> int:
    """Find the account's real inception year via a short yearly scan (Jan
    1 through Dec 31, or today for the current year) starting at
    XIRR_HISTORY_FALLBACK_START_YEAR - returns the first year with a
    nonzero opening balance or deposit. Falls back to `today.year` (a
    young/brand-new account) if none is found - only runs ONCE (the very
    first time the cache file doesn't exist yet)."""
    for year in range(XIRR_HISTORY_FALLBACK_START_YEAR, today.year + 1):
        year_start = date(year, 1, 1)
        year_end = min(date(year, 12, 31), today)
        summary = fetch_statement_summary(session, year_start, year_end)
        if summary["opening_balance"] or summary["deposits"] or summary["withdrawals"]:
            log.info("First active year found: %d.", year)
            return year
    log.info("No activity found back to %d - treating %d as the inception year.", XIRR_HISTORY_FALLBACK_START_YEAR, today.year)
    return today.year


def get_cached_monthly_summaries(session: requests.Session, today: date) -> dict:
    """Return `{"YYYY-MM": {...fetch_statement_summary()'s dict..., "days_covered": N}}`
    since account inception, fetching from account/summary only the
    calendar months not already cached locally - same incremental idea as
    lendermarket_diversification.get_cached_monthly_summaries()/
    iuvo_diversification.get_cached_monthly_summaries()."""
    state = load_state(XIRR_CASHFLOWS_STATE_FILE, XIRR_CASHFLOWS_STATE_DEFAULT)
    if state.get("schema_version") != XIRR_CACHE_SCHEMA_VERSION:
        # v1 summaries stored the API's near-zero interestIncome - refetch
        # every month with the ledger-derived interest.
        log.info("Monthly summaries cache has an outdated schema - discarding it and refetching everything.")
        state = {}
    monthly_summaries = dict(state.get("monthly_summaries") or {})
    last_fetched_month = state.get("last_fetched_month")

    if any("vault_interest" not in s for s in monthly_summaries.values()):
        log.info("Cached monthly summaries predate vault interest support - refetching the full history.")
        monthly_summaries = {}
        last_fetched_month = None

    if last_fetched_month:
        start_year, start_month = (int(part) for part in last_fetched_month.split("-"))
    else:
        log.info("No cached monthly summaries found - scanning for the account's inception year...")
        start_year = _find_first_active_year(session, today)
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
        summary = fetch_statement_summary(session, month_start, month_end)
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
        "schema_version": XIRR_CACHE_SCHEMA_VERSION,
    })
    log.info("Monthly summaries cache now holds %d month(s).", len(monthly_summaries))
    return monthly_summaries


def fetch_daily_record(session: requests.Session, day: date) -> dict:
    """One-day account/summary as a record for shared/daily_balances.py: closingBalance is the whole-account
    value of that day (matches "Total Wealth"), so no backward reconstruction is needed."""
    s = fetch_statement_summary(session, day, day, quiet=True)
    if s["closing_balance"] is None:
        raise RuntimeError(f"No closingBalance returned for {day}.")
    net_deposit = s["deposits"] - s["withdrawals"]
    return {
        "net_deposit": round(net_deposit, 2),
        "value_change": round(s["closing_balance"] - s["opening_balance"], 2),
        "total_close": s["closing_balance"],
    }


def get_daily_balances(session: requests.Session, monthly_summaries: dict, last_day: date) -> DailyBalances | None:
    """Day-by-day whole-account value since the first active month (see shared/daily_balances.py)."""
    first_day = first_active_day(monthly_summaries)
    if first_day is None:
        return None
    days = refresh_daily_cache(DAILY_STATE_FILE, lambda day: fetch_daily_record(session, day), first_day, last_day)
    return build_daily_balances(days, last_day)


def run() -> None:
    if not MONEFIT_EMAIL or not MONEFIT_PASSWORD:
        log.error("MONEFIT_EMAIL and MONEFIT_PASSWORD environment variables are required.")
        sys.exit(1)

    log.info("Starting Monefit diversification run (pure HTTP, no browser).")

    session = requests.Session()
    session.headers.update(_HEADERS)

    try:
        vaults, _ = get_or_refresh_session(
            session, SESSION_STATE_FILE,
            fetch_fn=lambda extra: fetch_vaults_breakdown(session),
            login_fn=lambda: (login(session), {}),
            platform_name="Monefit",
        )
        balance = vaults["total_wealth"]
    except Exception:
        log.exception("Failed to log in or fetch the Monefit balance.")
        sys.exit(1)

    try:
        log.info("Fetching this month's statement totals...")
        statement_totals = retry_call(lambda: fetch_current_month_statement_totals(session), "this month's statement totals")
    except Exception:
        log.exception(
            "Failed to fetch this month's From daily returns/Rewards & bonuses/Matured Vaults - "
            "aborting rather than writing 0 to the Sheet."
        )
        sys.exit(1)

    interest_total = _total_interest(statement_totals)
    originators = [{"originator": LOAN_ORIGINATOR_LABEL, "outstanding": balance}]
    log.info("Monefit balance: %.2f EUR", balance)
    log.info(
        "This month's From daily returns: %.2f EUR, Vault interest: %.2f EUR, Rewards & bonuses: %.2f EUR, Matured Vaults: %.2f EUR",
        statement_totals["daily_returns"], statement_totals["vault_interest"], statement_totals["rewards_bonuses"], statement_totals["matured_vaults"],
    )

    # Monefit's account/summary API has no gross/net/withholding-tax
    # breakdown (unlike Afranga/Bienpreter) - "From daily returns" is
    # mapped to both gross_interest_received/net_interest_received since
    # it's the closest equivalent figure on hand, withholding_tax defaults
    # to 0.0. Same standardized dict shape as every other
    # *_diversification.py, plus the platform-specific daily_returns/
    # rewards_bonuses/matured_vaults fields kept alongside it.
    # "rewards_bonuses" (the "Rewards & bonuses" figure) was already
    # fetched but only kept as a platform-specific extra field, never
    # surfaced under the standardized name - dissociated here too via
    # bonus_cashback_contest so it's ready to be written to its own Sheet
    # cell, separate from interest.
    current_month = is_current_month()
    today_date = get_report_now(REPORT_TIMEZONE).date()
    end_date = today_date
    closing_balance = statement_totals.get("closing_balance")
    # For the real current month, always use the live "Total Wealth"
    # balance (fetch_balance()). For a backfilled past month (a month-range
    # run), the account/summary endpoint's own "closingBalance" for that
    # month IS the real historical total (verified to match "Total Wealth"
    # - see module docstring) - use it instead of skipping the total
    # entirely, falling back to skip_total only if that field couldn't be
    # fetched/parsed this run.
    total = balance if current_month else (closing_balance if closing_balance is not None else balance)
    skip_total = not current_month and closing_balance is None

    amounts = {
        "total": total,
        "gross_interest_received": interest_total,
        "net_interest_received": interest_total,
        "withholding_tax": 0.0,
        "bonus_cashback_contest": statement_totals["rewards_bonuses"],
        "daily_returns": statement_totals["daily_returns"],
        "vault_interest": statement_totals["vault_interest"],
        "rewards_bonuses": statement_totals["rewards_bonuses"],
        "matured_vaults": statement_totals["matured_vaults"],
    }

    fill_current_month_amounts(
        platform="Monefit",
        amounts=amounts,
        section="Crowdlending savings",
        skip_total=skip_total,
    )

    # Since-inception XIRR (money-weighted return) + this month's Cash
    # drag + the XIRR Bonus/Cash drag/Taxes-Frais/Intérêts pie-chart
    # shares - same monthly-aggregate methodology as
    # lendermarket_diversification.py/iuvo_diversification.py (Monefit's
    # account/summary endpoint only returns aggregate totals for a queried
    # range, no per-transaction dated ledger). Cash drag's avg-idle-cash
    # uses the LIVE `mainAccount` snapshot (see fetch_vaults_breakdown()'s
    # docstring for why the monthly opening/closing balance can't be
    # reused here - it's the WHOLE account, not an idle-cash-only figure)
    # - a real, but current-snapshot-only (not a true historical average),
    # figure.
    xirr_value = None
    signed_cashflows = None
    total_account_value = None
    bonus_xirr_contribution = None
    cash_drag_brut_value = None
    cash_drag_net_value = None
    cash_drag_xirr_contribution = None
    taxes_xirr_contribution = 0.0  # Monefit has no withholding-tax data at all, see module docstring - genuinely 0, not a placeholder.
    frais_xirr_contribution = None
    # XIRR Intérêts (added 2026-08-19, mirrors afranga_diversification.py's/
    # peerberry_diversification.py's/swaper_diversification.py's own XIRR
    # Intérêts block - see module docstring for the full rationale):
    # counterfactual XIRR share attributable to real net interest received
    # since inception. Like Swaper/PeerBerry (and unlike Afranga, which has
    # to subtract a real withholding tax), Monefit has no withholding-tax
    # data at all, so the lifetime interest total already summed below for
    # Cash drag's lifetime_yield_rate (`lifetime_interest_total`) IS the
    # lifetime net interest figure, reused directly here.
    interest_xirr_contribution = None
    rendement_brut_value = None
    monthly_yield_shares: dict = {}
    monthly_summaries = None
    total_invested = vaults["invested"]
    avg_idle_cash = vaults["main_account"]

    # Fetching the since-inception monthly summaries no longer requires
    # `current_month` (added 2026-09-07, mirrors afranga_diversification.py's
    # own backfill support): XIRR/XIRR Bonus/XIRR Taxes-Frais/XIRR Intérêts
    # can all be computed for a BACKFILLED (past) REPORT_DATE month too,
    # since each cached monthly summary already carries a real
    # `closing_balance` for that month (fetch_statement_summary()'s
    # account/summary call, verified to match live "Total Wealth" - see
    # module docstring) - that IS the terminal value for a backfilled
    # month, no live-only data needed for these 4 figures. "Cash drag"/
    # "XIRR Cash drag" STAY current-month-only (unchanged) - they need
    # `vaults["invested"]`/`vaults["main_account"]`, which only exist as a
    # LIVE snapshot with no historical equivalent (see the comment above
    # this block).
    try:
        log.info("Fetching the since-inception monthly statement summaries (cached where possible)...")
        monthly_summaries = get_cached_monthly_summaries(session, end_date)
    except Exception:
        log.exception("Failed to fetch the monthly statement summary history - XIRR will not be updated.")
        monthly_summaries = None

    # Day-by-day whole-account value (real deposit dates, true daily averages); on any failure every figure
    # below silently falls back to the monthly approximation.
    daily_balances = None
    if monthly_summaries:
        try:
            daily_balances = get_daily_balances(session, monthly_summaries, end_date)
        except Exception:
            log.exception("Failed to build the daily balances - falling back to the monthly approximation.")
            daily_balances = None

    # Like the other platforms, "Rendements % brut" divides by the PREVIOUS month's average balance
    # (None for an account's first month, so no yield is reported for it).
    prev_avg_total_balance = _prev_month_avg_balance(monthly_summaries, f"{end_date.year:04d}-{end_date.month:02d}")
    if daily_balances is not None:
        prev_start, prev_end = previous_month_range(end_date)
        daily_prev_avg = daily_balances.average("total", prev_start, prev_end)
        if daily_prev_avg is not None:
            prev_avg_total_balance = daily_prev_avg
            log.info("Solde moyen journalier du mois N-1 (%s -> %s): %.2f EUR.", prev_start, prev_end, prev_avg_total_balance)

    if monthly_summaries:
        # get_cached_monthly_summaries()'s cache accumulates every month
        # ever fetched by ANY past run - for a backfilled month, filter out
        # any month key AFTER this run's own target month (REPORT_DATE),
        # in case a later real-current-month run already advanced the
        # cache past it.
        today_month_key = f"{end_date.year:04d}-{end_date.month:02d}"
        relevant_summaries = {k: v for k, v in monthly_summaries.items() if k <= today_month_key}
        total_account_value = balance if current_month else closing_balance
        if total_account_value is not None:
            # Real-dated flows when the daily balances are available, else the monthly approximation (loop below).
            signed_cashflows = daily_balances.cashflows(end_date) if daily_balances is not None else []
            monthly_flow_keys = [] if daily_balances is not None else sorted(relevant_summaries)
            for month_key in monthly_flow_keys:
                summary = relevant_summaries[month_key]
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

            signed_cashflows.append((end_date, total_account_value))

            xirr_value = compute_xirr(signed_cashflows)
            if xirr_value is None:
                log.warning("Could not compute XIRR from %d monthly cashflow(s) - XIRR row will not be updated.", len(signed_cashflows) - 1)
            else:
                log.info(
                    "Computed since-inception XIRR as of %s: %.2f%% (%d monthly cashflow(s), total value %.2f EUR).",
                    end_date, xirr_value * 100, len(signed_cashflows) - 1, total_account_value,
                )

                lifetime_bonus_total = sum(s["rewards_bonuses"] for s in relevant_summaries.values())
                # bonus_xirr_contribution/frais_xirr_contribution/
                # interest_xirr_contribution computed together via a
                # waterfall (switched from Shapley 2026-09-09, see
                # shared/xirr_waterfall.py's module docstring) - WITHOUT
                # Cash drag here (missed_earnings isn't known yet, needs
                # the live-only vaults snapshot below); overridden by a
                # full 4-step waterfall further below whenever Cash drag
                # CAN be computed (current month only).
                lifetime_fees_total = sum(s["fees"] for s in relevant_summaries.values())
                lifetime_gross_interest_total_as_of = sum(_total_interest(s) for s in relevant_summaries.values())

                # Monefit has genuine, real platform fees ("fees" field,
                # see module docstring) but NO withholding-tax data at all
                # - mapped to "XIRR Frais" here, NOT "XIRR Taxes" (which
                # is hardcoded 0.0 instead, skipped from the steps).
                steps = [
                    ("XIRR Intérêts", lifetime_gross_interest_total_as_of),
                    ("XIRR Bonus", lifetime_bonus_total),
                    ("XIRR Frais", -lifetime_fees_total),
                ]
                waterfall_shares = compute_waterfall_xirr_shares(
                    signed_cashflows[:-1], end_date, total_account_value, steps,
                    log=log, log_context="Monefit (no cash drag)",
                )
                bonus_xirr_contribution = waterfall_shares.get("XIRR Bonus")
                frais_xirr_contribution = waterfall_shares.get("XIRR Frais")
                interest_xirr_contribution = waterfall_shares.get("XIRR Intérêts")
                log.info(
                    "XIRR Waterfall shares (since-inception, no cash drag, lifetime fees %.2f EUR): %r",
                    lifetime_fees_total, {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
                )


    if current_month and total_invested > 0:
        # The main account earns daily returns too (interestIncome), so it is not idle cash: no drag.
        cash_weight = 0.0
        monthly_yield_rate = interest_total / total_invested
        cash_drag_brut_value = cash_weight * monthly_yield_rate
        # Monefit has no withholding-tax data at all (see module
        # docstring) - net interest equals gross here, so "Cash drag net"
        # is identical to "Cash drag brut", not a placeholder.
        cash_drag_net_value = cash_drag_brut_value
        log.info(
            "Computed Cash drag: brut=net=%.2f%% (avg idle cash %.2f EUR, cash weight %.2f%%, monthly yield %.2f%%).",
            cash_drag_brut_value * 100, avg_idle_cash, cash_weight * 100, monthly_yield_rate * 100,
        )

        # Monthly gross-yield waterfall ("Rendements % brut" block, added
        # 2026-09-14) - the non-annualized, this-month-only sibling of the
        # since-inception XIRR waterfall below. See
        # shared/monthly_yield_waterfall.py's module docstring for why
        # this is a plain division (no IRR-solving needed). Monefit has
        # genuine, real platform fees ("fees" field) but no withholding-
        # tax data at all (Taxes brut % hardcoded 0.0, same reasoning as
        # "XIRR Taxes" above).
        avg_total_balance_month = prev_avg_total_balance
        if avg_total_balance_month is not None and avg_total_balance_month > 0:
            missed_earnings_month = cash_drag_brut_value * avg_total_balance_month
            monthly_yield_steps = [
                ("Intérêts brut %", interest_total + missed_earnings_month),
                ("Cash drag brut %", -missed_earnings_month),
                ("Bonus brut %", statement_totals["rewards_bonuses"]),
                ("Frais brut %", -statement_totals["fees"]),
                ("Taxes brut %", 0.0),
            ]
            monthly_yield_shares = compute_monthly_yield_shares(
                avg_total_balance_month, monthly_yield_steps, log=log, log_context="Monefit",
            )
            rendement_brut_value = sum(v for v in monthly_yield_shares.values() if v is not None)
            log.info(
                "Monthly gross-yield waterfall shares (previous month avg balance %.2f EUR): Rendements %% brut=%.2f%% %r",
                avg_total_balance_month, rendement_brut_value * 100,
                {k: round(v * 100, 4) for k, v in monthly_yield_shares.items() if v is not None},
            )
        else:
            log.warning("No positive previous-month average balance - Rendements %% brut not computed.")

        if xirr_value is not None and signed_cashflows is not None and monthly_summaries:
            cash_weight_lifetime = cash_weight  # no real historical idle-cash time series - reuse the live snapshot (see comment above).
            lifetime_gross_interest_total = sum(_total_interest(s) for s in monthly_summaries.values())
            lifetime_yield_rate = lifetime_gross_interest_total / total_invested
            cash_drag_lifetime_total = cash_weight_lifetime * lifetime_yield_rate
            missed_earnings = cash_drag_lifetime_total * (avg_idle_cash + total_invested)
            lifetime_bonus_total = sum(s["rewards_bonuses"] for s in monthly_summaries.values())
            lifetime_fees_total = sum(s["fees"] for s in monthly_summaries.values())

            # Waterfall decomposition (switched from Shapley 2026-09-09,
            # see shared/xirr_waterfall.py's module docstring for why) -
            # full 4-step walk, overriding the 3-step (no cash drag)
            # partial result computed further above. "XIRR Taxes" stays
            # hardcoded 0.0 (Monefit has no withholding-tax data at all,
            # see module docstring) - skipped from the steps.
            steps = [
                ("XIRR Intérêts", lifetime_gross_interest_total + missed_earnings),
                ("XIRR Cash drag", -missed_earnings),
                ("XIRR Bonus", lifetime_bonus_total),
                ("XIRR Frais", -lifetime_fees_total),
            ]
            waterfall_shares = compute_waterfall_xirr_shares(
                signed_cashflows[:-1], end_date, total_account_value, steps,
                log=log, log_context="Monefit",
            )
            bonus_xirr_contribution = waterfall_shares.get("XIRR Bonus")
            cash_drag_xirr_contribution = waterfall_shares.get("XIRR Cash drag")
            frais_xirr_contribution = waterfall_shares.get("XIRR Frais")
            interest_xirr_contribution = waterfall_shares.get("XIRR Intérêts")
            log.info(
                "XIRR Waterfall shares (since-inception, avg idle cash %.2f EUR, missed earnings ~%.2f EUR): %r",
                avg_idle_cash, missed_earnings, {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
            )

    if not current_month and closing_balance is not None:
        # Backfilled month: previous month's whole-account (opening+closing)/2 is the denominator;
        # idle cash has no history, so Cash drag is left out (its row stays untouched).
        avg_total_balance_month = prev_avg_total_balance if prev_avg_total_balance is not None else 0.0
        monthly_yield_steps = [
            ("Intérêts brut %", interest_total),
            ("Bonus brut %", statement_totals["rewards_bonuses"]),
            ("Frais brut %", -statement_totals["fees"]),
            ("Taxes brut %", 0.0),
        ]
        monthly_yield_shares = compute_monthly_yield_shares(
            avg_total_balance_month, monthly_yield_steps, log=log, log_context="Monefit (backfilled month)",
        )
        if any(v is not None for v in monthly_yield_shares.values()):
            rendement_brut_value = sum(v for v in monthly_yield_shares.values() if v is not None)
            log.info(
                "Monthly gross-yield waterfall shares (backfilled month, avg balance %.2f EUR): Rendements %% brut=%.2f%% %r",
                avg_total_balance_month, rendement_brut_value * 100,
                {k: round(v * 100, 4) for k, v in monthly_yield_shares.items() if v is not None},
            )
        else:
            log.warning("No positive previous-month average balance for the backfilled month - Rendements %% brut not computed.")

    # Monefit's "bonus" field ("Rewards & bonuses") is written directly to
    # the "Bonus" row (no more prime/cashback/concours sub-rows). Note:
    # Monefit also runs a separate weekly investment-draw (lottery,
    # confirmed via live page text: "5 winners ... picked at random") but
    # the account/summary API has no distinct field for draw winnings.
    # "XIRR"/"Cash
    # drag" and the XIRR Bonus/Cash drag/Taxes-Frais/Intérêts pie-chart
    # shares (rows already added by the user) are only included when
    # actually computed. "XIRR Intérêts" (added 2026-08-19) sits right
    # after "XIRR Taxes/Frais" - this pushes the block one row taller than
    # before, so `max_rows` is bumped 14 -> 15 to keep the search bounded
    # before the next platform block. IMPORTANT: a "XIRR Intérêts" row
    # must exist in the Monefit block on the sheet itself (right after
    # "XIRR Taxes/Frais") for this new value to actually land somewhere -
    # this script fills an existing row by label, it doesn't insert new
    # labelled rows into this block.
    # Day-weighted average invested/non-invested balances (new Sheet rows
    # "solde moyen pondéré investi"/"non investi", added 2026-09-08).
    # Monefit's SmartSaver product actually DOES split into an "invested"
    # part (money placed in a loan/vault, `vaults["invested"]`) and an
    # uninvested "main account" cash part (`vaults["main_account"]`) -
    # already used above for Cash drag. "non investi" stays current-
    # month-only, live-snapshot-only (unchanged) - genuinely no historical
    # equivalent exists (see the comment above Cash drag's own block) -
    # but this is a minor loss in practice: SmartSaver auto-allocates
    # deposits into vaults almost immediately, so idle cash is normally
    # tiny anyway, real cash drag on this platform is genuinely close to
    # 0 most of the time. "investi" CAN be backfilled though (added
    # 2026-09-11): a backfilled month's `closing_balance` (whole-account
    # total, see module docstring) already approximates "investi" well for
    # the same reason - idle cash being consistently near-negligible means
    # total_wealth - main_account ~= total_wealth, so `closing_balance` is
    # used as a stand-in for a backfilled month instead of leaving the row
    # blank.
    avg_invested_balance = None
    avg_non_invested_balance = None
    if current_month:
        avg_invested_balance = total_invested
        avg_non_invested_balance = avg_idle_cash
        log.info(
            "Solde moyen pondéré - investi: %.2f EUR, non investi: %.2f EUR (both constant, live snapshot).",
            avg_invested_balance, avg_non_invested_balance,
        )
    elif closing_balance is not None:
        avg_invested_balance = closing_balance
        log.info(
            "Solde moyen pondéré - investi: %.2f EUR (backfilled month, closing_balance stand-in - idle cash "
            "assumed negligible, non investi left blank).",
            avg_invested_balance,
        )

    bonus_breakdown = {"Bonus": statement_totals["rewards_bonuses"]}
    if daily_balances is not None:
        # Whole-account value averaged day by day; the live idle cash (tiny, see above) is carved out for the current month.
        daily_total_avg = daily_balances.average("total", end_date.replace(day=1), end_date)
        if daily_total_avg is not None:
            avg_invested_balance = max(daily_total_avg - (avg_non_invested_balance or 0.0), 0.0)
            log.info("Solde moyen pondéré journalier (%s -> %s) - investi: %.2f EUR.", end_date.replace(day=1), end_date, avg_invested_balance)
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
        platform="Monefit",
        breakdown=bonus_breakdown,
        section="Crowdlending savings",
    )

    loan_originators = [{"name": LOAN_ORIGINATOR_LABEL, "amount": balance}]

    if current_month:
        fill_geographic_repartition_amounts(loan_originators)

        # Own try/except: the "durée" tab is a secondary view, its failure
        # must not fail the whole run.
        try:
            rates = RateWeights()
            fill_remaining_duration_amounts(
                "Monefit", fetch_remaining_durations(session, today_date, rates), platform_level=True, rates=rates,
                target_totals={None: balance},
            )
        except Exception:
            log.exception("Failed to update the 'durée' sheet for Monefit.")
        else:
            # Only when the durations were fetched: an empty `rates` would wipe the base-term rows of "taux".
            try:
                fill_rate_amounts("Monefit", rates, platform_level=True, target_totals={None: balance})
            except Exception:
                log.exception("Failed to update the 'taux' sheet for Monefit.")


if __name__ == "__main__":
    run()