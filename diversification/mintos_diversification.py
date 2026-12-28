"""Mintos loan portfolio fetcher (this month's interest + invested total).

Same family as bricks_diversification.py / monefit_diversification.py: pure
`requests` (no Playwright at runtime), reads the account's invested total,
its loans-vs-obligations OUTSTANDING split, and this calendar month's
interest received (also split loans-vs-obligations) / withholding tax, then
hands them to fill_current_month_amounts_with_labels() /
fill_geographic_repartition_amounts() (see google_sheet.py) so they can be
filled into the Google Sheet. No email is sent - same as the other
diversification scripts.

Sheet layout note (added 2026-07-29): Mintos' block in the "Crowdlending"
section was split by hand from a single merged "intérêts brut" row (right
below the "Mintos" row) into 4 individually-labeled sub-rows: "en cours
prêts", "en cours obligations", "intérêts brut prêts", "intérêts brut
obligations" (verified live at rows 47-51 of the "dashboard 2026" sheet).
"encours total" (the aggregate `invested` figure) is unaffected and still
written directly onto the "Mintos" row itself, same as before - only the
row(s) below it changed shape, hence the switch from
fill_current_month_amounts() (which hardcodes "the row right below the
platform is a single merged interest row") to
fill_current_month_amounts_with_labels() (label-matched, like
fill_current_month_bonus_breakdown()).

Why pure `requests` here (unlike an earlier Playwright-based version of
this file): Mintos's DATA endpoints (see below) are NOT bot-protected at
all - a plain authenticated HTTP request works with zero extra headers
beyond a CSRF token that's readable straight out of the server-rendered
HTML (no JS execution needed - confirmed live on 2026-07-24 with a plain
`requests.get()`, no browser). The LOGIN step, however, is gated by Google
reCAPTCHA Enterprise (site key `6Ldx1tcpAAAAAHgB7BUqc2A4h1Jn8ECfq416N2wT`)
which sometimes shows an explicit interactive puzzle (confirmed live via
real test logins - it's adaptive/risk-based, not deterministic, and more
likely to trigger from a datacenter/CI IP than a residential one). Since
CAPTCHAs are never programmatically solved/bypassed (repo security policy),
login is handled OUT OF BAND by mintos_get_session.py - a separate helper that
runs by hand locally or in the "mintos" jobs of diversification-protected.yml, where the
runner goes through Cloudflare WARP (plain datacenter IPs got the puzzle 7 times
out of 7, WARP none out of 2 - WARP only changes the IP, it solves nothing) and
a chain of retries on new runners covers the rest; see that file's docstring. This script
only ever does the (unprotected) DATA-fetching part, authenticating with the
two session cookies that helper prints.

Session cookies (MINTOS_PHPSESSID / MINTOS_MW_SESSION_ID env vars): Mintos
renews these on every authenticated request (a fresh `Set-Cookie` with a
later `Expires` was observed on every API call tested on 2026-07-24), so as
long as this script runs at least once within roughly 15 minutes of the
last use, the session should keep sliding forward indefinitely without
needing mintos_get_session.py to be re-run. If the cookies are missing/
stale, run() fails fast with a clear message instead of silently doing
nothing.

Data endpoints (all verified live on 2026-07-24 against a real authenticated
account, currency EUR = Mintos's numeric ISO 4217 id 978):

- `GET /webapp/api/marketplace-api/v1/accounts/978` -> NESTED fields, e.g.
  `{"invested": {"currency": "EUR", "amount": "836.40..."}, "available":
  {...}, ...}` - "invested" is this account's total loans portfolio value
  (matches the "Prêts" figure on the Portfolio Dashboard). Still used as-is
  for the "encours total" figure (unchanged by the 2026-07-29 split below).
- `GET /webapp/api/marketplace-api/v1/user/overview/currency/978` ->
  `{"total": {"value": ...}, "loans": {"value": ...}, "bonds": {"value":
  ...}, "realEstate": {...}, "etf": {...}, "smartCash": {...},
  "fundraising": {...}, "cryptoEtp": {...}, "singleStock": {...},
  "singleEtf": {...}}` (verified live 2026-07-29; cross-checked identity
  `total.value == loans.value + bonds.value + realEstate.value + ... +
  available_cash`, exact match on a real account). Used here for the
  "en cours prêts" / "en cours obligations" outstanding split
  (`fetch_portfolio_split()`); the other categories were 0 on the account
  tested and are not currently folded into either bucket.
- `GET /webapp/api/marketplace-api/v1/accounts/978/portfolio-distributions`
  -> `{"loanOriginators": {"distribution": [{"name": "ID Finance", "total":
  {"currency": "EUR", "amount": "169.34..."}, "count": 51}, ...]},
  "countries": {"distribution": [...]}, ...}` - per-LOAN-originator invested
  amounts (`fetch_loan_originator_breakdown()`); names have no date suffix.
- `GET /webapp/api/bonds-api/v3/investments/current` -> `{"items": [
  {"bondName": "ID Finance Sep 2028", "investedAmount": {"amount": "214.0"},
  ...}, ...]}` (verified live 2026-07-29) - per-BOND-issuer invested amounts
  (`fetch_bond_issuer_breakdown()`); `bondName` has a trailing maturity
  month+year stripped off (`_BOND_NAME_DATE_SUFFIX`) to get the plain
  issuer name, matching the loan originators' naming.
  The same issuer can appear in both lists (e.g. "ID Finance" held as both
  a loan and a bond) - run() merges them by name (summed) before writing to
  the Sheet, so each issuer gets a single combined row. Both are written to
  the "Répartition géographique" section, one row per merged issuer, right
  below the "Mintos" aggregate row and above the next platform's own row
  (verified live 2026-07-29 against the "ID Finance"/"Evergreen Finance"
  rows already present there) - same per-originator pattern as Swaper.
- This month's interest/withholding tax: `GET /fr/account-statement/` (the
  plain HTML page, no JS needed) embeds a per-session `csrfToken` directly
  in its server-rendered markup (regex-extracted below); `POST
  /webapp/api/fr/account-statement/summary/` (note the locale segment in the
  path) as `application/x-www-form-urlencoded` with body
  `account_statement_filter[currency]=978&account_statement_filter
  [fromDate]=<DD.MM.YYYY>&account_statement_filter[toDate]=<DD.MM.YYYY>`,
  requiring headers `X-Requested-With: XMLHttpRequest` and `Anti-Csrf-Token:
  <token>`. Response body: `{"data": {"summary": {"statementEntryGroups":
  {"<type_id>": "<net amount for that type over the period>", ...},
  "types": {"<type_id>": "<French label>", ...}, ...}}}` - e.g. type 17 =
  "Intérêt perçu" (interest received), type 46 = "Intérêts perçus sur le
  rachat de prêt" (interest received on loan buyback - also real interest,
  added to the gross total), type 137 = "Prélèvement à la source"
  (withholding tax, reported as a NEGATIVE amount). Matched here by the
  French label text (case-insensitive substring), not the numeric type id
  directly, in case the id mapping ever shifts - mirrors
  afranga_diversification.py's own label-based matching convention. The
  account's withholding tax rate is 5% (confirmed via the
  `individualWithholdingTax` field on the user profile API, and matches the
  Sheet's own "Mintos (Impôts à la source 5%)" row label).

  Loans vs. obligations interest split (added 2026-07-29, for type ids 17,
  46, 130, 163, 151, 143, 172, 174, 179 among others): any interest-matching
  label that ALSO contains "obligata"/"obligation" (e.g. type 151 "Revenus
  des intérêts sur les obligations", type 143 "Intérêts obligataires sur le
  rapprochement du transit") is bucketed as "intérêts brut obligations";
  everything else interest-matching (loans, loan buyback, pending-payment
  interest, real estate, Smart Cash, etc.) is bucketed as "intérêts brut
  prêts" - a deliberate catch-all so the two Sheet columns always sum to
  the FULL gross interest for the period, instead of silently dropping any
  product type this repo doesn't explicitly know about.

Also computes a since-inception XIRR (money-weighted return) plus this
month's Cash drag and the XIRR Bonus / XIRR Cash drag / XIRR Taxes/Frais
pie-chart shares - added 2026-08-14 per explicit user request, mirroring
Afranga/Swaper/Lendermarket/PeerBerry/Loanch's own XIRR blocks. Unlike the
aggregated 'summary' endpoint above, the Account Statement page
(https://www.mintos.com/fr/account-statement/) also backs a real
per-transaction dated ledger, found via a real browser network capture
(login automated with MINTOS_EMAIL/PASSWORD/TOTP_SECRET from .env):

    POST https://www.mintos.com/webapp/api/fr/v2/account-statement/page/
    (same csrfToken/Anti-Csrf-Token mechanism as the summary endpoint),
    body `account_statement_filter[currency]=978&...[fromDate]=DD.MM.YYYY&
    ...[toDate]=DD.MM.YYYY&...[maxResults]=100(&...[cursor]=<opaque>)`
    -> `{"data": {"nextCursor": "<opaque base64, absent on the final
    page>", "accountStatements": [{"transactionId", "date": "DD.MM.YYYY",
    "details": "ID de transaction : ... -  Dépôts" | "... (Prêt <a ...>
    ...</a>) Investissement" | "... Intérêt perçu" | "... Tax withholding"
    | ... (HTML-wrapped loan link plus a trailing French/English action
    label - see _extract_action_label()), "turnover": "<already SIGNED for
    its cash-balance impact>", "balance": "<the account's REAL uninvested
    cash/wallet balance right after this transaction>", "currency",
    "loanIdentifier", "isin"}, ...]}, "errors": [], "error_count": 0}`.

    Verified live 2026-08-14: `maxResults` is silently capped at 100 (110+
    falls back to a 20-row default, no error) and `fromDate` is rejected
    below MIN_STATEMENT_DATE (2025-01-01 for this account - the
    account-statement backend's own earliest available date, not
    necessarily the account's real inception). Entries are returned
    OLDEST-first (unlike PeerBerry/Loanch's newest-first APIs) with a
    forward-only opaque `cursor` - present on every full page, ABSENT on
    the final (possibly partial) page. get_cached_transactions() therefore
    resumes pagination from the last cursor seen on a PREVIOUS run (saved
    in XIRR_CASHFLOWS_STATE_FILE) and de-dupes by `transactionId`, instead
    of Loanch's "stop at an already-cached id" trick (which only works
    newest-first).

    The very last entry's `balance` was confirmed live to exactly match
    accounts/978's `available.amount` at the same instant - i.e. `balance`
    IS the account's real uninvested-cash figure after each transaction, so
    compute_average_idle_cash() can build the day-weighted average directly
    from it (forward-filling on days without a transaction) instead of
    reconstructing a running balance from signed deltas off a separate
    opening-balance anchor (unlike PeerBerry/Loanch/Swaper).

    Only "Dépôts" (deposit) / "Retrait" (withdrawal) rows are true EXTERNAL
    cashflows for XIRR - every other observed label (Investissement,
    Principal perçu, Intérêt perçu and their many Agreement
    Amendment/Rebuy Purpose Buyback/Agreement Prolongation/"Autre"/"The
    loan was repurchased..." prefixed variants, Tax withholding, bond
    interest/capital-increase rows) is an INTERNAL movement between cash
    and the invested portfolio - ignored for the cashflow list, but still
    reflected via `balance` for Cash drag. No "Bonus"-style transaction has
    ever occurred on this account (verified live against the account's full
    2025-01-01-to-date history) - _is_bonus() is a defensive keyword-only
    catch-all (same conservative-but-untested pattern as PeerBerry's
    REFERRAL_FEE/INVESTMENT_SALE_FEE), and the XIRR Taxes/Frais share
    reuses the already-verified gross/net/withholding-tax split from
    fetch_statement_totals() (generalized 2026-08-14 from
    fetch_current_month_statement_totals(), same pattern as
    peerberry_diversification.fetch_statement_summary()) over the
    since-inception range, instead of re-deriving it from the ledger a
    second time.

Added 2026-08-19: XIRR Intérêts, the counterfactual XIRR share attributable
to real net interest received (mirrors loanch_diversification.py's/
bienpreter_diversification.py's/afranga_diversification.py's/
iuvo_diversification.py's/lendermarket_diversification.py's own XIRR
Intérêts blocks). Unlike Loanch (no gross/withholding-tax split at all, so
"net interest" there is just the raw "Paid interest" ledger sum), Mintos
DOES have a genuine gross/withholding-tax split
(fetch_statement_totals()'s "gross_interest_received"/"withholding_tax",
5% rate) - so "lifetime net interest" here is
`lifetime_statement_totals["gross_interest_received"] -
lifetime_statement_totals["withholding_tax"]`, reusing the same
`lifetime_statement_totals` dict already fetched (once, since-inception)
for the Cash drag/XIRR Taxes-Frais block just above it, not recomputed a
second time. Same reasoning as the other platforms: "Intérêts" was
previously only ever a RESIDUAL (XIRR - XIRR Bonus - XIRR Cash drag - XIRR
Taxes/Frais) on the spreadsheet/dashboard side, which can legitimately go
negative or misleading depending on the other shares' relative size - XIRR
Intérêts instead gives a genuine, independently-measured figure (same
category of computation as Bonus/Cash drag/Taxes, not a derived leftover),
so the two can be compared/sanity-checked against each other on the
sheet/dashboard side.

Added 2026-09-07: the whole XIRR pie-chart block (Cash drag, XIRR, XIRR
Intérêts, XIRR Bonus, XIRR Cash drag, XIRR Taxes/Frais) can now ALSO be
computed for a BACKFILLED (past) month, not just the live current one -
mirroring afranga_diversification.py's own backfill port. New
`reconstruct_outstanding()`/`_outstanding_delta_for_entry()` replay the
ledger's own `turnover`/`details` fields to reconstruct the loans+bonds
outstanding balance as of an arbitrary past `end_date` (deposits/
withdrawals are external, neutral; a negative-turnover row is money
invested, a positive-turnover row is either interest/tax/bonus income
(neutral) or a principal/capital return, decided by the label text - see
`_outstanding_delta_for_entry()`'s own docstring for the full reasoning
and its "not fully verified live" caveat), `_wallet_balance_as_of()` reads
the wallet balance directly off the last ledger row at/before that date
(same trick `compute_average_idle_cash()` already uses), and
`compute_xirr_block_as_of()` ties it all together (mirrors
afranga_diversification.compute_xirr_block_as_of() closely). The
account-statement ledger fetch (`get_cached_transactions()`) now runs
unconditionally (was gated behind `if current_month:`) so a backfill run
can reconstruct up to that past date too. "en cours prêts"/"en cours
obligations"/"total" stay current-month-only as before (genuinely no
historical-outstanding endpoint exists, unrelated to this XIRR change).

FIXED 2026-09-08 (same day, twice): a version shipped earlier the same day
excluded bonds entirely from this whole XIRR block (terminal valuation +
gross interest/withholding tax), keeping the FULL deposit/withdrawal
cashflows unchanged - since deposits fund both loans AND bonds, this
silently understated the account's terminal value by the whole bonds
position while still counting the cash that bought it, making XIRR
persistently/artificially negative for any month on an account holding
bonds (confirmed against a real account: reported XIRR -11.7% vs. the
correct +9.8% once bonds were added back). Reverted the same day: bonds
are included again everywhere in this block (reconstruct_outstanding(),
compute_average_balances(), run(), compute_xirr_block_as_of()) - the
bond-classification heuristic (`"obligat" in details`) that motivated the
original exclusion was itself already verified accurate against the real
ledger, so there was no remaining reason to exclude bonds' real value.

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
single "XIRR Taxes/Frais" share into "XIRR Taxes" (the real, genuine 5%
withholding tax) and "XIRR Frais" - Mintos has no distinct platform-fee
concept beyond that withholding tax, so "XIRR Frais" is hardcoded to 0.0,
not computed via Shapley.

UPDATE 2026-12-16 (full audit of the 165 statement types Mintos lists, live
ledger of 10 223 rows): the old keyword matching ("inter"/"prime"/...) is
replaced by classify_statement_label(), an explicit classification of
the type labels (interest on loans/bonds, tax, bonus, fee, principal,
deposit/withdrawal). It fixes "Tax withheld" (missed as tax),
"Décote/prime sur le marché secondaire obligataire" (was a bonus), "Activation
Campaign" (missed as bonus) and the accounting types whose name contains
"inter" (accumulation/charge-off/reversal rows, counted as interest).
Investor-side fee types (service, secondary market, FX, inactivity, Smart
Cash, Core, closure...) are now summed as "fees" and feed "Frais brut %"/"XIRR
Frais" (none seen so far). Any other type with a non-zero amount is
reported as unknown (log.warning + e-mail, see shared/flow_types.py) and left
out of the interest/tax/fee/bonus sums instead of being silently dropped.


run() accepts an optional pre-built `requests.Session` (see
mintos_get_session.py) for a one-shot "log in by hand, then let this take
over" flow - the env vars below are only required when calling run() with
no session (the normal scheduled/headless case).

Required env vars:
    MINTOS_PHPSESSID, MINTOS_MW_SESSION_ID -> session cookies, see
                                               mintos_get_session.py
    GOOGLE_SHEET_ID, GOOGLE_CREDENTIALS     -> used to write this month's
                                               totals to the Google Sheet via
                                               fill_current_month_amounts_with_labels()
                                               (see google_sheet.py)
"""

import os
import re
import sys
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path

import requests
from dotenv import load_dotenv

from shared.duration_status_history import BUYBACK_WINDOW_DAYS
from shared.flow_types import report_unknown_flow_types
from shared.google_sheet import (
    buyback_days_for,
    fill_current_month_amounts_with_labels,
    fill_current_month_bonus_breakdown,
    fill_geographic_repartition_amounts,
    fill_geographic_repartition_uninvested_amount,
    fill_remaining_duration_amounts,
    default_after_late_days,
    country_name_key,
    french_country_name,
    with_countries,
)
from shared.rate_sheet import fill_rate_amounts
from shared.remaining_duration import RateWeights, base_term_between, overdue_months_and_days, remaining_months_and_days
from shared.report_date import get_report_date, is_current_month
from shared.state import load_state, save_state
from shared.weighted_average import INVESTED_BALANCE_LABEL, NON_INVESTED_BALANCE_LABEL, compute_time_weighted_average
from shared.monthly_yield_waterfall import compute_monthly_yield_shares
from shared.xirr import compute_xirr
from shared.xirr_waterfall import compute_waterfall_xirr_shares

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("mintos_diversification")

ACCOUNT_STATEMENT_PAGE_URL = "https://www.mintos.com/fr/account-statement/"
ACCOUNT_STATEMENT_SUMMARY_URL = "https://www.mintos.com/webapp/api/fr/account-statement/summary/"
# Per-transaction dated ledger backing the Account Statement page's own
# table (verified live 2026-08-14, see module docstring's XIRR/Cash drag
# section) - NOT the aggregated 'summary' endpoint above.
ACCOUNT_STATEMENT_ITEMS_URL = "https://www.mintos.com/webapp/api/fr/v2/account-statement/page/"
CURRENCY_ID = 978  # ISO 4217 numeric code for EUR
ACCOUNT_URL = f"https://www.mintos.com/webapp/api/marketplace-api/v1/accounts/{CURRENCY_ID}"
PORTFOLIO_DISTRIBUTIONS_URL = f"https://www.mintos.com/webapp/api/marketplace-api/v1/accounts/{CURRENCY_ID}/portfolio-distributions"
ACCOUNT_OVERVIEW_URL = f"https://www.mintos.com/webapp/api/marketplace-api/v1/user/overview/currency/{CURRENCY_ID}"
BONDS_INVESTMENTS_URL = "https://www.mintos.com/webapp/api/bonds-api/v3/investments/current"
LOAN_INVESTMENTS_URL = "https://www.mintos.com/webapp/api/marketplace-api/v1/user/note-series/investments/current"
LENDERS_URL = "https://www.mintos.com/webapp/api/marketplace-api/v1/lenders"
NOTE_SERIES_URL = "https://www.mintos.com/webapp/api/marketplace-api/v1/note-series/{isin}"
NOTE_SERIES_PAYMENT_SCHEDULE_URL = NOTE_SERIES_URL + "/payment-schedule"
NOTE_SERIES_LOANS_URL = NOTE_SERIES_URL + "/loans"
NOTE_SERIES_WORKERS = 6
LOAN_INVESTMENTS_PAGE_SIZE = 300
PLATFORM_LABEL = "Mintos"

# Bond names include a trailing maturity month+year, e.g. "ID Finance Sep
# 2028" - stripped to get the plain issuer name ("ID Finance") so it can be
# merged with the same issuer's loan originator entry.
_BOND_NAME_DATE_SUFFIX = re.compile(r"\s+[A-Za-z\u00c0-\u00ff]{3,5}\.?\s+\d{4}$")

# Verified live 2026-08-14: Mintos rejects any 'fromDate' earlier than this
# for this account ("Cette valeur doit être supérieure ou égale à 1 janv.
# 2025") - the account-statement backend's own earliest available date.
MIN_STATEMENT_DATE = date(2025, 1, 1)
# Server silently caps at 100 rows/page no matter what's requested
# (verified live: 110+ silently fell back to a 20-row default, no error).
TRANSACTIONS_PAGE_SIZE = 100
# Cache of every account-statement row ever fetched, plus the cursor to
# resume pagination from next run (see get_cached_transactions() below).
XIRR_CASHFLOWS_STATE_FILE = Path(__file__).parent / "mintos_xirr_cashflows_state.json"
XIRR_CASHFLOWS_STATE_DEFAULT = {"all_entries": [], "resume_cursor": None}
# {isin: originator} (see update_isin_originators()).
ISIN_ORIGINATORS_STATE_FILE = Path(__file__).parent / "mintos_isin_originators_state.json"
# Ledger label (the ledger's details are HTML-wrapped, so a substring) of the principal received from a loan the originator
# bought back for a late payment (see bought_back_amounts()).
REBUY_BUYBACK_PRINCIPAL_LABEL = "Rebuy Purpose Buyback: Principal"

_ACTION_LABEL_HTML_TAG = re.compile(r"<[^>]+>")

MINTOS_PHPSESSID = os.environ.get("MINTOS_PHPSESSID")
MINTOS_MW_SESSION_ID = os.environ.get("MINTOS_MW_SESSION_ID")
# Session shared by the invest bot and the report (mintos_get_session.py), so that only an expired one costs a login.
SESSION_STATE_FILE = Path(__file__).resolve().parent.parent / "monitors" / "mintos_invest_session_state.json"

SESSION_EXPIRED_MESSAGE = (
    "Mintos session looks expired or invalid (got redirected to /login or an "
    "auth error). Run `python -m diversification.mintos_get_session` to log "
    "in again (it is also what the \"mintos\" jobs of diversification-protected.yml run, "
    "behind Cloudflare WARP); locally, solve the CAPTCHA by hand if one "
    "appears."
)


def build_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0"})
    s.cookies.set("PHPSESSID", MINTOS_PHPSESSID, domain="www.mintos.com", path="/")
    s.cookies.set("MW_SESSION_ID", MINTOS_MW_SESSION_ID, domain="www.mintos.com", path="/")
    return s


def _check_authenticated(r: requests.Response) -> None:
    if r.status_code in (401, 403) or "/login" in r.url:
        raise RuntimeError(SESSION_EXPIRED_MESSAGE)


def check_session(session: requests.Session) -> dict:
    """Account summary of a session that is still fully usable, to decide whether to log in again. The accounts
    endpoint alone is not enough: it can keep accepting a session the site's pages refuse (seen 2026-12-28)."""
    summary = fetch_account_summary(session)
    get_csrf_token(session)
    return summary


def fetch_account_summary(session: requests.Session) -> dict:
    """Fetch this account's total invested (loans) amount and its
    uninvested "available" cash balance ("non investi"). See module
    docstring for the verified (nested) 'invested'/'available' fields."""
    log.info("GET %s (fetching account summary)...", ACCOUNT_URL)
    r = session.get(ACCOUNT_URL, timeout=20)
    log.info("GET accounts/%s: status=%s", CURRENCY_ID, r.status_code)
    _check_authenticated(r)
    if not r.ok:
        raise RuntimeError(f"Accounts endpoint returned status {r.status_code}")

    data = r.json() or {}
    invested = (data.get("invested") or {}).get("amount")
    if invested is None:
        raise RuntimeError(f"Could not find 'invested.amount' in the accounts response: {data!r}")
    available = (data.get("available") or {}).get("amount")

    try:
        invested = float(invested)
        available = float(available) if available is not None else 0.0
    except (TypeError, ValueError):
        raise RuntimeError(f"Could not parse 'invested.amount'/'available.amount' out of {data!r}.")

    return {"invested": invested, "available": available}


def fetch_portfolio_split(session: requests.Session) -> dict:
    """Fetch the loans-vs-bonds (obligations) OUTSTANDING split from the
    Overview page's own summary endpoint (verified live 2026-07-29):
    `GET /webapp/api/marketplace-api/v1/user/overview/currency/978` ->
    `{"total": {"value": <account total incl. uninvested cash>}, "loans":
    {"value": ...}, "bonds": {"value": ...}, "realEstate": {...}, "etf":
    {...}, "smartCash": {...}, "fundraising": {...}, "cryptoEtp": {...},
    "singleStock": {...}, "singleEtf": {...}}` - only "loans"/"bonds" are
    used here (both 0 for the other categories on this account as of
    writing - if this account ever invests in real estate/ETF/smart cash/
    etc., those amounts would currently not be reflected in either the
    'en cours prêts' or 'en cours obligations' Sheet rows, since the user
    only asked for a prêts/obligations split)."""
    log.info("GET %s (fetching loans/bonds outstanding split)...", ACCOUNT_OVERVIEW_URL)
    r = session.get(ACCOUNT_OVERVIEW_URL, timeout=20)
    log.info("GET user/overview: status=%s", r.status_code)
    _check_authenticated(r)
    if not r.ok:
        raise RuntimeError(f"Overview endpoint returned status {r.status_code}")

    data = r.json() or {}
    try:
        loans = float((data.get("loans") or {}).get("value", 0))
        bonds = float((data.get("bonds") or {}).get("value", 0))
    except (TypeError, ValueError):
        raise RuntimeError(f"Could not parse loans/bonds 'value' out of {data!r}.")

    log.info("Portfolio split: loans=%.2f EUR, bonds=%.2f EUR", loans, bonds)
    return {"loans": loans, "bonds": bonds}


def fetch_loan_originator_breakdown(session: requests.Session) -> list:
    """Fetch the per-loan-originator invested EUR breakdown (loans only -
    see fetch_bond_issuer_breakdown() for bonds), written per-originator to
    the Sheet's 'Répartition géographique' section under the 'Mintos' row
    (see module docstring)."""
    log.info("GET %s (fetching loan originator breakdown)...", PORTFOLIO_DISTRIBUTIONS_URL)
    r = session.get(PORTFOLIO_DISTRIBUTIONS_URL, timeout=20)
    log.info("GET portfolio-distributions: status=%s", r.status_code)
    if not r.ok:
        log.warning("Portfolio-distributions endpoint returned status %s - skipping.", r.status_code)
        return []

    data = r.json() or {}
    distribution = (data.get("loanOriginators") or {}).get("distribution") or []
    originators = []
    for item in distribution:
        name = item.get("name")
        try:
            amount = round(float((item.get("total") or {}).get("amount", 0)), 2)
        except (TypeError, ValueError):
            continue
        originators.append({"originator": name, "outstanding": amount})
    return originators


def fetch_bond_issuer_breakdown(session: requests.Session) -> list:
    """Fetch the per-bond-issuer invested EUR breakdown from the Bonds
    page's own current-investments endpoint (verified live 2026-07-29):
    `GET /webapp/api/bonds-api/v3/investments/current` -> `{"items": [
    {"bondName": "ID Finance Sep 2028", "investedAmount": {"amount": ...}},
    ...]}`. `bondName`'s trailing maturity month+year is stripped
    (_BOND_NAME_DATE_SUFFIX) to match the loan originators' plain naming,
    e.g. "ID Finance" - so the same issuer appearing in both loans and
    bonds can be merged (summed) into one Sheet row (see run())."""
    params = {"sorting[field]": "maturityDate", "sorting[order]": "asc", "pagination[limit]": "100"}
    log.info("GET %s (fetching bond issuer breakdown)...", BONDS_INVESTMENTS_URL)
    r = session.get(BONDS_INVESTMENTS_URL, params=params, timeout=20)
    log.info("GET bonds-api/investments/current: status=%s", r.status_code)
    if not r.ok:
        log.warning("Bonds investments endpoint returned status %s - skipping.", r.status_code)
        return []

    data = r.json() or {}
    issuers = []
    for item in data.get("items") or []:
        name = _BOND_NAME_DATE_SUFFIX.sub("", item.get("bondName") or "").strip()
        try:
            amount = round(float((item.get("investedAmount") or {}).get("amount", 0)), 2)
        except (TypeError, ValueError):
            continue
        issuers.append({"originator": name, "outstanding": amount})
    return issuers


def _parse_maturity_date(value) -> date | None:
    """Exact maturity date from an API value: epoch milliseconds/seconds,
    ISO "YYYY-MM-DD[...]" or "dd.mm.yyyy". None if unusable."""
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000 if value > 1e11 else value).date()
    if isinstance(value, str):
        match = re.match(r"(\d{4})-(\d{2})-(\d{2})", value.strip())
        if match:
            return date(*(int(g) for g in match.groups()))
        match = re.match(r"(\d{2})\.(\d{2})\.(\d{4})", value.strip())
        if match:
            day, month, year = (int(g) for g in match.groups())
            return date(year, month, day)
    return None


def _money(value) -> float:
    if isinstance(value, dict):
        value = value.get("amount")
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _percent(value):
    """Annual rate in percent from an API value (number or numeric string), None if absent/unreadable."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def fetch_originator_countries(session: requests.Session, loan_investments: list | None = None, bond_issuers=()) -> dict:
    """{country_name_key(originator): country (French name)} from `GET .../v1/lenders` (public, verified live 2026-12-01:
    each lending company has `country.iso` and a `groupId`). The Sheet's rows are per lender GROUP (the name of
    portfolio-distributions), so a group whose companies all sit in ONE country gets that country. For a multi-country
    group (Mogo, Creditstar, ID Finance...) the country of the companies actually held is used (`loan_investments`,
    see fetch_loan_investments()), when they are all in one country; otherwise the group is left out so that it is
    reported instead of being given a wrong country. Groups that also hold bonds (`bond_issuers`) only use the
    group-wide rule, a bond's issuing company being unknown. Best effort: {} on any error."""
    try:
        r = session.get(PORTFOLIO_DISTRIBUTIONS_URL, timeout=20)
        distribution = ((r.json() or {}).get("loanOriginators") or {}).get("distribution") or [] if r.ok else []
        group_names = {str(item.get("id")): item.get("name") for item in distribution}
        r = session.get(LENDERS_URL, timeout=20)
        if not r.ok:
            raise RuntimeError(f"status {r.status_code}")
        lenders = (r.json() or {}).get("items") or []
    except Exception:
        log.exception("Could not fetch Mintos' lender countries.")
        return {}

    countries_by_group = {}
    identifiers = {}
    country_by_company = {}
    for lender in lenders:
        group_id = str(lender.get("groupId"))
        iso = ((lender.get("country") or {}).get("iso") or "").upper()
        country = french_country_name(iso) if iso else None
        countries_by_group.setdefault(group_id, set()).add(country)
        identifiers[group_id] = lender.get("lenderGroupIdentifier")
        country_by_company[str(lender.get("id"))] = country

    result = {}
    for group_id, countries in countries_by_group.items():
        if len(countries) != 1 or None in countries:
            continue
        country = next(iter(countries))
        for name in (group_names.get(group_id), identifiers.get(group_id)):
            if name:
                result[country_name_key(name)] = country

    bond_keys = {country_name_key(name) for name in bond_issuers}
    held = {}
    for investment in loan_investments or []:
        key = country_name_key(investment.get("originator"))
        if key and key not in bond_keys and investment.get("amount", 0) > 0 and investment.get("company_id"):
            held.setdefault(key, set()).add(country_by_company.get(investment["company_id"]))
    for key, countries in held.items():
        if len(countries) == 1 and None not in countries:
            result[key] = next(iter(countries))
    return result


def _loan_originator_names_by_company(session: requests.Session) -> dict:
    """{lenderCompanyId: originator name as shown by the portfolio
    distribution}. An investment only carries its lender company id (and a
    per-product `lenderName`, e.g. "Evergreen (discount)"), while
    portfolio-distributions groups by lender *group id* under the group's
    name ("Evergreen Finance"); `GET .../v1/lenders` links company -> group."""
    r = session.get(PORTFOLIO_DISTRIBUTIONS_URL, timeout=20)
    _check_authenticated(r)
    distribution = ((r.json() or {}).get("loanOriginators") or {}).get("distribution") or []
    group_names = {str(item.get("id")): item.get("name") for item in distribution}
    r = session.get(LENDERS_URL, timeout=20)
    _check_authenticated(r)
    if not r.ok:
        raise RuntimeError(f"Lenders endpoint returned status {r.status_code}")
    return {
        str(lender.get("id")): group_names.get(str(lender.get("groupId")))
        for lender in (r.json() or {}).get("items") or []
    }


def fetch_loan_investments(session: requests.Session) -> list:
    """Every current loan investment in bulk (verified live 2026-10-16):
    `POST /webapp/api/marketplace-api/v1/user/note-series/investments/current`
    (needs the `Anti-Csrf-Token` header, see get_csrf_token()), paginated
    300 at a time via `pagination.hasNextPage`. Each item has the exact
    `maturityDate` and `investedAmount` (outstanding principal, same basis
    as the geo sheet's portfolio-distributions totals).
    Returns [{"originator", "amount", "maturity"}] with the originator named
    as in fetch_loan_originator_breakdown() (falls back to `lenderName`)."""
    headers = {"Anti-Csrf-Token": get_csrf_token(session)}
    names = _loan_originator_names_by_company(session)
    investments = []
    page = 0
    while True:
        page += 1
        body = {
            "currency": CURRENCY_ID,
            "pagination": {"maxResults": LOAN_INVESTMENTS_PAGE_SIZE, "page": page},
            "sorting": {"sortField": "maturityDate", "sortOrder": "ASC"},
        }
        r = session.post(LOAN_INVESTMENTS_URL, json=body, headers=headers, timeout=30)
        _check_authenticated(r)
        if not r.ok:
            raise RuntimeError(f"Loan investments endpoint returned status {r.status_code}")
        data = r.json() or {}
        for item in data.get("items") or []:
            investments.append(
                {
                    "originator": names.get(str(item.get("lenderCompanyId"))) or item.get("lenderName"),
                    "amount": _money(item.get("investedAmount")),
                    "maturity": _parse_maturity_date(item.get("maturityDate")),
                    "pending": _money(item.get("pendingPaymentAmount")) > 0,
                    "in_recovery": _money(item.get("inRecoveryAmount")) > 0,
                    "next_payment": _parse_maturity_date(item.get("nextPaymentDate")),
                    "rate": _percent(item.get("interestRate")),
                    "isin": item.get("isin"),
                    "company_id": str(item.get("lenderCompanyId")),
                }
            )
        if not (data.get("pagination") or {}).get("hasNextPage"):
            return investments


def fetch_bond_investments(session: requests.Session) -> list:
    """Every current bond investment (same endpoint as
    fetch_bond_issuer_breakdown()), same output shape as
    fetch_loan_investments(); the exact date is the item's `maturityDate`."""
    params = {"sorting[field]": "maturityDate", "sorting[order]": "asc", "pagination[limit]": "100"}
    r = session.get(BONDS_INVESTMENTS_URL, params=params, timeout=20)
    _check_authenticated(r)
    if not r.ok:
        raise RuntimeError(f"Bonds investments endpoint returned status {r.status_code}")
    return [
        {
            "originator": _BOND_NAME_DATE_SUFFIX.sub("", item.get("bondName") or "").strip(),
            "amount": _money(item.get("investedAmount")),
            "maturity": _parse_maturity_date(item.get("maturityDate")),
            "rate": _percent(item.get("bondTotalInterestRate")),
            "isin": next((s.get("isin") for s in item.get("noteSeriesInvestments") or [] if s.get("isin")), None),
        }
        for item in (r.json() or {}).get("items") or []
    ]


def _fetch_note_series_base_term(session: requests.Session, isin: str):
    """(months, days) from the note series' listing date (`noteListedAt`) to its
    initial maturity (`initialMaturityDate`), None if unavailable (verified
    live 2026-10-26 on `GET /v1/note-series/{isin}` for loans and bonds)."""
    r = session.get(NOTE_SERIES_URL.format(isin=isin), timeout=20)
    _check_authenticated(r)
    if not r.ok:
        raise RuntimeError(f"Note series endpoint returned status {r.status_code}")
    data = r.json() or {}
    return base_term_between(
        _parse_maturity_date(data.get("noteListedAt")),
        _parse_maturity_date(data.get("initialMaturityDate") or data.get("maturityDate")),
    )


def fetch_note_series_base_terms(session: requests.Session, investments: list) -> dict:
    """{isin: (months, days)} for the distinct ISINs of `investments`; an ISIN
    whose lookup fails is left out (warning)."""
    isins = sorted({inv["isin"] for inv in investments if inv.get("isin")})

    def lookup(isin):
        try:
            return isin, _fetch_note_series_base_term(session, isin)
        except Exception as exc:
            log.warning("Base term lookup failed for %s: %s", isin, exc)
            return isin, None

    with ThreadPoolExecutor(max_workers=NOTE_SERIES_WORKERS) as pool:
        return {isin: term for isin, term in pool.map(lookup, isins) if term is not None}


def _fetch_note_series_late_loans(session: requests.Session, isin: str, today: date) -> list:
    """[(due_date, share)] for each still-active loan of the note series that
    has an unpaid payment: `due_date` is its oldest unpaid due date and
    `share` the fraction of the note that loan represents (its remaining
    principal over the series' loans' total). Verified live 2026-10-31 on
    `GET /v1/note-series/{isin}/payment-schedule` + `/loans` (both
    unpaginated): summing the notes' invested amount x share by days late
    reproduces Mintos' own "1 à 15 / 16 à 30 / 31 à 60 jours de retard"
    totals to the cent. A late schedule row stays `not_paid_on_time` after
    the lender rebought its loan, so rows of `rebought` loans are ignored;
    `lateDays` is only the final delay of a repayment (it never grows while
    a row is unpaid), so the age is `today - paymentDate`."""
    r = session.get(NOTE_SERIES_LOANS_URL.format(isin=isin), timeout=20)
    _check_authenticated(r)
    if not r.ok:
        raise RuntimeError(f"Note series loans endpoint returned status {r.status_code}")
    loans = (r.json() or {}).get("items") or []
    remaining = {loan.get("identifier"): _money(loan.get("remainingAmount")) for loan in loans}
    total = sum(remaining.values())
    if total <= 0:
        return []
    active = {loan.get("identifier") for loan in loans if loan.get("status") == "active"}
    r = session.get(NOTE_SERIES_PAYMENT_SCHEDULE_URL.format(isin=isin), timeout=20)
    _check_authenticated(r)
    if not r.ok:
        raise RuntimeError(f"Note series payment schedule endpoint returned status {r.status_code}")
    oldest = {}
    for row in (r.json() or {}).get("paymentSchedule") or []:
        loan_id = (row.get("loan") or {}).get("identifier")
        if row.get("status") != "not_paid_on_time" or row.get("isClosed") or loan_id not in active:
            continue
        due = _parse_maturity_date(row.get("paymentDate"))
        if due is not None and due < today and (loan_id not in oldest or due < oldest[loan_id]):
            oldest[loan_id] = due
    return [(due, remaining[loan_id] / total) for loan_id, due in oldest.items() if remaining[loan_id] > 0]


def fetch_late_loans(session: requests.Session, investments: list, today: date) -> None:
    """Set `late_loans` ([(due_date, share)], empty when nothing is really
    unpaid) on every loan investment, mirroring how Mintos itself buckets
    late amounts (per loan, not per note). A failed lookup leaves the key
    unset (warning)."""
    isins = sorted({inv["isin"] for inv in investments if inv.get("isin") and "pending" in inv})

    def lookup(isin):
        try:
            return isin, _fetch_note_series_late_loans(session, isin, today)
        except Exception as exc:
            log.warning("Late payments lookup failed for %s: %s", isin, exc)
            return isin, None

    with ThreadPoolExecutor(max_workers=NOTE_SERIES_WORKERS) as pool:
        results = dict(pool.map(lookup, isins))
    for inv in investments:
        if results.get(inv.get("isin")) is not None:
            inv["late_loans"] = results[inv["isin"]]


def aggregate_remaining_durations(
    investments: list, today: date, rates: RateWeights | None = None, base_terms: dict | None = None,
    buyback_terms: dict | None = None,
) -> dict:
    """Group investments (loans + bonds, merged by issuer name like the geo
    sheet) by remaining term as of `today` (months, days):
    {originator: {(months, days): amount}}. Investments without a usable
    originator or maturity date are skipped (with a warning). `rates`
    (optional) collects each note's interest rate (%) for the "durée" sheet.

    A loan note is split per underlying loan (see fetch_late_loans()): the
    share of each loan with an unpaid payment on a still-active loan goes to
    its own late bucket (age of its oldest unpaid due date), the rest keeps
    the note's remaining term. A late share is a default once the note is in
    recovery (`inRecoveryAmount` > 0) or more than DEFAULT_AFTER_LATE_DAYS
    late. A note without late loans keeps its remaining term:
    `pendingPaymentAmount` is just payments in transit (e.g. rebuy proceeds)
    and `nextPaymentDate` is a pool-level date that can be stale. A note in
    recovery without any late loan (none found, or lookup failed) falls back
    to its `nextPaymentDate` for the whole amount.

    `buyback_terms` (optional dict, filled in place): {originator: {late term: {(months, days) left before the
    buyback: amount}}}, the originator's buyback delay counted from the real unpaid due date (not recovered from the
    "1 mois 2 jours" label, which is ambiguous at month ends)."""
    result = {}
    for inv in investments:
        originator = inv.get("originator")
        if not originator or inv.get("maturity") is None:
            log.warning("Missing originator/maturity for an investment of %s (%.2f EUR) - skipped.", originator, inv.get("amount", 0.0))
            continue
        in_recovery = bool(inv.get("in_recovery"))
        late_loans = [(due, share) for due, share in inv.get("late_loans") or [] if due < today]
        if not late_loans and in_recovery and inv.get("next_payment") and inv["next_payment"] < today:
            late_loans = [(inv["next_payment"], 1.0)]
        pieces = []
        late_share = min(sum(share for _, share in late_loans), 1.0)
        for due, share in late_loans:
            term = overdue_months_and_days(today, due, default=in_recovery or (today - due).days > default_after_late_days(PLATFORM_LABEL, originator))
            if term is not None:
                pieces.append((term, inv["amount"] * share))
                buyback_days = buyback_days_for(PLATFORM_LABEL, originator) if buyback_terms is not None else None
                if buyback_days:
                    left = remaining_months_and_days(today, due + timedelta(days=buyback_days))
                    by_left = buyback_terms.setdefault(originator, {}).setdefault(term, {})
                    by_left[left] = by_left.get(left, 0.0) + inv["amount"] * share
        if late_share < 1.0:
            pieces.append((remaining_months_and_days(today, inv["maturity"]), inv["amount"] * (1.0 - late_share)))
        base_term = (base_terms or {}).get(inv.get("isin"))
        if rates is not None and base_term is None:
            log.warning("No base term for %s (%s, %.2f EUR).", originator, inv.get("isin"), inv["amount"])
        durations = result.setdefault(originator, {})
        for term, amount in pieces:
            durations[term] = durations.get(term, 0.0) + amount
            if rates is not None:
                rates.add(originator, term, amount, inv.get("rate"), base_term=base_term)
    return result


def update_isin_originators(investments: list) -> dict:
    """{isin: originator} of every note series seen in the current investments, kept in
    ISIN_ORIGINATORS_STATE_FILE: the account-statement ledger only gives the ISIN of a loan, and a note series
    whose loans were all bought back is no longer in the current investments."""
    known = load_state(ISIN_ORIGINATORS_STATE_FILE, {})
    known.update({inv["isin"]: inv["originator"] for inv in investments if inv.get("isin") and inv.get("originator")})
    save_state(ISIN_ORIGINATORS_STATE_FILE, known)
    return known


def _ledger_date(entry: dict) -> date | None:
    try:
        return datetime.strptime(entry.get("date") or "", "%d.%m.%Y").date()
    except ValueError:
        return None


def bought_back_amounts(entries: list, isin_originators: dict, today: date) -> dict:
    """{originator: principal bought back over the last BUYBACK_WINDOW_DAYS days up to `today`} by the loan originator
    under the buyback guarantee, from the ledger's "Rebuy Purpose Buyback" principal rows (the loan is then closed so
    it is no longer in the current investments; the other rebuy reasons - Agreement Amendment/Prolongation, early
    repayment - are not late loans; checked 2026-11-19 on the cached ledger: the last regular payment of a "Rebuy
    Purpose Buyback" loan was mostly 60-98 days before the rebuy, against ~22-28 days for the other reasons, but a
    few came much sooner), so a rebuy only counts when it happens at least the originator's buyback delay after
    the loan's first investment in the ledger (a loan can't be late for the delay before that; a loan with no
    investment row, bought before the ledger's start, is kept).
    Only originators with a buyback delay in the "durée" tab are considered (no delay = no buyback), and rows
    whose ISIN has no known originator are skipped (warning)."""
    window_start = today - timedelta(days=BUYBACK_WINDOW_DAYS - 1)
    first_invested = {}
    for entry in entries or []:
        if "Investissement" in (entry.get("details") or "") and (invested := _ledger_date(entry)):
            key = (entry.get("isin"), entry.get("loanIdentifier"))
            first_invested[key] = min(invested, first_invested.get(key, invested))
    result = {}
    unknown_isins = set()
    for entry in entries or []:
        if REBUY_BUYBACK_PRINCIPAL_LABEL not in (entry.get("details") or ""):
            continue
        booked = _ledger_date(entry)
        if booked is None or not window_start <= booked <= today:
            continue
        originator = isin_originators.get(entry.get("isin"))
        if originator is None:
            unknown_isins.add(entry.get("isin"))
            continue
        buyback_days = buyback_days_for(PLATFORM_LABEL, originator)
        invested = first_invested.get((entry.get("isin"), entry.get("loanIdentifier")))
        if not buyback_days or (invested is not None and (booked - invested).days < buyback_days):
            continue
        result[originator] = result.get(originator, 0.0) + _money(entry.get("turnover"))
    if unknown_isins:
        log.warning("Bought-back loans of %d unknown ISIN(s) ignored (no originator known): %s", len(unknown_isins), ", ".join(sorted(unknown_isins)))
    return result


def get_csrf_token(session: requests.Session) -> str:
    """The account-statement page embeds a per-session `csrfToken` directly
    in its server-rendered HTML (no JS execution needed - verified
    2026-07-24)."""
    r = session.get(ACCOUNT_STATEMENT_PAGE_URL, timeout=20)
    _check_authenticated(r)
    if not r.ok:
        raise RuntimeError(f"Account statement page returned status {r.status_code}")

    match = re.search(r'csrfToken["\']?\s*:\s*["\']([^"\']+)', r.text)
    if not match:
        raise RuntimeError("Could not find 'csrfToken' in the account statement page HTML.")
    return match.group(1)


def fetch_statement_totals(session: requests.Session, from_date: date, to_date: date) -> dict:
    """Fetch gross interest received / withholding tax for an arbitrary
    [from_date, to_date] range via the Account Statement page's own
    summary endpoint - generalized 2026-08-14 (was
    fetch_current_month_statement_totals(), hardcoded to the current
    calendar month - kept below as a thin wrapper) so run() can ALSO query
    this once for the account's full since-inception range, needed by the
    XIRR/Cash drag/XIRR Intérêts block (see module docstring). See module
    docstring for the verified endpoint/fields/CSRF mechanism."""
    csrf_token = get_csrf_token(session)

    form = {
        "account_statement_filter[currency]": str(CURRENCY_ID),
        "account_statement_filter[fromDate]": from_date.strftime("%d.%m.%Y"),
        "account_statement_filter[toDate]": to_date.strftime("%d.%m.%Y"),
    }
    log.info("POST %s (fetching statement summary %s to %s)...", ACCOUNT_STATEMENT_SUMMARY_URL, from_date, to_date)
    r = session.post(
        ACCOUNT_STATEMENT_SUMMARY_URL,
        data=form,
        headers={"X-Requested-With": "XMLHttpRequest", "Anti-Csrf-Token": csrf_token},
        timeout=20,
    )
    log.info("POST account-statement/summary: status=%s", r.status_code)
    _check_authenticated(r)
    if not r.ok:
        raise RuntimeError(f"Account statement summary endpoint returned status {r.status_code}")

    data = r.json() or {}
    summary = (data.get("data") or {}).get("summary") or {}
    groups = summary.get("statementEntryGroups") or {}
    types = summary.get("types") or {}
    log.info("Raw statementEntryGroups: %r", groups)

    gross_interest_received_loans = 0.0
    gross_interest_received_obligations = 0.0
    withholding_tax = 0.0
    withholding_tax_bonus = 0.0
    fees = 0.0
    unknown_types: dict = {}
    for type_id, raw_amount in groups.items():
        label = types.get(type_id) or ""
        try:
            amount = float(raw_amount)
        except (TypeError, ValueError):
            continue
        kind = classify_statement_label(label)
        if kind == "interest_bonds":
            gross_interest_received_obligations += amount
        elif kind == "interest_loans":
            # Loans, loan buyback, pending-payment interest, real estate,
            # Smart Cash... (see module docstring) are all bucketed as loan
            # interest, so 'intérêts brut prêts' + 'intérêts brut
            # obligations' always adds up to the full gross interest.
            gross_interest_received_loans += amount
        elif kind == "tax":
            withholding_tax += abs(amount)
            if _is_bonus(label):
                withholding_tax_bonus += abs(amount)
        elif kind == "fee":
            # Fee rows are negative; a reversed fee is positive and offsets.
            fees -= amount
        elif kind is None and abs(amount) >= 0.005:
            unknown_types[label or f"type {type_id}"] = f"{amount:+.2f} EUR sur {from_date} -> {to_date} - ignoré dans XIRR/rendement"
    report_unknown_flow_types(PLATFORM_LABEL, unknown_types)

    gross_interest_received = gross_interest_received_loans + gross_interest_received_obligations

    return {
        "gross_interest_received": round(gross_interest_received, 2),
        "gross_interest_received_loans": round(gross_interest_received_loans, 2),
        "gross_interest_received_obligations": round(gross_interest_received_obligations, 2),
        "withholding_tax": round(withholding_tax, 2),
        "withholding_tax_bonus": round(withholding_tax_bonus, 2),
        "withholding_tax_interest": round(withholding_tax - withholding_tax_bonus, 2),
        "fees": round(fees, 2),
    }


def fetch_current_month_statement_totals(session: requests.Session) -> dict:
    """Thin wrapper around fetch_statement_totals() for the current
    calendar month (1st of the month through today)."""
    today = get_report_date()
    return fetch_statement_totals(session, today.replace(day=1), today)


def _extract_action_label(details: str) -> str:
    """Mintos' per-transaction 'details' field embeds a loan/ISIN link plus
    a trailing French/English action description, e.g. 'ID de transaction :
    ... - ISIN: ... (Prêt <a ...>70036404-01</a>) Investissement' or
    'ID de transaction : ... -  Dépôts' (no loan reference). Strips the
    HTML link tag, then returns just the trailing action text (after the
    last ')' if present, else after the last ' - ')."""
    text = _ACTION_LABEL_HTML_TAG.sub("", details or "")
    paren_idx = text.rfind(")")
    if paren_idx != -1:
        return text[paren_idx + 1:].strip()
    dash_idx = text.rfind(" - ")
    return text[dash_idx + 3:].strip() if dash_idx != -1 else text.strip()


def _is_deposit(label: str) -> bool:
    return "dépôt" in label.lower() or "depot" in label.lower()


def _is_withdrawal(label: str) -> bool:
    return "retrait" in label.lower() or "withdrawal" in label.lower()


def _is_bonus(label: str) -> bool:
    """Bonus/cashback/campaign types (Refer a friend, Affiliate partner,
    Cashback, Activation Campaign, Bonus de bienvenue, Bonus, Referred by a
    friend, and their "Reversed ..." counterparts, which are negative). None
    has ever occurred on this account (verified live 2026-12-16 on its full
    2025-01-01-to-date history). "prime" is deliberately NOT a keyword:
    "Décote/prime sur le marché secondaire obligataire" is a secondary-market
    price adjustment, not a bonus."""
    l = label.lower()
    return "bonus" in l or "activation campaign" in l or "cashback" in l or "parrainage" in l


# Explicit (lower-case) type labels, from the 165 types Mintos lists in the
# account-statement summary (audited live 2026-12-16). A ledger action label
# carries a "<reason>: " prefix ("Agreement Amendment: ...", "Autre: ...") that
# classify_statement_label() strips first.
_LOAN_INTEREST_LABELS = {
    "intérêt perçu", "intérêts perçus sur le rachat de prêt", "delayed interest income on transit rebuy",
    "delayed interest", "default interest received", "default interest income on rebuy",
    "intérêts perçus sur les paiements en attente", "interest received - mintos smart cash",
    "pending payment interest incoming from lender", "pending payment interest income on transit reconciliation",
    "real estate interest income", "real estate interest income on transit reconciliation",
    "frais de retard perçus", "investment late payment fee transit reconciliation",
}
_BOND_INTEREST_LABELS = {"revenus des intérêts sur les obligations", "intérêts obligataires sur le rapprochement du transit"}
_TAX_LABELS = {"tax withholding", "tax withheld", "prélèvement à la source sur les obligations", "real estate tax withholding"}
_FEE_LABELS = {
    "frais de service", "frais du marché secondaire", "frais de conversion de devises", "bank commission fee",
    "frais d'inactivité", "frais du marché secondaire obligataire", "real estate secondary market fee",
    "mintos smart cash fee", "mintos core fee", "mintos custom loans fee", "account closure fee",
    "incoming client payment service fee", "reversed incoming client payment service fee",
    "service fee on transit reconciliation",
}
# Capital moving between the wallet and the invested portfolio (no income).
_PRINCIPAL_LABELS = {
    "investissement", "principal perçu", "principal perçu sur le rachat de prêt",
    "principal perçu sur le rachat de parts de petits prêts", "augmentation du capital des investissements obligataires",
    "remboursement du principal des investissements obligataires",
    "rapprochement du transit du capital des investissements obligataires",
    "investment share purchase", "bond investment share purchase", "real estate investment share purchase",
    "real estate investment principal increase", "real estate investment principal repayment",
    "real estate investment principal transit reconciliation",
}


def classify_statement_label(label: str) -> str | None:
    """"deposit" | "withdrawal" | "tax" | "bonus" | "fee" | "interest_loans" | "interest_bonds" | "principal",
    or None for a label that is not known (reported by the callers as an unknown flow type)."""
    if _is_deposit(label):
        return "deposit"
    if _is_withdrawal(label):
        return "withdrawal"
    base = label.rsplit(": ", 1)[-1].strip().lower()
    if base in _TAX_LABELS:
        return "tax"
    if _is_bonus(base):
        return "bonus"
    if base in _FEE_LABELS:
        return "fee"
    if base in _BOND_INTEREST_LABELS:
        return "interest_bonds"
    if base in _LOAN_INTEREST_LABELS:
        return "interest_loans"
    if base in _PRINCIPAL_LABELS:
        return "principal"
    return None


def _report_unknown_ledger_labels(entries: list) -> None:
    """Alert (log + e-mail) on ledger rows whose action label is not classified by classify_statement_label()."""
    unknown: dict = {}
    for entry in entries or []:
        label = _extract_action_label(entry.get("details") or "")
        amount = _entry_amount(entry)
        if classify_statement_label(label) is None and abs(amount) >= 0.005:
            unknown[label] = f"{amount:+.2f} EUR le {entry.get('date')} - compté comme mouvement de capital selon son signe"
    report_unknown_flow_types(PLATFORM_LABEL, unknown)


def fetch_transaction_ledger_page(session: requests.Session, csrf_token: str, cursor: str | None) -> dict:
    """Fetch one page of the Account Statement's per-transaction ledger
    (see module docstring for the verified request/response shape).
    `fromDate`/`toDate` are pinned to [MIN_STATEMENT_DATE, today] on every
    call; once `cursor` is supplied (from a previous page's `nextCursor`)
    it takes precedence for continuing pagination forward."""
    today = get_report_date()
    form = {
        "account_statement_filter[currency]": str(CURRENCY_ID),
        "account_statement_filter[fromDate]": MIN_STATEMENT_DATE.strftime("%d.%m.%Y"),
        "account_statement_filter[toDate]": today.strftime("%d.%m.%Y"),
        "account_statement_filter[maxResults]": str(TRANSACTIONS_PAGE_SIZE),
    }
    if cursor:
        form["account_statement_filter[cursor]"] = cursor
    r = session.post(
        ACCOUNT_STATEMENT_ITEMS_URL,
        data=form,
        headers={"X-Requested-With": "XMLHttpRequest", "Anti-Csrf-Token": csrf_token},
        timeout=20,
    )
    _check_authenticated(r)
    if not r.ok:
        raise RuntimeError(f"Account statement page endpoint returned status {r.status_code}")
    return r.json() or {}


def get_cached_transactions(session: requests.Session) -> list:
    """Return every account-statement transaction row since inception,
    fetching from the ledger API only the pages not already cached locally
    (in XIRR_CASHFLOWS_STATE_FILE). Unlike Loanch (newest-first, stop at an
    already-cached id), Mintos' ledger is OLDEST-first with an opaque
    forward-only `nextCursor` (see module docstring) - so this resumes
    pagination from the last cursor saved on a previous run (pointing just
    before that run's final, possibly-partial page) and de-dupes by
    `transactionId`, instead of scanning for an already-seen row."""
    state = load_state(XIRR_CASHFLOWS_STATE_FILE, XIRR_CASHFLOWS_STATE_DEFAULT)
    cached_entries = state.get("all_entries") or []
    cached_ids = {entry.get("transactionId") for entry in cached_entries}
    cursor = state.get("resume_cursor")

    csrf_token = get_csrf_token(session)

    log.info("Found %d cached transaction(s) - resuming pagination (cursor=%s)...", len(cached_entries), "yes" if cursor else "start of history")
    new_entries = []
    last_good_cursor = cursor
    page_number = 0
    while True:
        page_number += 1
        body = fetch_transaction_ledger_page(session, csrf_token, cursor)
        rows = (body.get("data") or {}).get("accountStatements") or []
        next_cursor = (body.get("data") or {}).get("nextCursor")
        log.info("Page %d: %d entrie(s) found.", page_number, len(rows))
        for row in rows:
            tid = row.get("transactionId")
            if tid in cached_ids:
                continue
            cached_ids.add(tid)
            new_entries.append(row)
        if not next_cursor:
            break
        if next_cursor == cursor:
            raise RuntimeError("Transaction ledger pagination is not advancing (nextCursor repeats the current cursor).")
        last_good_cursor = next_cursor
        cursor = next_cursor

    merged = cached_entries + new_entries
    save_state(XIRR_CASHFLOWS_STATE_FILE, {"all_entries": merged, "resume_cursor": last_good_cursor})
    log.info("Transaction ledger cache now holds %d entrie(s) (was %d before this run, %d new).", len(merged), len(cached_entries), len(new_entries))
    return merged


def compute_average_idle_cash(entries: list, start_date: str, end_date: str) -> float:
    """Day-weighted average uninvested-cash/wallet balance over
    [start_date, end_date] ('YYYY-MM-DD'), built directly from each ledger
    row's own `balance` field - verified live 2026-08-14 that this IS the
    account's real uninvested cash balance right after that transaction
    (the account's very last entry's `balance` matched accounts/978's
    `available.amount` exactly at the same instant), so no delta-
    accumulation off a separate opening-balance anchor is needed (unlike
    PeerBerry/Loanch/Swaper). Forward-fills the last known balance on days
    without a transaction. Never raises - returns 0.0 if dates can't be
    parsed or no entry is found at or before `end_date`.
    """
    try:
        start = datetime.strptime(start_date, "%Y-%m-%d").date()
        end = datetime.strptime(end_date, "%Y-%m-%d").date()
    except ValueError:
        return 0.0

    daily_balance: dict = {}
    for entry in entries:
        raw_date = entry.get("date")
        raw_balance = entry.get("balance")
        if not raw_date or raw_balance is None:
            continue
        try:
            entry_date = datetime.strptime(raw_date, "%d.%m.%Y").date()
            balance = float(raw_balance)
        except (TypeError, ValueError):
            continue
        if entry_date > end:
            continue
        # Entries are returned oldest-first, so the last one seen for a
        # given day is that day's real end-of-day balance.
        daily_balance[entry_date] = balance

    if not daily_balance:
        return 0.0

    running_balance = 0.0
    total_balance = 0.0
    day_count = 0
    current = min(daily_balance)
    while current <= end:
        running_balance = daily_balance.get(current, running_balance)
        if current >= start:
            total_balance += running_balance
            day_count += 1
        current += timedelta(days=1)

    if day_count == 0:
        return running_balance
    return total_balance / day_count


def _entry_date(entry: dict):
    raw = entry.get("date")
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%d.%m.%Y").date()
    except ValueError:
        return None


def _entry_amount(entry: dict) -> float:
    try:
        return float(entry.get("turnover") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _outstanding_delta_for_entry(label: str, turnover: float) -> float:
    """Signed change to the OUTSTANDING invested balance (the same loans+
    bonds sum fetch_portfolio_split() represents for the account's CURRENT
    state) that one ledger row represents - needed to reconstruct that
    balance for a past end_date (see reconstruct_outstanding() below).

    Deposits/withdrawals are external cashflows (handled separately as
    XIRR cashflows) and never touch the invested balance - always 0. Since
    `turnover` is already signed for its WALLET-balance impact (see module
    docstring), a NEGATIVE turnover on any other row means money left the
    wallet to fund an investment ("Investissement" or an unclassified
    variant) - outstanding increases by the same amount. A POSITIVE
    turnover on any other row is either real interest/tax/bonus income
    (wallet-only, doesn't touch principal) or a principal/capital return
    (buyback, agreement termination, bond capital decrease) that DOES
    reduce the outstanding balance - the sign alone can't distinguish the
    two, so the label's own text decides. An unrecognized positive-turnover
    label is conservatively treated as a principal return (not silently
    ignored) since mis-classifying a real principal event as neutral would
    understate how much capital had already come back out of the portfolio
    by a past date - not fully verified live, revisit if a future run's
    reconstructed closing balance looks off.
    """
    if _is_deposit(label) or _is_withdrawal(label):
        return 0.0
    # Tax, fees, bonus and interest move only the wallet, never the invested balance (live audit 2026-10-04: counting withholding tax overstated outstanding by ~5.6 EUR).
    if classify_statement_label(label) in ("tax", "fee", "bonus", "interest_loans", "interest_bonds"):
        return 0.0
    if turnover < 0:
        return abs(turnover)
    if turnover > 0:
        return -abs(turnover)
    return 0.0


def reconstruct_outstanding(entries: list, end_date: date) -> float:
    """Reconstruct the OUTSTANDING invested balance (loans + bonds) as of
    an arbitrary past `end_date`, by replaying every ledger row dated on
    or before that date and applying _outstanding_delta_for_entry() to
    each - mirrors afranga_diversification.reconstruct_outstanding().
    Starts from 0 (before the account's first-ever transaction, outstanding
    is necessarily 0).

    NOTE: a 2026-09-08 version of this function excluded bonds entirely
    from the XIRR block (deposits/withdrawals still counted in full) -
    this silently understated the account's terminal value by the whole
    bonds position while still counting the cash that funded it, making
    XIRR persistently/artificially negative for any account holding bonds.
    Reverted 2026-09-08 (same day, found via a real account's cached
    ledger): bonds are included again."""
    outstanding = 0.0
    for entry in entries:
        entry_date = _entry_date(entry)
        if entry_date is None or entry_date > end_date:
            continue
        label = _extract_action_label(entry.get("details") or "")
        outstanding += _outstanding_delta_for_entry(label, _entry_amount(entry))
    return outstanding


def _wallet_balance_as_of(entries: list, end_date: date) -> float:
    """The wallet/uninvested-cash balance as of `end_date`, taken directly
    from the last ledger row (in chronological/cached order) dated on or
    before it - each row's own `balance` field is already the real
    uninvested-cash balance right after that transaction (see module
    docstring), so no delta-accumulation is needed."""
    balance = 0.0
    for entry in entries:
        entry_date = _entry_date(entry)
        if entry_date is None or entry_date > end_date:
            continue
        raw_balance = entry.get("balance")
        if raw_balance is None:
            continue
        try:
            balance = float(raw_balance)
        except (TypeError, ValueError):
            continue
    return balance


def compute_average_balances(entries: list, start_date, end_date, invested_closing_anchor: float = None) -> tuple:
    """Day-weighted average INVESTED ("outstanding") and NON-INVESTED
    (wallet cash) balances over [start_date, end_date] (`date` objects) -
    for the "solde moyen pondéré investi"/"solde moyen pondéré non
    investi" Sheet rows (added 2026-09-08). The invested side reuses the
    SAME per-entry classifier as reconstruct_outstanding() above
    (_outstanding_delta_for_entry), fed into the generic shared day-
    weighted-average helper - rebuilt from account inception
    (opening_balance=0.0) unless `invested_closing_anchor` is given (the
    real LIVE loans+bonds outstanding total, only meaningful for the real
    current month - no historical equivalent exists on Mintos), in which
    case the period's own events are replayed BACKWARDS from that real
    value instead, bounding any drift risk to just this month's own
    entries. The cash side is different and already immune to this: Mintos
    ledger rows carry a real running `balance` snapshot (forward-fill, see
    compute_average_idle_cash()'s docstring) rather than a per-row signed
    delta - converted here into an equivalent delta sequence (delta =
    balance_after - balance_before per entry, processed in ascending date
    order) so the SAME generic averaging helper can be reused for both
    sides uniformly, with no anchor needed. `entries` is expected to
    cover the account's full history (see get_cached_transactions()), so
    the running balance carried into `start_date` is accurate."""
    dated_entries = []
    for entry in entries:
        entry_date = _entry_date(entry)
        if entry_date is None:
            continue
        dated_entries.append((entry_date, entry))
    dated_entries.sort(key=lambda t: t[0])

    invested_events = []
    non_invested_events = []
    running_cash_balance = 0.0
    for entry_date, entry in dated_entries:
        label = _extract_action_label(entry.get("details") or "")
        invested_events.append((entry_date, _outstanding_delta_for_entry(label, _entry_amount(entry))))

        raw_balance = entry.get("balance")
        if raw_balance is not None:
            try:
                balance = float(raw_balance)
            except (TypeError, ValueError):
                balance = None
            if balance is not None:
                non_invested_events.append((entry_date, balance - running_cash_balance))
                running_cash_balance = balance

    if invested_closing_anchor is not None:
        period_invested = [(d, v) for d, v in invested_events if start_date <= d <= end_date]
        avg_invested = compute_time_weighted_average(
            period_invested, start_date, end_date,
            opening_balance=invested_closing_anchor - sum(v for _, v in period_invested),
        )
    else:
        avg_invested = compute_time_weighted_average(invested_events, start_date, end_date)
    avg_non_invested = compute_time_weighted_average(non_invested_events, start_date, end_date)
    return avg_invested, avg_non_invested


def _build_deposit_withdrawal_cashflows_as_of(entries: list, end_date: date) -> tuple:
    """Real Dépôts/Retrait cashflows (signed, XIRR convention) dated <=
    end_date, the earliest deposit date found (or None), and the lifetime
    bonus total over the same filtered range - shared building block for
    compute_xirr_block_as_of() (backfilled months)."""
    signed_cashflows = []
    deposit_dates = []
    lifetime_bonus = 0.0
    for entry in entries:
        entry_date = _entry_date(entry)
        if entry_date is None or entry_date > end_date:
            continue
        label = _extract_action_label(entry.get("details") or "")
        amount = _entry_amount(entry)
        if _is_deposit(label):
            signed_cashflows.append((entry_date, -amount))
            deposit_dates.append(entry_date)
        elif _is_withdrawal(label):
            signed_cashflows.append((entry_date, -amount))
        elif _is_bonus(label):
            lifetime_bonus += amount
    since_inception_date = min(deposit_dates) if deposit_dates else None
    return signed_cashflows, since_inception_date, lifetime_bonus


def compute_xirr_block_as_of(session: requests.Session, all_entries: list, end_date: date) -> dict:
    """Compute the FULL XIRR pie-chart block (XIRR, Cash drag, XIRR Bonus,
    XIRR Cash drag, XIRR Taxes, XIRR Frais, XIRR Intérêts) for a BACKFILLED
    (non-current) month, as of that month's own `end_date` - the
    historical equivalent of run()'s live-today block, mirroring
    afranga_diversification.compute_xirr_block_as_of(). "Cash drag" stays a
    MONTHLY figure (this backfilled month alone); everything else is a
    Shapley decomposition (see shared/xirr_shapley.py) of the
    since-inception XIRR gap through end_date. Returns a dict with any
    subset of {"XIRR", "Cash drag", "XIRR Bonus", "XIRR Cash drag", "XIRR
    Taxes", "XIRR Frais", "XIRR Intérêts"} that could actually be computed
    (soft-fail - a missing key means the existing Sheet cell is left
    untouched).
    """
    result: dict = {}

    outstanding_as_of = reconstruct_outstanding(all_entries, end_date)
    wallet_balance_as_of = _wallet_balance_as_of(all_entries, end_date)
    total_value_as_of = outstanding_as_of + wallet_balance_as_of

    base_cashflows, since_inception_date, lifetime_bonus_as_of = _build_deposit_withdrawal_cashflows_as_of(all_entries, end_date)
    if not base_cashflows:
        return result

    xirr_value = compute_xirr(base_cashflows + [(end_date, total_value_as_of)])
    if xirr_value is None:
        log.warning("Could not compute XIRR as of %s (backfilled month) from the reconstructed cashflows.", end_date)
        return result
    result["XIRR"] = xirr_value
    log.info(
        "Computed XIRR as of %s (backfilled month): %.2f%% (reconstructed outstanding=%.2f EUR, wallet balance=%.2f EUR).",
        end_date, xirr_value * 100, outstanding_as_of, wallet_balance_as_of,
    )

    if outstanding_as_of <= 0 or since_inception_date is None:
        if lifetime_bonus_as_of:
            xirr_without_bonus = compute_xirr(base_cashflows + [(end_date, total_value_as_of - lifetime_bonus_as_of)])
            if xirr_without_bonus is not None:
                result["XIRR Bonus"] = xirr_value - xirr_without_bonus
        else:
            result["XIRR Bonus"] = 0.0
        return result

    month_start_date = end_date.replace(day=1)
    try:
        month_statement_totals = fetch_statement_totals(session, month_start_date, end_date)
    except Exception:
        log.exception("Failed to fetch this backfilled month's statement totals - Cash drag as of %s will not be updated.", end_date)
        month_statement_totals = None

    if month_statement_totals is not None:
        # Cash drag now derived from compute_average_balances() (both
        # sides period-averaged) instead of mixing avg_idle_cash_month (a
        # period average) with outstanding_as_of (a point-in-time
        # snapshot) - fixed 2026-09-11 to match the live current-month
        # path. No invested_closing_anchor is passed: there's no real
        # historical "ground truth" invested total for a backfilled month
        # to anchor against, so the invested side falls back to the
        # inception-anchored reconstruction (the non-invested side is
        # always accurate regardless, via Mintos's own real running
        # balance snapshots - see compute_average_balances()'s docstring).
        # Cash drag/Rendements % brut's DENOMINATOR uses the PREVIOUS
        # calendar month's average balances, not this month's - added
        # 2026-09-15. Mintos pays interest with a one-month lag (a given
        # month's accrued interest is only credited/visible the FOLLOWING
        # month), so the interest actually received in end_date's month
        # was earned by whatever capital was invested during the PRIOR
        # month, not this one. The NUMERATOR (month_statement_totals[...]
        # below, from end_date's OWN month) deliberately stays on THIS
        # month. This is separate from the "solde moyen pondéré" Sheet
        # rows (still this month, computed in run()).
        prev_month_end_date = month_start_date - timedelta(days=1)
        avg_invested_month, avg_non_invested_month = compute_average_balances(
            all_entries, prev_month_end_date.replace(day=1), prev_month_end_date,
        )
        if avg_invested_month > 0:
            cash_weight = avg_non_invested_month / (avg_non_invested_month + avg_invested_month)
            month_net_interest = month_statement_totals["gross_interest_received"] - month_statement_totals["withholding_tax"]
            monthly_yield_rate_brut = month_statement_totals["gross_interest_received"] / avg_invested_month
            monthly_yield_rate_net = month_net_interest / avg_invested_month
            result["Cash drag brut"] = cash_weight * monthly_yield_rate_brut
            result["Cash drag net"] = cash_weight * monthly_yield_rate_net
            log.info(
                "Computed Cash drag as of %s (backfilled month): brut=%.2f%% net=%.2f%% (avg non-invested balance %.2f EUR).",
                end_date, result["Cash drag brut"] * 100, result["Cash drag net"] * 100, avg_non_invested_month,
            )

            # Monthly gross-yield waterfall ("Rendements % brut" block) for
            # this BACKFILLED month - was missing entirely until
            # 2026-09-16 (only the live/current-month path in run() ever
            # populated "Rendements % brut"/"Intérêts brut %"/"Cash drag
            # brut %"/"Bonus brut %"/"Frais brut %"/"Taxes brut %", so
            # every backfilled month left those six Sheet columns empty).
            # Mirrors the live path's steps exactly (see run() below), just
            # scoped to [month_start_date, end_date] instead of
            # [today_date.replace(day=1), today_date]. Mintos has no
            # platform-fee concept (XIRR Frais hardcoded 0.0 below, same
            # here) and no live bonus/cashback feature today, but this
            # stays generic - a future bonus type matched by _is_bonus()
            # would be correctly scoped to this backfilled month here.
            month_bonus_backfill = sum(
                _entry_amount(e) for e in all_entries
                if _is_bonus(_extract_action_label(e.get("details") or ""))
                and (_entry_date(e) or date.max) >= month_start_date and (_entry_date(e) or date.min) <= end_date
            )
            avg_total_balance_month = avg_invested_month + avg_non_invested_month
            missed_earnings_month = result["Cash drag brut"] * avg_total_balance_month
            monthly_yield_steps = [
                ("Intérêts brut %", month_statement_totals["gross_interest_received"] + missed_earnings_month),
                ("Cash drag brut %", -missed_earnings_month),
                ("Bonus brut %", month_bonus_backfill),
                ("Frais brut %", -month_statement_totals["fees"]),
                ("Taxes brut %", -month_statement_totals["withholding_tax"]),
            ]
            monthly_yield_shares = compute_monthly_yield_shares(
                avg_total_balance_month, monthly_yield_steps, log=log, log_context=f"Mintos as of {end_date}",
            )
            result["Rendements % brut"] = sum(v for v in monthly_yield_shares.values() if v is not None)
            result.update({k: v for k, v in monthly_yield_shares.items() if v is not None})
            log.info(
                "Monthly gross-yield waterfall shares as of %s (backfilled month): Rendements %% brut=%.2f%% %r",
                end_date, result["Rendements % brut"] * 100, {k: round(v * 100, 4) for k, v in monthly_yield_shares.items() if v is not None},
            )

    try:
        lifetime_statement_totals = fetch_statement_totals(session, since_inception_date, end_date)
    except Exception:
        log.exception("Failed to fetch since-inception statement totals as of %s - XIRR Cash drag/Taxes/Intérêts will not be updated.", end_date)
        if lifetime_bonus_as_of:
            xirr_without_bonus = compute_xirr(base_cashflows + [(end_date, total_value_as_of - lifetime_bonus_as_of)])
            if xirr_without_bonus is not None:
                result["XIRR Bonus"] = xirr_value - xirr_without_bonus
        else:
            result["XIRR Bonus"] = 0.0
        return result

    avg_idle_cash_lifetime = compute_average_idle_cash(all_entries, since_inception_date.strftime("%Y-%m-%d"), end_date.strftime("%Y-%m-%d"))
    # Time-weighted like the idle cash: end-of-period balance understates the yield on a fast-growing account.
    avg_invested_lifetime = compute_average_balances(all_entries, since_inception_date, end_date)[0]
    if avg_invested_lifetime is None or avg_invested_lifetime <= 0:
        avg_invested_lifetime = outstanding_as_of
    cash_weight_lifetime = avg_idle_cash_lifetime / (avg_idle_cash_lifetime + avg_invested_lifetime)
    lifetime_yield_rate = lifetime_statement_totals["gross_interest_received"] / avg_invested_lifetime
    cash_drag_lifetime_total = cash_weight_lifetime * lifetime_yield_rate
    missed_earnings = cash_drag_lifetime_total * (avg_idle_cash_lifetime + avg_invested_lifetime)

    lifetime_withholding_tax = lifetime_statement_totals["withholding_tax"]
    lifetime_gross_interest = lifetime_statement_totals["gross_interest_received"]

    # Waterfall decomposition (switched from Shapley 2026-09-09, see
    # shared/xirr_waterfall.py's module docstring for why) - walks a true
    # 0%-return baseline up to total_value_as_of in the fixed order
    # Intérêts -> Cash drag -> Bonus -> Frais -> Taxes, using GROSS
    # interest (not net) at the Intérêts step and subtracting
    # missed_earnings right after - each euro counted exactly once, so
    # the shares sum EXACTLY to XIRR real (checked at runtime via a
    # warning log). Mintos has a genuine withholding-tax split (5% rate,
    # see module docstring); "XIRR Frais" covers the platform fee types
    # (see classify_statement_label()).
    steps = [
        ("XIRR Intérêts", lifetime_gross_interest + missed_earnings),
        ("XIRR Cash drag", -missed_earnings),
        ("XIRR Bonus", lifetime_bonus_as_of),
        ("XIRR Frais", -lifetime_statement_totals["fees"]),
        ("XIRR Taxes", -lifetime_withholding_tax),
    ]
    waterfall_shares = compute_waterfall_xirr_shares(
        base_cashflows, end_date, total_value_as_of, steps,
        log=log, log_context=f"Mintos as of {end_date}",
    )
    for name, value in waterfall_shares.items():
        if value is not None:
            result[name] = value
    result["XIRR Frais"] = waterfall_shares.get("XIRR Frais") or 0.0
    log.info(
        "XIRR Waterfall shares as of %s (since-inception, missed earnings ~%.2f EUR): %r",
        end_date, missed_earnings, {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
    )

    return result


def run(session: requests.Session | None = None) -> None:
    """Runs the full fetch + Google Sheet write.

    `session` lets a caller hand off an already-authenticated
    `requests.Session` (e.g. `mintos_get_session.py`, right after a real
    manual login) instead of building one from the
    MINTOS_PHPSESSID/MINTOS_MW_SESSION_ID env vars - useful for a one-shot
    "log in by hand, then let the automation take over" flow. When omitted
    (the normal scheduled-run case), falls back to the env-var-based
    session as before.
    """
    if session is None:
        if not MINTOS_PHPSESSID or not MINTOS_MW_SESSION_ID:
            log.error(
                "MINTOS_PHPSESSID and MINTOS_MW_SESSION_ID environment variables are required. %s",
                SESSION_EXPIRED_MESSAGE,
            )
            sys.exit(1)
        session = build_session()

    log.info("Starting Mintos diversification run (pure HTTP, no Playwright).")

    try:
        account_summary = fetch_account_summary(session)
        originators = fetch_loan_originator_breakdown(session)
        bond_issuers = fetch_bond_issuer_breakdown(session)
        portfolio_split = fetch_portfolio_split(session)
        statement_totals = fetch_current_month_statement_totals(session)
    except Exception:
        log.exception("Failed to fetch Mintos account data.")
        sys.exit(1)

    log.info("Total invested (loans): %.2f EUR, available (non investi): %.2f EUR", account_summary["invested"], account_summary["available"])
    for o in originators:
        log.info("  %s: %.2f EUR", o["originator"], o["outstanding"])
    for o in bond_issuers:
        log.info("  %s (bond): %.2f EUR", o["originator"], o["outstanding"])

    # Same issuer can hold both loans and bonds (e.g. "ID Finance") - merge
    # by name, summing, into a single Sheet row per issuer.
    combined_originators = {}
    for o in originators + bond_issuers:
        combined_originators[o["originator"]] = combined_originators.get(o["originator"], 0) + o["outstanding"]

    net_interest_received = statement_totals["gross_interest_received"] - statement_totals["withholding_tax_interest"]
    log.info(
        "This month's interest: gross=%.2f EUR, net=%.2f EUR, tax on interest=%.2f EUR, tax on bonus=%.2f EUR",
        statement_totals["gross_interest_received"], net_interest_received,
        statement_totals["withholding_tax_interest"], statement_totals["withholding_tax_bonus"],
    )

    # "invested" (from accounts/978) only reflects the loans portfolio, not
    # bonds - the two "en cours" sub-rows below the Mintos row must sum to
    # loans+obligations only (invested, no cash).
    total_outstanding = portfolio_split["loans"] + portfolio_split["bonds"]
    # The "Mintos" row's own "total" cell represents the account's whole
    # balance including uninvested cash (per user request 2026-08-14,
    # matching Bienprêter/Iuvo/Bricks/Lande/etc.'s own convention) - it no
    # longer equals the sum of the "en cours prêts"/"en cours obligations"
    # sub-rows below it (those stay invested-only).
    total_with_cash = total_outstanding + account_summary["available"]

    amounts = {
        "total": total_with_cash,
        "gross_interest_received": statement_totals["gross_interest_received"],
        "net_interest_received": net_interest_received,
        "withholding_tax": statement_totals["withholding_tax"],
        "loans_outstanding": portfolio_split["loans"],
        "obligations_outstanding": portfolio_split["bonds"],
    }
    log.info("Amounts to write: %s", amounts)

    # "en cours prêts"/"en cours obligations" (like "total") only reflect the
    # account's CURRENT balance - Mintos has no endpoint to fetch a past
    # month's historical outstanding balance (unlike Lande's tax-report PDF),
    # so these are only written for the real current month, same convention
    # as skip_total elsewhere (see shared/report_date.is_current_month()).
    current_month = is_current_month()

    # Since-inception XIRR (money-weighted return) + this month's Cash drag
    # + the XIRR Bonus/Cash drag/Taxes-Frais/Intérêts pie-chart shares - see
    # module docstring for the real per-transaction ledger this is built
    # from.
    today_date = get_report_date()
    all_entries = None
    try:
        log.info("Fetching the since-inception account-statement ledger (cached where possible)...")
        all_entries = get_cached_transactions(session)
    except Exception:
        log.exception("Failed to fetch the account-statement ledger - XIRR/Cash drag will not be updated.")
        all_entries = None

    if all_entries:
        _report_unknown_ledger_labels(all_entries)

    xirr_value = None
    signed_cashflows = None
    bonus_xirr_contribution = None
    since_inception_date = None
    lifetime_bonus = 0.0
    month_bonus = 0.0
    if current_month and all_entries:
        signed_cashflows = []
        deposit_dates = []
        month_start_date_for_bonus = today_date.replace(day=1)
        for entry in all_entries:
            entry_date = _entry_date(entry)
            if entry_date is None:
                continue
            label = _extract_action_label(entry.get("details") or "")
            if _is_deposit(label):
                # `turnover` is already signed for its cash-balance impact
                # (Dépôts positive, Retrait negative) - negate for XIRR's
                # own convention (money going INTO the platform is negative).
                signed_cashflows.append((entry_date, -_entry_amount(entry)))
                deposit_dates.append(entry_date)
            elif _is_withdrawal(label):
                signed_cashflows.append((entry_date, -_entry_amount(entry)))
            elif _is_bonus(label):
                lifetime_bonus += _entry_amount(entry)
                # Mintos has no live bonus/cashback feature today (see
                # module docstring), but this stays generic - a future
                # bonus type matched by _is_bonus() would be correctly
                # scoped to the run's calendar month here, for "Bonus
                # brut %" (see monthly gross-yield waterfall below).
                if entry_date >= month_start_date_for_bonus:
                    month_bonus += _entry_amount(entry)

        since_inception_date = min(deposit_dates) if deposit_dates else None
        signed_cashflows.append((today_date, total_with_cash))

        xirr_value = compute_xirr(signed_cashflows)
        if xirr_value is None:
            log.warning("Could not compute XIRR from %d cashflow(s) - XIRR row will not be updated.", len(signed_cashflows) - 1)
        else:
            log.info(
                "Computed since-inception XIRR: %.2f%% (%d deposit/withdrawal cashflow(s), current total value %.2f EUR).",
                xirr_value * 100, len(signed_cashflows) - 1, total_with_cash,
            )
            # bonus_xirr_contribution computed jointly with Cash drag/
            # Taxes/Intérêts further below (Shapley game, added
            # 2026-09-09) once missed_earnings is known.

    cash_drag_brut_value = None
    cash_drag_net_value = None
    rendement_brut_value = None
    monthly_yield_shares: dict = {}
    cash_drag_xirr_contribution = None
    taxes_xirr_contribution = None
    frais_xirr_contribution = None
    # XIRR Intérêts (added 2026-08-19, mirrors loanch_diversification.py's/
    # bienpreter_diversification.py's/afranga_diversification.py's/
    # iuvo_diversification.py's/lendermarket_diversification.py's own XIRR
    # Intérêts blocks): counterfactual XIRR share attributable to real net
    # interest received since inception. Unlike Loanch (no gross/
    # withholding-tax split), Mintos DOES have one
    # (fetch_statement_totals()'s gross_interest_received/withholding_tax,
    # 5% rate), so "lifetime net interest" here is
    # lifetime_statement_totals["gross_interest_received"] -
    # lifetime_statement_totals["withholding_tax"], reusing the same
    # lifetime_statement_totals dict already fetched below for Cash
    # drag/XIRR Taxes-Frais (not recomputed a second time).
    interest_xirr_contribution = None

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
            invested_closing_anchor=total_outstanding if current_month else None,
        )
        log.info(
            "Solde moyen pondéré - investi: %.2f EUR, non investi: %.2f EUR (%s to %s).",
            avg_invested_balance, avg_non_invested_balance, month_start_date, today_date,
        )

    # cash_weight/monthly_yield_rate use period AVERAGES rather than the
    # live total_outstanding snapshot (fixed 2026-09-11). The lifetime
    # share below still uses total_outstanding (no lifetime-average
    # equivalent exists).
    # Cash drag/Rendements % brut's DENOMINATOR uses the PREVIOUS calendar
    # month's average balances, not this month's - added 2026-09-15. See
    # the matching comment in compute_xirr_block_as_of() above for why
    # (Mintos' one-month interest-crediting lag). Deliberately a SEPARATE
    # pair of averages from avg_invested_balance/avg_non_invested_balance
    # above (which stays THIS month - it feeds the standalone "solde moyen
    # pondéré" Sheet rows, unrelated to this fix). No invested_closing_anchor:
    # the live invested total is only a valid anchor for TODAY, not for the
    # end of the previous month.
    avg_invested_prev_month = None
    avg_non_invested_prev_month = None
    if all_entries is not None:
        prev_month_end_date = month_start_date - timedelta(days=1)
        avg_invested_prev_month, avg_non_invested_prev_month = compute_average_balances(
            all_entries, prev_month_end_date.replace(day=1), prev_month_end_date,
        )
        log.info(
            "Solde moyen pondéré (mois N-1, dénominateur du rendement) - investi: %.2f EUR, non investi: %.2f EUR (%s to %s).",
            avg_invested_prev_month, avg_non_invested_prev_month, prev_month_end_date.replace(day=1), prev_month_end_date,
        )

    if current_month and avg_invested_prev_month is not None and avg_invested_prev_month > 0 and all_entries is not None:
        today_str = today_date.strftime("%Y-%m-%d")
        cash_weight = avg_non_invested_prev_month / (avg_non_invested_prev_month + avg_invested_prev_month)
        monthly_yield_rate_brut = statement_totals["gross_interest_received"] / avg_invested_prev_month
        monthly_yield_rate_net = net_interest_received / avg_invested_prev_month
        cash_drag_brut_value = cash_weight * monthly_yield_rate_brut
        cash_drag_net_value = cash_weight * monthly_yield_rate_net
        log.info(
            "Computed Cash drag: brut=%.2f%% net=%.2f%% (avg non-invested balance %.2f EUR, cash weight %.2f%%).",
            cash_drag_brut_value * 100, cash_drag_net_value * 100, avg_non_invested_prev_month, cash_weight * 100,
        )

        # Monthly gross-yield waterfall ("Rendements % brut" block, added
        # 2026-09-14) - the non-annualized, this-month-only sibling of the
        # since-inception XIRR waterfall below. Linear (see
        # shared/monthly_yield_waterfall.py's module docstring), so no
        # IRR-solving needed: each step's EUR delta / avg_total_balance.
        # Mintos has no live bonus/cashback feature today (month_bonus
        # stays 0.0 unless a bonus type ever shows up this month); fees
        # come from the summary's fee types.
        avg_total_balance_month = avg_invested_prev_month + avg_non_invested_prev_month
        missed_earnings_month = cash_drag_brut_value * avg_total_balance_month
        monthly_yield_steps = [
            ("Intérêts brut %", statement_totals["gross_interest_received"] + missed_earnings_month),
            ("Cash drag brut %", -missed_earnings_month),
            ("Bonus brut %", month_bonus),
            ("Frais brut %", -statement_totals["fees"]),
            ("Taxes brut %", -statement_totals["withholding_tax"]),
        ]
        monthly_yield_shares = compute_monthly_yield_shares(
            avg_total_balance_month, monthly_yield_steps, log=log, log_context="Mintos",
        )
        rendement_brut_value = sum(v for v in monthly_yield_shares.values() if v is not None)
        log.info(
            "Monthly gross-yield waterfall shares: Rendements %% brut=%.2f%% %r",
            rendement_brut_value * 100, {k: round(v * 100, 4) for k, v in monthly_yield_shares.items() if v is not None},
        )

        if xirr_value is not None and signed_cashflows is not None and since_inception_date is not None and total_outstanding > 0:
            avg_idle_cash_lifetime = compute_average_idle_cash(all_entries, since_inception_date.strftime("%Y-%m-%d"), today_str)
            # Time-weighted like the idle cash: end-of-period balance understates the yield on a fast-growing account.
            avg_invested_lifetime = compute_average_balances(all_entries, since_inception_date, today_date)[0]
            if avg_invested_lifetime is None or avg_invested_lifetime <= 0:
                avg_invested_lifetime = total_outstanding
            cash_weight_lifetime = avg_idle_cash_lifetime / (avg_idle_cash_lifetime + avg_invested_lifetime)
            try:
                lifetime_statement_totals = fetch_statement_totals(session, since_inception_date, today_date)
            except Exception:
                log.exception("Failed to fetch lifetime statement totals - Cash drag/Taxes/Intérêts XIRR shares will not be updated.")
                lifetime_statement_totals = None

            if lifetime_statement_totals is not None:
                lifetime_yield_rate = lifetime_statement_totals["gross_interest_received"] / avg_invested_lifetime
                cash_drag_lifetime_total = cash_weight_lifetime * lifetime_yield_rate
                missed_earnings = cash_drag_lifetime_total * (avg_idle_cash_lifetime + avg_invested_lifetime)
                lifetime_withholding_tax = lifetime_statement_totals["withholding_tax"]
                lifetime_gross_interest = lifetime_statement_totals["gross_interest_received"]

                # Waterfall decomposition (switched from Shapley
                # 2026-09-09, see shared/xirr_waterfall.py's module
                # docstring for why) - walks a true 0%-return baseline up
                # to total_with_cash in the fixed order Intérêts -> Cash
                # drag -> Bonus -> Frais -> Taxes, using GROSS interest
                # (not net) at the Intérêts step and subtracting
                # missed_earnings right after - each euro counted exactly
                # once, so the shares sum EXACTLY to XIRR real (checked at
                # runtime via a warning log). Mintos has a genuine
                # withholding-tax split (5% rate, see module docstring);
                # "XIRR Frais" covers the platform fee types.
                steps = [
                    ("XIRR Intérêts", lifetime_gross_interest + missed_earnings),
                    ("XIRR Cash drag", -missed_earnings),
                    ("XIRR Bonus", lifetime_bonus),
                    ("XIRR Frais", -lifetime_statement_totals["fees"]),
                    ("XIRR Taxes", -lifetime_withholding_tax),
                ]
                waterfall_shares = compute_waterfall_xirr_shares(
                    signed_cashflows[:-1], today_date, total_with_cash, steps,
                    log=log, log_context="Mintos",
                )
                bonus_xirr_contribution = waterfall_shares.get("XIRR Bonus")
                cash_drag_xirr_contribution = waterfall_shares.get("XIRR Cash drag")
                taxes_xirr_contribution = waterfall_shares.get("XIRR Taxes")
                frais_xirr_contribution = waterfall_shares.get("XIRR Frais") or 0.0
                interest_xirr_contribution = waterfall_shares.get("XIRR Intérêts")
                log.info(
                    "XIRR Waterfall shares (since-inception, avg idle cash %.2f EUR, missed earnings ~%.2f EUR): %r",
                    avg_idle_cash_lifetime, missed_earnings, {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
                )
    elif not current_month and all_entries is not None:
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

    labeled_amounts = {
        "intérêts brut prêts": statement_totals["gross_interest_received_loans"],
        "intérêts brut obligations": statement_totals["gross_interest_received_obligations"],
        "prélèvements": statement_totals["withholding_tax_interest"],
        "prélèvements bonus": statement_totals["withholding_tax_bonus"],
    }
    if current_month:
        labeled_amounts["en cours prêts"] = portfolio_split["loans"]
        labeled_amounts["en cours obligations"] = portfolio_split["bonds"]

    # Mintos' Sheet block was split (2026-07-29) into 4 individually-labeled
    # sub-rows instead of a single merged "intérêts brut" row directly below
    # the platform - fill_current_month_amounts() assumes THAT single-row
    # shape and would silently write into the wrong row ("en cours prêts")
    # here, so this uses the label-matching variant instead.
    # "prélèvements" (verified live 2026-08-05) sits several rows below the
    # "Mintos" row - the search is bounded dynamically (stops at the next
    # platform's own row), no hardcoded `max_rows` needed.
    fill_current_month_amounts_with_labels(
        platform=PLATFORM_LABEL,
        total=total_with_cash,
        labeled_amounts=labeled_amounts,
        skip_total=not current_month,
    )

    # "Cash drag"/"XIRR" and the XIRR Bonus/Cash drag/Taxes-Frais/Intérêts
    # pie-chart shares sit further below Mintos' block (rows already added
    # by the user, mirroring Afranga/Swaper/Lendermarket/PeerBerry/Loanch's
    # own blocks) - past "Bonus"/"prime"/"cashback"/"concours" (unused
    # here, Mintos has no bonus/cashback feature). Only included when
    # actually computed (current month only).
    # UPDATED 2026-08-19: "XIRR Intérêts" sits right after "XIRR
    # Taxes/Frais" (mirrors Loanch's/Bienprêter's/Afranga's/Iuvo's/
    # Lendermarket's own block layout) - this pushes the block one row
    # taller than it was before, so max_rows is bumped 18 -> 19 to keep the
    # search bounded before the next platform block. IMPORTANT: a "XIRR
    # Intérêts" row must exist in the Mintos block on the sheet itself
    # (right after "XIRR Taxes/Frais") for this new value to actually land
    # somewhere - this script fills an existing row by label, it doesn't
    # insert new labelled rows into this block.
    bonus_breakdown = {}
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
    if bonus_breakdown:
        fill_current_month_bonus_breakdown(platform=PLATFORM_LABEL, breakdown=bonus_breakdown)

    # "Répartition géographique": the "Mintos" row itself is a computed
    # cell in the Sheet (sums its own sub-rows) - only write the per-issuer
    # rows below it, same pattern as Swaper. Per-issuer amounts are also
    # only the CURRENT balance, so only written for the real current month.
    if current_month:
        # Fetched once for the country detection below and the "durée" tab.
        try:
            loan_investments = fetch_loan_investments(session)
        except Exception:
            log.exception("Failed to fetch Mintos' loan investments.")
            loan_investments = None
        geo_entries = with_countries(
            [{"name": name, "amount": round(amount, 2)} for name, amount in combined_originators.items()],
            fetch_originator_countries(session, loan_investments, [o["originator"] for o in bond_issuers]),
        )
        fill_geographic_repartition_amounts(geo_entries, platform="Mintos")
        fill_geographic_repartition_uninvested_amount("Mintos", account_summary["available"])

        # Own try/except: the "durée" tab is a secondary view, its failure
        # must not fail the whole run.
        rates = RateWeights()
        try:
            if loan_investments is None:
                loan_investments = fetch_loan_investments(session)
            investments = loan_investments + fetch_bond_investments(session)
            base_terms = fetch_note_series_base_terms(session, investments)
            fetch_late_loans(session, investments, today_date)
            buyback_terms = {}
            fill_remaining_duration_amounts(
                "Mintos",
                aggregate_remaining_durations(investments, today_date, rates, base_terms, buyback_terms),
                rates=rates,
                buyback_terms=buyback_terms,
                bought_back=bought_back_amounts(all_entries, update_isin_originators(investments), today_date),
            )
        except Exception:
            log.exception("Failed to update the 'durée' sheet for Mintos.")
        else:
            try:
                fill_rate_amounts("Mintos", rates)
            except Exception:
                log.exception("Failed to update the 'taux' sheet for Mintos.")


if __name__ == "__main__":
    run()