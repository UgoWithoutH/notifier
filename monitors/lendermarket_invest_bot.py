"""Lendermarket investment bot.

Since 2026-12-30 the login form requires a Cloudflare Turnstile token, so the
password login below is refused (422 "credentials do not match"). Log in by
hand with `python -m diversification.lendermarket_get_session --push-secret`:
the session is then reused (LENDERMARKET_SESSION in GitHub Actions) and stays
alive as long as it is used at least every 2 h.

Balance lookup is pure HTTP (no browser needed). Login flow, as verified
2026-07-18 via a real browser network capture, before Turnstile:
  1. GET  /users/v1/auth/getCsrfToken   -> sets XSRF-TOKEN + users_session
     cookies (Laravel/Sanctum-style CSRF).
  2. POST /users/v1/auth/login          json={"email","password"}, header
     `x-xsrf-token: unquote(cookies["XSRF-TOKEN"])`. Response may require a
     TOTP_CHALLENGE step. The XSRF-TOKEN cookie is refreshed on every
     response - always re-read it from the session right before the next
     call, never reuse a stale value.
  3. POST /users/v1/auth/submitTotpChallenge  json={"code": <TOTP>}, same
     xsrf header pattern. Response contains `data.currentInvestor.investorId`
     - required as an `X-INVESTOR-ID` header on every authenticated call
     below (without it: 401 "Unauthenticated" even with valid cookies/xsrf -
     this was the non-obvious missing piece, found via the response's
     `access-control-allow-headers` listing `X-INVESTOR-ID`).
  4. Authenticated GETs (e.g. the account summary balance) need
     x-xsrf-token (refreshed again) + X-INVESTOR-ID.

Checking loan availability itself only needs the public, unauthenticated
`claims/v1/public/getActiveLoans` endpoint - verified on 2026-07-08 by
comparing its JSON output against the real filtered listing pages:
    https://app.lendermarket.com/fr/listes-des-prets/non-reglemente?...
    https://app.lendermarket.com/fr/listes-des-prets/reglemente?...

Required env vars:
    LENDERMARKET_EMAIL, LENDERMARKET_PASSWORD  -> Lendermarket credentials
    SMTP_HOST, SMTP_USER, SMTP_PASSWORD,       -> outgoing mail server
    EMAIL_TO                                   -> notification recipient
Optional:
    SMTP_PORT (default 587), EMAIL_FROM (default SMTP_USER)
    LENDERMARKET_TOTP_SECRET                   -> base32 secret used to set up
                                                   Google Authenticator, needed
                                                   if 2FA is enabled on the account
    LENDERMARKET_SESSION                       -> session captured by
                                                   lendermarket_get_session.py

NOTE: this module used to also have a one-time "invest-structure
exploration" capture (added 2026-07-23, Playwright-based, emailed the raw
HTML/API structure of a selected lender's listing page) meant to help build
a future Lendermarket auto-invest bot. That bot was built and confirmed
working (see the "Lendermarket real auto-invest" section further below/in
repo memory) - the exploration email is now obsolete and was REMOVED
2026-07-26 per explicit user request ("j'ai plus besoin de recevoir la
structure html, je voulais juste notifier des loans qui ont des prêts et du
solde dispo"). This module is now pure HTTP end-to-end again (no
Playwright/browser dependency at all) - only the loan-availability
notification email and the real auto-invest step remain.
"""

import json
import logging
import os
import sys
import time
import traceback
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib import request, parse, error
from urllib.parse import unquote

import pyotp
import requests
from dotenv import load_dotenv

from shared.missing_loans import report_missing_loans
from shared.notifier import send_lendermarket_invest_summary_email
from shared.google_sheet import get_geo_platform_snapshot
from shared.invest_history import invest_history
from shared.robot_config import (
    Candidate,
    PlatformConfig,
    build_tracker,
    get_platform_config,
    begin_run,
    match_name,
    months_from_days,
    plan_allocations,
    resolve_schedule_minutes,
)
from shared.state import load_state, save_state
from shared.session_cache import get_or_refresh_session, save_session_state
from shared.cron_schedule import ensure_schedule_interval, apply_startup_jitter

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("lendermarket_monitor")

LENDERMARKET_EMAIL = os.environ.get("LENDERMARKET_EMAIL")
LENDERMARKET_PASSWORD = os.environ.get("LENDERMARKET_PASSWORD")
LENDERMARKET_TOTP_SECRET = os.environ.get("LENDERMARKET_TOTP_SECRET")
LENDERMARKET_SESSION = os.environ.get("LENDERMARKET_SESSION")
LENDERMARKET_CRON_JOB_ID = os.environ.get("LENDERMARKET_CRON_JOB_ID")

API_BASE = "https://api.lendermarket.com"
CSRF_URL = f"{API_BASE}/users/v1/auth/getCsrfToken"
LOGIN_URL = f"{API_BASE}/users/v1/auth/login"
_LOGIN_MAX_ATTEMPTS = 3
TOTP_URL = f"{API_BASE}/users/v1/auth/submitTotpChallenge"
LOANS_API_URL = f"{API_BASE}/claims/v1/public/getActiveLoans"
BALANCE_API_URL = f"{API_BASE}/ledger/v1/investor/getInvestorAccountSummary"
# Real invest submission call - see module docstring/repo memory
# ("2026-07-24 ... createInvestment") for how this was captured (safe,
# network-intercepted click-through, no real money spent).
INVEST_URL = f"{API_BASE}/claims/v1/investor/createInvestment"

STATE_FILE = Path(__file__).parent / "lendermarket_state.json"
SESSION_STATE_FILE = Path(__file__).parent / "lendermarket_monitor_session_state.json"
CRON_SCHEDULE_STATE_FILE = Path(__file__).parent / "lendermarket_cron_schedule_state.json"
# Diagnostics for the real auto-invest feature (added 2026-07-24) - full
# request/response detail for every real investment attempt, same idea as
# peerberry_invest_bot.py's DIAGNOSTICS_FILE: never printed to stdout, only
# ever attached (this run's own entries) to the invest summary email.
INVEST_DIAGNOSTICS_FILE = Path(__file__).parent / "lendermarket_invest_diagnostics.log"

# Auto-invest is skipped below this amount per loan (same rationale/default
# as PeerBerry's own invest bot) - the platform's own real minimum per
# investment, confirmed by the user 2026-07-24.
MIN_INVESTMENT_AMOUNT = float(os.environ.get("LENDERMARKET_MIN_INVESTMENT_AMOUNT", "10"))

# "dry" (selected through the workflow's manual-run "mode" input) plans the
# investments but buys nothing; scheduled runs are always "live".
DRY_RUN = os.environ.get("LENDERMARKET_BOT_MODE", "live").strip().lower() == "dry"

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://app.lendermarket.com/",
    "Accept": "application/json",
    "Content-Type": "application/json",
}

DEFAULT_STATE = {
    "lender_search": {},
}

# Auto-invest search window (days), same bounds as the user's own filtered
# listing pages. The lenders themselves are NOT hardcoded for the invest bot:
# they are found at run time from the "config robots" sheet names, whatever
# their regulation status (see search_lender_loans()).
INVEST_MIN_REMAINING_TERM_IN_DAYS = 1
INVEST_MAX_REMAINING_TERM_IN_DAYS = 360
# Planning passes per run (a refused loan triggers a new listing + plan for the rest).
MAX_PASSES = 3
INVEST_REGULATION_STATUSES = ("REGULATED", "UNREGULATED")
# Whole-marketplace scan (many pages) at most this often, only triggered by a
# sheet name matching no known lender.
LENDER_SCAN_INTERVAL_SECONDS = 30 * 60
# Lenders already used by the bot, so they stay "known" while they have no loan
# (a lender with no loan can't be seen on the marketplace). Everything else is
# learned from the marketplace and persisted in the state file.
KNOWN_LENDERS = {
    "9d501521-54f8-4aa2-b975-6b34f8aac5a0": {"displayName": "Dineo", "statuses": ["REGULATED"]},
    "9babf437-637c-47b4-b0e7-937c30fa587c": {"displayName": "Creditstar Spain", "statuses": ["UNREGULATED"]},
    "9babf437-6ccb-4ae2-a22f-c887e9e3696c": {"displayName": "Creditstar Sweden", "statuses": ["UNREGULATED"]},
    "9babf437-6970-48e6-8175-62ef53465eba": {"displayName": "Creditstar Denmark", "statuses": ["UNREGULATED"]},
    "9babf437-5bf8-41fb-840d-6edf7012e408": {"displayName": "Creditstar Czech", "statuses": ["UNREGULATED"]},
}

def fetch_marketplace_loans(
    regulation_status: str, lender_ids: list | None = None, min_interest_rate: float | None = None,
    any_term: bool = False,
) -> list | None:
    """Active loans of one regulation status (all pages, same public API and
    term window as the user's own listing pages, unless `any_term`), optionally
    restricted to `lender_ids` and to a minimum interest rate (pre-filter only,
    the exact rate bounds are checked per lender by plan_allocations()). Returns
    None if the API could not be read completely."""
    loans, seen = [], set()
    page = 0
    while True:
        page += 1
        params = [("regulationStatus", regulation_status), ("page", str(page))]
        if not any_term:
            params += [
                ("minRemainingTermInDays", str(INVEST_MIN_REMAINING_TERM_IN_DAYS)),
                ("maxRemainingTermInDays", str(INVEST_MAX_REMAINING_TERM_IN_DAYS)),
            ]
        if min_interest_rate:
            params.append(("minInterestRate", f"{min_interest_rate:g}"))
        params += [("lenders[]", lender_id) for lender_id in lender_ids or []]
        req = request.Request(f"{LOANS_API_URL}?{parse.urlencode(params)}", headers={"User-Agent": "Mozilla/5.0"})
        try:
            with request.urlopen(req, timeout=20) as resp:
                payload = json.loads(resp.read())
        except error.HTTPError as exc:
            log.error("Lendermarket API returned HTTP %s while listing %s loans (page %d).", exc.code, regulation_status, page)
            return None
        except Exception:
            log.exception("Failed to list %s Lendermarket loans (page %d).", regulation_status, page)
            return None

        for loan in payload.get("data") or []:
            if loan.get("uuid") not in seen:
                seen.add(loan.get("uuid"))
                loans.append(loan)
        if page >= int((payload.get("meta") or {}).get("last_page") or 1):
            return loans


def _sheet_name_for_lender(lender: dict, sheet_names: list) -> str | None:
    """Sheet name (from "config robots") designating this API lender: strictly
    the same name as the lender's display name (the one shown in the account's
    investments, e.g. "Creditstar Spain"), ignoring case/accents only - no
    partial match, so "Creditstar Spain" never matches "Creditstar Sweden" or
    a bare "Creditstar"."""
    return match_name(lender.get("displayName"), sheet_names, partial=False)


def _scan_lenders(any_term: bool = False) -> tuple | None:
    """Lists the whole marketplace (both regulation statuses) and returns
    (catalog, loans), `catalog` being {lender uuid: lender fields + the
    regulation statuses it was seen with}. None if a listing failed."""
    catalog, all_loans = {}, []
    for regulation_status in INVEST_REGULATION_STATUSES:
        loans = fetch_marketplace_loans(regulation_status, any_term=any_term)
        if loans is None:
            return None
        all_loans.extend(loans)
        for loan in loans:
            lender = loan.get("lender") or {}
            if not lender.get("uuid"):
                continue
            entry = catalog.setdefault(lender["uuid"], {
                **{key: lender.get(key) for key in ("displayName", "identifier", "legalName")}, "statuses": [],
            })
            if regulation_status not in entry["statuses"]:
                entry["statuses"].append(regulation_status)
    return catalog, all_loans


def search_lender_loans(
    sheet_names: list, search_state: dict, min_rates: dict | None = None, any_term: bool = False,
) -> tuple:
    """Finds the loans of the lenders named in the "config robots" sheet,
    whatever their regulation status. Returns (loans_by_name, found, complete):
    `loans_by_name` {sheet name: [loans]} (`min_rates` {sheet name: "Taux min"}
    only pre-filters what is fetched), `found` {sheet name: bool} for the
    names whose existence was settled this run (True = the lender is known,
    False = not found on a fresh marketplace scan - typo or unknown lender;
    a known lender with no loan right now is NOT "not found"), `complete`
    False if a listing failed (loans may be missing).

    The lenders seen so far are kept in `search_state["catalog"]` (persisted
    between runs) so a run only fetches the lenders' own loans; the whole
    marketplace is only scanned when a sheet name matches no known lender, at
    most every LENDER_SCAN_INTERVAL_SECONDS."""
    catalog = search_state.setdefault("catalog", {})
    for lender_id, seed in KNOWN_LENDERS.items():
        catalog.setdefault(lender_id, dict(seed))

    def resolve() -> dict:
        resolved = {}
        for lender_id, lender in catalog.items():
            name = _sheet_name_for_lender(lender, sheet_names)
            if name is not None:
                resolved[lender_id] = name
        return resolved

    resolved = resolve()
    scanned_loans = None
    unknown = [name for name in sheet_names if name not in resolved.values()]
    scan_due = time.time() - search_state.get("scanned_at", 0) >= LENDER_SCAN_INTERVAL_SECONDS
    scan_failed = False
    if unknown and scan_due:
        log.info("Lender(s) %s unknown yet - scanning the whole Lendermarket marketplace.", unknown)
        scan = _scan_lenders(any_term)
        if scan is None:
            scan_failed = True
        else:
            search_state["scanned_at"] = time.time()
            for lender_id, lender in scan[0].items():
                catalog[lender_id] = lender
            scanned_loans = scan[1]
            resolved = resolve()
            unknown = [name for name in sheet_names if name not in resolved.values()]

    if scanned_loans is not None:
        loans = [loan for loan in scanned_loans if (loan.get("lender") or {}).get("uuid") in resolved]
        complete = True
    else:
        loans, complete = [], not scan_failed
        groups = {}
        for lender_id, name in resolved.items():
            rate = (min_rates or {}).get(name)
            for regulation_status in INVEST_REGULATION_STATUSES:
                groups.setdefault((regulation_status, rate), []).append(lender_id)
        for (regulation_status, rate), ids in groups.items():
            fetched = fetch_marketplace_loans(regulation_status, ids, rate, any_term)
            if fetched is None:
                complete = False
            else:
                loans.extend(fetched)

    loans_by_name = {name: [] for name in sheet_names}
    for loan in loans:
        name = resolved.get((loan.get("lender") or {}).get("uuid"))
        if name is not None:
            loans_by_name[name].append(loan)

    # Only a fresh scan can settle that a name is unknown.
    settled = {name: True for name in sheet_names if name not in unknown}
    if scanned_loans is not None:
        settled.update({name: False for name in unknown})
    return loans_by_name, settled, complete


def _redact_sensitive_headers(headers: dict) -> dict:
    """Same redaction rule as swaper_invest_bot.py's equivalent - keep header
    names/values needed to see the request shape (content-type, custom API
    headers like x-xsrf-token/X-INVESTOR-ID) but blank out raw cookies/auth
    tokens before they go into an emailed diagnostics attachment.
    """
    redacted = {}
    for name, value in headers.items():
        if name.lower() in ("cookie", "authorization", "set-cookie"):
            redacted[name] = "[REDACTED - sensitive session/auth value, not needed to see the request shape]"
        else:
            redacted[name] = value
    return redacted


def _xsrf_headers(session: requests.Session, investor_id: str | None = None) -> dict:
    headers = dict(_HEADERS)
    xsrf = session.cookies.get("XSRF-TOKEN")
    if xsrf:
        headers["x-xsrf-token"] = unquote(xsrf)
    if investor_id:
        headers["X-INVESTOR-ID"] = investor_id
    return headers


def login(session: requests.Session) -> str:
    """Log into Lendermarket via pure HTTP (email/password + TOTP 2FA if
    enabled) and return the authenticated `investorId`, needed as an
    `X-INVESTOR-ID` header on every subsequent authenticated call.

    See the module docstring for the full CSRF/XSRF + TOTP flow, verified
    2026-07-18 via a real browser network capture.
    """
    if not LENDERMARKET_EMAIL or not LENDERMARKET_PASSWORD:
        raise RuntimeError("LENDERMARKET_EMAIL/LENDERMARKET_PASSWORD environment variables are required.")

    # Lendermarket intermittently answers the login POST with a 2xx and a
    # non-JSON (empty/HTML) body, seen on GitHub Actions - retry with a fresh
    # CSRF token and log what came back instead of crashing on r.json().
    payload = None
    for attempt in range(1, _LOGIN_MAX_ATTEMPTS + 1):
        r = session.get(CSRF_URL, headers=_HEADERS, timeout=20)
        r.raise_for_status()

        r = session.post(
            LOGIN_URL,
            json={"email": LENDERMARKET_EMAIL, "password": LENDERMARKET_PASSWORD},
            headers=_xsrf_headers(session),
            timeout=20,
        )
        r.raise_for_status()
        try:
            payload = r.json()
            break
        except ValueError:
            log.warning(
                "Lendermarket login returned a non-JSON body (attempt %d/%d, status=%s, content-type=%s, "
                "length=%d): %r",
                attempt, _LOGIN_MAX_ATTEMPTS, r.status_code, r.headers.get("Content-Type"),
                len(r.content), r.text[:200],
            )
            if attempt < _LOGIN_MAX_ATTEMPTS:
                time.sleep(2 * attempt)
    if payload is None:
        raise RuntimeError(
            f"Lendermarket login returned a non-JSON response {_LOGIN_MAX_ATTEMPTS} times in a row "
            f"(last status={r.status_code})."
        )
    data = payload.get("data") or {}
    mandatory_steps = (data.get("person") or {}).get("mandatorySteps") or []
    needs_totp = any(step.get("stepName") == "TOTP_CHALLENGE" for step in mandatory_steps)

    if needs_totp:
        if not LENDERMARKET_TOTP_SECRET:
            raise RuntimeError(
                "Lendermarket is asking for a 2FA code but LENDERMARKET_TOTP_SECRET is not set. "
                "Set it to the base32 secret used to configure Google Authenticator."
            )
        log.info("2FA prompt detected, generating and submitting TOTP code...")
        totp = pyotp.TOTP(LENDERMARKET_TOTP_SECRET)

        # Diagnostic only (no secret/code values logged): compare
        # Lendermarket's server-reported clock (Date response header) to
        # our local clock - helps distinguish a genuine clock-skew issue
        # from a wrong LENDERMARKET_TOTP_SECRET if this still fails below.
        server_date_header = r.headers.get("Date")
        if server_date_header:
            try:
                server_time = parsedate_to_datetime(server_date_header)
                skew = (datetime.now(timezone.utc) - server_time).total_seconds()
                log.info("Clock check: local vs. Lendermarket server Date header skew = %.1fs", skew)
            except Exception:
                pass

        # Guard against submitting a code right as its 30s window is about
        # to roll over - the network round-trip can push the server-side
        # check past the boundary and get rejected as "Invalid code
        # provided" even though the code was valid when generated.
        remaining = 30 - (int(time.time()) % 30)
        if remaining < 5:
            time.sleep(remaining + 1)

        # Retrying with a same-window code is a no-op (calling totp.now()
        # again within under a second returns the IDENTICAL code, since
        # it's still the same 30s window - confirmed via a real GitHub
        # Actions failure where the initial attempt and the "retry" were
        # only ~300ms apart and both got rejected). Genuine resilience
        # against boundary-rollover/clock-skew requires trying distinct
        # adjacent-window codes instead.
        now = time.time()
        candidates = [totp.at(now), totp.at(now - 30), totp.at(now + 30)]
        r = None
        for attempt, code in enumerate(candidates, start=1):
            r = session.post(TOTP_URL, json={"code": code}, headers=_xsrf_headers(session), timeout=20)
            if r.status_code != 422:
                break
            log.info("TOTP code rejected (attempt %d/%d)...", attempt, len(candidates))
        if not r.ok:
            raise RuntimeError(
                f"Lendermarket TOTP submission failed (status={r.status_code}): {r.text[:500]}"
            )
        data = r.json().get("data") or {}

    investor_id = (data.get("currentInvestor") or {}).get("investorId")
    if not investor_id:
        raise RuntimeError("Lendermarket login succeeded but no investorId was returned.")
    log.info("Logged in successfully, investorId=%s", investor_id)
    return investor_id


def _reuse_browser_session(session: requests.Session) -> str | None:
    """Load the LENDERMARKET_SESSION cookies into `session`; return their investorId if the API accepts them."""
    if not LENDERMARKET_SESSION:
        return None
    try:
        data = json.loads(LENDERMARKET_SESSION)
        session.cookies.clear()
        for cookie in data["cookies"]:
            session.cookies.set(
                cookie["name"], cookie["value"], domain=cookie["domain"], path=cookie["path"], secure=cookie["secure"],
            )
        investor_id = data["extra"]["investor_id"]
        _fetch_balance_payload(session, investor_id)
    except Exception as exc:
        log.warning("LENDERMARKET_SESSION is not usable (%s).", type(exc).__name__)
        session.cookies.clear()
        return None
    return investor_id


def authenticate(session: requests.Session) -> str:
    """investorId of an authenticated `session`: the browser session if it is still alive, else a password login."""
    return _reuse_browser_session(session) or login(session)


def save_lendermarket_session(session: requests.Session, path: Path, investor_id: str) -> None:
    """To call after each use: the server pushes the 2 h expiry forward on every call, so the cookies' original
    expiry must not be kept, or `requests` would stop sending them while the session is still alive."""
    for cookie in session.cookies:
        cookie.expires = None
    save_session_state(session, path, extra={"investor_id": investor_id})


def _fetch_balance_payload(session: requests.Session, investor_id: str) -> dict:
    """Raises on any HTTP error (e.g. 401 on an expired persisted session)."""
    r = session.get(
        BALANCE_API_URL,
        params={"currency": "EUR"},
        headers=_xsrf_headers(session, investor_id),
        timeout=20,
    )
    r.raise_for_status()
    return r.json().get("data") or {}


def _parse_balance(payload: dict) -> float | None:
    try:
        return float(payload.get("investorAvailableBalanceAmount"))
    except (TypeError, ValueError):
        return None


def fetch_account_balance(session: requests.Session, investor_id: str) -> float | None:
    """Fetch the investor's available balance (EUR)."""
    try:
        payload = _fetch_balance_payload(session, investor_id)
    except Exception:
        log.exception("Failed to fetch the Lendermarket account balance.")
        return None
    return _parse_balance(payload)


def fetch_account_pending_payments(session: requests.Session, investor_id: str) -> float:
    """Fetch `investorPendingPaymentsAmount` (EUR): repayments already received
    by the platform but not yet credited to the wallet/statement - part of
    the platform's own `investorAccountValueAmount`. Returns 0.0 on failure."""
    try:
        r = session.get(
            BALANCE_API_URL,
            params={"currency": "EUR"},
            headers=_xsrf_headers(session, investor_id),
            timeout=20,
        )
        r.raise_for_status()
        return float((r.json().get("data") or {}).get("investorPendingPaymentsAmount") or 0.0)
    except Exception:
        log.exception("Failed to fetch the Lendermarket pending payments - assuming 0.0.")
        return 0.0


def login_and_fetch_balance() -> tuple:
    """Log in once and return `(session, investor_id, balance)` - the
    authenticated session/investor_id are kept (unlike the old
    fetch_balance_via_login(), which discarded them) so the SAME login can
    also be reused for the real auto-invest step below (`invest_selected_
    lenders()`), instead of logging in twice per run (extra network
    round-trip + doubles the risk of a TOTP-rollover timing issue on 2FA
    accounts). Returns `(None, None, None)` if credentials are missing or
    login fails."""
    if not LENDERMARKET_EMAIL or not LENDERMARKET_PASSWORD:
        log.warning("LENDERMARKET_EMAIL/PASSWORD not set, skipping account balance lookup.")
        return None, None, None

    session = requests.Session()
    try:
        payload, extra = get_or_refresh_session(
            session, SESSION_STATE_FILE,
            fetch_fn=lambda extra: _fetch_balance_payload(session, extra["investor_id"]),
            login_fn=lambda: (None, {"investor_id": authenticate(session)}),
            platform_name="Lendermarket",
        )
    except Exception:
        log.exception(
            "Failed to log into Lendermarket to fetch the account balance. Renew the session with "
            "`python -m diversification.lendermarket_get_session --push-secret`."
        )
        return None, None, None

    save_lendermarket_session(session, SESSION_STATE_FILE, extra["investor_id"])
    return session, extra["investor_id"], _parse_balance(payload)


def _log_invest_diagnostics(tag: str, **fields) -> None:
    """Append one JSON line of full diagnostic detail to
    INVEST_DIAGNOSTICS_FILE (never printed to stdout/the console log - same
    convention as peerberry_invest_bot.py's _log_diagnostics())."""
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "tag": tag,
        **fields,
    }
    try:
        with INVEST_DIAGNOSTICS_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, default=str, ensure_ascii=False) + "\n")
    except OSError:
        log.exception("Could not write to invest diagnostics file %s", INVEST_DIAGNOSTICS_FILE)


# Cap how much diagnostics text gets attached to the summary email, same
# value/rationale as peerberry_invest_bot.py's equivalent.
MAX_INVEST_DIAGNOSTICS_EMAIL_CHARS = 2_000_000


def _collect_run_invest_diagnostics(since: datetime) -> str | None:
    """Read INVEST_DIAGNOSTICS_FILE and return only the JSON lines written
    at/after `since` (this run's own entries, since the file accumulates
    history across every past run too) - same idea as
    peerberry_invest_bot.py's `_collect_run_diagnostics()`, so the full
    request/response detail (and any error) is attached directly to the
    invest summary email instead of requiring manual access to the runner's
    filesystem. Returns None if the file doesn't exist or this run added
    nothing to it."""
    if not INVEST_DIAGNOSTICS_FILE.exists():
        return None
    lines = []
    try:
        with INVEST_DIAGNOSTICS_FILE.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.rstrip("\n")
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    entry_time = datetime.fromisoformat(entry["timestamp"])
                except (json.JSONDecodeError, KeyError, ValueError):
                    continue
                if entry_time >= since:
                    lines.append(line)
    except OSError:
        log.exception("Could not read invest diagnostics file %s for the summary email attachment.", INVEST_DIAGNOSTICS_FILE)
        return None
    if not lines:
        return None
    text = "\n".join(lines)
    if len(text) > MAX_INVEST_DIAGNOSTICS_EMAIL_CHARS:
        text = text[-MAX_INVEST_DIAGNOSTICS_EMAIL_CHARS:]
        text = "(truncated, showing the last part only)\n" + text
    return text


def _format_amount(amount: float) -> str:
    """Mimic the string Lendermarket's own invest-form number input sends:
    whole numbers with no decimals ("10"), fractional ones trimmed of
    trailing zeros ("33.33") - same convention as peerberry_invest_bot.py's
    equivalent (real capture on 2026-07-24 showed a plain "10" string)."""
    rounded = round(float(amount), 2)
    if rounded == int(rounded):
        return str(int(rounded))
    return f"{rounded:.2f}".rstrip("0").rstrip(".")


def _extract_invested_amount(response_text: str) -> float | None:
    """`data.investmentAmount` of the createInvestment response, i.e. what
    Lendermarket really booked."""
    try:
        return float(((json.loads(response_text) or {}).get("data") or {}).get("investmentAmount"))
    except (TypeError, ValueError, AttributeError):
        return None


def _term_days(loan: dict | None) -> float | None:
    """Remaining term in days of a marketplace loan, None if unreadable."""
    try:
        days = float((loan or {}).get("remainingTermInDays"))
    except (TypeError, ValueError):
        return None
    return days if days > 0 else None


def _loan_offer(loan: dict) -> tuple:
    """(amount still investable, interest rate) of a marketplace loan."""
    try:
        available = float(loan.get("investableAmount") or loan.get("loanAmount") or 0)
    except (TypeError, ValueError):
        available = 0.0
    try:
        rate = float(loan.get("interestRate"))
    except (TypeError, ValueError):
        rate = None
    return available, rate


def attempt_investment(session: requests.Session, loan_uuid: str, amount: float) -> tuple[bool, str | None, float]:
    """Real invest submission call - `POST claims/v1/investor/createInvestment`,
    see module docstring/repo memory ("2026-07-24 ... createInvestment") for
    how this was captured (safe, network-intercepted click-through, no real
    money ever spent during that capture). Notably NO `X-INVESTOR-ID` header
    on this specific call (unlike other authenticated Lendermarket calls in
    this file). Both `acceptedLimitedPurposeTerms` and
    `acceptedLimitedRecourseTerms` are sent as `true` (the capture only had
    the first one checked/true - the second, a "Contrat de rachat"
    checkbox, wasn't expanded/checked - but a real bot should accept both
    sets of terms to actually invest properly).
    Always logs the full request+response to INVEST_DIAGNOSTICS_FILE,
    whether it succeeds or fails. Returns `(success, failure_reason,
    invested_amount)`; `invested_amount` is read from the API response
    (`data.investmentAmount`), 0.0 on failure."""
    payload = {
        "investmentAmount": _format_amount(amount),
        "acceptedLimitedPurposeTerms": True,
        "acceptedLimitedRecourseTerms": True,
        "acceptRisk": "true",
        "loanUuid": loan_uuid,
    }
    try:
        r = session.post(INVEST_URL, json=payload, headers=_xsrf_headers(session), timeout=20)
    except Exception as exc:
        _log_invest_diagnostics(
            "invest_attempt_exception",
            loan_uuid=loan_uuid,
            payload=payload,
            error=str(exc),
            traceback=traceback.format_exc(),
        )
        log.exception("Investment attempt raised an exception for loan %s.", loan_uuid)
        return False, f"exception : {exc}", 0.0

    _log_invest_diagnostics(
        "invest_attempt",
        loan_uuid=loan_uuid,
        payload=payload,
        status=r.status_code,
        response_headers=_redact_sensitive_headers(dict(r.headers)),
        response_body=r.text[:5000],
    )
    if r.ok:
        invested = _extract_invested_amount(r.text)
        if invested is None:
            log.warning(
                "Investment for loan %s returned status=%s but no investmentAmount could be read from the response, "
                "falling back to the requested %.2f EUR.", loan_uuid, r.status_code, amount,
            )
            invested = amount
        elif abs(invested - amount) > 0.005:
            log.warning("Loan %s: requested %.2f EUR but the API reports %.2f EUR invested.", loan_uuid, amount, invested)
        log.info("Investment for loan %s: %.2f EUR invested (status=%s).", loan_uuid, invested, r.status_code)
        return True, None, invested
    log.warning(
        "Investment attempt for loan %s (%.2f EUR) FAILED status=%s - full request/response saved to diagnostics.",
        loan_uuid, amount, r.status_code,
    )
    return False, f"HTTP {r.status_code} : {' '.join(r.text.split())[:300]}", 0.0


def invest_selected_lenders(
    session: requests.Session,
    balance: float,
    config: PlatformConfig,
    geo_snapshot: dict | None = None,
    search_state: dict | None = None,
    investor_id: str | None = None,
) -> dict:
    """Real auto-invest step, driven by the "config robots" Google Sheet
    (`config` = get_platform_config("Lendermarket"), see
    shared/robot_config.py for the meaning of each column).

    Every lender flagged ACTIF is searched BY ITS SHEET NAME
    (`search_lender_loans()`): a lender can be in either regulation status, so
    adding a row to the sheet is enough. A flagged lender that doesn't exist
    on the marketplace is reported by mail (once, see shared/missing_loans.py).
    `search_state` is a dict persisted between runs (known lenders, last scan,
    mail gates). Each loan is then checked against its lender's
    min/max rate, and the whole investable balance (`balance` minus the
    "Garder non investi" amount) is allocated across all the
    candidate loans by `plan_allocations()`: per-lender min/max amount per
    investment, "Pourcentage max du solde par loan" and "Pourcentage max du
    solde par pays" caps (both relative to balance + everything already
    invested, as read from "Répartition géographique" by
    get_geo_platform_snapshot(), counting inactive lenders too), and the
    "Répartition équivalente" flag (equal split between the flagged loans).
    Checked once per run (one-shot bot), caps are also updated after each
    successful investment.

    Returns a stats dict: `balance_before`, `balance_after`,
    `lender_budgets` (amount planned per lender), `invest_attempts`,
    `invest_successes`, `invest_failures`, `total_invested`, `lender_stats`
    (per-lender: `budget`, `country`, `loans_seen`, `attempts`,
    `successes`, `failures`, `invested_amount`, `invested_loans`),
    `country_blocked` / `originator_blocked` (active lenders excluded
    because their country / own cap is already reached),
    `min_interest_rate` (lowest configured min rate, or None),
    `country_threshold_percentage`, `country_status` and
    `originator_cap_status` (refreshed at the end for the summary email)."""
    stats = {
        "balance_before": balance,
        "balance_after": balance,
        "lender_budgets": {},
        "invest_attempts": 0,
        "invest_successes": 0,
        "invest_failures": 0,
        "failed_attempts": [],
        "total_invested": 0.0,
        "lender_stats": {},
        "country_blocked": [],
        "originator_blocked": [],
        "min_interest_rate": config.lowest_min_rate(),
        "country_threshold_percentage": config.country_max_pct,
        "country_threshold_label": config.country_cap_label(),
    }

    tracker = build_tracker(config, balance, geo_snapshot)
    if investor_id:
        try:
            # Imported here: the diversification module itself imports this one.
            from diversification.lendermarket_diversification import aggregate_by_lender, fetch_investments

            lenders = aggregate_by_lender(fetch_investments(session, investor_id))
            tracker.sync_live_invested((l["lender"], l["remaining_principal"]) for l in lenders)
        except Exception:
            log.exception("Could not read the live investments - caps use the (possibly stale) geographic sheet this run.")

    active_names = config.active_names()
    search_state = search_state if search_state is not None else {}
    excluded: set = set()
    relevant_countries = set()
    # A loan refused (taken by someone else, amount changed) leaves part of the
    # budget unplaced: the listing is read again without it and the rest planned.
    for pass_number in range(1, MAX_PASSES + 1):
        first_pass = pass_number == 1
        # Lenders at their own / country cap cannot be bought from: they are not even fetched.
        open_names = tracker.investable_names(MIN_INVESTMENT_AMOUNT)
        loans_by_name, found, listing_complete = (
            search_lender_loans(open_names, search_state, {name: config.loans[name].min_rate for name in open_names})
            if open_names else ({}, {}, True)
        )
        # An incomplete listing must not flag lenders as unknown.
        if first_pass and listing_complete and found:
            report_missing_loans(
                "Lendermarket", found, search_state.setdefault("missing_gates", {}), all_names=open_names,
            )
        matched = []
        for sheet_name in active_names:
            country = tracker.country_of(sheet_name)
            if country:
                relevant_countries.add(country)
            if tracker.loan_room(sheet_name) <= 0:
                if first_pass:
                    log.info("Lender '%s' is blocked this run: already at/above its own cap.", sheet_name)
                    stats["originator_blocked"].append(sheet_name)
                continue
            if tracker.country_room(country) <= 0:
                if first_pass:
                    log.info("Lender '%s' (country '%s') is blocked this run: already at/above the country cap.", sheet_name, country)
                    stats["country_blocked"].append(sheet_name)
                continue
            if sheet_name not in loans_by_name:
                if first_pass:
                    log.info("Lender '%s' has less room under its caps than the minimum amount: not fetched.", sheet_name)
                continue
            matched.append((sheet_name, country))

        candidates = []
        loan_lookup = {}
        loan_raw = {}
        for sheet_name, country in matched:
            loans = [loan for loan in loans_by_name[sheet_name] if loan.get("uuid") not in excluded]
            lender_stat = stats["lender_stats"].setdefault(sheet_name, {
                "budget": 0.0,
                "country": country,
                "loans_seen": 0,
                "attempts": 0,
                "successes": 0,
                "failures": 0,
                "invested_amount": 0.0,
                "invested_loans": [],
            })
            lender_stat["loans_seen"] = max(lender_stat["loans_seen"], len(loans))
            for loan in loans:
                loan_uuid = loan.get("uuid")
                if not loan_uuid:
                    continue
                available, rate = _loan_offer(loan)
                days = _term_days(loan)
                if config.loans[sheet_name].term_rejection_reason(months_from_days(days)) is not None:
                    continue
                candidates.append(Candidate(loan_uuid, sheet_name, available, rate, days))
                loan_lookup[loan_uuid] = (sheet_name, rate)
                loan_raw[loan_uuid] = loan

        if not candidates:
            log.info("No available loan for the active Lendermarket lenders %s - nothing to invest this run.", [m[0] for m in matched])
            break

        budget = config.investable_balance(stats["balance_after"])
        plan = plan_allocations(candidates, tracker, budget, MIN_INVESTMENT_AMOUNT)
        if not plan:
            log.info("%d candidate loan(s), nothing fundable under the configured limits (balance=%.2f EUR, investable=%.2f EUR).", len(candidates), stats["balance_after"], budget)
            break

        for loan_uuid, amount in plan.items():
            sheet_name, _rate = loan_lookup[loan_uuid]
            stats["lender_budgets"][sheet_name] = stats["lender_budgets"].get(sheet_name, 0.0) + amount
            stats["lender_stats"][sheet_name]["budget"] += amount
        log.info("Investment plan (loan uuid -> EUR): %s", plan)
        if DRY_RUN:
            log.info("Dry run - nothing bought.")
            break

        unplaced = False
        for loan_uuid, amount in plan.items():
            sheet_name, rate = loan_lookup[loan_uuid]
            lender_stat = stats["lender_stats"][sheet_name]
            stats["invest_attempts"] += 1
            lender_stat["attempts"] += 1
            success, failure_reason, invested = attempt_investment(session, loan_uuid, amount)
            if success:
                stats["invest_successes"] += 1
                stats["total_invested"] += invested
                stats["balance_after"] -= invested
                lender_stat["successes"] += 1
                lender_stat["invested_amount"] += invested
                term_days = _term_days(loan_raw.get(loan_uuid))
                lender_stat["invested_loans"].append({
                    "amount": invested, "interestRate": rate, "term_days": term_days,
                })
                invest_history.record(sheet_name, invested, rate, term_days, ref=loan_uuid)
                tracker.add(sheet_name, invested)
                if invested < amount - 0.01:
                    unplaced = True
                    excluded.add(loan_uuid)
            else:
                stats["invest_failures"] += 1
                lender_stat["failures"] += 1
                unplaced = True
                excluded.add(loan_uuid)
                stats["failed_attempts"].append({
                    "label": sheet_name, "amount": amount, "reason": failure_reason,
                    # Marketplace data of the loan + plan, attached to the email to diagnose a rejection.
                    "loan_uuid": loan_uuid, "loan": loan_raw.get(loan_uuid),
                    "context": {"balance_before": balance, "balance_now": stats["balance_after"], "plan": plan},
                })

        remaining = config.investable_balance(stats["balance_after"])
        if not unplaced or pass_number == MAX_PASSES or remaining < MIN_INVESTMENT_AMOUNT:
            break
        log.info("Part of the plan could not be placed - planning the remaining %.2f EUR (pass %d/%d).", remaining, pass_number + 1, MAX_PASSES)

    stats["country_status"] = tracker.country_status(relevant_countries)
    stats["originator_cap_status"] = tracker.loan_cap_status()
    return stats


def run() -> None:
    # Before the startup wait: schedule check against the sheet + stop if no market is active.
    disabled, wait_range = begin_run("Lendermarket", LENDERMARKET_CRON_JOB_ID, CRON_SCHEDULE_STATE_FILE)
    if disabled:
        return

    run_started_at = datetime.now(timezone.utc)
    apply_startup_jitter(CRON_SCHEDULE_STATE_FILE, wait_range)
    state = load_state(STATE_FILE, DEFAULT_STATE)

    # Same rule as Swaper (see notification_gate.py): a segment is only
    # really "available" when there's money to invest AND at least one loan
    # listed. If the balance couldn't be determined (login/fetch failed),
    # don't let that silently gate segments closed - assume money's fine and
    # fall back to loan availability alone. The session/investor_id are kept
    # (not discarded) so the real auto-invest step below can reuse this same
    # login instead of authenticating twice per run.
    session, investor_id, balance = login_and_fetch_balance()
    config = None
    log.info("Account balance: %s", f"{balance:.2f} €" if balance is not None else "unavailable")

    # Real auto-invest (added 2026-07-24, per explicit user request) - runs
    # BEFORE the segment-availability monitor below (invest first, monitor/
    # notify after), so a matching loan gets a real investment attempt as
    # soon as possible each run instead of after the informational checks.
    # See invest_selected_lenders()'s docstring for the exact budget-
    # splitting rules. The bot stops itself as soon as the balance is <
    # MIN_INVESTMENT_AMOUNT (10 EUR by default) - explicit user request
    # 2026-07-24, nothing left to invest below that. FIXED 2026-09-09 (real
    # GitHub Actions log showed a 0.01 EUR run still doing the Sheet reads
    # for selected lenders/minInterestRate/country+lender caps below before
    # this check): the low-balance stop now happens BEFORE any of those
    # Google Sheet reads, not just before the actual invest call, so a
    # low-balance run skips them entirely instead of reading the Sheet for
    # nothing. The summary email is only sent if something actually
    # happened this run (an investment was attempted, or an unexpected
    # error occurred) - NOT on every run - so this frequent scheduled
    # monitor doesn't spam an email every cycle.
    if session is None or balance is None:
        log.info("Skipping auto-invest: no authenticated session/balance available this run.")
    elif balance < MIN_INVESTMENT_AMOUNT:
        log.info("Auto-invest bot stopping: balance (%.2f EUR) is below the minimum investment amount (%.2f EUR), nothing to invest.", balance, MIN_INVESTMENT_AMOUNT)
    else:
        # The whole robot configuration (active lenders, rate bounds, caps,
        # min/max amounts, equal split) comes from the "config robots"
        # sheet; the amounts already invested (per country/lender) from
        # "Répartition géographique". The config is required (an error is
        # logged and auto-invest skipped); the geographic snapshot is
        # soft-fail: without it caps are computed from the available
        # balance only, so country/loan blocking is disabled for this run.
        try:
            config = get_platform_config("Lendermarket")
        except Exception:
            log.exception("Could not read the Lendermarket configuration from the 'config robots' sheet.")
            config = None

        if config is None:
            pass
        elif not config.active_names():
            log.info("Skipping auto-invest: no Lendermarket lender is active (ACTIF = x) in the 'config robots' sheet.")
        elif config.investable_balance(balance) < MIN_INVESTMENT_AMOUNT:
            log.info(
                "Auto-invest bot stopping: balance (%.2f EUR) minus the amount kept uninvested (%.2f EUR) is below the minimum investment amount (%.2f EUR).",
                balance, config.keep_uninvested, MIN_INVESTMENT_AMOUNT,
            )
        else:
            geo_snapshot = None
            try:
                geo_snapshot = get_geo_platform_snapshot("Lendermarket", "Loanch")
            except Exception:
                log.exception("Could not read the Lendermarket geographic snapshot from the Google Sheet, country/loan caps are computed from the balance only this run.")

            invest_error = None
            try:
                invest_stats = invest_selected_lenders(
                    session, balance, config, geo_snapshot, search_state=state.setdefault("lender_search", {}),
                                        investor_id=investor_id,
                )
            except Exception as exc:
                invest_error = str(exc)
                invest_stats = {"balance_before": balance, "balance_after": balance, "invest_attempts": 0}
                _log_invest_diagnostics("run_error", error=invest_error, traceback=traceback.format_exc())
                log.exception("Unexpected error during the Lendermarket auto-invest step.")
            invest_history.flush("Lendermarket")

            # The bot runs BEFORE the loan-availability recap below, so the
            # recap/notification email further down must reflect the
            # account's state AFTER this run's investments. Previously this
            # re-fetched the balance from the server right after investing
            # and TRUSTED that live value over the already-accurate computed
            # one - removed 2026-09-19 (explicit user request, real bug
            # report: "le mail que je reçois se base sur les données du
            # compte avant investissement... je ne veux pas recevoir le
            # mail [...] si solde <10€ et que des prêts sont disponible").
            # Lendermarket's balance endpoint appears to lag a moment behind
            # a just-submitted investment (same class of eventual-
            # consistency issue already documented for Swaper in this repo,
            # see swaper_invest_bot.py's `_extract_balance_from_attempts()`),
            # so that live re-fetch could return the PRE-invest balance and
            # silently overwrite the correct value with it. `balance_after`
            # (from `invest_selected_lenders()`) is fully deterministic - it
            # only decrements by an amount once `attempt_investment()`
            # returned an HTTP success for that exact call - so it's used
            # directly here instead, with no live re-fetch at all.
            balance = invest_stats.get("balance_after", balance)

            if invest_stats.get("invest_attempts", 0) > 0 or invest_error:
                log.info("Auto-invest run finished: %s", invest_stats)
                send_lendermarket_invest_summary_email(
                    invest_stats,
                    error=invest_error,
                    diagnostics_text=_collect_run_invest_diagnostics(run_started_at),
                    robot_config=config,
                )
            else:
                log.info("Auto-invest: no fundable loan found this run for the selected lenders.")

    # Same cron-job.org speed-up/slow-down as Swaper (see cron_schedule.py):
    # poll faster while there's money to invest. The two intervals come from
    # the "Temps planification solde (in)suffisant" columns of the Lendermarket
    # row in "config robots" (both required). Skipped when the
    # balance couldn't be determined, rather than guessing and possibly
    # slowing down polling incorrectly.
    if balance is not None:
        investable = config.investable_balance(balance) if config else balance
        sufficient = investable >= 10
        minutes = resolve_schedule_minutes("Lendermarket", sufficient, config)
        if minutes is not None:
            ensure_schedule_interval(
                minutes,
                cron_job_id=LENDERMARKET_CRON_JOB_ID, state_file=CRON_SCHEDULE_STATE_FILE, sufficient=sufficient,
            )

    save_state(STATE_FILE, state)

    if session is None:
        # Login failed: the run goes on to monitor the public listings, then fails.
        sys.exit(1)


if __name__ == "__main__":
    run()
