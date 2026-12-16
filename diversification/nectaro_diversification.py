"""Nectaro portfolio diversification (by lending company) fetcher.

Nectaro (nectaro.eu) is a Dyninno-group crowdlending platform, built as a
Nuxt.js (Vue) single-page app on top of a pure JSON REST API
(api.nectaro.eu, Symfony backend). Unlike most other platforms in this
repo, login/2FA/data are ALL plain HTTP JSON calls - no Playwright/browser
needed at all (same category as Go & Grow/Bricks/Iuvo).

Auth flow (reverse-engineered 2026-09-08 via a real login + Playwright
network capture, then independently verified with a plain
`requests.Session()` - see repo memory for the full exploration):
  1. POST https://api.nectaro.eu/api/login
     JSON body `{"username": <email>, "password": <password>}` (NOT
     "email" - a bare `{"email":...}` body gets rejected with a generic
     "This value should be of type string." validation error, since the
     API only recognizes the "username" field name).
     -> `{"token": <jwt>|null, "refresh_token": <str>|null,
          "temporary_token": <jwt>|null, "twoFactorAuthRequired": bool}`.
     If `token` is already set, 2FA is not required this time (not
     observed on the real test account, which always has 2FA enabled -
     handled defensively below anyway).
  2. If `twoFactorAuthRequired`, POST
     https://api.nectaro.eu/api/two-factor/verify
     JSON body `{"code": <6-digit TOTP>, "temporaryToken": <temporary_token
     from step 1>}` -> `{"token": <jwt>, "refresh_token": <str>}`.
  3. Every subsequent authenticated call sends `Authorization: Bearer
     <token>` (a JWT, ~45 min lifetime - a single run finishes in seconds,
     no refresh-token handling needed).

Data endpoints (all under api.nectaro.eu, `Authorization: Bearer` auth):
  - `GET /api/customer/me` -> `cashAccountBalance` (uninvested wallet,
    "non investi"), `portfolioAmount` (current invested/outstanding total,
    matches `investedFunds` below).
  - `GET /api/investment/dashboard` -> `investedFunds`/`currentBalance`
    (LIVE snapshot totals, same two figures as customer/me).
  - `GET /api/dashboard/investment?isHistorical=false&grouping=loan-originator`
    -> `[{"id": <product id>, "totalAmount", "totalResidueAmount"}, ...]` -
    `totalResidueAmount` is the CURRENT outstanding (residue) amount per
    product id, used for the "Répartition géographique" breakdown.
  - `GET /api/products` -> `{<product id>: {"entity": {"loanOriginator":
    {"legalName": ...}, ...}}}` - maps each product id above to its real
    lending company name (`legalName`, e.g. `SIA "Abele Finance"`) -
    confirmed to match the `lendingCompany` field on individual loans in
    the portfolio listing below exactly.
  - `POST /api/investment/portfolio` body `{"meta": [{"limit": N, "page":
    P}], "filters": []}` -> paginated list of individual loans (ID, ISIN,
    amount (ORIGINAL), interestRate, lendingCompany, borrowerCountry, status,
    maturityDate, ...) - NOT used for the geographic breakdown itself (the
    grouping endpoint above is simpler/already residue-based), used for the
    "durée" tab (exact maturityDate per loan).
  - `GET /api/investment/show/{isin}` -> `data.noteSetList`: the ~15
    underlying loans of a note, each with `loanStatus` (SCHEDULED/DELAYED/
    BUYBACK/PAID OFF), `dpd` (days past due) and principal - the only
    per-loan lateness data (verified live 2026-10-16), see
    fetch_late_shares().
  - `POST /api/statement/list` body `{"meta": [{"limit": N, "page": P}],
    "filters": [{"name": "type", "values": [], "type": "multiselect"},
    {"name": "dateFrom", "value": "YYYY-MM-DD", "type": "datepicker"},
    {"name": "dateUntil", "value": "YYYY-MM-DD", "type": "datepicker"}]}
    -> `{"statement": {"openingBalance", "closingBalance", "incomingSum",
    "outgoingSum"}, "transactions": [{"date": "DD Mon YYYY HH:MM", "type":
    ..., "direction": "IN"|"OUT", "details", "amount", "status", "id"}]}`.
    An EMPTY `values` array on the "type" filter means "no type filter -
    every transaction type included" (confirmed live: identical result
    with vs. without a "type" filter present at all) - per explicit user
    request ("regarde dans le filtre tout les transactions type pour tous
    les prendre en compte"), the "type" filter is deliberately OMITTED
    entirely here so every real type is always included, forward-
    compatible with any new type Nectaro might add later without needing
    a code change. Real types confirmed live on the test account:
    DEPOSIT, WITHDRAWAL (not observed yet, forward-looking), INVESTMENT,
    PRINCIPAL, INTEREST, TAXATION (tax on interest), REWARD (bonus, gross),
    REWARD_TAXATION (tax on a REWARD, ~5%; a separate type, confirmed live
    2026-10-02).
    UPDATE 2026-12-16: the API's type filter advertises 13 types; the 5 never
    seen (SMART_REINVEST_PRINCIPAL, CORRECTION_IN/OUT, TRANSFER_IN/OUT) would
    move cash without touching the XIRR/yield maths. Any type outside
    KNOWN_TRANSACTION_TYPES is now reported (log.warning + e-mail, see
    shared/flow_types.py) so it gets classified.
    `direction` is a clean, generic "IN credits the cash wallet, OUT
    debits it" scheme (confirmed against every observed type) - much
    simpler than Afranga's CSS-class-based direction-in/direction-out
    convention, used directly for the day-by-day idle-cash/invested-
    balance reconstruction below instead of a type->sign lookup table.

Since-inception XIRR/Cash drag block (mirrors afranga_diversification.py's
ORIGINAL design, i.e. before its 2026-09-07 backward-reconstruction-for-
backfill enhancement - see that module's docstring/repo memory for the
full methodology this is based on): now also supports a REPORT_DATE-
backfilled past month - the account value at that date is the live
balances minus every cash/invested movement after it (see run()).
  - XIRR cashflows: every DEPOSIT (negative, money invested) and WITHDRAWAL
    (positive, money returned) transaction, since account inception,
    fetched incrementally via `nectaro_xirr_cashflows_state.json` (deduped
    by Nectaro's own transaction "id" field - confirmed to be a real,
    stable, per-row unique integer, unlike Afranga's reused transaction_id
    that needed a composite dedup key).
  - Terminal cashflow: today's real `investedFunds + cashAccountBalance`.
  - Cash drag / XIRR Cash drag / XIRR Bonus / XIRR Taxes / XIRR Frais /
    XIRR Intérêts: XIRR Bonus/Cash drag/Taxes/Intérêts use a Shapley-value
    decomposition (see shared/xirr_shapley.py, added 2026-09-09) instead
    of isolated counterfactuals, so the shares sum back to the real XIRR
    gap exactly. Nectaro's "TAXATION" transaction type is a genuine
    withholding tax, kept under "XIRR Taxes"; no distinct fee concept
    exists on this platform, so "XIRR Frais" is hardcoded 0.0. Cash drag's
    own avg-idle-cash input computed via the existing generic
    `shared.weighted_average.compute_time_weighted_average()` (a plain
    day-weighted average of a running balance) instead of a bespoke
    per-platform reconstruction function - Nectaro's clean IN/OUT
    direction field makes this a direct drop-in.
  - "solde moyen pondéré investi"/"non investi" rows use the same utility,
    fed by INVESTMENT (direction OUT, +invested)/PRINCIPAL (direction IN,
    -invested) for the invested-balance series and every transaction's own
    IN/OUT delta for the cash-balance series.

Required environment variables:
    NECTARO_EMAIL, NECTARO_PASSWORD -> login credentials.
    NECTARO_TOTP_SECRET             -> base32 TOTP secret (2FA is always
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
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

load_dotenv()

from shared.google_sheet import (
    fill_current_month_amounts,
    fill_current_month_bonus_breakdown,
    fill_geographic_repartition_amounts,
    french_country_name,
    fill_geographic_repartition_uninvested_amount,
    fill_remaining_duration_amounts,
    default_after_late_days,
)
from shared.rate_sheet import fill_rate_amounts
from shared.flow_types import report_unknown_flow_types
from shared.remaining_duration import BUYBACK_TRIGGER_DAYS, RateWeights, overdue_months_and_days, remaining_months_and_days
from shared.report_date import get_report_date, is_current_month
from shared.retry import retry_call
from shared.session_cache import get_or_refresh_session
from shared.state import load_state, save_state
from shared.weighted_average import INVESTED_BALANCE_LABEL, NON_INVESTED_BALANCE_LABEL, compute_time_weighted_average
from shared.monthly_yield_waterfall import compute_monthly_yield_shares
from shared.xirr import compute_xirr
from shared.xirr_waterfall import compute_waterfall_xirr_shares

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("nectaro_diversification")

API_BASE = "https://api.nectaro.eu/api"
LOGIN_URL = f"{API_BASE}/login"
TWO_FA_URL = f"{API_BASE}/two-factor/verify"
CUSTOMER_ME_URL = f"{API_BASE}/customer/me"
# NOTE the path order difference between these two - easy to mix up:
# /investment/dashboard = the account-wide overview totals (currentBalance/
# investedFunds/...), /dashboard/investment = per-grouping breakdowns
# (needs isHistorical/grouping query params, see fetch_portfolio_by_lending_company()).
INVESTMENT_OVERVIEW_URL = f"{API_BASE}/investment/dashboard"
DASHBOARD_INVESTMENT_URL = f"{API_BASE}/dashboard/investment"
PRODUCTS_URL = f"{API_BASE}/products"
PORTFOLIO_URL = f"{API_BASE}/investment/portfolio"
STATEMENT_LIST_URL = f"{API_BASE}/statement/list"

NECTARO_EMAIL = os.environ.get("NECTARO_EMAIL")
NECTARO_PASSWORD = os.environ.get("NECTARO_PASSWORD")
NECTARO_TOTP_SECRET = os.environ.get("NECTARO_TOTP_SECRET")

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Content-Type": "application/json",
}

# Cash-crediting ("IN") transaction types, per the observed real account -
# any OTHER value is treated as a debit ("OUT") by the API's own
# `direction` field (read directly, never inferred from `type`) - this
# list is informational/for reference only, not actually branched on.
STATEMENT_PAGE_SIZE = 500

# Every statement `type` seen live on the account or already handled by the
# maths below; anything else is reported by run() (see shared/flow_types.py).
KNOWN_TRANSACTION_TYPES = {
    "DEPOSIT", "WITHDRAWAL", "INVESTMENT", "PRINCIPAL", "INTEREST",
    "TAXATION", "REWARD", "REWARD_TAXATION",
}

# XIRR is a since-inception money-weighted return - this start date is
# early enough to cover any real account's full history (Nectaro itself
# only launched in 2023 per /api/products' earliest `createdAt`).
XIRR_HISTORY_START_DATE = date(2000, 1, 1)

SESSION_STATE_FILE = Path(__file__).parent / "nectaro_diversification_session_state.json"
XIRR_CASHFLOWS_STATE_FILE = Path(__file__).parent / "nectaro_xirr_cashflows_state.json"
XIRR_CASHFLOWS_STATE_DEFAULT = {"transactions": [], "last_fetched_date": None}
# Rows can be posted days after their own date, so re-fetch this many days before the cache frontier.
XIRR_CACHE_OVERLAP_DAYS = 30


def login(session: requests.Session) -> str:
    """Log in to Nectaro using NECTARO_EMAIL/PASSWORD + NECTARO_TOTP_SECRET
    (2FA is always enabled on the observed test account). Returns the real
    access token (a JWT) to use as `Authorization: Bearer <token>` on every
    subsequent call. See the module docstring for the full verified flow.
    """
    if not NECTARO_EMAIL or not NECTARO_PASSWORD:
        raise RuntimeError("NECTARO_EMAIL and NECTARO_PASSWORD environment variables are required.")

    log.info("Submitting credentials...")
    r = session.post(
        LOGIN_URL,
        json={"username": NECTARO_EMAIL, "password": NECTARO_PASSWORD},
        headers=_HEADERS,
        timeout=20,
    )
    r.raise_for_status()
    data = r.json()

    if data.get("token"):
        log.info("Logged in successfully (no 2FA prompt).")
        return data["token"]

    temp_token = data.get("temporary_token")
    if not temp_token:
        raise RuntimeError(f"Nectaro login returned neither a token nor a temporary_token: {data}")

    if not data.get("twoFactorAuthRequired"):
        raise RuntimeError(f"Nectaro login did not return a real token and did not ask for 2FA either: {data}")

    if not NECTARO_TOTP_SECRET:
        raise RuntimeError(
            "Nectaro is asking for a 2FA code but NECTARO_TOTP_SECRET is not set. "
            "Set it to the base32 secret used to configure the authenticator app."
        )

    # Diagnostic only (no secret/code values logged): compare Nectaro's
    # server-reported clock (Date response header) to our local clock -
    # same precaution as every other TOTP-gated platform in this repo,
    # after multiple real GitHub Actions TOTP-rejection incidents that
    # turned out unrelated to clock skew but were only ruled out this way.
    server_date_header = r.headers.get("Date")
    if server_date_header:
        try:
            server_time = parsedate_to_datetime(server_date_header)
            skew = (datetime.now(timezone.utc) - server_time).total_seconds()
            log.info("Clock check: local vs. Nectaro server Date header skew = %.1fs", skew)
        except Exception:
            pass

    log.info("2FA prompt detected, generating and submitting TOTP code...")
    totp = pyotp.TOTP(NECTARO_TOTP_SECRET)
    now = time.time()
    # Same-window retries are a no-op (pyotp.now() called twice within a
    # second returns the identical code) - try 3 DISTINCT candidate codes
    # (current/previous/next 30s window) instead, same resilience pattern
    # as every other TOTP-gated platform in this repo.
    candidates = [totp.at(now), totp.at(now - 30), totp.at(now + 30)]
    for attempt, code in enumerate(candidates, start=1):
        r2 = session.post(
            TWO_FA_URL,
            json={"code": code, "temporaryToken": temp_token},
            headers=_HEADERS,
            timeout=20,
        )
        if r2.ok:
            data2 = r2.json()
            if data2.get("token"):
                log.info("Logged in successfully after 2FA.")
                return data2["token"]
        log.info("TOTP code rejected (attempt %d/%d)...", attempt, len(candidates))

    raise RuntimeError("Nectaro rejected the TOTP code (all 3 candidates).")


def fetch_overview(session: requests.Session, headers: dict) -> dict:
    """Fetch the LIVE account overview: `cash_balance` (uninvested wallet,
    "non investi") and `invested_funds` (current outstanding/invested
    total, residue-based - matches the sum of every lending company's own
    `totalResidueAmount` from fetch_portfolio_by_lending_company())."""
    r = session.get(CUSTOMER_ME_URL, headers=headers, timeout=20)
    r.raise_for_status()
    customer = r.json()

    r = session.get(INVESTMENT_OVERVIEW_URL, headers=headers, timeout=20)
    r.raise_for_status()
    dashboard = r.json()

    cash_balance = customer.get("cashAccountBalance", 0.0)
    invested_funds = dashboard.get("investedFunds", customer.get("portfolioAmount", 0.0))
    # `pendingPayments`: loan payments already due/received by the lending
    # company but not yet credited to the wallet (live audit 2026-10: the
    # platform's own `totalValue` = investedFunds + pendingPayments + cash,
    # and the statement ledger reconciles to that totalValue exactly, NOT to
    # investedFunds + cash). Kept separate from `invested_funds` so the
    # residue-based geographic breakdown still sums to invested_funds.
    pending_payments = dashboard.get("pendingPayments", 0.0) or 0.0
    log.info(
        "Overview: cash_balance=%.2f EUR, invested_funds=%.2f EUR, pending_payments=%.2f EUR.",
        cash_balance, invested_funds, pending_payments,
    )
    return {"cash_balance": cash_balance, "invested_funds": invested_funds, "pending_payments": pending_payments}


def fetch_portfolio_by_lending_company(session: requests.Session, headers: dict) -> list:
    """Fetch the current outstanding (residue) amount per lending company,
    via `grouping=loan-originator` (keyed by internal product id) + a
    products directory lookup (id -> real lending company name). Returns
    a list of {"name", "amount"} dicts, sorted by amount descending."""
    r = session.get(
        DASHBOARD_INVESTMENT_URL,
        params={"isHistorical": "false", "grouping": "loan-originator"},
        headers=headers,
        timeout=20,
    )
    r.raise_for_status()
    groups = r.json().get("data", [])

    r = session.get(PRODUCTS_URL, headers=headers, timeout=20)
    r.raise_for_status()
    products = r.json().get("data", {})

    totals = {}
    for group in groups:
        product_id = str(group.get("id"))
        product = products.get(product_id)
        if not product:
            log.warning("Product id %s (from the loan-originator grouping) not found in /api/products - skipped.", product_id)
            continue
        name = product["entity"]["loanOriginator"]["legalName"]
        amount = group.get("totalResidueAmount", 0.0)
        totals[name] = totals.get(name, 0.0) + amount

    companies = [{"name": name, "amount": amount} for name, amount in totals.items()]
    companies.sort(key=lambda c: c["amount"], reverse=True)
    return companies


def fetch_late_shares(session: requests.Session, headers: dict, isin: str) -> list:
    """Late part of one note (a portfolio "loan" is a note series backed by
    ~15 underlying loans). GET /api/investment/show/{isin} lists them in
    `data.noteSetList`: [{"LoanID", "principal" (ORIGINAL amount, they sum
    to the note's total), "loanStatus" (SCHEDULED | DELAYED | BUYBACK |
    PAID OFF), "dpd" (days past due), "updatedAt"}]. Verified live
    2026-10-16: DELAYED loans have dpd 4-47 and are refreshed daily; a loan
    still late after 60 days shows BUYBACK (lending company repurchase
    obligation, not a late loan anymore); SCHEDULED rows may carry a
    leftover dpd, so dpd only counts when DELAYED. PAID OFF loans carry no
    outstanding amount, so the weights only use the other loans. BUYBACK loans
    stay listed (live 2026-11-09: for weeks, until PAID OFF) with `updatedAt`/`dpd`
    frozen at the day they turned BUYBACK (dpd 61-65), so updatedAt - dpd is still
    the missed payment date; they keep their share of the note's outstanding
    (the buyback is not paid yet), which the DELAYED/SCHEDULED loans no longer absorb.
    Returns [(share of the note's outstanding, due date of the missed
    payment = updatedAt - dpd, is_buyback)] for the DELAYED and BUYBACK underlying loans."""
    r = session.get(f"{API_BASE}/investment/show/{isin}", headers=headers, timeout=20)
    r.raise_for_status()
    live = [
        loan for loan in r.json()["data"].get("noteSetList") or []
        if loan.get("loanStatus") != "PAID OFF"
    ]
    total = sum(float(loan["principal"]) for loan in live)
    shares = []
    for loan in live:
        is_buyback = loan.get("loanStatus") == "BUYBACK"
        dpd = loan.get("dpd") or 0
        if total <= 0 or not (is_buyback or (loan.get("loanStatus") == "DELAYED" and dpd > 0)):
            continue
        updated = date.fromisoformat(loan["updatedAt"]) if loan.get("updatedAt") else date.today()
        shares.append((float(loan["principal"]) / total, updated - timedelta(days=dpd or BUYBACK_TRIGGER_DAYS), is_buyback))
    return shares


def fetch_current_loans(session: requests.Session, headers: dict) -> list:
    """Current loans from /api/investment/portfolio (exact `maturityDate`
    per loan, verified live 2026-10-16). Its `amount` is the ORIGINAL
    amount, not the outstanding one, and its `status` (SETTLED) says
    nothing about repayment lateness, see fetch_late_shares(). Only SETTLED
    loans are returned (FULFILLED ones aren't in Nectaro's outstanding yet). Returns
    [{"originator", "amount", "rate" (interestRate, in percent, e.g. 12 for
    12%), "maturity", "late": [(share, due date, is_buyback)]}]."""
    loans = []
    seen = 0
    page = 0
    while True:
        page += 1
        r = session.post(
            PORTFOLIO_URL,
            json={
                "meta": [{"limit": STATEMENT_PAGE_SIZE, "page": page}],
                "filters": [{"name": "portfolioType", "value": "Current", "type": "single"}],
            },
            headers=headers,
            timeout=20,
        )
        r.raise_for_status()
        data = r.json()["data"]
        payload = data.get("payload", [])
        seen += len(payload)
        for loan in payload:
            # A FULFILLED loan is funded but not settled yet: Nectaro's own
            # invested funds/residue groupings don't include it (live
            # 2026-10-20: a 250 EUR ECOFINANCE loan made the durée tab 91.91
            # EUR higher than the geographic one), so skip it until SETTLED.
            if loan.get("status") != "SETTLED":
                log.info("Skipping loan %s (status %s, not settled yet, not in Nectaro's outstanding).", loan.get("ID"), loan.get("status"))
                continue
            loans.append({
                "originator": loan["lendingCompany"],
                "amount": float(loan["amount"]),
                "rate": loan.get("interestRate"),
                "maturity": date.fromisoformat(loan["maturityDate"]),
                "late": fetch_late_shares(session, headers, loan["ISIN"]),
            })
        if not payload or seen >= data.get("meta", {}).get("total", 0):
            break
    return loans


def fetch_originator_countries(session: requests.Session, headers: dict) -> dict:
    """{lendingCompany: country (French name)} from the `borrowerCountry` of the current loans of /api/investment/portfolio
    (most frequent country of each company's loans). Best effort: {} if it cannot be read, the geographic sheet then
    reports the missing countries by email instead."""
    counts = {}
    seen = 0
    page = 0
    try:
        while True:
            page += 1
            r = session.post(
                PORTFOLIO_URL,
                json={
                    "meta": [{"limit": STATEMENT_PAGE_SIZE, "page": page}],
                    "filters": [{"name": "portfolioType", "value": "Current", "type": "single"}],
                },
                headers=headers,
                timeout=20,
            )
            r.raise_for_status()
            data = r.json()["data"]
            payload = data.get("payload", [])
            seen += len(payload)
            for loan in payload:
                company, raw_country = loan.get("lendingCompany"), loan.get("borrowerCountry")
                country = french_country_name(raw_country)
                if company and country:
                    by_country = counts.setdefault(company, {})
                    by_country[country] = by_country.get(country, 0) + 1
                elif company:
                    log.warning("Unusable borrowerCountry %r for %s.", raw_country, company)
            if not payload or seen >= data.get("meta", {}).get("total", 0):
                break
    except Exception:
        log.exception("Nectaro borrower countries not read.")
        return {}
    return {company: max(by_country, key=by_country.get) for company, by_country in counts.items()}


def _assign_to_groups(amounts_cents: list, group_totals_cents: list):
    """Assign each loan to a group whose total equals the sum of its loans
    (exact, in cents). Returns a list of group indexes or None."""
    remaining = list(group_totals_cents)
    order = sorted(range(len(amounts_cents)), key=lambda i: -amounts_cents[i])
    assignment = [None] * len(amounts_cents)

    def solve(k: int) -> bool:
        if k == len(order):
            return all(r == 0 for r in remaining)
        i = order[k]
        for g in range(len(remaining)):
            if remaining[g] >= amounts_cents[i]:
                remaining[g] -= amounts_cents[i]
                assignment[i] = g
                if solve(k + 1):
                    return True
                remaining[g] += amounts_cents[i]
        return False

    return assignment if solve(0) else None


def fetch_outstanding_by_loan(session: requests.Session, headers: dict, loans: list, today: date) -> list:
    """Outstanding (residue) amount of each loan of `loans`, in the same
    order. Nectaro only exposes residues per group of loans (grouping=
    maturity-date: `totalAmount`/`totalResidueAmount` per (maturityInMonths,
    remainingTerm), where remainingTerm is the calendar month difference
    between today and the maturity), never per loan. Each loan is matched to
    its group by remainingTerm + exact sum of original amounts, and gets
    amount * group residue/total ratio (loans of a group amortize
    identically). Unmatchable loans fall back to their remainingTerm bucket's
    average ratio.

    Side effect: each loan gets "base_term" ((months, 0) = the matched group's
    `maturityInMonths`, Nectaro's own original loan term in whole months,
    verified live 2026-10-26: 12/15/21..24; for an unmatched loan, the bucket's
    only maturityInMonths if unique) or None. This is cleaner than the dates
    (the note's issueDate/purchaseDate to maturityDate give e.g. 23m13d for a
    24-month loan) which only serve as a rough check."""
    r = session.get(
        DASHBOARD_INVESTMENT_URL,
        params={"isHistorical": "false", "grouping": "maturity-date"},
        headers=headers,
        timeout=20,
    )
    r.raise_for_status()
    groups_by_term = {}
    for g in r.json().get("data", []):
        groups_by_term.setdefault(g["remainingTerm"], []).append(g)

    loans_by_term = {}
    for index, loan in enumerate(loans):
        term = (loan["maturity"].year - today.year) * 12 + loan["maturity"].month - today.month
        loans_by_term.setdefault(term, []).append(index)

    outstanding = [0.0] * len(loans)
    for term, indexes in loans_by_term.items():
        groups = groups_by_term.get(term, [])
        amounts_cents = [round(loans[i]["amount"] * 100) for i in indexes]
        assignment = _assign_to_groups(amounts_cents, [round(g["totalAmount"] * 100) for g in groups]) if groups else None
        if assignment is not None:
            for i, g in zip(indexes, assignment):
                ratio = groups[g]["totalResidueAmount"] / groups[g]["totalAmount"]
                outstanding[i] = loans[i]["amount"] * ratio
                loans[i]["base_term"] = (int(groups[g]["maturityInMonths"]), 0)
            continue
        log.warning("Could not match the loans with %d month(s) left to Nectaro's maturity groups exactly - using the average ratio.", term)
        total = sum(g["totalAmount"] for g in groups)
        ratio = sum(g["totalResidueAmount"] for g in groups) / total if total else 1.0
        bucket_months = {g.get("maturityInMonths") for g in groups}
        single_months = int(next(iter(bucket_months))) if len(bucket_months) == 1 and None not in bucket_months else None
        for i in indexes:
            outstanding[i] = loans[i]["amount"] * ratio
            if single_months is not None:
                loans[i]["base_term"] = (single_months, 0)
    return outstanding


def aggregate_remaining_durations(session: requests.Session, headers: dict, today: date, rates: RateWeights | None = None) -> dict:
    """Group the outstanding amounts by lending company (same key as the
    geographic breakdown), then by remaining term as of `today` (months,
    days) to each loan's exact maturity date:
    {originator: {(months, days): outstanding}}.
    The share of a note held by DELAYED underlying loans is grouped by
    overdue_months_and_days() since the missed payment instead (negated =
    late; (months, days, "default") if still late beyond the 60-day buyback
    obligation plus the grace period (shared DEFAULT_AFTER_LATE_DAYS; such loans turn
    BUYBACK as soon as the 60 days pass, so the default case is inferred and never observed).
    BUYBACK underlying loans (status given by the API, kept in the note until the buyback is paid)
    get (months, days, "buyback") since their missed payment, with no delay needed in the "durée" tab.
    Totals per originator are unchanged. Verified live 2026-10-16
    on late loans (dpd 4-47 days) and 2026-11-09 on BUYBACK loans; the default case is untested.
    `rates` (optional RateWeights) collects each loan's `interestRate` (already
    in percent), under the same originator/term/amount as the durations, plus its
    `base_term` (see fetch_outstanding_by_loan()) for the "taux" tab."""
    loans = fetch_current_loans(session, headers)
    outstanding = fetch_outstanding_by_loan(session, headers, loans, today)
    result = {}
    for loan, amount in zip(loans, outstanding):
        base_term = loan.get("base_term")
        if rates is not None and base_term is None:
            log.warning("No base term found for the %s loan maturing %s - excluded from the 'taux' sheet.", loan["originator"], loan["maturity"])
        durations = result.setdefault(loan["originator"], {})
        normal_share = 1.0
        for share, due, is_buyback in loan["late"]:
            if is_buyback:
                # Status given by the API: no default inference, the term is (months, days, "buyback") since the missed payment.
                term = overdue_months_and_days(today, due)
                term = (-term[0], -term[1], "buyback") if term is not None else None
                log.info(
                    "[Nectaro] %s - prêt sous-jacent BUYBACK : échéance manquée (updatedAt - dpd)=%s, %d j depuis, terme retenu=%s, part de la note=%.1f%%.",
                    loan["originator"], due, (today - due).days, term, share * 100,
                )
            else:
                overdue_days = (today - due).days
                term = overdue_months_and_days(today, due, default=overdue_days > default_after_late_days("Nectaro", loan["originator"]))
            if term is None:
                continue
            durations[term] = durations.get(term, 0.0) + amount * share
            if rates is not None:
                rates.add(loan["originator"], term, amount * share, loan["rate"], base_term=base_term)
            normal_share -= share
        if normal_share > 1e-9:
            term = remaining_months_and_days(today, loan["maturity"])
            normal_amount = amount if normal_share == 1.0 else amount * normal_share
            durations[term] = durations.get(term, 0.0) + normal_amount
            if rates is not None:
                rates.add(loan["originator"], term, normal_amount, loan["rate"], base_term=base_term)
    return result


def _fetch_statement_page(session: requests.Session, headers: dict, start_date: date, end_date: date, page: int) -> list:
    """Fetch one page of the statement transaction list for [start_date,
    end_date] (inclusive), deliberately WITHOUT a "type" filter (an empty/
    absent filter means every transaction type is included - see module
    docstring)."""
    body = {
        "meta": [{"limit": STATEMENT_PAGE_SIZE, "page": page}],
        "filters": [
            {"name": "dateFrom", "value": start_date.strftime("%Y-%m-%d"), "type": "datepicker"},
            {"name": "dateUntil", "value": end_date.strftime("%Y-%m-%d"), "type": "datepicker"},
        ],
    }
    r = session.post(STATEMENT_LIST_URL, json=body, headers=headers, timeout=20)
    r.raise_for_status()
    payload = r.json().get("data", {}).get("payload", {})
    return payload.get("transactions", [])


def fetch_all_statement_transactions(session: requests.Session, headers: dict, start_date: date, end_date: date) -> list:
    """Fetch every statement transaction in [start_date, end_date]
    (inclusive), paginating until a page comes back empty (not "fewer than
    STATEMENT_PAGE_SIZE rows", so a server-side cap on the page size can't
    silently truncate the history)."""
    all_transactions = []
    previous_rows = None
    page = 0
    while True:
        page += 1
        rows = _fetch_statement_page(session, headers, start_date, end_date, page)
        log.info("Statement page %d: %d row(s) fetched.", page, len(rows))
        if not rows:
            break
        if rows == previous_rows:
            raise RuntimeError(f"Statement pagination is not advancing (page {page} repeats page {page - 1}).")
        previous_rows = rows
        all_transactions.extend(rows)
    return all_transactions


def get_cached_statement_transactions(session: requests.Session, headers: dict, end_date: date) -> list:
    """Incremental fetch of every statement transaction ever seen, cached
    in XIRR_CASHFLOWS_STATE_FILE and deduped by Nectaro's own transaction
    `id` field (a real, stable, per-row unique integer - confirmed live,
    unlike some other platforms' reused ids)."""
    state = load_state(XIRR_CASHFLOWS_STATE_FILE, XIRR_CASHFLOWS_STATE_DEFAULT)
    cached = {t["id"]: t for t in state["transactions"]}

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

    log.info("Fetching statement transactions from %s to %s (incremental cache)...", fetch_start, end_date)
    new_rows = fetch_all_statement_transactions(session, headers, fetch_start, end_date)
    for row in new_rows:
        cached[row["id"]] = row

    state["transactions"] = list(cached.values())
    state["last_fetched_date"] = max(end_date, last_fetched_date or end_date).strftime("%Y-%m-%d")
    save_state(XIRR_CASHFLOWS_STATE_FILE, state)

    log.info("%d cached statement transaction(s) in total.", len(cached))
    return list(cached.values())


def _parse_transaction_date(raw: str) -> date:
    """Parse Nectaro's own "DD Mon YYYY HH:MM" date format (e.g. "02 Sep
    2026 04:41") into a plain date."""
    return datetime.strptime(raw, "%d %b %Y %H:%M").date()


def _report_unknown_transaction_types(transactions: list) -> None:
    unknown_types: dict = {}
    for t in transactions:
        ttype = t.get("type")
        if ttype not in KNOWN_TRANSACTION_TYPES:
            entry = unknown_types.setdefault(ttype, [0, 0.0])
            entry[0] += 1
            entry[1] += t.get("amount") or 0.0
    report_unknown_flow_types("Nectaro", {
        k: f"{count} ligne(s), {total:.2f} EUR - compté comme simple mouvement de cash, hors XIRR/rendement"
        for k, (count, total) in unknown_types.items()
    })


def _cash_delta(transaction: dict) -> float:
    """Signed delta to the uninvested cash wallet for one statement
    transaction - direction "IN" credits it, "OUT" debits it (a clean,
    generic scheme confirmed against every observed transaction type)."""
    direction = transaction.get("direction")
    amount = transaction.get("amount", 0.0)
    if direction == "IN":
        return amount
    if direction == "OUT":
        return -amount
    log.warning("Unrecognized statement transaction direction %r (type=%r) - treated as 0.", direction, transaction.get("type"))
    return 0.0


def _invested_delta(transaction: dict) -> float:
    """Signed delta to the INVESTED (outstanding) balance for one statement
    transaction - INVESTMENT (buying a loan, direction OUT on the cash
    side) increases it, PRINCIPAL (a loan repayment, direction IN on the
    cash side) decreases it. Every other type is a neutral cash-only
    reallocation (interest/taxes/deposits/withdrawals/rewards)."""
    ttype = transaction.get("type")
    amount = transaction.get("amount", 0.0)
    if ttype == "INVESTMENT":
        return amount
    if ttype == "PRINCIPAL":
        return -amount
    return 0.0


def run() -> None:
    if not NECTARO_EMAIL or not NECTARO_PASSWORD:
        log.error("NECTARO_EMAIL and NECTARO_PASSWORD environment variables are required.")
        sys.exit(1)

    # Needs the live balances as final cashflow; for a backfilled month they are backed out to the report date.
    current_month = is_current_month()

    log.info("Starting Nectaro diversification run (pure HTTP, no browser).")

    session = requests.Session()
    # Nectaro intermittently drops idle/fresh connections (RemoteDisconnected); only idempotent GETs are retried.
    session.mount("https://", HTTPAdapter(max_retries=Retry(
        total=4, connect=4, read=4, status=0, backoff_factor=1.0,
        allowed_methods=frozenset(["GET"]),
    )))
    try:
        (overview, companies), extra = get_or_refresh_session(
            session, SESSION_STATE_FILE,
            fetch_fn=lambda extra: (
                fetch_overview(session, {**_HEADERS, "Authorization": f"Bearer {extra['token']}"}),
                fetch_portfolio_by_lending_company(session, {**_HEADERS, "Authorization": f"Bearer {extra['token']}"}),
            ),
            login_fn=lambda: (None, {"token": login(session)}),
            platform_name="Nectaro",
        )
        headers = {**_HEADERS, "Authorization": f"Bearer {extra['token']}"}
    except Exception:
        log.exception("Failed to log in or fetch Nectaro's portfolio/overview.")
        sys.exit(1)

    log.info("Fetched %d lending compan(y/ies).", len(companies))
    for c in companies:
        log.info("  %s: %.2f EUR", c["name"], c["amount"])

    today_date = get_report_date()

    amounts = {
        "total": overview["invested_funds"] + overview["cash_balance"] + overview.get("pending_payments", 0.0),
        "gross_interest_received": 0.0,
        "net_interest_received": 0.0,
        "withholding_tax": 0.0,
        "bonus_cashback_contest": 0.0,
    }

    try:
        month_start_date = today_date.replace(day=1)
        this_month_transactions = retry_call(
            lambda: fetch_all_statement_transactions(session, headers, month_start_date, today_date),
            "this month's statement transactions",
        )
        gross_interest = sum(t["amount"] for t in this_month_transactions if t.get("type") == "INTEREST")
        bonus_tax = sum(t["amount"] for t in this_month_transactions if t.get("type") == "REWARD_TAXATION")
        interest_tax = sum(t["amount"] for t in this_month_transactions if t.get("type") == "TAXATION")
        withholding_tax = interest_tax + bonus_tax
        bonus = sum(t["amount"] for t in this_month_transactions if t.get("type") == "REWARD")
        amounts["gross_interest_received"] = gross_interest
        amounts["net_interest_received"] = gross_interest - interest_tax
        amounts["withholding_tax"] = withholding_tax
        amounts["withholding_tax_interest"] = interest_tax
        amounts["withholding_tax_bonus"] = bonus_tax
        amounts["bonus_cashback_contest"] = bonus
        log.info(
            "This month's statement totals: gross_interest=%.2f EUR, tax on interest=%.2f EUR, tax on bonus=%.2f EUR, bonus=%.2f EUR.",
            gross_interest, interest_tax, bonus_tax, bonus,
        )
    except Exception:
        log.exception("Failed to fetch this month's statement totals - aborting rather than writing 0 to the Sheet.")
        sys.exit(1)

    # Since-inception XIRR/Cash drag block - see module docstring for the
    # full methodology (mirrors afranga_diversification.py's original,
    # non-backfill-capable design).
    xirr_value = None
    cash_drag_brut_value = None
    cash_drag_net_value = None
    bonus_xirr_contribution = None
    cash_drag_xirr_contribution = None
    taxes_xirr_contribution = None
    frais_xirr_contribution = 0.0  # Nectaro has no distinct fee data source, see module docstring - genuinely 0, not a placeholder.
    interest_xirr_contribution = None
    rendement_brut_value = None
    monthly_yield_shares: dict = {}
    avg_invested_balance = None
    avg_non_invested_balance = None

    # Fetched through the real today so a backfill can back out later events.
    real_today = date.today()
    all_transactions = None
    try:
        all_transactions = get_cached_statement_transactions(session, headers, max(today_date, real_today))
    except Exception:
        log.exception("Failed to fetch the since-inception statement history - XIRR/Cash drag will not be updated.")

    if all_transactions is not None:
        _report_unknown_transaction_types(all_transactions)

        cash_events = []
        invested_events = []
        for t in all_transactions:
            try:
                t_date = _parse_transaction_date(t["date"])
            except (KeyError, ValueError):
                log.warning("Skipping a statement transaction with an unparseable date: %r", t)
                continue
            cash_events.append((t_date, _cash_delta(t)))
            invested_events.append((t_date, _invested_delta(t)))

        # Anchored on the real LIVE overview["invested_funds"]/["cash_balance"]
        # (only meaningful for the real current month - no historical
        # equivalent exists on Nectaro) instead of a pure since-inception
        # reconstruction (opening_balance=0.0) - bounds any transaction
        # misclassification drift to just this month's own events instead
        # of the account's entire history. Falls back to the plain
        # reconstruction for a backfilled month.
        if current_month:
            period_invested = [(d, v) for d, v in invested_events if month_start_date <= d <= today_date]
            avg_invested_balance = compute_time_weighted_average(
                period_invested, month_start_date, today_date,
                opening_balance=overview["invested_funds"] - sum(v for _, v in period_invested),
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

        # Cash drag now computed for a backfilled month too - only needs
        # the avg balances above (already backfill-aware) and this
        # period's own already-fetched gross_interest_received.
        # Cash drag/Rendements % brut's DENOMINATOR uses the PREVIOUS
        # calendar month's average balances, not this month's - added
        # 2026-09-15. Nectaro pays interest with a one-month lag (a given
        # month's accrued interest is only credited/visible the FOLLOWING
        # month), so the interest actually received this month was earned
        # by whatever capital was invested during the PRIOR month, not
        # this one. The NUMERATOR (amounts[...] below) deliberately stays
        # on THIS month. Deliberately a SEPARATE pair of averages from
        # avg_invested_balance/avg_non_invested_balance above (which stays
        # THIS month - it feeds the standalone "solde moyen pondéré" Sheet
        # rows, unrelated to this fix). No live-balance anchoring: the
        # live totals are only a valid anchor for TODAY, not for the end
        # of the previous month.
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
            # for a backfilled month too, same as Cash drag above. Nectaro
            # has no distinct fee data source (Frais brut % hardcoded 0.0,
            # same reasoning as "XIRR Frais" above).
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
                avg_total_balance_month, monthly_yield_steps, log=log, log_context="Nectaro",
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
            except (KeyError, ValueError):
                continue

        if transactions_as_of:
            deposit_dates = [
                _parse_transaction_date(t["date"]) for t in transactions_as_of if t.get("type") == "DEPOSIT"
            ]
            if today_date >= real_today:
                total_invested = overview["invested_funds"]
                cash_value = overview["cash_balance"]
            else:
                # Backfill: back out every cash/invested movement after the report date from the live balances.
                total_invested = overview["invested_funds"] - sum(v for d, v in invested_events if d > today_date)
                cash_value = overview["cash_balance"] - sum(v for d, v in cash_events if d > today_date)
                log.info(
                    "Backfilled account value as of %s: invested=%.2f EUR, cash=%.2f EUR.",
                    today_date, total_invested, cash_value,
                )
            # Pending payments are part of the platform's own totalValue (see
            # fetch_overview()); for a backfilled date the current amount is
            # used as an approximation (no historical equivalent exists).
            total_account_value = total_invested + cash_value + overview.get("pending_payments", 0.0)

            signed_cashflows = []
            for t in transactions_as_of:
                ttype = t.get("type")
                if ttype not in ("DEPOSIT", "WITHDRAWAL"):
                    continue
                try:
                    t_date = _parse_transaction_date(t["date"])
                except (KeyError, ValueError):
                    continue
                amount = t.get("amount", 0.0)
                signed_cashflows.append((t_date, -amount if ttype == "DEPOSIT" else amount))
            signed_cashflows.append((today_date, total_account_value))

            xirr_value = compute_xirr(signed_cashflows)
            if xirr_value is None:
                log.warning("Could not compute XIRR from %d cashflow(s) - XIRR row will not be updated.", len(signed_cashflows))
            else:
                log.info(
                    "Computed since-inception XIRR: %.2f%% (current total value %.2f EUR).",
                    xirr_value * 100, total_account_value,
                )

                lifetime_bonus_total = sum(t["amount"] for t in transactions_as_of if t.get("type") == "REWARD")
                lifetime_withholding_tax = sum(
                    t["amount"] for t in transactions_as_of if t.get("type") in ("TAXATION", "REWARD_TAXATION")
                )
                lifetime_gross_interest = sum(t["amount"] for t in transactions_as_of if t.get("type") == "INTEREST")

                # Waterfall decomposition (switched from Shapley
                # 2026-09-09, see shared/xirr_waterfall.py's module
                # docstring for why) - Nectaro has a genuine "TAXATION"
                # transaction type, a real withholding tax kept under
                # "XIRR Taxes"; no distinct fee concept exists, so "XIRR
                # Frais" is hardcoded 0.0 (fixed further below, not part
                # of the steps). This 3-step call (no Cash drag) is a
                # fallback used when `total_invested`/`missed_earnings`
                # aren't computable (e.g. no invested funds) - overridden
                # by the full 4-step call below whenever Cash drag CAN be
                # computed.
                steps = [
                    ("XIRR Intérêts", lifetime_gross_interest),
                    ("XIRR Bonus", lifetime_bonus_total),
                    ("XIRR Taxes", -lifetime_withholding_tax),
                ]
                waterfall_shares = compute_waterfall_xirr_shares(
                    signed_cashflows[:-1], today_date, total_account_value, steps,
                    log=log, log_context="Nectaro (no cash drag)",
                )
                bonus_xirr_contribution = waterfall_shares.get("XIRR Bonus")
                taxes_xirr_contribution = waterfall_shares.get("XIRR Taxes")
                interest_xirr_contribution = waterfall_shares.get("XIRR Intérêts")

                # cash_drag_brut_value is now computed earlier (unconditionally,
                # backfill-aware) - only the lifetime waterfall shares
                # still need this current-month-only XIRR block.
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

                    # Waterfall decomposition (switched from Shapley
                    # 2026-09-09, see shared/xirr_waterfall.py's
                    # module docstring for why) - full 4-step walk,
                    # overriding the 3-step (no cash drag) partial
                    # result computed further above.
                    steps = [
                        ("XIRR Intérêts", lifetime_gross_interest + missed_earnings),
                        ("XIRR Cash drag", -missed_earnings),
                        ("XIRR Bonus", lifetime_bonus_total),
                        ("XIRR Taxes", -lifetime_withholding_tax),
                    ]
                    waterfall_shares = compute_waterfall_xirr_shares(
                        signed_cashflows[:-1], today_date, total_account_value, steps,
                        log=log, log_context="Nectaro",
                    )
                    bonus_xirr_contribution = waterfall_shares.get("XIRR Bonus")
                    cash_drag_xirr_contribution = waterfall_shares.get("XIRR Cash drag")
                    taxes_xirr_contribution = waterfall_shares.get("XIRR Taxes")
                    interest_xirr_contribution = waterfall_shares.get("XIRR Intérêts")
                    log.info(
                        "XIRR Waterfall shares (since-inception, missed earnings ~%.2f EUR): %r",
                        missed_earnings, {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
                    )

    fill_current_month_amounts(
        platform="Nectaro",
        amounts=amounts,
        skip_total=not current_month,
    )

    bonus_breakdown = {
        "prélèvements": amounts.get("withholding_tax_interest", amounts["withholding_tax"]),
    }
    if "withholding_tax_bonus" in amounts:
        bonus_breakdown["prélèvements bonus"] = amounts["withholding_tax_bonus"]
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
        platform="Nectaro",
        breakdown=bonus_breakdown,
    )

    if current_month:
        countries = fetch_originator_countries(session, headers)
        fill_geographic_repartition_amounts(
            [{**c, "country": countries[c["name"]]} if c["name"] in countries else c for c in companies],
            platform="Nectaro",
        )
        fill_geographic_repartition_uninvested_amount("Nectaro", overview["cash_balance"])

        # Own try/except: the "durée" tab is a secondary view, its failure
        # must not fail the whole run.
        try:
            rates = RateWeights()
            company_totals = {c["name"]: c["amount"] for c in companies}
            fill_remaining_duration_amounts(
                "Nectaro", aggregate_remaining_durations(session, headers, today_date, rates), rates=rates,
                target_totals=company_totals,
            )
        except Exception:
            log.exception("Failed to update the 'durée' sheet for Nectaro.")
        else:
            # Only when the durations were fetched: an empty `rates` would wipe the base-term rows of "taux".
            try:
                fill_rate_amounts("Nectaro", rates, target_totals=company_totals)
            except Exception:
                log.exception("Failed to update the 'taux' sheet for Nectaro.")


if __name__ == "__main__":
    run()