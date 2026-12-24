"""Twino (www.twino.eu) portfolio diversification fetcher.

Twino is a Nuxt SPA on top of a JSON API (https://www.twino.eu/ws/...),
behind a Cloudflare challenge that blocks Playwright's bundled browsers.
Reverse-engineered live 2026-12-18 (real Chrome attached over CDP, same
technique as lande_get_session.py, then a crawl of every page of the
investor area and of the frontend bundles).

LOCAL helper + optional GitHub Actions job: the login is done by
`twino_get_session.py` (real Chrome + email/password + TOTP, also run by the
"twino" job of diversification-protected.yml under xvfb), which hands an authenticated
`requests.Session` to `run(session=...)`. This module itself is pure HTTP.

Auth:
    POST /ws/public/login2fa  JSON {"name": <email>, "password": ..., "googleAnalyticClientId": ...}
      -> {"success": false, "required2FACode": true}, then the same call
         with an extra "code" (TOTP) -> {"success": true}.
    The session is made of two cookies only (no CSRF/Authorization header):
    `hazelcast.sessionId` (www.twino.eu) and `cf_clearance` (.twino.eu, tied
    to the User-Agent of the browser that passed Cloudflare - the helper
    passes that User-Agent along). An expired session answers HTTP 401
    {"message": "Full authentication is required..."}.

Data endpoints (all under /ws/web/):
    - GET client/info -> `investmentBalance` (available cash, all wallets).
    - GET investor/my-combined-account-summary -> {"total": {...},
      "byWallet": {"MAIN": {...}, "FLEXI": {...}}}; `total.accountValue` is
      the account value (cash + invested). Two wallets exist: MAIN and FLEXI.
    - GET investor/my-product-summary -> `investedAmountSecurities/Flexi/
      ClaimRights/RealEstate` (cross-check of the invested amount).
    - POST investor/account-entries/list (the "Account statement" page): body
      {"accountTypeList": [...], "transactionTypeList": [{"transactionType":
      ..., ["positive": bool]}], "processingDateFrom"/"processingDateTo":
      [y, m, d], "page": 1.., "pageSize": <=100 ("Pagesize field asked is too
      big" above), "sortDirection", "sortField": "created"} -> {"results":
      [...], "totalRecords", "page"}. A row has `id`, `amount` (signed),
      `transactionType`, `accountType`, `processingDate` ([y, m, d, ...]),
      `wallet`. Dates in the API are JSON arrays, never strings.
    - POST investor/my-shares/pools (the "My investments" page, securities):
      {"page", "pageSize", "query": {"assetProductTypes": ["MAXI"],
      "countries": ["PL", "VN", "PH"], "loanInitialTerms": [...],
      "statuses": ["ACTIVE"], "sortOption": {...}}} -> same paging envelope.
      A row's invested amount is `currentSecurities` * `currentFaceValue`
      (the face value is the one of a SINGLE security, 1 EUR).

PARTLY VERIFIED ON REAL DATA: this module was written against an empty account;
holding rows were then checked on real investments (2026-12-24, MAXI pools in
EUR, nothing repaid yet). Parsing stays defensive, and anything unrecognised is
logged / reported (shared.flow_types) instead of being guessed silently. Keep
an eye on the "Reconstructed wallet balance" and "holdings total" warnings.

Transaction classification (see the *_TYPES constants):
    deposits/withdrawals = FUNDING rows (positive/negative) - the only XIRR
    cash flows; interest = INTEREST/PENALTY entries; bonus = CASHBACK,
    REFERRAL, AFFILIATE, CAMPAIGN_BONUS; tax = WITHHOLDING_TAX entries.
    PRINCIPAL entries move the invested amount (BUY_SHARES < 0 increases it,
    repayments decrease it). WALLET_TRANSFER (MAIN <-> FLEXI) is neutral for
    the combined account. No distinct platform-fee category is used, so the
    "Frais" shares are hardcoded 0.0.

Required environment variables (only for `run()` without a handed-off session):
    TWINO_HAZELCAST_SESSION_ID, TWINO_CF_CLEARANCE, TWINO_USER_AGENT
    GOOGLE_SHEET_ID, GOOGLE_CREDENTIALS -> Google Sheet, as every other
    *_diversification.py. The Sheet needs a "Twino" row under "Crowdlending".
"""

import logging
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()

from shared import duration_status_history, rate_history
from shared.flow_types import report_unknown_flow_types
from shared.google_sheet import (
    fill_current_month_amounts,
    fill_current_month_bonus_breakdown,
    fill_geographic_repartition_amounts,
    fill_geographic_repartition_uninvested_amount,
    fill_remaining_duration_amounts,
    french_country_name,
)
from shared.http_session import browser_session
from shared.monthly_yield_waterfall import compute_monthly_yield_shares
from shared.rate_sheet import fill_rate_amounts
from shared.remaining_duration import RateWeights
from shared.report_date import get_report_date, is_current_month
from shared.retry import retry_call
from shared.state import load_state, save_state
from shared.weighted_average import INVESTED_BALANCE_LABEL, NON_INVESTED_BALANCE_LABEL, compute_time_weighted_average
from shared.xirr import compute_xirr
from shared.xirr_waterfall import compute_waterfall_xirr_shares

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("twino_diversification")

PLATFORM = "Twino"
SITE_ORIGIN = "https://www.twino.eu"
API_BASE = f"{SITE_ORIGIN}/ws/web"
CLIENT_INFO_URL = f"{API_BASE}/client/info"
ACCOUNT_SUMMARY_URL = f"{API_BASE}/investor/my-combined-account-summary"
PRODUCT_SUMMARY_URL = f"{API_BASE}/investor/my-product-summary"
ACCOUNT_ENTRIES_URL = f"{API_BASE}/investor/account-entries/list"
MY_SHARES_URL = f"{API_BASE}/investor/my-shares/pools"
REQUEST_TIMEOUT_SECONDS = 60
# The API refuses larger pages ("Pagesize field asked is too big" at 200, accepted at 100).
PAGE_SIZE = 100

TWINO_HAZELCAST_SESSION_ID = os.environ.get("TWINO_HAZELCAST_SESSION_ID")
TWINO_CF_CLEARANCE = os.environ.get("TWINO_CF_CLEARANCE")
TWINO_USER_AGENT = os.environ.get("TWINO_USER_AGENT")

SESSION_EXPIRED_MESSAGE = (
    "Twino session looks expired or invalid (HTTP 401/403 from the API). Run "
    "`python -m diversification.twino_get_session` (it logs in again and "
    "fetches the data with a fresh session; also run by the \"twino\" job of "
    "diversification-protected.yml)."
)

# Transaction types of the account-statement filter of the web UI (the full list the API knows about).
ENTRY_ACCOUNT_TYPES = [
    "PRINCIPAL", "INTEREST", "PENALTY", "SALE", "COMMISSION", "WITHHOLDING_TAX", "ASSET_VALUE", "DIVIDENDS", "TRANSFER",
]
ENTRY_TRANSACTION_TYPES = [
    {"transactionType": "REPAYMENT"},
    {"transactionType": "EARLY_FULL_REPAYMENT"},
    {"transactionType": "EARLY_PARTIAL_REPAYMENT"},
    {"transactionType": "BUY_SHARES", "positive": False},
    {"transactionType": "BUY_SHARES", "positive": True},
    {"transactionType": "WALLET_TRANSFER"},
    {"transactionType": "FUNDING", "positive": True},
    {"transactionType": "FUNDING", "positive": False},
    {"transactionType": "EXTENSION"},
    {"transactionType": "ACCRUED_INTEREST"},
    {"transactionType": "BUYBACK"},
    {"transactionType": "SCHEDULE"},
    {"transactionType": "RECOVERY"},
    {"transactionType": "REPURCHASE"},
    {"transactionType": "LOSS_ON_WRITEOFF"},
    {"transactionType": "WRITEOFF"},
    {"transactionType": "CURRENCY_FLUCTUATION"},
    {"transactionType": "CASHBACK"},
    {"transactionType": "REFERRAL"},
    {"transactionType": "AFFILIATE"},
    {"transactionType": "SECONDARY_MARKET"},
    {"transactionType": "DIVIDEND_PAYMENT"},
    {"transactionType": "BUY_SHARES_RESERVED"},
    {"transactionType": "CORRECTION"},
    {"transactionType": "BUY_OUT"},
    {"transactionType": "CHARITY"},
    {"transactionType": "ROUNDING_DIFFERENCE"},
    {"transactionType": "CAMPAIGN_BONUS"},
]

DEPOSIT_WITHDRAWAL_TYPE = "FUNDING"  # positive = deposit, negative = withdrawal
BONUS_TYPES = {"CASHBACK", "REFERRAL", "AFFILIATE", "CAMPAIGN_BONUS"}
INTEREST_ACCOUNT_TYPES = {"INTEREST", "PENALTY"}
TAX_ACCOUNT_TYPE = "WITHHOLDING_TAX"
PRINCIPAL_ACCOUNT_TYPE = "PRINCIPAL"
# Entries that really move cash in/out of the combined wallets (amount already signed).
CASH_TYPES = {
    "REPAYMENT", "EARLY_FULL_REPAYMENT", "EARLY_PARTIAL_REPAYMENT", "BUY_SHARES", "FUNDING", "EXTENSION", "ACCRUED_INTEREST",
    "BUYBACK", "RECOVERY", "REPURCHASE", "SECONDARY_MARKET", "DIVIDEND_PAYMENT", "CORRECTION", "BUY_OUT", "CHARITY",
    "ROUNDING_DIFFERENCE",
} | BONUS_TYPES
# Known but not a cash movement of the combined account (internal transfer, accruals, write-offs, reservations).
NEUTRAL_TYPES = {
    "WALLET_TRANSFER", "SCHEDULE", "LOSS_ON_WRITEOFF", "WRITEOFF", "CURRENCY_FLUCTUATION", "BUY_SHARES_RESERVED",
}
NON_CASH_ACCOUNT_TYPES = {"ASSET_VALUE"}

SHARES_COUNTRIES = ["PL", "VN", "PH"]
SHARES_INITIAL_TERMS = ["TERM_1_TO_3_MONTHS", "TERM_4_TO_11_MONTHS", "TERM_MORE_THAN_12_MONTHS"]
UNKNOWN_COUNTRY_LABEL = "Autres"
# "My investments" only gives the country of a security, and Twino has one lending company per country.
# Names as in the "notes bilans" sheet, so the web app attaches the invested amounts to them.
LENDER_BY_COUNTRY = {
    "Pologne": "Fincard",
    "Vietnam": "Hoang Kim Nhat Company Limited (Vamo)",
    "Philippines": "Vamo Lending Inc.",
}

XIRR_HISTORY_START_DATE = date(2000, 1, 1)
# Re-fetch this many days before the cache frontier: rows can show up in the statement after their own processing date.
XIRR_CACHE_OVERLAP_DAYS = 30
XIRR_CASHFLOWS_STATE_FILE = Path(__file__).parent / "twino_xirr_cashflows_state.json"
XIRR_CASHFLOWS_STATE_DEFAULT = {"transactions": [], "last_fetched_date": None}


def build_session() -> requests.Session:
    return build_session_from_cookies(TWINO_HAZELCAST_SESSION_ID, TWINO_CF_CLEARANCE, TWINO_USER_AGENT)


def build_session_from_cookies(session_id: str, cf_clearance: str, user_agent: str, languages=None) -> requests.Session:
    # cf_clearance is bound to the User-Agent of the browser that passed Cloudflare.
    session = browser_session(
        user_agent or "Mozilla/5.0", "application/json, text/plain, */*", f"{SITE_ORIGIN}/", languages,
    )
    session.cookies.set("hazelcast.sessionId", session_id, domain="www.twino.eu", path="/")
    session.cookies.set("cf_clearance", cf_clearance, domain=".twino.eu", path="/")
    return session


def _check_response(response: requests.Response) -> None:
    if response.status_code in (401, 403):
        raise RuntimeError(SESSION_EXPIRED_MESSAGE)
    if not response.ok:
        raise RuntimeError(f"{response.request.method} {response.url} returned HTTP {response.status_code}: {response.text[:300]}")


def _get_json(session: requests.Session, url: str):
    response = session.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
    _check_response(response)
    return response.json()


def _post_json(session: requests.Session, url: str, body: dict):
    response = session.post(url, json=body, headers={"Origin": SITE_ORIGIN}, timeout=REQUEST_TIMEOUT_SECONDS)
    _check_response(response)
    return response.json()


def _to_float(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _date_from_array(raw) -> date | None:
    """The API encodes dates as [year, month, day, ...] arrays (sometimes ISO strings elsewhere)."""
    try:
        if isinstance(raw, (list, tuple)):
            return date(int(raw[0]), int(raw[1]), int(raw[2]))
        return date.fromisoformat(str(raw)[:10])
    except (TypeError, ValueError, IndexError):
        return None


def fetch_overview(session: requests.Session) -> dict:
    """LIVE account overview: `cash_balance` (available cash of every wallet), `invested_total` (account value minus
    cash: invested + reserved amounts) and, for a cross-check only, the sum of `my-product-summary`'s invested amounts."""
    info = _get_json(session, CLIENT_INFO_URL)
    summary = _get_json(session, ACCOUNT_SUMMARY_URL)
    products = _get_json(session, PRODUCT_SUMMARY_URL)

    cash_balance = _to_float(info.get("investmentBalance"))
    account_value = _to_float((summary.get("total") or {}).get("accountValue"))
    invested_total = max(account_value - cash_balance, 0.0)
    products_total = sum(
        _to_float(products.get(key))
        for key in ("investedAmountSecurities", "investedAmountFlexi", "investedAmountClaimRights", "investedRealEstate")
    )
    if abs(products_total - invested_total) > 0.05:
        log.warning(
            "Invested amount from the account value (%.2f EUR) differs from the product summary (%.2f EUR).",
            invested_total, products_total,
        )
    log.info("Overview: cash_balance=%.2f EUR, invested_total=%.2f EUR.", cash_balance, invested_total)
    return {"cash_balance": cash_balance, "invested_total": invested_total}


def _date_array(d: date) -> list:
    return [d.year, d.month, d.day]


def fetch_all_statement_transactions(session: requests.Session, start_date: date, end_date: date) -> list:
    """Every account-statement entry processed in [start_date, end_date] (inclusive), paged by PAGE_SIZE.
    Returns [{"id", "date" (YYYY-MM-DD), "amount", "type", "account_type", "wallet"}]."""
    transactions = []
    page = 1
    while True:
        body = {
            "investmentLoanId": None,
            "accountTypeList": ENTRY_ACCOUNT_TYPES,
            "transactionTypeList": ENTRY_TRANSACTION_TYPES,
            "processingDateFrom": _date_array(start_date),
            "processingDateTo": _date_array(end_date),
            "page": page,
            "pageSize": PAGE_SIZE,
            "sortDirection": "ASC",
            "sortField": "created",
        }
        data = _post_json(session, ACCOUNT_ENTRIES_URL, body)
        results = data.get("results") or []
        for row in results:
            row_date = _date_from_array(row.get("processingDate"))
            if row_date is None:
                log.warning("Skipping a statement entry with an unparseable processing date: id=%r", row.get("id"))
                continue
            transactions.append({
                "id": row.get("id"),
                "date": row_date.isoformat(),
                "amount": _to_float(row.get("amount")),
                "type": row.get("transactionType"),
                "account_type": row.get("accountType"),
                "wallet": row.get("wallet"),
            })
        total_records = data.get("totalRecords") or 0
        if not results or page * PAGE_SIZE >= total_records:
            break
        page += 1
    log.info("Account statement (%s to %s): %d row(s) fetched.", start_date, end_date, len(transactions))
    return transactions


def _transaction_key(t: dict) -> str:
    return f"{t['id']}" if t.get("id") is not None else f"{t['type']}|{t['account_type']}|{t['date']}|{t['amount']}"


def get_cached_statement_transactions(session: requests.Session, end_date: date) -> list:
    """Incremental fetch of every statement entry ever seen, cached in XIRR_CASHFLOWS_STATE_FILE and deduped on the
    entry id."""
    state = load_state(XIRR_CASHFLOWS_STATE_FILE, XIRR_CASHFLOWS_STATE_DEFAULT)
    cached = {_transaction_key(t): t for t in state["transactions"]}

    last_fetched_date_str = state.get("last_fetched_date")
    last_fetched_date = datetime.strptime(last_fetched_date_str, "%Y-%m-%d").date() if last_fetched_date_str else None
    fetch_start = (
        max(XIRR_HISTORY_START_DATE, last_fetched_date - timedelta(days=XIRR_CACHE_OVERLAP_DAYS))
        if last_fetched_date
        else XIRR_HISTORY_START_DATE
    )

    if fetch_start > end_date:
        log.info("Cache already covers up to %s (requested end date %s) - using cached data only.", fetch_start, end_date)
        return list(cached.values())

    log.info("Fetching statement entries from %s to %s (incremental cache)...", fetch_start, end_date)
    for row in fetch_all_statement_transactions(session, fetch_start, end_date):
        cached[_transaction_key(row)] = row

    state["transactions"] = list(cached.values())
    state["last_fetched_date"] = max(end_date, last_fetched_date or end_date).strftime("%Y-%m-%d")
    save_state(XIRR_CASHFLOWS_STATE_FILE, state)
    log.info("%d cached statement entr(y/ies) in total.", len(cached))
    return list(cached.values())


def _parse_transaction_date(raw: str) -> date:
    return datetime.strptime(raw, "%Y-%m-%d").date()


def _cash_delta(t: dict) -> float:
    """Signed delta to the combined cash balance (the API's `amount` is already signed)."""
    if t["type"] in CASH_TYPES and t["account_type"] not in NON_CASH_ACCOUNT_TYPES:
        return t["amount"]
    return 0.0


def _invested_delta(t: dict) -> float:
    """Signed delta to the invested amount: PRINCIPAL entries of purchases (negative amount) increase it, those of
    repayments/sales (positive amount) decrease it. Deposits and withdrawals never touch it."""
    if t["type"] in CASH_TYPES and t["type"] != DEPOSIT_WITHDRAWAL_TYPE and t["account_type"] == PRINCIPAL_ACCOUNT_TYPE:
        return -t["amount"]
    return 0.0


def _report_unknown_types(transactions: list) -> None:
    unknown = {}
    for t in transactions:
        if t["type"] in CASH_TYPES or t["type"] in NEUTRAL_TYPES:
            continue
        count, total = unknown.get(t["type"], (0, 0.0))
        unknown[t["type"]] = (count + 1, total + t["amount"])
    report_unknown_flow_types(PLATFORM, {
        str(k): f"{count} ligne(s), {total:.2f} EUR - compté comme delta de cash nul, hors XIRR/rendement"
        for k, (count, total) in unknown.items()
    })


def _month_amounts(transactions: list, month_start: date, today: date) -> dict:
    gross_interest = bonus = tax = 0.0
    for t in transactions:
        if not (month_start <= _parse_transaction_date(t["date"]) <= today):
            continue
        if t["type"] in BONUS_TYPES:
            bonus += t["amount"]
        elif t["account_type"] in INTEREST_ACCOUNT_TYPES and t["type"] in CASH_TYPES:
            gross_interest += t["amount"]
        elif t["account_type"] == TAX_ACCOUNT_TYPE:
            tax -= t["amount"]
    return {"gross_interest": gross_interest, "bonus": bonus, "tax": tax}


def _lifetime_amounts(transactions: list) -> dict:
    return _month_amounts(transactions, date.min, date.max)


def _term_months(term) -> int | None:
    """Months of a {"value", "unit"} term object (MONTHS/DAYS/YEARS); None if unusable."""
    try:
        value = float((term or {}).get("value"))
    except (TypeError, ValueError):
        return None
    unit = str((term or {}).get("unit") or "MONTHS").upper()
    if unit.startswith("DAY"):
        return int(round(value * 12 / 365.25))
    if unit.startswith("YEAR"):
        return int(round(value * 12))
    return int(round(value))


def fetch_holdings(session: requests.Session) -> list:
    """Active holdings of "My investments" (securities, MAXI pools): [{"country", "amount", "rate", "remaining_months",
    "base_months"}]. Unusable rows are skipped with a warning."""
    holdings = []
    page = 1
    while True:
        body = {
            "page": page,
            "pageSize": PAGE_SIZE,
            "query": {
                "assetProductTypes": ["MAXI"],
                "countries": SHARES_COUNTRIES,
                "loanInitialTerms": SHARES_INITIAL_TERMS,
                "statuses": ["ACTIVE"],
                "sortOption": {"propertyName": "id", "direction": "DESC"},
            },
        }
        data = _post_json(session, MY_SHARES_URL, body)
        results = data.get("results") or []
        for row in results:
            amount = _to_float(row.get("currentSecurities")) * _to_float(row.get("currentFaceValue"))
            if amount <= 0:
                log.warning("Holding without a usable amount skipped (keys: %s).", sorted(row.keys()))
                continue
            rate = row.get("interestRatePerYear", row.get("rate"))
            holdings.append({
                "country": row.get("country"),
                "amount": amount,
                "rate": rate,
                "remaining_months": _term_months(row.get("remainingTerm")),
                "base_months": _term_months(row.get("initialTerm")),
            })
        total_records = data.get("totalRecords") or 0
        if not results or page * PAGE_SIZE >= total_records:
            break
        page += 1
    log.info("%d active holding(s) fetched.", len(holdings))
    return holdings


def _lender_and_country(raw_country) -> tuple[str, str | None]:
    """(name of the line in the sheets, French country name) of a holding."""
    country = french_country_name(raw_country) if raw_country else None
    if country and country not in LENDER_BY_COUNTRY:
        log.warning("No lending company known for '%s': the country is used as its name.", country)
    return LENDER_BY_COUNTRY.get(country, country or UNKNOWN_COUNTRY_LABEL), country


def lenders_from_holdings(holdings: list) -> list:
    """Per-lender invested totals [{"name", "country", "amount"}], the grouping key of the geographic repartition."""
    totals, countries = {}, {}
    for h in holdings:
        name, country = _lender_and_country(h["country"])
        totals[name] = totals.get(name, 0.0) + h["amount"]
        countries[name] = country
    return [
        {"name": name, "amount": round(amount, 2), **({"country": countries[name]} if countries[name] else {})}
        for name, amount in sorted(totals.items(), key=lambda item: item[1], reverse=True)
    ]


def aggregate_remaining_durations(holdings: list, rates: RateWeights) -> dict:
    """{lender: {(months, 0): amount}} and fills `rates` (weighted by amount, per lender and remaining term)."""
    result = {}
    for h in holdings:
        if h["remaining_months"] is None:
            log.warning("No remaining term for a holding of %.2f EUR - skipped in the 'durée' sheet.", h["amount"])
            continue
        name = _lender_and_country(h["country"])[0]
        term = (h["remaining_months"], 0)
        durations = result.setdefault(name, {})
        durations[term] = durations.get(term, 0.0) + h["amount"]
        base_term = (h["base_months"], 0) if h["base_months"] else None
        rates.add(name, term, h["amount"], h["rate"], base_term=base_term)
    return result


def _rename_country_history() -> None:
    """Moves the 'durée' / 'taux' histories recorded under a country name to its lending company: the sheets would
    otherwise keep a line for the country as long as its history is in the horizon."""
    renames = {country.casefold(): lender for country, lender in LENDER_BY_COUNTRY.items()}
    for history in (duration_status_history, rate_history):
        path = history.state_path(PLATFORM)
        days, names, runs = history.load_history(path)
        changed = False
        for entries in (names, *days.values(), *runs.values()):
            for old in renames.keys() & entries.keys():
                value = entries.pop(old)
                entries.setdefault(renames[old].casefold(), renames[old] if entries is names else value)
                changed = True
        if changed:
            history.save_history(path, days, names, runs)


def run(session: requests.Session | None = None) -> None:
    """Runs the full fetch + Google Sheet write.

    `session` lets a caller (twino_get_session.py, right after a real login) hand off an authenticated
    `requests.Session`; otherwise it is built from the TWINO_* environment variables."""
    if session is None:
        if not TWINO_HAZELCAST_SESSION_ID or not TWINO_CF_CLEARANCE:
            log.error(
                "TWINO_HAZELCAST_SESSION_ID and TWINO_CF_CLEARANCE (and TWINO_USER_AGENT) environment variables are required. %s",
                SESSION_EXPIRED_MESSAGE,
            )
            sys.exit(1)
        session = build_session()

    log.info("Starting Twino diversification run (pure HTTP, no Playwright).")

    # The live balances are the final cashflow of the XIRR; for a backfilled month they are backed out to the report date.
    current_month = is_current_month()
    today_date = get_report_date()
    real_today = date.today()
    month_start_date = today_date.replace(day=1)

    try:
        overview = retry_call(lambda: fetch_overview(session), "account overview")
        all_transactions = retry_call(
            lambda: get_cached_statement_transactions(session, max(today_date, real_today)), "statement history",
        )
    except Exception:
        log.exception("Failed to fetch Twino's overview/statement history - aborting rather than writing 0 to the Sheet.")
        sys.exit(1)

    holdings = None
    if current_month:
        # Own try/except: the holdings feed secondary sheets (pays/durée/taux), their failure must not fail the whole run.
        try:
            holdings = fetch_holdings(session)
            holdings_total = sum(h["amount"] for h in holdings)
            if abs(holdings_total - overview["invested_total"]) > 0.05:
                log.warning(
                    "Securities holdings add up to %.2f EUR but the invested total is %.2f EUR "
                    "(Flexi / claim rights / real estate / reserved amounts are not in 'My investments').",
                    holdings_total, overview["invested_total"],
                )
        except Exception:
            log.exception("Failed to fetch the holdings for the geographic/'durée'/'taux' sheets.")

    _report_unknown_types(all_transactions)

    month = _month_amounts(all_transactions, month_start_date, today_date)
    amounts = {
        "total": overview["invested_total"] + overview["cash_balance"],
        "gross_interest_received": month["gross_interest"],
        "net_interest_received": month["gross_interest"] - month["tax"],
        "withholding_tax": month["tax"],
        "bonus_cashback_contest": month["bonus"],
    }
    log.info(
        "This month's statement totals: gross_interest=%.2f EUR, tax=%.2f EUR, bonus=%.2f EUR.",
        month["gross_interest"], month["tax"], month["bonus"],
    )

    xirr_value = None
    cash_drag_xirr_contribution = None
    bonus_xirr_contribution = None
    taxes_xirr_contribution = None
    interest_xirr_contribution = None
    frais_xirr_contribution = 0.0  # no distinct fee category, see module docstring
    rendement_brut_value = None
    monthly_yield_shares: dict = {}

    dated_transactions = []
    for t in all_transactions:
        try:
            dated_transactions.append((_parse_transaction_date(t["date"]), t))
        except (KeyError, ValueError, TypeError):
            log.warning("Skipping a statement entry with an unparseable date: %r", t)
    cash_events = [(d, _cash_delta(t)) for d, t in dated_transactions]
    invested_events = [(d, _invested_delta(t)) for d, t in dated_transactions]

    if current_month:
        reconstructed_cash = sum(v for _, v in cash_events)
        if abs(reconstructed_cash - overview["cash_balance"]) > 0.05:
            log.warning(
                "Reconstructed wallet balance (%.2f EUR) != live cash balance (%.2f EUR) - "
                "statement history is likely incomplete or misclassified, XIRR may be wrong.",
                reconstructed_cash, overview["cash_balance"],
            )

    # Anchored on the LIVE balances for the real current month: bounds any misclassification drift to this month's events.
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

    # Same convention as Income Marketplace / Nectaro: the yield's denominator is last month's average balances.
    prev_month_end_date = month_start_date - timedelta(days=1)
    prev_month_start_date = prev_month_end_date.replace(day=1)
    avg_invested_prev_month = compute_time_weighted_average(invested_events, prev_month_start_date, prev_month_end_date)
    avg_non_invested_prev_month = compute_time_weighted_average(cash_events, prev_month_start_date, prev_month_end_date)

    cash_drag_brut_value = None
    if avg_invested_prev_month is not None and avg_invested_prev_month > 0:
        cash_weight = avg_non_invested_prev_month / (avg_non_invested_prev_month + avg_invested_prev_month)
        cash_drag_brut_value = cash_weight * (amounts["gross_interest_received"] / avg_invested_prev_month)
        log.info("Computed Cash drag: brut=%.4f%% (avg idle cash %.2f EUR).", cash_drag_brut_value * 100, avg_non_invested_prev_month)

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
            avg_total_balance_month, monthly_yield_steps, log=log, log_context=PLATFORM,
        )
        rendement_brut_value = sum(v for v in monthly_yield_shares.values() if v is not None)
        log.info(
            "Monthly gross-yield waterfall shares: Rendements %% brut=%.2f%% %r",
            rendement_brut_value * 100, {k: round(v * 100, 4) for k, v in monthly_yield_shares.items() if v is not None},
        )

    transactions_as_of = [t for d, t in dated_transactions if d <= today_date]
    if transactions_as_of:
        if today_date >= real_today:
            total_invested = overview["invested_total"]
            cash_value = overview["cash_balance"]
        else:
            # Backfill: back out every cash/invested movement after the report date from the live balances.
            total_invested = overview["invested_total"] - sum(v for d, v in invested_events if d > today_date)
            cash_value = overview["cash_balance"] - sum(v for d, v in cash_events if d > today_date)
            log.info("Backfilled account value as of %s: invested=%.2f EUR, cash=%.2f EUR.", today_date, total_invested, cash_value)
        total_account_value = total_invested + cash_value

        signed_cashflows = []
        deposit_dates = []
        for d, t in dated_transactions:
            if d > today_date or t["type"] != DEPOSIT_WITHDRAWAL_TYPE:
                continue
            # A deposit credits the wallet (+amount) but is a negative cashflow for the investor, a withdrawal the opposite.
            signed_cashflows.append((d, -t["amount"]))
            if t["amount"] > 0:
                deposit_dates.append(d)
        signed_cashflows.append((today_date, total_account_value))

        xirr_value = compute_xirr(signed_cashflows)
        if xirr_value is None:
            log.warning("Could not compute XIRR from %d cashflow(s) - XIRR row will not be updated.", len(signed_cashflows))
        else:
            log.info("Computed since-inception XIRR: %.2f%% (current total value %.2f EUR).", xirr_value * 100, total_account_value)
            lifetime = _lifetime_amounts(transactions_as_of)

            steps = [
                ("XIRR Intérêts", lifetime["gross_interest"]),
                ("XIRR Bonus", lifetime["bonus"]),
                ("XIRR Taxes", -lifetime["tax"]),
            ]
            if deposit_dates and total_invested > 0:
                since_inception_date = min(deposit_dates)
                avg_idle_cash_lifetime = compute_time_weighted_average(cash_events, since_inception_date, today_date)
                avg_invested_lifetime = compute_time_weighted_average(invested_events, since_inception_date, today_date)
                if avg_invested_lifetime is None or avg_invested_lifetime <= 0:
                    avg_invested_lifetime = total_invested
                cash_weight_lifetime = avg_idle_cash_lifetime / (avg_idle_cash_lifetime + avg_invested_lifetime)
                lifetime_yield_rate = lifetime["gross_interest"] / avg_invested_lifetime
                missed_earnings = cash_weight_lifetime * lifetime_yield_rate * (avg_idle_cash_lifetime + avg_invested_lifetime)
                steps = [
                    ("XIRR Intérêts", lifetime["gross_interest"] + missed_earnings),
                    ("XIRR Cash drag", -missed_earnings),
                    ("XIRR Bonus", lifetime["bonus"]),
                    ("XIRR Taxes", -lifetime["tax"]),
                ]
            waterfall_shares = compute_waterfall_xirr_shares(
                signed_cashflows[:-1], today_date, total_account_value, steps, log=log, log_context=PLATFORM,
            )
            bonus_xirr_contribution = waterfall_shares.get("XIRR Bonus")
            cash_drag_xirr_contribution = waterfall_shares.get("XIRR Cash drag")
            taxes_xirr_contribution = waterfall_shares.get("XIRR Taxes")
            interest_xirr_contribution = waterfall_shares.get("XIRR Intérêts")
            log.info(
                "XIRR Waterfall shares (since-inception): %r",
                {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
            )

    fill_current_month_amounts(platform=PLATFORM, amounts=amounts, skip_total=not current_month)

    bonus_breakdown = {
        "prélèvements": amounts["withholding_tax"],
        "Bonus": amounts["bonus_cashback_contest"],
    }
    if rendement_brut_value is not None:
        bonus_breakdown["Rendements % brut"] = rendement_brut_value
    for step_name in ("Intérêts brut %", "Cash drag brut %", "Bonus brut %", "Frais brut %", "Taxes brut %"):
        step_value = monthly_yield_shares.get(step_name)
        if step_value is not None:
            bonus_breakdown[step_name] = step_value
    for label, value in (
        ("XIRR", xirr_value),
        ("XIRR Bonus", bonus_xirr_contribution),
        ("XIRR Cash drag", cash_drag_xirr_contribution),
        ("XIRR Taxes", taxes_xirr_contribution),
        ("XIRR Frais", frais_xirr_contribution),
        ("XIRR Intérêts", interest_xirr_contribution),
        (INVESTED_BALANCE_LABEL, avg_invested_balance),
        (NON_INVESTED_BALANCE_LABEL, avg_non_invested_balance),
    ):
        if value is not None:
            bonus_breakdown[label] = value

    fill_current_month_bonus_breakdown(platform=PLATFORM, breakdown=bonus_breakdown)

    if current_month and holdings is not None:
        fill_geographic_repartition_amounts(lenders_from_holdings(holdings), platform=PLATFORM)
        fill_geographic_repartition_uninvested_amount(PLATFORM, overview["cash_balance"])

        duration_rates = RateWeights()
        remaining_durations = aggregate_remaining_durations(holdings, duration_rates)
        _rename_country_history()
        try:
            fill_remaining_duration_amounts(PLATFORM, remaining_durations, rates=duration_rates, reclassify_buyback=False)
        except Exception:
            log.exception("Failed to update the 'durée' sheet for Twino.")
        else:
            # Only when the durations were filled: an empty `duration_rates` would wipe the base-term rows of "taux".
            try:
                fill_rate_amounts(PLATFORM, duration_rates)
            except Exception:
                log.exception("Failed to update the 'taux' sheet for Twino.")


if __name__ == "__main__":
    run()
