"""Bricks (app.bricks.co) portfolio balance fetcher.

Same family as bienpreter_diversification.py / monefit_diversification.py:
Bricks is a French real-estate crowdfunding platform (immobilier), not
broken down by loan originator here - per the user's request this just
logs in and reads two figures:
  - "Investissements en cours" (currently invested capital)
  - "Solde total" (cash wallet balance = "Solde principal" + "Solde
    cadeau")
and hands total = investissements_en_cours + solde_total to
fill_current_month_amounts() - same pattern as
bienpreter_diversification.py (which similarly sums two dashboard
figures into one total), mirroring every other *_diversification.py.

REWRITTEN 2026-07-17 to use plain `requests` instead of Playwright (no
browser at all), the same technique used for
goandgrow_diversification.py. Historical context (kept for anyone reading
this later): earlier testing (2026-07-16) found that a plain non-browser
HTTP client (urllib) hitting api.bricks.co got blocked by Cloudflare (HTTP
403, "error code: 1010", Bot Fight Mode) on an OPTIONS CORS-preflight
request specifically - this led to a whole workaround (BRICKS_STORAGE_
STATE_B64: seed a Playwright storage_state exported from a real manual
login, since Playwright itself worked fine from the user's home network
but NOT from GitHub Actions' sign-in attempt, which also got "Failed to
fetch" errors matching that same Cloudflare block). Re-tested 2026-07-17
with a real Python `requests` session (not urllib, not an OPTIONS
preflight - a direct POST, which is what actually matters since browsers
only send an OPTIONS preflight for genuinely cross-origin requests, not
what a same-machine non-browser script needs to send) and it went through
cleanly: `POST api.bricks.co/api/auth/sign-in/email` returned a normal 200
with a real session cookie (`__Secure-better-auth.session_token`, 7-day
`Max-Age`), and every authenticated endpoint tested worked immediately
after. Whatever was blocking the OPTIONS preflight either doesn't apply to
a direct POST, or Cloudflare's rule has changed/relaxed since - either way,
this is now CONFIRMED working end-to-end against the real account, so the
Playwright + BRICKS_STORAGE_STATE_B64 workaround is no longer needed and
has been removed (see .github/workflows/diversification.yml). If this
platform ever gets blocked again for the plain HTTP approach too, revisit
this docstring before assuming a Playwright-based fix is the only option -
try a plain `requests` session again first, it may just work.

Auth mechanism: `POST https://api.bricks.co/api/auth/sign-in/email` with
JSON body `{"email": ..., "password": ...}` sets a
`__Secure-better-auth.session_token` cookie (a "better-auth" library
session, HttpOnly/Secure/SameSite=None) - `requests.Session()`'s cookie
jar carries it automatically on every subsequent request to
api.bricks.co, no bearer-token/header wiring needed. No session
persistence across runs is implemented (same design choice as
goandgrow_diversification.py) - logging in fresh every run is cheap and
avoids ever needing to think about cookie/session expiry.

Data sources (both real JSON APIs, found 2026-07-17 by downloading the
Expo/React-Native-Web SPA's JS bundles - `https://app.bricks.co/` links to
`/_expo/static/js/web/index-<hash>.js`, filename may change on future
redeploys, re-fetch the homepage HTML to find the current one if this
404s later - and grepping for `investor/` API path string literals):
  - `GET https://api.bricks.co/investor/portfolio/wealth/home-metrics` ->
    `{"portfolioCurrentValue": <cents>, "balanceAvailable": <cents>,
    "giftBalance": <cents>}` - this is exactly the "Patrimoine" widget's
    data (verified 2026-07-17 against the real account: portfolioCurrentValue
    = 308753 cents = 3087.53 EUR "Investissements en cours",
    balanceAvailable = 39973 cents = 399.73 EUR "Solde principal",
    giftBalance = 27 cents = 0.27 EUR "Solde cadeau" - total =
    3087.53 + 399.73 + 0.27 = 3487.53 EUR, matching the exact total
    verified via DOM-scraping in an earlier session). `solde_total` =
    balanceAvailable + giftBalance (mirrors the DOM widget's own "Solde
    total" = "Solde principal" + "Solde cadeau" breakdown).
  - `GET https://api.bricks.co/investor/portfolio/revenue?startDate=
    <yyyy-mm>&endDate=<yyyy-mm>` (MONTH granularity, unlike every other
    platform's day-level "1st of month to today" - using the current
    month for both start/end gives month-to-date) - same endpoint/shape
    already verified in earlier sessions (see fetch_current_month_revenue_totals()
    below), now just called directly via `requests` instead of through
    `page.evaluate(fetch(...))`.

Login is a real 401 (`{"message": "Invalid email or password", "code":
"INVALID_EMAIL_OR_PASSWORD"}`) on wrong credentials, not a Cloudflare
block page - handled as a normal auth failure.

IMPORTANT (2026-07-15, still applies): fill_current_month_amounts() IS
called, despite a known Sheet layout issue the user was made aware of and
chose to accept: the "Bricks" row (under the "Crowdfunding immobilier"
section) has NO blank spacer row below it like every other platform - the
very next row is "Bourse" (a different, unrelated section).
fill_current_month_amounts() always writes the platform's own row (total)
AND the row directly below it (gross_interest_received) at the
current-month column - here that second write lands on Bourse's row
instead of a spacer. The user was asked twice whether to insert a blank
row first and explicitly said not to worry about it and to just call the
Sheet function anyway - don't "fix" this by skipping the Sheet call again
without being asked.

Added 2026-09-07: Cash drag/XIRR/XIRR Bonus/XIRR Cash drag/XIRR Taxes/Frais/
XIRR Interets, mirroring the same block already built for Afranga/Swaper/
Lendermarket/PeerBerry/Loanch/Mintos/Lande - per explicit user request,
same corrections as afranga_diversification.py's 2026-09-07 backfill-month
fix (see that module's docstring), applied here from scratch. Unlike
Afranga (separate Details/Summary endpoints) or Loanch (a transaction-type
enum ledger), Bricks exposes a SINGLE unified per-transaction wallet
ledger, found via a real browser network capture (Playwright, logged in
with BRICKS_EMAIL/PASSWORD) while opening the "Mon solde" ("wallet") page:

    GET https://api.bricks.co/wallet-transactions?cursor=<offset>&take=50
    -> {"data": [{"id", "kind", "createdAt": "<ISO8601>", "status":
    confirmed/canceled/declined, "value": <cents, SIGNED for its real
    wallet-cash impact>, "giftBalanceChange": <cents>, "propertyId"/
    "propertyName": <only for property-linked kinds>, ...}], "cursor":
    <next page's cursor>, "size": 0}. `take` silently caps at 50
    server-side (2000 tested, still returned 50) - pagination is by
    `cursor` (a simple forward offset) only, newest-first, no date-range
    filter (same limitation as Loanch's transaction API) - the incremental
    cache below stops as soon as an already-cached id is seen.

    Every `kind` observed by paginating the ENTIRE account history (332
    transactions, 2025-04-16 to today) and reconciling against the live
    home-metrics API (see fetch_balances() above) - reconstructing BOTH
    the invested principal ("Investissements en cours") AND the wallet
    cash balance ("Solde total") from ONLY the confirmed rows' `value`
    field matched the live API EXACTLY (3060.34 EUR / 441.96 EUR),
    confirming the classification below is complete and correct:
      - "primary_purchase_with_refund" (confirmed only - status
        "canceled" means the purchase was refunded and net-zero - since
        Nov 2026 Bricks ALSO lists a matching "primary_purchase_refund"/
        "primary_refund_property_not_financed" row per canceled purchase
        (back-dated); those are ignored, see _REFUND_KINDS) -
        INVESTMENT: value negative (wallet -> project), outstanding
        increases by -value.
      - "obligation_principal_repayment_partial"/"_final" - REPAYMENT:
        value positive (project -> wallet), outstanding decreases by
        -value (same formula as investment, just the opposite sign of
        value).
      - "topup_wire"/"topup_card" (confirmed only - "declined" card
        top-ups never reached the wallet) - EXTERNAL deposit cashflow
        for XIRR (value positive).
      - "withdrawal" - EXTERNAL withdrawal cashflow for XIRR (value
        negative).
      - "recurring_revenue" - gross interest received (gross, i.e.
        BEFORE tax - matches the existing revenue endpoint's
        obligationCoupons.untaxedTotal).
      - "withholding_tax" - tax withheld on interest (value negative,
        stored here as a positive amount, same sign convention as
        Afranga's own withholding_tax).
      - "boosted_balance_gain"/"refer_referee" - bonus/referral income
        (matches the existing revenue endpoint's boostedBalanceGain/
        referrals totals exactly).
      - Every kind above only ever affects the WALLET cash balance via
        its own `value` (no separate direction lookup needed, unlike
        Afranga's CSS-class-based direction-in/out) -
        _wallet_balance_as_of()/compute_average_idle_cash() below simply
        sum `value` for every CONFIRMED row regardless of kind.

    Live re-check 2026-12-16 (390 rows): every kind above, and no other, is
    present. A confirmed row of any other kind is now reported
    (_report_unknown_kinds: log.warning + e-mail, see shared/flow_types.py).

    Because the ledger is fetched back to account inception (like
    Loanch), reconstruct_outstanding()/_wallet_balance_as_of() start
    accumulating from a true 0, and - UNLIKE every other platform in this
    repo - the reconstructed total (outstanding + wallet balance) can
    ALSO stand in for a BACKFILLED month's "total" (see run() below):
    home-metrics is a live-only endpoint with no historical equivalent,
    but since reconstructing from the ledger matches it exactly for
    today, it's used as a genuine historical total instead of Bricks'
    previous skip_total=True lock for any non-current month.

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
single "XIRR Taxes/Frais" share into "XIRR Taxes" (withholding tax) and
"XIRR Frais" - Bricks has no platform-fee concept distinct from
withholding tax (no separate fee `kind` was ever found in the wallet
ledger), so "XIRR Frais" is hardcoded to 0.0, not computed via Shapley.
Note "XIRR Cash drag" here is the LIFETIME (since-inception) share,
distinct from the plain monthly "Cash drag" row above, which is unchanged.

Required env vars:
    BRICKS_EMAIL, BRICKS_PASSWORD       -> Bricks account credentials
Optional:
    GOOGLE_SHEET_ID, GOOGLE_CREDENTIALS  -> used to write this month's
                                            totals to the Google Sheet via
                                            fill_current_month_amounts()/
                                            fill_current_month_bonus_breakdown()
                                            (see google_sheet.py)
"""

import os
import sys
import time
import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

import requests

try:
    from shared.google_sheet import (
        fill_current_month_amounts,
        fill_current_month_bonus_breakdown,
        fill_bricks_project_geo_amounts,
        fill_geographic_repartition_uninvested_amount,
        fill_remaining_duration_amounts,
    )
    from shared.report_date import get_report_now, is_current_month
except ModuleNotFoundError:
    # Support direct execution (python diversification/bricks_diversification.py)
    # where the project root may not be on sys.path.
    project_root = Path(__file__).resolve().parents[1]
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    from shared.google_sheet import (
        fill_current_month_amounts,
        fill_current_month_bonus_breakdown,
        fill_bricks_project_geo_amounts,
        fill_geographic_repartition_uninvested_amount,
        fill_remaining_duration_amounts,
    )
    from shared.report_date import get_report_now, is_current_month

from shared.rate_sheet import fill_rate_amounts
from shared.flow_types import report_unknown_flow_types
from shared.remaining_duration import RateWeights, overdue_months_and_days, remaining_months_and_days
from shared.session_cache import get_or_refresh_session
from shared.state import load_state, save_state
from shared.weighted_average import INVESTED_BALANCE_LABEL, NON_INVESTED_BALANCE_LABEL, compute_time_weighted_average
from shared.monthly_yield_waterfall import compute_monthly_yield_shares
from shared.xirr import compute_xirr
from shared.xirr_waterfall import compute_waterfall_xirr_shares

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("bricks_diversification")

SIGNIN_URL = "https://api.bricks.co/api/auth/sign-in/email"
HOME_METRICS_URL = "https://api.bricks.co/investor/portfolio/wealth/home-metrics"
REVENUE_API_URL = "https://api.bricks.co/investor/portfolio/revenue"
WALLET_TRANSACTIONS_URL = "https://api.bricks.co/wallet-transactions"
PORTFOLIO_PROPERTIES_URL = "https://api.bricks.co/investor/portfolio/properties"
# financialStatus de l'API -> statut (absent = projet sain), utilisé pour regrouper retards/défauts dans l'onglet "durée".
_PROJECT_STATUS_SECTIONS = {"repayment-delay": "delay", "repayment-default": "default"}
# Server-side cap, confirmed live (requesting take=2000 still only returned 50).
WALLET_TRANSACTIONS_PAGE_SIZE = 50
# Incremental cache of every wallet-transactions row ever fetched (since
# account inception) - same idea as loanch_diversification.XIRR_CASHFLOWS_STATE_FILE.
SESSION_STATE_FILE = Path(__file__).parent / "bricks_diversification_session_state.json"
XIRR_CASHFLOWS_STATE_FILE = Path(__file__).parent / "bricks_xirr_cashflows_state.json"
XIRR_CASHFLOWS_STATE_DEFAULT = {"all_entries": []}

# wallet-transactions "kind" classification - see module docstring for how
# each was verified (live reconciliation against home-metrics' own
# portfolioCurrentValue/balanceAvailable+giftBalance).
_DEPOSIT_KINDS = {"topup_wire", "topup_card"}
_WITHDRAWAL_KIND = "withdrawal"
_OUTSTANDING_KINDS = {
    "primary_purchase_with_refund", "obligation_principal_repayment_partial", "obligation_principal_repayment_final",
}
# Refund rows Bricks back-filled into the ledger in Nov 2026 (dated back to
# 2025-04) for purchases that are already status "canceled" and therefore
# ignored (net zero) - counting the refund without its canceled purchase
# inflated the reconstructed total by exactly the refunded amount (1360 EUR)
# vs. home-metrics and pushed the XIRR to ~21%. Ignored together with them.
_REFUND_KINDS = {"primary_purchase_refund", "primary_refund_property_not_financed"}
LEDGER_RECONCILIATION_TOLERANCE_EUR = 1.0
_INTEREST_KIND = "recurring_revenue"
_TAX_KIND = "withholding_tax"
_BONUS_KINDS = {"boosted_balance_gain", "refer_referee"}
_KNOWN_KINDS = (
    _DEPOSIT_KINDS | {_WITHDRAWAL_KIND, _INTEREST_KIND, _TAX_KIND} | _OUTSTANDING_KINDS | _REFUND_KINDS | _BONUS_KINDS
)
# Sentinel "since the dawn of time" start date for lifetime/since-inception
# range sums below - the ledger itself never has anything before account
# inception, so this is just a convenient lower bound.
_LEDGER_EPOCH = date(2000, 1, 1)
# Bricks' revenue endpoint is aggregated by MONTH (not day like every other
# platform's equivalent) - using the current month for both startDate/endDate
# gives month-to-date totals. Pinned explicitly rather than relying on the
# executing machine's local clock (e.g. UTC on a CI runner), same pattern as
# every other *_diversification.py's REPORT_TIMEZONE.
REPORT_TIMEZONE = ZoneInfo("Europe/Paris")

BRICKS_EMAIL = os.environ.get("BRICKS_EMAIL")
BRICKS_PASSWORD = os.environ.get("BRICKS_PASSWORD")


def login(session: requests.Session) -> None:
    """Log in to Bricks via a direct POST to its sign-in API (no browser -
    see module docstring). Sets the `__Secure-better-auth.session_token`
    cookie on `session` for all subsequent authenticated requests."""
    log.info("Signing in to Bricks as %s...", BRICKS_EMAIL)
    resp = session.post(SIGNIN_URL, json={"email": BRICKS_EMAIL, "password": BRICKS_PASSWORD}, timeout=15)
    log.info("Sign-in response: status=%s", resp.status_code)
    if resp.status_code != 200:
        raise RuntimeError(f"Bricks login failed: HTTP {resp.status_code} - {resp.text[:300]}")
    if "__Secure-better-auth.session_token" not in session.cookies.get_dict():
        raise RuntimeError("Bricks login did not return a session cookie - response: " + resp.text[:300])
    log.info("Logged in successfully.")


def fetch_balances(session: requests.Session) -> dict:
    """Fetch "Investissements en cours" / "Solde total" (and its "Solde
    principal"/"Solde cadeau" breakdown) via the portfolio wealth
    home-metrics API - see module docstring for the verified field
    mapping."""
    log.info("Requesting Bricks portfolio wealth home-metrics...")
    resp = session.get(HOME_METRICS_URL, timeout=15)
    log.info("Home-metrics response: status=%s", resp.status_code)
    if resp.status_code == 401:
        # Seen on at least one other account: a valid, just-established session
        # can still 401 here once - log details and retry once after a short
        # pause in case it's a server-side session-propagation race.
        log.warning(
            "Home-metrics returned 401 right after a successful login - headers=%r body=%s. "
            "Retrying once after a short pause.",
            {k: v for k, v in resp.headers.items() if k.lower() in ("cf-ray", "server", "content-type")},
            resp.text[:500],
        )
        time.sleep(3)
        resp = session.get(HOME_METRICS_URL, timeout=15)
        log.info("Home-metrics retry response: status=%s", resp.status_code)
    if resp.status_code != 200:
        raise RuntimeError(
            f"Bricks home-metrics endpoint returned status {resp.status_code} - body: {resp.text[:500]}"
        )

    data = resp.json()
    log.info("Raw home-metrics payload: %r", data)

    try:
        investments_en_cours = round(float(data.get("portfolioCurrentValue") or 0) / 100, 2)
    except (TypeError, ValueError):
        raise RuntimeError(f"Could not parse 'portfolioCurrentValue' out of {data.get('portfolioCurrentValue')!r}.")
    try:
        solde_principal = round(float(data.get("balanceAvailable") or 0) / 100, 2)
    except (TypeError, ValueError):
        raise RuntimeError(f"Could not parse 'balanceAvailable' out of {data.get('balanceAvailable')!r}.")
    try:
        solde_cadeau = round(float(data.get("giftBalance") or 0) / 100, 2)
    except (TypeError, ValueError):
        log.warning("Could not parse 'giftBalance' %r - defaulting to 0.0.", data.get("giftBalance"))
        solde_cadeau = 0.0

    solde_total = round(solde_principal + solde_cadeau, 2)

    return {
        "investments_en_cours": investments_en_cours,
        "solde_total": solde_total,
        "solde_principal": solde_principal,
        "solde_cadeau": solde_cadeau,
    }


def fetch_current_month_revenue_totals(session: requests.Session) -> dict:
    """Fetch this calendar month's gross/net interest received and
    withholding tax from the same JSON API the "Suivi" > "Revenus" page
    (https://app.bricks.co/portfolio/revenues) itself calls - that page's
    whole UI is rendered on a react-native-skia canvas (no accessible DOM
    text to scrape at all, unlike the Accueil page), so this replays the
    request directly instead.

    Verified against the real account on 2026-07-15 (see module docstring
    for the full reconciliation, incl. cross-checking the full-history
    range against the Accueil page's "Revenus ... perçus depuis le début"
    = 527.61 EUR, exact match): `GET .../investor/portfolio/revenue?
    startDate=<yyyy-mm>&endDate=<yyyy-mm>` (MONTH granularity - the current
    month for both gives month-to-date) returns `{"revenuesTotal":
    {"untaxedTotal": <cents>, "taxedTotal": <cents>, "revenues": {
    "referrals": {"total": <cents>}, "boostedBalanceGain": {"total":
    <cents>}, "obligationCoupons": {"untaxedTotal": <cents>, "taxedTotal":
    <cents>, ...}, ...}}}`.

    Per explicit user request (2026-07-17), interest is now dissociated
    from bonus/cashback/referral income instead of folding everything into
    one figure: `revenuesTotal.revenues.obligationCoupons.untaxedTotal`/
    `.taxedTotal` are the REAL rent-coupon-only interest (excludes
    referrals/boosted-balance gains), while `bonus_cashback_contest` =
    `referrals.total + boostedBalanceGain.total` (both pass through
    untaxed, verified 2026-07-17: this month's referrals=0,
    boostedBalanceGain=0, obligationCoupons.untaxedTotal=2248==
    revenuesTotal.untaxedTotal=2248, confirming the identity
    untaxedTotal = obligationCoupons.untaxedTotal + referrals.total +
    boostedBalanceGain.total holds and obligationCoupons alone can safely
    be used as the "real" gross/net interest going forward).
    `withholding_tax` = obligationCoupons gross - net (interest-only tax,
    referrals/boosted-balance gains being untaxed have none to subtract).
    """
    month_str = get_report_now(REPORT_TIMEZONE).strftime("%Y-%m")
    log.info("Requesting Bricks revenue endpoint for %s...", month_str)

    resp = session.get(
        REVENUE_API_URL,
        params={"startDate": month_str, "endDate": month_str},
        timeout=15,
    )
    log.info("Revenue endpoint response: status=%s", resp.status_code)
    if resp.status_code != 200:
        raise RuntimeError(f"Bricks revenue endpoint returned status {resp.status_code}")

    revenues_total = (resp.json() or {}).get("revenuesTotal") or {}
    revenues_detail = revenues_total.get("revenues") or {}
    obligation_coupons = revenues_detail.get("obligationCoupons") or {}
    log.info("Raw revenuesTotal for %s: %r", month_str, revenues_total)

    try:
        gross_interest_received = round(float(obligation_coupons.get("untaxedTotal") or 0) / 100, 2)
    except (TypeError, ValueError):
        log.warning("Could not parse obligationCoupons 'untaxedTotal' %r - defaulting to 0.0.", obligation_coupons.get("untaxedTotal"))
        gross_interest_received = 0.0
    try:
        net_interest_received = round(float(obligation_coupons.get("taxedTotal") or 0) / 100, 2)
    except (TypeError, ValueError):
        log.warning("Could not parse obligationCoupons 'taxedTotal' %r - defaulting to 0.0.", obligation_coupons.get("taxedTotal"))
        net_interest_received = 0.0

    withholding_tax = round(gross_interest_received - net_interest_received, 2)

    try:
        referrals_total = float((revenues_detail.get("referrals") or {}).get("total") or 0) / 100
    except (TypeError, ValueError):
        log.warning("Could not parse 'referrals.total' %r - defaulting to 0.0.", (revenues_detail.get("referrals") or {}).get("total"))
        referrals_total = 0.0
    try:
        boosted_balance_gain_total = float((revenues_detail.get("boostedBalanceGain") or {}).get("total") or 0) / 100
    except (TypeError, ValueError):
        log.warning("Could not parse 'boostedBalanceGain.total' %r - defaulting to 0.0.", (revenues_detail.get("boostedBalanceGain") or {}).get("total"))
        boosted_balance_gain_total = 0.0
    bonus_cashback_contest = round(referrals_total + boosted_balance_gain_total, 2)

    log.info(
        "Parsed revenue totals for %s: gross_interest_received=%.2f, net_interest_received=%.2f, "
        "withholding_tax=%.2f, bonus_cashback_contest=%.2f (referrals=%.2f, boosted_balance_gain=%.2f)",
        month_str, gross_interest_received, net_interest_received, withholding_tax,
        bonus_cashback_contest, referrals_total, boosted_balance_gain_total,
    )
    return {
        "gross_interest_received": gross_interest_received,
        "net_interest_received": net_interest_received,
        "withholding_tax": withholding_tax,
        "bonus_cashback_contest": bonus_cashback_contest,
        "referrals": referrals_total,
        "boosted_balance_gain": boosted_balance_gain_total,
    }


def fetch_active_project_geo_amounts(session: requests.Session, all_entries: list = None) -> tuple:
    """Projets Bricks en cours sous la forme ``(project_amounts, project_statuses)`` :
    ``{nom: {pays: capital restant}}`` et ``{nom: "current"|"delay"|"default"}``.

    Source : ``GET /investor/portfolio/properties`` (la page "Mes projets"), qui renvoie ``ongoing``/``refunded``
    et ``total.value`` (centimes = "Investissements en cours"). ``brickPrice`` est arrondi à l'euro près après un
    remboursement partiel (écart vérifié de 0.22 EUR sur le total) : si le grand livre ``all_entries`` est fourni et
    que son capital restant par projet colle au centime à ``total.value``, c'est lui qui donne les montants ;
    sinon repli sur ``brickCount * brickPrice`` (tolérance proportionnelle au nombre de bricks).
    """
    log.info("Requesting Bricks portfolio properties...")
    resp = session.get(PORTFOLIO_PROPERTIES_URL, timeout=15)
    log.info("Portfolio properties response: status=%s", resp.status_code)
    if resp.status_code != 200:
        raise RuntimeError(f"Bricks portfolio properties endpoint returned status {resp.status_code}")
    resp.encoding = "utf-8"
    data = resp.json() or {}

    ongoing = data.get("ongoing") or []
    expected_total = round(float((data.get("total") or {}).get("value") or 0) / 100, 2)

    ledger = {}
    for entry in all_entries or []:
        if _is_confirmed(entry) and entry.get("kind") in _OUTSTANDING_KINDS and entry.get("propertyId"):
            ledger[entry["propertyId"]] = ledger.get(entry["propertyId"], 0.0) - _entry_value(entry)
    ledger_amounts = {p.get("propertyId"): round(ledger.get(p.get("propertyId"), 0.0), 2) for p in ongoing}
    use_ledger = bool(ledger) and abs(sum(ledger_amounts.values()) - expected_total) <= 0.02
    log.info("Per-project amounts from the %s.", "wallet ledger" if use_ledger else "brickCount * brickPrice")

    project_amounts = {}
    project_statuses = {}
    for project in ongoing:
        name = (project.get("propertyName") or "").strip()
        if use_ledger:
            amount = ledger_amounts[project.get("propertyId")]
        else:
            amount = round(float(project.get("brickCount") or 0) * float(project.get("brickPrice") or 0) / 100, 2)
        if not name or amount <= 0:
            continue
        country = (project.get("country") or "").strip()
        countries = project_amounts.setdefault(name, {})
        countries[country] = round(countries.get(country, 0.0) + amount, 2)
        project_statuses[name] = _PROJECT_STATUS_SECTIONS.get(project.get("financialStatus"), "current")

    parsed_total = round(sum(a for countries in project_amounts.values() for a in countries.values()), 2)
    total_bricks = sum(float(p.get("brickCount") or 0) for p in ongoing)
    if abs(parsed_total - expected_total) > (0.02 if use_ledger else 0.10 + 0.005 * total_bricks):
        raise RuntimeError(
            f"Bricks projects total {parsed_total:.2f} EUR != portfolio total {expected_total:.2f} EUR - "
            "répartition non mise à jour pour ne supprimer aucune ligne à tort."
        )
    log.info(
        "Bricks projects: %d en cours (%.2f EUR), statuts: %r",
        len(project_amounts), parsed_total, {s: list(project_statuses.values()).count(s) for s in set(project_statuses.values())},
    )
    return project_amounts, project_statuses


def fetch_project_maturity_dates(session: requests.Session) -> dict:
    """``{nom de projet: date d'échéance}`` des projets en cours, depuis ``lastEcheancePeriod`` ("YYYY-MM",
    mois du dernier remboursement, vérifié en direct le 2026-10-16 : ``contractRemainingMonths`` en est l'écart
    en mois et ``principalRepayments`` y place le solde du capital). Bricks ne donne pas le jour : on retient la
    fin de ce mois, échéance au plus tard."""
    resp = session.get(PORTFOLIO_PROPERTIES_URL, timeout=15)
    if resp.status_code != 200:
        raise RuntimeError(f"Bricks portfolio properties endpoint returned status {resp.status_code}")
    resp.encoding = "utf-8"
    maturities = {}
    for project in (resp.json() or {}).get("ongoing") or []:
        name = (project.get("propertyName") or "").strip()
        period = project.get("lastEcheancePeriod")
        if not name or not period:
            continue
        year, month = (int(part) for part in period.split("-"))
        next_month_start = date(year + (month == 12), month % 12 + 1, 1)
        maturities[name] = next_month_start - timedelta(days=1)
    return maturities


def fetch_project_missed_payment_dates(session: requests.Session) -> dict:
    """``{nom de projet: date du coupon manqué}`` des projets en retard/défaut (``financialStatus`` =
    ``repayment-delay``/``repayment-default``), depuis ``GET /investor/portfolio/properties/{propertyId}``.

    Ce détail donne ``nextRevenue.month`` ("YYYY-MM", prochain coupon à verser) : pour un projet sain c'est
    toujours le mois suivant, pour un projet en retard/défaut c'est le mois du coupon non versé, parfois déjà
    passé (vérifié en direct le 2026-10-16 : p. ex. "2026-07" pour un projet en retard dont le dernier coupon
    versé date du 2026-06-08). Bricks ne donne pas le jour : on reprend celui du dernier coupon versé
    (``pastRevenues``, toujours entre le 5 et le 10 du mois en direct), à défaut le 8. Les projets dont le détail
    est introuvable sont ignorés (repli sur l'échéance dans :func:`aggregate_remaining_durations`)."""
    resp = session.get(PORTFOLIO_PROPERTIES_URL, timeout=15)
    if resp.status_code != 200:
        raise RuntimeError(f"Bricks portfolio properties endpoint returned status {resp.status_code}")
    resp.encoding = "utf-8"
    missed = {}
    for project in (resp.json() or {}).get("ongoing") or []:
        name = (project.get("propertyName") or "").strip()
        if not name or project.get("financialStatus") not in _PROJECT_STATUS_SECTIONS:
            continue
        try:
            detail_resp = session.get(f"{PORTFOLIO_PROPERTIES_URL}/{project.get('propertyId')}", timeout=15)
            if detail_resp.status_code != 200:
                raise RuntimeError(f"HTTP {detail_resp.status_code}")
            detail = detail_resp.json() or {}
            year, month = (int(part) for part in detail["nextRevenue"]["month"].split("-"))
            past = detail.get("pastRevenues") or []
            day = int(past[-1]["date"][8:10]) if past else 8
            next_month_start = date(year + (month == 12), month % 12 + 1, 1)
            missed[name] = date(year, month, min(day, (next_month_start - timedelta(days=1)).day))
        except Exception as exc:
            log.warning("No missed-coupon date for Bricks project %r: %s", name, exc)
    return missed


def fetch_project_rates(session: requests.Session) -> dict:
    """``{nom de projet: taux d'intérêt annuel en %}`` des projets en cours, depuis ``property.interestRate`` de
    ``GET /investor/portfolio/properties/{propertyId}`` (ex. ``10.5`` ; vérifié en direct le 2026-10-26 : en pourcent,
    cohérent avec le coupon mensuel ``nextRevenue``). La liste ne le donne pas. Un projet dont le taux est
    introuvable est ignoré."""
    resp = session.get(PORTFOLIO_PROPERTIES_URL, timeout=15)
    if resp.status_code != 200:
        raise RuntimeError(f"Bricks portfolio properties endpoint returned status {resp.status_code}")
    resp.encoding = "utf-8"
    project_rates = {}
    for project in (resp.json() or {}).get("ongoing") or []:
        name = (project.get("propertyName") or "").strip()
        if not name:
            continue
        try:
            detail_resp = session.get(f"{PORTFOLIO_PROPERTIES_URL}/{project.get('propertyId')}", timeout=15)
            if detail_resp.status_code != 200:
                raise RuntimeError(f"HTTP {detail_resp.status_code}")
            project_rates[name] = float(detail_resp.json()["property"]["interestRate"])
        except Exception as exc:
            log.warning("No interest rate for Bricks project %r: %s", name, exc)
    return project_rates


def fetch_project_base_terms(session: requests.Session) -> dict:
    """``{nom de projet: (mois, 0)}`` durée de base (d'origine) des projets en cours, depuis
    ``investmentHorizonInMonths`` de ``GET /investor/portfolio/properties`` (horizon de placement annoncé à la
    souscription, vérifié en direct le 2026-10-26 ; égal à ``property.investmentHorizonInMonths`` du détail). Les
    prolongations ne sont pas comptées : ``contractDuration.totalMonths`` du détail les inclut (p. ex. 12 -> 24).
    Un projet sans horizon valide est ignoré."""
    resp = session.get(PORTFOLIO_PROPERTIES_URL, timeout=15)
    if resp.status_code != 200:
        raise RuntimeError(f"Bricks portfolio properties endpoint returned status {resp.status_code}")
    resp.encoding = "utf-8"
    base_terms = {}
    for project in (resp.json() or {}).get("ongoing") or []:
        name = (project.get("propertyName") or "").strip()
        try:
            months = int(project.get("investmentHorizonInMonths"))
        except (TypeError, ValueError):
            continue
        if name and months > 0:
            base_terms[name] = (months, 0)
    return base_terms


def aggregate_remaining_durations(
    project_amounts: dict, maturities: dict, today: date, project_statuses: dict = None, missed_dates: dict = None,
    rates=None, project_rates: dict = None, base_terms: dict = None,
) -> dict:
    """Groupe les projets (même clé que la répartition géographique) par durée restante à `today`
    (mois, jours) : ``{projet: {(mois, jours): capital restant}}``. Les projets sans échéance connue
    sont ignorés (avec un avertissement).

    Si `rates` (:class:`shared.remaining_duration.RateWeights`) est fourni, y ajoute le taux annuel en % de chaque
    projet (`project_rates`, voir :func:`fetch_project_rates`) pondéré par son capital restant, ainsi que sa durée
    de base `base_terms` (voir :func:`fetch_project_base_terms`, None si inconnue) pour l'onglet "taux".

    Projet en retard ("delay") ou en défaut ("default") d'après `project_statuses` : il est groupé par
    :func:`overdue_months_and_days` depuis le coupon manqué `missed_dates` (voir
    :func:`fetch_project_missed_payment_dates`), à défaut depuis son échéance si elle est dépassée
    (retard ``(-mois, -jours)``, défaut ``(mois, jours, "default")``). Sinon (dont retard sans date passée),
    durée restante normale."""
    result = {}
    for name, countries in project_amounts.items():
        maturity = maturities.get(name)
        term = None
        status = (project_statuses or {}).get(name)
        if status in ("delay", "default"):
            for due in ((missed_dates or {}).get(name), maturity):
                if due is not None:
                    term = overdue_months_and_days(today, due, default=status == "default")
                    if term is not None:
                        break
        if term is None:
            if maturity is None:
                log.warning("No maturity date found for Bricks project %r (%.2f EUR) - skipped.", name, sum(countries.values()))
                continue
            term = remaining_months_and_days(today, maturity)
        durations = result.setdefault(name, {})
        durations[term] = round(durations.get(term, 0.0) + sum(countries.values()), 2)
        if rates is not None:
            base_term = (base_terms or {}).get(name)
            if base_term is None:
                log.warning("No base term found for Bricks project %r - excluded from the 'taux' sheet.", name)
            rates.add(name, term, sum(countries.values()), (project_rates or {}).get(name), base_term=base_term)
    return result


def fetch_wallet_transactions_page(session: requests.Session, cursor: int) -> dict:
    """Fetch one page of the account's own wallet-transactions ledger API
    (see module docstring for the verified request/response shape)."""
    resp = session.get(
        WALLET_TRANSACTIONS_URL,
        params={"cursor": cursor, "take": WALLET_TRANSACTIONS_PAGE_SIZE},
        timeout=15,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Bricks wallet-transactions endpoint returned status {resp.status_code} (cursor={cursor})")
    return resp.json() or {}


def get_cached_wallet_transactions(session: requests.Session) -> list:
    """Return every wallet-transactions row since account inception,
    fetching only the newest page(s) not already cached locally (in
    XIRR_CASHFLOWS_STATE_FILE) - same "stop at an already-cached id"
    incremental-cache idea as loanch_diversification.get_cached_transactions()
    (this endpoint has no date-range filter either, only a forward `cursor`
    offset, newest first)."""
    state = load_state(XIRR_CASHFLOWS_STATE_FILE, XIRR_CASHFLOWS_STATE_DEFAULT)
    cached_entries = state.get("all_entries") or []
    cached_ids = {entry.get("id") for entry in cached_entries}

    log.info("Found %d cached wallet-transaction(s) - fetching newest page(s) until an already-cached one is seen...", len(cached_entries))
    new_entries = []
    cursor = 0
    page_number = 0
    reached_cached_entry = False
    while True:
        page_number += 1
        body = fetch_wallet_transactions_page(session, cursor)
        page_entries = body.get("data") or []
        log.info("Page %d (cursor=%d): %d entrie(s) found.", page_number, cursor, len(page_entries))
        for entry in page_entries:
            if entry.get("id") in cached_ids:
                reached_cached_entry = True
                break
            new_entries.append(entry)
        if reached_cached_entry or not page_entries:
            break
        next_cursor = body.get("cursor")
        if next_cursor is None or next_cursor == cursor:
            break
        cursor = next_cursor

    seen = set()
    merged = []
    for entry in new_entries + cached_entries:
        key = entry.get("id")
        if key in seen:
            continue
        seen.add(key)
        merged.append(entry)

    save_state(XIRR_CASHFLOWS_STATE_FILE, {"all_entries": merged})
    log.info("Wallet-transactions cache now holds %d entrie(s) (was %d before this run, %d new).", len(merged), len(cached_entries), len(new_entries))
    return merged


def _entry_date(entry: dict):
    raw = entry.get("createdAt")
    if not raw:
        return None
    try:
        return datetime.strptime(raw[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _entry_value(entry: dict) -> float:
    try:
        return float(entry.get("value") or 0) / 100
    except (TypeError, ValueError):
        return 0.0


def _report_unknown_kinds(all_entries: list) -> None:
    """Confirmed ledger rows whose `kind` no calculation above knows: their value still moves the
    reconstructed wallet balance, but they are not counted as interest, tax, bonus or capital."""
    unknown = {}
    for entry in all_entries:
        kind = entry.get("kind")
        if entry.get("status") != "confirmed" or kind in _KNOWN_KINDS:
            continue
        stats = unknown.setdefault(kind, [0, 0.0])
        stats[0] += 1
        stats[1] += _entry_value(entry)
    report_unknown_flow_types("Bricks", {
        k: f"{count} ligne(s), {total:.2f} EUR - compté dans le cash mais ni intérêts/taxes/bonus ni capital"
        for k, (count, total) in unknown.items()
    })


def _is_confirmed(entry: dict) -> bool:
    return entry.get("status") == "confirmed" and entry.get("kind") not in _REFUND_KINDS


def reconstruct_outstanding(all_entries: list, end_date) -> float:
    """Reconstruct the INVESTED principal ("Investissements en cours") as
    of an arbitrary past `end_date`, by replaying every confirmed
    purchase/repayment row dated on or before that date - see module
    docstring for why `-value` is the right delta for BOTH investment
    (value negative, outstanding increases) and repayment (value positive,
    outstanding decreases) kinds."""
    outstanding = 0.0
    for entry in all_entries:
        entry_date = _entry_date(entry)
        if entry_date is None or entry_date > end_date or not _is_confirmed(entry):
            continue
        if entry.get("kind") in _OUTSTANDING_KINDS:
            outstanding += -_entry_value(entry)
    return outstanding


def _wallet_balance_as_of(all_entries: list, end_date) -> float:
    """Reconstructed wallet cash balance ("Solde total") as of `end_date` -
    every CONFIRMED row's own `value` already represents its real
    wallet-cash impact regardless of kind (see module docstring), so this
    is just their sum, starting from a true 0 at account inception (the
    ledger is fetched back that far - see get_cached_wallet_transactions())."""
    balance = 0.0
    for entry in all_entries:
        entry_date = _entry_date(entry)
        if entry_date is None or entry_date > end_date or not _is_confirmed(entry):
            continue
        balance += _entry_value(entry)
    return balance


def compute_average_idle_cash(all_entries: list, start_date: str, end_date: str) -> float:
    """Reconstruct the wallet's uninvested-cash balance for every day up to
    end_date from the raw ledger rows and return the day-weighted average
    over [start_date, end_date] - same technique as
    loanch_diversification.compute_average_idle_cash()."""
    try:
        start = datetime.strptime(start_date, "%Y-%m-%d").date()
        end = datetime.strptime(end_date, "%Y-%m-%d").date()
    except ValueError:
        return 0.0

    daily_deltas: dict = {}
    for entry in all_entries:
        entry_date = _entry_date(entry)
        if entry_date is None or entry_date > end or not _is_confirmed(entry):
            continue
        daily_deltas[entry_date] = daily_deltas.get(entry_date, 0.0) + _entry_value(entry)

    if not daily_deltas:
        return 0.0

    running_balance = 0.0
    total_balance = 0.0
    day_count = 0
    current = min(daily_deltas)
    while current <= end:
        running_balance += daily_deltas.get(current, 0.0)
        if current >= start:
            total_balance += running_balance
            day_count += 1
        current += timedelta(days=1)

    if day_count == 0:
        return running_balance
    return total_balance / day_count


def compute_average_balances(
    all_entries: list, start_date, end_date,
    invested_closing_anchor: float = None, non_invested_closing_anchor: float = None,
) -> tuple:
    """Day-weighted average INVESTED ("outstanding") and NON-INVESTED
    (wallet cash) balances over [start_date, end_date] (`date` objects) -
    for the "solde moyen pondéré investi"/"solde moyen pondéré non
    investi" Sheet rows (added 2026-09-08). Reuses the SAME per-entry
    classifiers as reconstruct_outstanding()/compute_average_idle_cash()
    above (_OUTSTANDING_KINDS/_entry_value), just fed into the generic
    shared day-weighted-average helper - `all_entries` is expected to
    cover the account's full history (see get_cached_wallet_transactions()).

    Without an anchor, both averages are rebuilt from account inception
    (opening_balance=0.0), which can only ever drift if a `kind` isn't
    fully covered by _OUTSTANDING_KINDS/_entry_value (unverified for
    inception - see module docstring's exact-reconciliation note for
    today only). When `invested_closing_anchor`/`non_invested_closing_anchor`
    are given (the real LIVE `investments_en_cours`/`solde_total` from
    fetch_balances(), only meaningful for the real current month - no
    historical equivalent exists via home-metrics), the period's own
    events are replayed BACKWARDS from that real value instead, bounding
    any drift risk to just this month's own entries.
    """
    invested_events = []
    non_invested_events = []
    for entry in all_entries:
        entry_date = _entry_date(entry)
        if entry_date is None or not _is_confirmed(entry):
            continue
        value = _entry_value(entry)
        non_invested_events.append((entry_date, value))
        if entry.get("kind") in _OUTSTANDING_KINDS:
            invested_events.append((entry_date, -value))

    if invested_closing_anchor is not None:
        period_invested = [(d, v) for d, v in invested_events if start_date <= d <= end_date]
        avg_invested = compute_time_weighted_average(
            period_invested, start_date, end_date,
            opening_balance=invested_closing_anchor - sum(v for _, v in period_invested),
        )
    else:
        avg_invested = compute_time_weighted_average(invested_events, start_date, end_date)

    if non_invested_closing_anchor is not None:
        period_non_invested = [(d, v) for d, v in non_invested_events if start_date <= d <= end_date]
        avg_non_invested = compute_time_weighted_average(
            period_non_invested, start_date, end_date,
            opening_balance=non_invested_closing_anchor - sum(v for _, v in period_non_invested),
        )
    else:
        avg_non_invested = compute_time_weighted_average(non_invested_events, start_date, end_date)

    return avg_invested, avg_non_invested


def _sum_in_range(all_entries: list, kinds: set, start_date, end_date) -> float:
    """Sum of every confirmed entry's own `value` whose `kind` is in
    `kinds`, dated within [start_date, end_date] (inclusive)."""
    total = 0.0
    for entry in all_entries:
        entry_date = _entry_date(entry)
        if entry_date is None or entry_date < start_date or entry_date > end_date or not _is_confirmed(entry):
            continue
        if entry.get("kind") in kinds:
            total += _entry_value(entry)
    return total


def _lifetime_sum_as_of(all_entries: list, kinds: set, end_date) -> float:
    """Sum of every confirmed entry's own `value` whose `kind` is in
    `kinds`, dated on or before `end_date` (since account inception)."""
    return _sum_in_range(all_entries, kinds, _LEDGER_EPOCH, end_date)


def _build_since_inception_cashflows_as_of(all_entries: list, end_date) -> list:
    """Real deposit ("topup_wire"/"topup_card")/withdrawal cashflows,
    signed and dated, filtered to date<=end_date - `value` is already
    signed for its wallet-cash impact (deposit positive, withdrawal
    negative), so negating it uniformly gives the right XIRR convention
    for both (deposit -> negative cashflow, withdrawal -> positive one)."""
    signed_cashflows = []
    for entry in all_entries:
        entry_date = _entry_date(entry)
        if entry_date is None or entry_date > end_date or not _is_confirmed(entry):
            continue
        kind = entry.get("kind")
        if kind in _DEPOSIT_KINDS or kind == _WITHDRAWAL_KIND:
            signed_cashflows.append((entry_date, -_entry_value(entry)))
    return signed_cashflows


def compute_xirr_block_as_of(
    all_entries: list, end_date, avg_invested_balance: float = None, avg_non_invested_balance: float = None,
) -> dict:
    """Compute the FULL XIRR pie-chart block (XIRR, Cash drag, XIRR Bonus,
    XIRR Cash drag, XIRR Taxes, XIRR Frais, XIRR Intérêts) as of an arbitrary
    `end_date` - works identically for the current month or a BACKFILLED
    (past) one, since Bricks' single wallet-transactions ledger can
    reconstruct the terminal account value (outstanding + wallet balance)
    for ANY past date, unlike every other platform in this repo that needs
    a live-only endpoint for "today" - see module docstring. Mirrors
    afranga_diversification.compute_xirr_block_as_of() /
    loanch_diversification.compute_xirr_block_as_of()'s methodology
    exactly: Cash drag is a MONTHLY figure (this month alone), everything
    else is a Shapley decomposition (see shared/xirr_shapley.py) of the
    since-inception XIRR gap through end_date.

    `avg_invested_balance`/`avg_non_invested_balance`: day-weighted averages
    computed by the caller via compute_average_balances() over the PREVIOUS
    calendar month (changed 2026-09-15 - see the caller's own comment for
    why: Bricks' one-month interest-crediting lag means the interest
    received in end_date's month was earned by the PRIOR month's capital).
    Used as the DENOMINATOR for the monthly "Cash drag"/"Rendements % brut"
    %% instead of the point-in-time outstanding_as_of/wallet balance (fixed
    2026-09-11). Note these are therefore NO LONGER the same figures as the
    "solde moyen pondéré" Sheet rows (which stay on end_date's own month).
    The NUMERATOR (monthly interest/bonus/tax below) still sums over
    end_date's OWN month. The lifetime XIRR Cash drag share further below
    still uses outstanding_as_of (no lifetime-average equivalent is
    computed anywhere).

    Returns a dict with any subset of {"XIRR", "Cash drag", "XIRR Bonus",
    "XIRR Cash drag", "XIRR Taxes", "XIRR Frais", "XIRR Intérêts"} that
    could actually be computed - a missing key means "couldn't be
    computed", same soft-fail convention as everywhere else in this module.
    """
    result: dict = {}

    outstanding_as_of = reconstruct_outstanding(all_entries, end_date)
    wallet_balance_as_of = _wallet_balance_as_of(all_entries, end_date)
    total_value_as_of = outstanding_as_of + wallet_balance_as_of

    base_cashflows = _build_since_inception_cashflows_as_of(all_entries, end_date)
    xirr_value = compute_xirr(base_cashflows + [(end_date, total_value_as_of)])
    if xirr_value is None:
        log.warning("Could not compute XIRR as of %s from the reconstructed cashflows.", end_date)
        return result
    if abs(xirr_value) < 1e-9:  # root-finder noise
        xirr_value = 0.0
    result["XIRR"] = xirr_value
    log.info("Computed XIRR as of %s: %.2f%% (total value=%.2f EUR).", end_date, xirr_value * 100, total_value_as_of)

    end_date_str = end_date.strftime("%Y-%m-%d")
    if avg_invested_balance is not None and avg_invested_balance > 0:
        monthly_interest = _sum_in_range(all_entries, {_INTEREST_KIND}, end_date.replace(day=1), end_date)
        monthly_tax_raw = _sum_in_range(all_entries, {_TAX_KIND}, end_date.replace(day=1), end_date)
        monthly_net_interest = monthly_interest + monthly_tax_raw
        cash_weight = avg_non_invested_balance / (avg_non_invested_balance + avg_invested_balance)
        monthly_yield_rate_brut = monthly_interest / avg_invested_balance
        monthly_yield_rate_net = monthly_net_interest / avg_invested_balance
        result["Cash drag brut"] = cash_weight * monthly_yield_rate_brut
        result["Cash drag net"] = cash_weight * monthly_yield_rate_net
        log.info(
            "Computed Cash drag as of %s: brut=%.2f%% net=%.2f%% (avg non-invested balance %.2f EUR, cash weight %.2f%%).",
            end_date, result["Cash drag brut"] * 100, result["Cash drag net"] * 100, avg_non_invested_balance, cash_weight * 100,
        )

        # Monthly gross-yield waterfall ("Rendements % brut" block, added
        # 2026-09-14) - the non-annualized, this-month-only sibling of the
        # since-inception XIRR waterfall below. See
        # shared/monthly_yield_waterfall.py's module docstring for why
        # this is a plain division (no IRR-solving needed). Bricks has no
        # platform-fee concept distinct from withholding tax (same
        # reasoning as "XIRR Frais" below).
        monthly_bonus = _sum_in_range(all_entries, _BONUS_KINDS, end_date.replace(day=1), end_date)
        monthly_withholding_tax = -monthly_tax_raw
        avg_total_balance_month = avg_invested_balance + avg_non_invested_balance
        missed_earnings_month = result["Cash drag brut"] * avg_total_balance_month
        monthly_yield_steps = [
            ("Intérêts brut %", monthly_interest + missed_earnings_month),
            ("Cash drag brut %", -missed_earnings_month),
            ("Bonus brut %", monthly_bonus),
            ("Frais brut %", 0.0),
            ("Taxes brut %", -monthly_withholding_tax),
        ]
        monthly_yield_shares = compute_monthly_yield_shares(
            avg_total_balance_month, monthly_yield_steps, log=log, log_context=f"Bricks as of {end_date}",
        )
        result["Rendements % brut"] = sum(v for v in monthly_yield_shares.values() if v is not None)
        result.update({k: v for k, v in monthly_yield_shares.items() if v is not None})
        log.info(
            "Monthly gross-yield waterfall shares as of %s: Rendements %% brut=%.2f%% %r",
            end_date, result["Rendements % brut"] * 100, {k: round(v * 100, 4) for k, v in monthly_yield_shares.items() if v is not None},
        )

    deposit_dates = [
        d for d in (_entry_date(e) for e in all_entries if e.get("kind") in _DEPOSIT_KINDS and _is_confirmed(e))
        if d is not None and d <= end_date
    ]
    if not deposit_dates:
        return result
    since_inception_date = min(deposit_dates)
    since_inception_str = since_inception_date.strftime("%Y-%m-%d")

    lifetime_bonus = _lifetime_sum_as_of(all_entries, _BONUS_KINDS, end_date)

    avg_idle_cash_lifetime = compute_average_idle_cash(all_entries, since_inception_str, end_date_str)
    lifetime_gross_interest = _lifetime_sum_as_of(all_entries, {_INTEREST_KIND}, end_date)
    if outstanding_as_of > 0:
        # Time-weighted like the idle cash: end-of-period balance understates the yield on a fast-growing account.
        avg_invested_lifetime = compute_average_balances(all_entries, since_inception_date, end_date)[0]
        if avg_invested_lifetime is None or avg_invested_lifetime <= 0:
            avg_invested_lifetime = outstanding_as_of
        cash_weight_lifetime = avg_idle_cash_lifetime / (avg_idle_cash_lifetime + avg_invested_lifetime)
        lifetime_yield_rate = lifetime_gross_interest / avg_invested_lifetime
        cash_drag_lifetime_total = cash_weight_lifetime * lifetime_yield_rate
        missed_earnings = cash_drag_lifetime_total * (avg_idle_cash_lifetime + avg_invested_lifetime)
    else:
        # Nothing invested at end_date: no yield rate to extrapolate idle cash from.
        missed_earnings = 0.0

    # withholding_tax's own `value` is already negative (see module
    # docstring) - flip it here to a positive "amount withheld" figure,
    # same sign convention as Afranga's withholding_tax.
    lifetime_withholding_tax = -_lifetime_sum_as_of(all_entries, {_TAX_KIND}, end_date)

    # Waterfall decomposition (switched from Shapley 2026-09-09, see
    # shared/xirr_waterfall.py's module docstring for why): walks a true
    # 0%-return baseline up to total_value_as_of in the fixed order
    # Intérêts -> Cash drag -> Bonus -> Frais -> Taxes, using GROSS
    # interest (not net) at the Intérêts step and subtracting
    # missed_earnings right after - each euro counted exactly once, so
    # the shares sum EXACTLY to XIRR real (checked at runtime via a
    # warning log). Bricks has no platform-fee concept distinct from
    # withholding tax (no separate "frais" wallet-transaction kind was
    # ever found - see module docstring's `_TAX_KIND` classification) -
    # "XIRR Frais" is hardcoded to 0.0 rather than duplicating/inventing
    # a value, and is skipped from the steps below.
    steps = [
        ("XIRR Intérêts", lifetime_gross_interest + missed_earnings),
        ("XIRR Cash drag", -missed_earnings),
        ("XIRR Bonus", lifetime_bonus),
        ("XIRR Taxes", -lifetime_withholding_tax),
    ]
    waterfall_shares = compute_waterfall_xirr_shares(
        base_cashflows, end_date, total_value_as_of, steps,
        log=log, log_context=f"Bricks as of {end_date}",
    )
    for name, value in waterfall_shares.items():
        if value is not None:
            result[name] = value
    result["XIRR Frais"] = 0.0
    log.info(
        "XIRR Waterfall shares as of %s (since-inception, missed earnings ~%.2f EUR): %r",
        end_date, missed_earnings, {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
    )

    return result


def run() -> None:
    if not BRICKS_EMAIL or not BRICKS_PASSWORD:
        log.error("BRICKS_EMAIL and BRICKS_PASSWORD environment variables are required.")
        sys.exit(1)

    log.info("Starting Bricks diversification run (pure-HTTP, no browser).")

    session = requests.Session()
    # Sent on EVERY request (not just sign-in) - some accounts have been seen
    # to get a 401 on the very next authenticated call otherwise.
    session.headers.update({"Origin": "https://app.bricks.co", "Referer": "https://app.bricks.co/"})

    try:
        balances, _ = get_or_refresh_session(
            session, SESSION_STATE_FILE,
            fetch_fn=lambda extra: fetch_balances(session),
            login_fn=lambda: (login(session), {}),
            platform_name="Bricks",
        )
    except Exception:
        log.exception("Failed to log in or fetch Bricks balances.")
        sys.exit(1)

    revenue_totals = None
    for attempt in range(1, 4):
        try:
            log.info("Fetching this month's revenue totals (attempt %d/3)...", attempt)
            revenue_totals = fetch_current_month_revenue_totals(session)
            break
        except Exception:
            log.exception("Failed to fetch this month's revenue totals (attempt %d/3).", attempt)
    if revenue_totals is None:
        log.error("Revenue totals unavailable - interest/tax/bonus cells left untouched in the Sheet (NOT defaulted to 0).")

    total = round(balances["investments_en_cours"] + balances["solde_total"], 2)
    log.info(
        "Bricks balances: investments_en_cours=%.2f EUR, solde_total=%.2f EUR "
        "(solde_principal=%.2f EUR, solde_cadeau=%.2f EUR), total=%.2f EUR",
        balances["investments_en_cours"], balances["solde_total"],
        balances["solde_principal"], balances["solde_cadeau"], total,
    )

    # Since-inception XIRR (money-weighted return) + this month's Cash drag
    # + the XIRR Bonus/Cash drag/Taxes-Frais/Intérêts pie-chart shares - see
    # module docstring for the wallet-transactions ledger this is built
    # from. Fetched/cached unconditionally (not just for current_month) -
    # this endpoint has no date-range params to invert (paginates by
    # `cursor` only, newest first, stopping at an already-cached id), so a
    # backfilled month's run can safely extend/persist this cache too, same
    # reasoning as loanch_diversification.py.
    all_entries = None
    try:
        log.info("Fetching the since-inception wallet-transactions ledger (cached where possible)...")
        all_entries = get_cached_wallet_transactions(session)
    except Exception:
        log.exception("Failed to fetch the wallet-transactions ledger - XIRR/Cash drag will not be updated.")
        all_entries = None

    current_month = is_current_month()
    today_date = get_report_now(REPORT_TIMEZONE).date()

    # Day-weighted average invested/non-invested balances (new Sheet rows
    # "solde moyen pondéré investi"/"non investi", added 2026-09-08) -
    # computed whenever all_entries is available, independent of
    # current_month, so this also works for a REPORT_DATE-backfilled past
    # month. Uses the REAL number of days in the period, never a
    # hardcoded 30. Moved ahead of compute_xirr_block_as_of() below
    # (2026-09-11) so its own monthly Cash drag can be computed FROM these
    # same two averages instead of the point-in-time outstanding_as_of.
    avg_invested_balance = None
    avg_non_invested_balance = None
    if all_entries is not None:
        _report_unknown_kinds(all_entries)
        month_start_date = today_date.replace(day=1)
        avg_invested_balance, avg_non_invested_balance = compute_average_balances(
            all_entries, month_start_date, today_date,
            invested_closing_anchor=balances["investments_en_cours"] if current_month else None,
            non_invested_closing_anchor=balances["solde_total"] if current_month else None,
        )
        log.info(
            "Solde moyen pondéré - investi: %.2f EUR, non investi: %.2f EUR (%s to %s).",
            avg_invested_balance, avg_non_invested_balance, month_start_date, today_date,
        )

    # Cash drag/Rendements % brut's DENOMINATOR uses the PREVIOUS calendar
    # month's average balances, not this month's - added 2026-09-15. Bricks
    # pays interest with a one-month lag (a given month's accrued interest
    # is only credited/visible the FOLLOWING month), so the interest
    # actually received in `today_date`'s month was earned by whatever
    # capital was invested during the PRIOR month, not this one. The
    # NUMERATOR (monthly_interest/monthly_bonus/monthly_tax inside
    # compute_xirr_block_as_of(), all summed over end_date's OWN month)
    # deliberately stays on THIS month. Deliberately a SEPARATE pair of
    # averages from avg_invested_balance/avg_non_invested_balance above
    # (which stays THIS month - it feeds the standalone "solde moyen
    # pondéré" Sheet rows, unrelated to this fix). No anchors are passed:
    # the live balances are only a valid anchor for TODAY, not for the end
    # of the previous month.
    avg_invested_prev_month = None
    avg_non_invested_prev_month = None
    if all_entries is not None:
        prev_month_end_date = month_start_date - timedelta(days=1)
        prev_month_start_date = prev_month_end_date.replace(day=1)
        avg_invested_prev_month, avg_non_invested_prev_month = compute_average_balances(
            all_entries, prev_month_start_date, prev_month_end_date,
        )
        log.info(
            "Solde moyen pondéré (mois N-1, dénominateur du rendement) - investi: %.2f EUR, non investi: %.2f EUR (%s to %s).",
            avg_invested_prev_month, avg_non_invested_prev_month, prev_month_start_date, prev_month_end_date,
        )

    xirr_block = {}
    if all_entries is not None:
        try:
            if current_month:
                reconstructed_total = reconstruct_outstanding(all_entries, today_date) + _wallet_balance_as_of(all_entries, today_date)
                if abs(reconstructed_total - total) > LEDGER_RECONCILIATION_TOLERANCE_EUR:
                    raise RuntimeError(
                        f"Reconstructed ledger total {reconstructed_total:.2f} EUR != live total {total:.2f} EUR "
                        f"(gap {reconstructed_total - total:+.2f} EUR) - a wallet-transactions kind is probably "
                        "misclassified: XIRR block not updated."
                    )
            xirr_block = compute_xirr_block_as_of(
                all_entries, today_date,
                avg_invested_balance=avg_invested_prev_month, avg_non_invested_balance=avg_non_invested_prev_month,
            )
        except Exception:
            log.exception("Failed to compute the XIRR block as of %s.", today_date)
            xirr_block = {}

    # Unlike every other platform in this repo, Bricks' single ledger can
    # ALSO reconstruct a genuine historical total (outstanding + wallet
    # balance) for a backfilled month, reconciled exactly against the live
    # home-metrics balances above (see module docstring) - so a backfilled
    # month is no longer forced to skip "total" the way it used to.
    skip_total = False
    if not current_month:
        if all_entries is not None:
            reconstructed_total = round(
                reconstruct_outstanding(all_entries, today_date) + _wallet_balance_as_of(all_entries, today_date), 2
            )
            log.info("Backfilled month (%s): using reconstructed total %.2f EUR instead of skipping it.", today_date, reconstructed_total)
            total = reconstructed_total
        else:
            skip_total = True

    amounts = {
        "total": total,
        "gross_interest_received": revenue_totals["gross_interest_received"] if revenue_totals else None,
        "net_interest_received": revenue_totals["net_interest_received"] if revenue_totals else None,
        "withholding_tax": revenue_totals["withholding_tax"] if revenue_totals else None,
        "bonus_cashback_contest": revenue_totals["bonus_cashback_contest"] if revenue_totals else None,
        "investments_en_cours": balances["investments_en_cours"],
        "solde_total": balances["solde_total"],
        "solde_principal": balances["solde_principal"],
        "solde_cadeau": balances["solde_cadeau"],
    }
    if revenue_totals:
        log.info(
            "This month's revenue totals: gross_interest_received=%.2f EUR, net_interest_received=%.2f EUR, "
            "withholding_tax=%.2f EUR",
            amounts["gross_interest_received"], amounts["net_interest_received"], amounts["withholding_tax"],
        )

    # Per the user's explicit decision (2026-07-15, after being warned
    # twice about the Sheet layout issue described in the module
    # docstring), fill_current_month_amounts() IS called even though the
    # "Bricks" row has no blank spacer row below it - the
    # gross_interest_received write below will land on "Bourse"'s row
    # instead. Don't revert this to a log-only skeleton without being
    # asked again.

    # "total" used to be unconditionally skipped for a backfilled month
    # (home-metrics is LIVE-only, no historical equivalent) - now it's
    # reconstructed from the ledger instead (see above) and only skipped
    # if that ledger fetch itself failed, matching every other platform's
    # soft-fail convention instead of an unconditional lock.
    fill_current_month_amounts(
        platform="Bricks",
        amounts=amounts,
        section="Crowdfunding immobilier",
        skip_total=skip_total,
    )

    # Bricks' block uses its own distinct sub-row labels ("parrainages" /
    # "soldes boostés"), not the generic prime/cashback/concours trio used
    # elsewhere - map referrals/boostedBalanceGain to them directly, never
    # touching the "Bonus" row itself (a SUM formula over those sub-rows).
    # "prélèvements" gets the real withholding tax on the obligationCoupons
    # interest, same convention as Afranga/Bienprêter/Mintos's equivalent row
    # - previously missing here, silently leaving that row blank for Bricks.
    # "Cash drag"/"XIRR"/"XIRR Intérêts"/"XIRR Bonus"/"XIRR Cash drag"/
    # "XIRR Taxes"/"XIRR Frais" rows (since 2026-09-09, replacing the old
    # single "XIRR Taxes/Frais" row - "XIRR Taxes" still substring-matches
    # an existing "XIRR Taxes/Frais" cell, see shared/google_sheet.py's
    # find_rows_by_texts_below; "XIRR Frais" needs its own new row to be
    # written anywhere - Bricks has no platform-fee concept distinct from
    # withholding tax, so it's always hardcoded 0.0, no row needed) already
    # exist in the live Sheet (rows already pre-added below Bricks' own
    # row) - the search below the platform's row is bounded dynamically
    # (stops at the next platform's own row), no hardcoded `max_rows`
    # needed - only included when actually computed (soft-fail, same
    # convention as everywhere else).
    breakdown = {}
    if revenue_totals:
        breakdown = {
            "parrainages": revenue_totals["referrals"],
            "soldes boost\u00e9s": revenue_totals["boosted_balance_gain"],
            "pr\u00e9l\u00e8vements": revenue_totals["withholding_tax"],
        }
    breakdown.update(xirr_block)
    if avg_invested_balance is not None:
        breakdown[INVESTED_BALANCE_LABEL] = avg_invested_balance
    if avg_non_invested_balance is not None:
        breakdown[NON_INVESTED_BALANCE_LABEL] = avg_non_invested_balance
    fill_current_month_bonus_breakdown(
        platform="Bricks",
        breakdown=breakdown,
        section="Crowdfunding immobilier",
    )

    # "Répartition géographique" : une ligne par projet (pays en colonne, comme Lande) ; la ligne "Bricks" en est
    # la somme. Retards/défauts ne sont plus rangés en sections ici, ils sont dans l'onglet "durée".
    # Relevés LIVE (sans date) : mois courant uniquement.
    if current_month:
        project_amounts = None
        try:
            project_amounts, project_statuses = fetch_active_project_geo_amounts(session, all_entries)
            for issue in fill_bricks_project_geo_amounts(project_amounts):
                log.warning("Bricks geographic breakdown: %s", issue)
        except Exception:
            log.exception("Failed to fetch/update Bricks' per-project geographic breakdown.")
        try:
            fill_geographic_repartition_uninvested_amount("Bricks", balances["solde_total"])
        except Exception:
            log.exception("Failed to update Bricks' 'non investi' row.")

        # Own try/except: the "durée" tab is a secondary view, its failure
        # must not fail the whole run.
        if project_amounts:
            rates = RateWeights()
            try:
                fill_remaining_duration_amounts(
                    "Bricks",
                    aggregate_remaining_durations(
                        project_amounts, fetch_project_maturity_dates(session), today_date,
                        project_statuses, fetch_project_missed_payment_dates(session),
                        rates=rates, project_rates=fetch_project_rates(session),
                        base_terms=fetch_project_base_terms(session),
                    ),
                    platform_level=True,
                    projects=True,
                    rates=rates,
                )
            except Exception:
                log.exception("Failed to update the 'durée' sheet for Bricks.")
            else:
                try:
                    fill_rate_amounts("Bricks", rates, platform_level=True, projects=True)
                except Exception:
                    log.exception("Failed to update the 'taux' sheet for Bricks.")


if __name__ == "__main__":
    run()