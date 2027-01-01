"""Mintos auto-invest bot (primary + secondary market, loan Notes only, never bonds).

Driven by the "config robots" Google Sheet like the other invest bots
(Mintos platform row + one row per lending company, e.g. "Evergreen Finance").
The invest rules (rate, amount, caps,
equal split, remaining term) are the shared ones of shared/robot_config.py.
"Actif marché primaire" drives the primary market, "Actif marché secondaire"
(+ rate / remaining months / discount-premium bounds, like Afranga) the
secondary market: notes shares sold by other investors, paid at their price
(premium or discount included). When a secondary market is active, both markets
are served together, best real yield first (primary: interest rate; secondary:
Mintos' weighted yield to maturity, premium included), then shortest term. A
share with a yield of 0 or less is never bought.

Pure HTTP on the same authenticated session as the diversification report
(cookies PHPSESSID / MW_SESSION_ID + `Anti-Csrf-Token` header).
Authentication works in two passes, like the diversification workflow's login
(real Chrome + MINTOS_EMAIL / MINTOS_PASSWORD / MINTOS_TOTP_SECRET, which needs
a virtual display and WARP on a runner):
  1. normal run: reuses the persisted session (the cookie slides forward at
     every call), which the diversification report shares. With no valid
     session it exits with NEED_LOGIN_EXIT_CODE;
  2. MINTOS_LOGIN_PASS=1: logs in through
     diversification.mintos_get_session.login_and_get_cookies, then invests.
Mintos' reCAPTCHA is never solved programmatically (repo policy): when the
login is blocked the run fails so the workflow tries again on a new runner (two
more attempts), and the last attempt emails an alert (at most once every
SESSION_ALERT_INTERVAL_SECONDS).

Endpoints (marketplace-api/v1, all under https://www.mintos.com/webapp/api):
    GET    lenders                      lending companies (id, group, name, risk score)
    POST   note-series/primary          primary-market listing, filtered by lenderCompanies
    GET    cart/note-series             current cart
    POST   cart/note-series             add notes: [{"isin", "amount": "<EUR as string>"}]
    DELETE cart/note-series             empty the cart
    POST   cart/note-series/confirm     buy EVERYTHING in the cart:     {"reference": <ULID>}
    POST   note-series/secondary        secondary-market listing (shares on sale)
    GET    cart/note-series-shares      current shares cart (separate from the notes cart)
    POST   ../v2/cart/note-series-shares    add shares: [{"id": <shareId>, "price": "<EUR as string>"}]
    DELETE cart/note-series-shares      empty the shares cart
    POST   cart/note-series-shares/confirm  buy EVERYTHING in it:   {"reference": <ULID>}

The secondary cart calls come from the site's JavaScript (2026-12-27) and have
never bought anything yet: every attempt records its HTTP exchanges, the listing
items and the site's cart code in the diagnostics attached to the email. The cart
is only confirmed when it shows exactly the planned amounts, and a failed
secondary purchase pauses the secondary market only.

The first five were verified against the live site (read-only, nothing was
    ever bought while building this bot). The confirm endpoint comes from the
    site's JavaScript bundles (the reference is a client-generated ULID: a UUID
    is refused with HTTP 400 "not a valid ULID", code 8224), so every
purchase attempt writes its full request/response to the diagnostics file,
which is attached (PJ) to the summary email, together with the run context
(balance, config), the listing (rejection reason of every rejected note), the
candidates, the plan and the real balance after the purchase. The email is
sent when a purchase was attempted or when something failed (session, config,
listing, investing). After a failed purchase the bot stops
buying for PURCHASE_BLOCK_SECONDS so a wrong assumption cannot loop.

Safety: the confirm buys the whole cart, so the bot never confirms a cart that
contains notes it did not add itself (it skips the run instead), and always
empties its own cart afterwards.

Optional env vars: MINTOS_BOT_MODE (live|dry, default live),
MINTOS_RESET_PURCHASE_BLOCK=1 (lifts the pause that follows a failed purchase),
MINTOS_MORE_ATTEMPTS=1 (no session alert, another attempt follows),
MINTOS_MIN_INVESTMENT_AMOUNT (default 10), MINTOS_CRON_JOB_ID.
"""

import json
import logging
import os
import re
import secrets
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timezone
from math import floor
from pathlib import Path

import requests
from dotenv import load_dotenv

from diversification.mintos_diversification import (
    LENDERS_URL,
    SESSION_EXPIRED_MESSAGE,
    SESSION_STATE_FILE,
    _check_authenticated,
    check_session,
    fetch_account_summary,
    fetch_loan_investments,
    get_csrf_token,
)
from shared.cron_schedule import apply_startup_jitter, ensure_schedule_interval
from shared.google_sheet import get_geo_platform_snapshot
from shared.invest_history import invest_history
from shared.missing_loans import report_missing_loans
from shared.notifier import send_mintos_invest_summary_email
from shared.robot_config import (
    Candidate,
    LoanConfig,
    PlatformConfig,
    _norm,
    market_passes,
    begin_run,
    build_tracker,
    get_platform_config,
    plan_allocations,
    resolve_schedule_minutes,
)
from shared.session_cache import get_or_refresh_session, save_session_state
from shared.state import load_state, save_state

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("mintos_invest_bot")

MINTOS_CRON_JOB_ID = os.environ.get("MINTOS_CRON_JOB_ID")

API_BASE = "https://www.mintos.com/webapp/api/marketplace-api/v1"
PRIMARY_URL = f"{API_BASE}/note-series/primary"
CART_URL = f"{API_BASE}/cart/note-series"
CONFIRM_URL = f"{CART_URL}/confirm"
SECONDARY_URL = f"{API_BASE}/note-series/secondary"
SHARES_CART_URL = f"{API_BASE}/cart/note-series-shares"
SHARES_ADD_URL = "https://www.mintos.com/webapp/api/marketplace-api/v2/cart/note-series-shares"
SHARES_CONFIRM_URL = f"{SHARES_CART_URL}/confirm"
CURRENCIES_URL = f"{API_BASE}/currencies"

STATE_FILE = Path(__file__).parent / "mintos_invest_state.json"
CRON_SCHEDULE_STATE_FILE = Path(__file__).parent / "mintos_cron_schedule_state.json"
INVEST_DIAGNOSTICS_FILE = Path(__file__).parent / "mintos_invest_diagnostics.log"

MIN_INVESTMENT_AMOUNT = float(os.environ.get("MINTOS_MIN_INVESTMENT_AMOUNT", "10"))
DRY_RUN = os.environ.get("MINTOS_BOT_MODE", "live").strip().lower() == "dry"
LOGIN_PASS = os.environ.get("MINTOS_LOGIN_PASS") == "1"
RESET_PURCHASE_BLOCK = os.environ.get("MINTOS_RESET_PURCHASE_BLOCK") == "1"
# Set by the workflow when another attempt follows a failed one: the session alert is left to the last one.
MORE_ATTEMPTS = os.environ.get("MINTOS_MORE_ATTEMPTS") == "1"
NEED_LOGIN_EXIT_CODE = 75

MAX_PASSES = 3
# Larger pages fall back to 30.
LISTING_PAGE_SIZE = 300
MAX_LISTING_PAGES = 30
SECONDARY_MAX_PAGES = 100
LISTING_RETRY_STATUSES = (502, 503, 504)
LISTING_RETRY_DELAYS = (2, 5)
# Minimum per note series on the secondary market (GET currencies, 2026-12-27): no smaller rest is left on a share.
SECONDARY_MIN_LEFT = 1.0
MAX_SITE_CODE_CHARS = 300_000
SESSION_ALERT_INTERVAL_SECONDS = 6 * 3600
PURCHASE_BLOCK_SECONDS = 6 * 3600
MAX_INVEST_DIAGNOSTICS_EMAIL_CHARS = 2_000_000
MAX_DIAGNOSTICS_ROWS = 300
DAYS_PER_MONTH = 30.4375

DEFAULT_STATE = {
    "missing_gates": {},
    "bot_cart_isins": [],
    "bot_cart_shares": [],
    "purchase_blocked_until": 0,
    "secondary_blocked_until": 0,
    "session_alert_at": 0,
}


def _log_invest_diagnostics(tag: str, **fields) -> None:
    """Append one JSON line to INVEST_DIAGNOSTICS_FILE (never to the console;
    only this run's lines are attached to the summary email)."""
    entry = {"timestamp": datetime.now(timezone.utc).isoformat(), "tag": tag, **fields}
    try:
        with INVEST_DIAGNOSTICS_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, default=str, ensure_ascii=False) + "\n")
    except OSError:
        log.exception("Could not write to invest diagnostics file %s", INVEST_DIAGNOSTICS_FILE)


def _collect_run_invest_diagnostics(since: datetime) -> str | None:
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
                    entry_time = datetime.fromisoformat(json.loads(line)["timestamp"])
                except (json.JSONDecodeError, KeyError, ValueError):
                    continue
                if entry_time >= since:
                    lines.append(line)
    except OSError:
        log.exception("Could not read invest diagnostics file %s.", INVEST_DIAGNOSTICS_FILE)
        return None
    if not lines:
        return None
    text = "\n".join(lines)
    if len(text) > MAX_INVEST_DIAGNOSTICS_EMAIL_CHARS:
        text = "(truncated, showing the last part only)\n" + text[-MAX_INVEST_DIAGNOSTICS_EMAIL_CHARS:]
    return text


# ---------------------------------------------------------------- pure helpers

def _to_float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def resolve_lender_ids(sheet_name: str, lenders: list) -> list:
    """Ids of the Mintos lending companies designated by a sheet name: exact
    (normalised) match on the company name, group identifier or display title,
    else a containment match; every company of the matched group(s) is returned
    (e.g. "Evergreen Finance" -> all Evergreen companies)."""
    value = _norm(sheet_name)
    if not value:
        return []

    def labels(lender: dict) -> list:
        return [
            _norm(label) for label in (
                lender.get("name"), lender.get("lenderGroupIdentifier"), (lender.get("image") or {}).get("title"),
            ) if label
        ]

    matched = [lender for lender in lenders if value in labels(lender)]
    if not matched:
        matched = [
            lender for lender in lenders
            if any(len(label) >= 3 and (label in value or value in label) for label in labels(lender))
        ]
    groups = {str(lender.get("groupId")) for lender in matched if lender.get("groupId") is not None}
    ids = {lender["id"] for lender in matched}
    ids |= {lender["id"] for lender in lenders if str(lender.get("groupId")) in groups}
    return sorted(int(i) for i in ids)


def note_available_eur(note: dict) -> float:
    """EUR still available on a note, floored to the cent (0 if not in EUR)."""
    available = note.get("availableForInvestmentAmount") or {}
    if available.get("currency") != "EUR":
        return 0
    amount = _to_float(available.get("amount"))
    return floor_cents(amount) if amount else 0


def note_remaining_days(note: dict, today: date) -> int | None:
    try:
        maturity = date.fromisoformat(str(note.get("maturityDate"))[:10])
    except ValueError:
        return None
    return (maturity - today).days


def note_remaining_months(note: dict, today: date) -> float | None:
    days = note_remaining_days(note, today)
    return None if days is None else days / DAYS_PER_MONTH


def note_rejection_reason(note: dict, loan: LoanConfig, today: date) -> str | None:
    """None if the note satisfies the Mintos-specific rules of its lending
    company row (the rate bounds are checked by plan_allocations()). An unknown
    value under a configured bound rejects the note."""
    if not note.get("manualInvestmentAllowed"):
        return "investissement manuel non autorisé"
    if (note.get("availableForInvestmentAmount") or {}).get("currency") != "EUR":
        return "note non disponible en EUR"
    months = note_remaining_months(note, today)
    if loan.min_months is None and loan.max_months is None:
        return None
    if months is None:
        return "durée restante inconnu(e)"
    if loan.min_months is not None and months < loan.min_months:
        return f"durée restante {months:.2f} < min {loan.min_months}"
    if loan.max_months is not None and months > loan.max_months:
        return f"durée restante {months:.2f} > max {loan.max_months}"
    return None


def floor_cents(amount: float) -> float:
    return floor(amount * 100 + 1e-6) / 100


def cents_plan(plan: dict, lookup: dict, config: PlatformConfig, shares: dict | None = None) -> dict:
    """Round each planned amount down to the cent (Mintos accepts cents) and
    drop what falls under the loan's minimum. `shares`: {share id: price} of the
    secondary offers, never left with a rest under SECONDARY_MIN_LEFT."""
    result = {}
    for isin, amount in plan.items():
        loan = config.loans[lookup[isin][0]]
        minimum = loan.min_amount if loan.min_amount is not None else MIN_INVESTMENT_AMOUNT
        rounded = floor_cents(amount)
        price = (shares or {}).get(isin)
        if price is not None and 0.005 < price - rounded < SECONDARY_MIN_LEFT:
            rounded = floor_cents(price - SECONDARY_MIN_LEFT)
        if rounded > 0 and rounded >= minimum:
            result[isin] = rounded
    return result


def _money(value) -> float | None:
    """Amount of a Mintos {"currency", "amount"} object, None unless in EUR."""
    if not isinstance(value, dict) or value.get("currency") != "EUR":
        return None
    return _to_float(value.get("amount"))


def share_rejection_reason(share: dict, loan: LoanConfig, today: date) -> str | None:
    """None if this share on sale may be bought for its lending company row."""
    if not share.get("manualInvestmentAllowed"):
        return "investissement manuel non autorisé"
    if not _money(share.get("shareAmount")) or not _money(share.get("sharePrice")):
        return "offre non disponible en EUR"
    reason = loan.secondary_rejection_reason(
        _to_float(share.get("interestRate")), _to_float(share.get("premiumOrDiscount")),
        note_remaining_months(share, today),
    )
    if reason is not None:
        return reason
    real_yield = _to_float(share.get("weightedAverageYieldToMaturity"))
    if real_yield is None:
        return "rendement réel inconnu"
    if real_yield <= 0:
        return f"rendement réel {real_yield}% nul ou négatif"
    return None


ULID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def generate_ulid(now_ms: int | None = None) -> str:
    """26-char ULID (48-bit ms timestamp + 80 random bits, Crockford base32),
    the format of the confirm `reference` (same as the site's own ulid())."""
    value = ((int(time.time() * 1000) if now_ms is None else now_ms) << 80) | secrets.randbits(80)
    return "".join(ULID_ALPHABET[(value >> shift) & 31] for shift in range(125, -1, -5))


def _cart_isins(payload) -> set:
    """Every `isin` found anywhere in a cart/confirm payload."""
    found = set()
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key == "isin" and isinstance(value, str):
                found.add(value)
            else:
                found |= _cart_isins(value)
    elif isinstance(payload, list):
        for item in payload:
            found |= _cart_isins(item)
    return found


def _item_isins(item) -> set:
    """Ids of one confirm result item: Mintos identifies the note by `id`
    (verified on a live purchase), `isin` anywhere inside is also accepted, and
    `shareId` for the secondary market."""
    found = _cart_isins(item)
    if isinstance(item, dict):
        found.update(item[key] for key in ("id", "shareId") if isinstance(item.get(key), str))
    return found


def parse_confirm_response(payload, planned: set) -> tuple | None:
    """(succeeded isins, {failed isin: reason}) from the confirm response
    (`successfulItems` / `failedItems`), None when it has no such lists."""
    if not isinstance(payload, dict) or not (
        isinstance(payload.get("successfulItems"), list) or isinstance(payload.get("failedItems"), list)
    ):
        return None
    succeeded = set()
    for item in payload.get("successfulItems") or []:
        succeeded |= _item_isins(item) & planned
    failed = {}
    for item in payload.get("failedItems") or []:
        text = " ".join(json.dumps(item, ensure_ascii=False).split())[:300]
        for isin in _item_isins(item) & planned:
            failed[isin] = text
    return succeeded, failed


# ------------------------------------------------------------------- HTTP part

def fetch_lenders(session: requests.Session) -> list:
    r = session.get(LENDERS_URL, timeout=20)
    _check_authenticated(r)
    if not r.ok:
        raise RuntimeError(f"Lenders endpoint returned status {r.status_code}")
    return (r.json() or {}).get("items") or []


def listing_body(company_ids: list, page: int) -> dict:
    """Body of the note-series listings (primary and secondary). Sorted by listing date: sorted by rate, the many
    notes of equal rate are shuffled from one page to the next (seen twice, others never)."""
    return {
        "pledgeTypeGroups": None, "countries": None, "lenderCompanies": company_ids, "lenderGroups": None,
        "minLendingCompanyRiskScore": None, "maxLendingCompanyRiskScore": None, "lateLoanExposure": None,
        "scheduleTypes": None, "isin": None, "minInterestRate": None, "maxInterestRate": None,
        "termFrom": None, "termTo": None,
        "sorting": {"sortField": "listedAt", "sortOrder": "DESC"},
        "pagination": {"maxResults": LISTING_PAGE_SIZE, "page": page},
        "minAmount": None,
    }


def _post_listing(session: requests.Session, url: str, headers: dict, company_ids: list, page: int,
                  timeout: int) -> requests.Response:
    """One listing page. It only reads, so a passing gateway error is retried."""
    body = listing_body(company_ids, page)
    for delay in LISTING_RETRY_DELAYS:
        r = session.post(url, json=body, headers=headers, timeout=timeout)
        if r.status_code not in LISTING_RETRY_STATUSES:
            return r
        log.warning("Mintos listing returned HTTP %s (page %d), retrying in %ds.", r.status_code, page, delay)
        time.sleep(delay)
    return session.post(url, json=body, headers=headers, timeout=timeout)


def fetch_primary_notes(session: requests.Session, headers: dict, company_ids: list,
                        max_pages: int = MAX_LISTING_PAGES) -> list | None:
    """Primary-market loan Notes of the given lending companies (all pages,
    best rate first). None if the listing could not be read completely."""
    notes: dict = {}
    for page in range(1, max_pages + 1):
        r = _post_listing(session, PRIMARY_URL, headers, company_ids, page, timeout=30)
        _check_authenticated(r)
        if not r.ok:
            log.error("Mintos primary listing returned HTTP %s (page %d).", r.status_code, page)
            _log_http("listing_http_error", r, url=PRIMARY_URL, page=page)
            return None
        data = r.json() or {}
        # By ISIN: a note listed while reading shifts the pages, and a note counted twice takes budget twice.
        notes.update((n.get("isin"), n) for n in data.get("items") or [] if n.get("assetType", "loans") == "loans")
        if not (data.get("pagination") or {}).get("hasNextPage"):
            break
    else:
        log.warning("Mintos primary listing truncated after %d pages.", max_pages)
    return sorted(notes.values(), key=lambda note: _to_float(note.get("interestRate")) or 0.0, reverse=True)


def fetch_secondary_shares(session: requests.Session, headers: dict, company_ids: list) -> list | None:
    """Shares on sale of the given lending companies (all pages). None if the
    listing could not be read."""
    shares: dict = {}
    for page in range(1, SECONDARY_MAX_PAGES + 1):
        r = _post_listing(session, SECONDARY_URL, headers, company_ids, page, timeout=60)
        _check_authenticated(r)
        if not r.ok:
            log.error("Mintos secondary listing returned HTTP %s (page %d).", r.status_code, page)
            _log_http("listing_http_error", r, url=SECONDARY_URL, page=page)
            return None
        data = r.json() or {}
        for share in data.get("items") or []:
            if share.get("assetType", "loans") == "loans" and share.get("shareId"):
                shares[share["shareId"]] = share
        if not (data.get("pagination") or {}).get("hasNextPage"):
            return list(shares.values())
    log.warning("Mintos secondary listing truncated after %d pages.", SECONDARY_MAX_PAGES)
    return list(shares.values())


def _log_http(tag: str, r: requests.Response | None, **fields) -> None:
    _log_invest_diagnostics(
        tag, status=r.status_code if r is not None else None,
        response_body=r.text[:5000] if r is not None else None, **fields,
    )


def _redact_headers(headers) -> dict:
    return {
        key: "<redacted>" if any(word in key.lower() for word in ("cookie", "token", "csrf", "auth")) else value
        for key, value in headers.items()
    }


@contextmanager
def _capture_exchanges(session: requests.Session):
    """Records every HTTP exchange of the session in the diagnostics, without its secrets."""
    def record(r, **_kwargs):
        body = r.request.body
        _log_invest_diagnostics(
            "secondary_http", method=r.request.method, url=r.url, status=r.status_code,
            request_headers=_redact_headers(r.request.headers),
            request_body=body.decode("utf-8", "replace") if isinstance(body, bytes) else body,
            response_headers=_redact_headers(r.headers), response_body=r.text[:50_000],
        )

    session.hooks["response"].append(record)
    try:
        yield
    finally:
        session.hooks["response"].remove(record)


# Most useful first: the capture stops at MAX_SITE_CODE_CHARS.
SITE_CODE_KEYWORDS = (
    "note-series-shares", "confirmShares(", "confirmShareCart", "addShare([", "updateShare(", "setInvestmentError(",
    "investShares", "investmentAmountWithPremiumOrDiscount", "NOTE_SERIES_LOCKED", "minInvestmentInOneNoteSeries",
    "setNoteSeriesCartShares",
)


def _site_code_snippets(files: dict) -> list:
    """Extracts around SITE_CODE_KEYWORDS of the site's JavaScript files {name: source}."""
    snippets, seen, size = [], {}, 0
    for keyword in SITE_CODE_KEYWORDS:
        for name, source in files.items():
            for match in re.finditer(re.escape(keyword), source):
                if any(start <= match.start() < end for start, end in seen.get(name, [])):
                    continue
                start, end = max(0, match.start() - 1200), match.end() + 1200
                seen.setdefault(name, []).append((start, end))
                snippet = source[start:end]
                size += len(snippet)
                if size > MAX_SITE_CODE_CHARS:
                    return snippets
                snippets.append({"file": name, "keyword": keyword, "code": snippet})
    return snippets


def _fetch_site_code() -> dict:
    """{name: source} of every JavaScript file of the Mintos web app (public, no session)."""
    base = "https://assets.mintos.com/webapp/"

    def get(url: str) -> str:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        return r.text if r.ok else ""

    page = get("https://www.mintos.com/fr/login/")
    with ThreadPoolExecutor(8) as pool:
        urls = sorted(set(re.findall(re.escape(base) + r"[\w.\-]+\.js", page)))
        files = dict(zip(urls, pool.map(get, urls)))
        # The other files are only listed, as chunk id -> hash, in the webpack runtime.
        chunks = [
            f"{base}{number}.{digest}.js" for source in list(files.values())
            for number, digest in re.findall(r'[{,](\d+):"([0-9a-f]{20})"', source)
        ]
        missing = [url for url in dict.fromkeys(chunks) if url not in files]
        files.update(zip(missing, pool.map(get, missing)))
    return {url.rsplit("/", 1)[-1]: source for url, source in files.items()}


def _capture_secondary_context(session: requests.Session, share_items: list, rejected_items: list) -> None:
    """What is needed besides the HTTP exchanges to fix the secondary purchase. Never fails the run."""
    _log_invest_diagnostics("secondary_listing_items", planned=share_items, rejected_sample=rejected_items[:5])
    try:
        with _capture_exchanges(session):
            session.get(CURRENCIES_URL, timeout=20)
        _log_invest_diagnostics("secondary_site_code", snippets=_site_code_snippets(_fetch_site_code()))
    except Exception:
        log.exception("Could not capture the Mintos secondary market context.")
        _log_invest_diagnostics("secondary_capture_failed", traceback=traceback.format_exc())


def _clear_cart(session: requests.Session, headers: dict, secondary: bool = False) -> bool:
    r = session.delete(SHARES_CART_URL if secondary else CART_URL, headers=headers, timeout=20)
    _log_http("cart_clear", r)
    return r.ok


def _read_cart(session: requests.Session, headers: dict, secondary: bool = False) -> dict | None:
    """{ISIN or share id: price in the cart (secondary only)}, None if unreadable."""
    r = session.get(SHARES_CART_URL if secondary else CART_URL, headers=headers, timeout=20)
    _check_authenticated(r)
    if not r.ok:
        _log_http("cart_read_failed", r)
        return None
    if not secondary:
        return dict.fromkeys(_cart_isins(r.json()))
    # An item without share id still counts: the cart is not empty.
    return {
        item.get("shareId") or f"?{number}": _money(item.get("investmentAmountWithPremiumOrDiscount"))
        for number, item in enumerate(r.json().get("items") or [])
    }


def _balance_available(session: requests.Session) -> float | None:
    try:
        return fetch_account_summary(session)["available"]
    except Exception:
        log.exception("Could not read the Mintos balance.")
        return None


class CartBusyError(RuntimeError):
    """The cart holds notes the bot did not add: it must not be confirmed."""


def buy_notes(session: requests.Session, headers: dict, plan: dict, state: dict, secondary: bool = False) -> tuple:
    """Add the planned notes (`secondary`: shares, {share id: price}) to an empty
    cart and confirm it. Returns (succeeded {id: amount}, failed {id: reason},
    fatal), `fatal` meaning the purchase flow itself failed (nothing can be
    trusted, buying is paused). Raises CartBusyError (nothing touched) if the
    cart is not the bot's own."""
    planned = set(plan)
    owned = "bot_cart_shares" if secondary else "bot_cart_isins"
    in_cart = _read_cart(session, headers, secondary)
    if in_cart is None:
        return {}, {i: "panier illisible" for i in planned}, True
    if in_cart:
        if not set(in_cart) <= set(state.get(owned) or []):
            _log_invest_diagnostics("cart_not_empty_skipped", cart_isins=sorted(in_cart), secondary=secondary)
            raise CartBusyError(f"{len(in_cart)} note(s) ajoutée(s) manuellement au panier Mintos")
        _clear_cart(session, headers, secondary)

    state[owned] = sorted(planned)
    save_state(STATE_FILE, state)
    if secondary:
        items = [{"price": f"{amount:.2f}", "id": share_id} for share_id, amount in plan.items()]
    else:
        items = [{"amount": f"{amount:.2f}", "isin": isin} for isin, amount in plan.items()]
    try:
        r = session.post(SHARES_ADD_URL if secondary else CART_URL, json=items, headers=headers, timeout=30)
        _log_http("cart_add", r, request=items)
        if not r.ok:
            return {}, {i: f"ajout au panier refusé (HTTP {r.status_code})" for i in planned}, True
        cart_now = _read_cart(session, headers, secondary)
        matches = cart_now is not None and set(cart_now) == planned
        if matches and secondary:
            # Never confirm another amount than the planned one: the add format has never been used yet.
            matches = all(
                price is not None and abs(price - plan[share_id]) < 0.011 for share_id, price in cart_now.items()
            )
        if not matches:
            _log_invest_diagnostics("cart_mismatch", expected=plan, actual=cart_now)
            return {}, {i: "le panier ne correspond pas au plan" for i in planned}, True

        before = _balance_available(session)
        reference = generate_ulid()
        r = session.post(
            SHARES_CONFIRM_URL if secondary else CONFIRM_URL, json={"reference": reference}, headers=headers,
            timeout=60,
        )
        _log_http("cart_confirm", r, request={"reference": reference}, balance_before=before, plan=plan)
        if not r.ok:
            return {}, {i: f"confirmation refusée (HTTP {r.status_code})" for i in planned}, True

        try:
            parsed = parse_confirm_response(r.json(), planned)
        except ValueError:
            parsed = None
        if parsed is not None and secondary and not (parsed[0] or parsed[1]):
            parsed = None  # items identified another way than expected: trust the balance
        if parsed is not None:
            succeeded, failed = parsed
            for isin in planned - succeeded - set(failed):
                failed[isin] = "absent de la réponse de confirmation"
            return {i: plan[i] for i in succeeded}, failed, False

        # Unknown response shape: the balance tells whether the money was spent.
        spent = 0.0
        for _ in range(3):
            time.sleep(3)
            after = _balance_available(session)
            if before is not None and after is not None:
                spent = before - after
                if spent > 0.005:
                    break
        _log_invest_diagnostics("cart_confirm_unparsed", balance_spent=spent, planned_total=sum(plan.values()))
        if abs(spent - sum(plan.values())) < 0.01:
            return dict(plan), {}, False
        reason = f"réponse de confirmation non exploitable ({spent:.2f} € débités sur {sum(plan.values())} € prévus)"
        return {}, {i: reason for i in planned}, True
    finally:
        # The confirm buys the whole cart: never leave anything behind.
        try:
            leftover = _read_cart(session, headers, secondary)
            if leftover:
                _clear_cart(session, headers, secondary)
        except Exception:
            log.exception("Could not verify/empty the Mintos cart after the purchase.")
        state[owned] = []
        save_state(STATE_FILE, state)


# ------------------------------------------------------------------- main step

def invest_notes(session: requests.Session, balance: float, config: PlatformConfig,
                 geo_snapshot: dict | None, state: dict) -> dict:
    stats = {
        "balance_before": balance, "balance_after": balance, "invested": [], "failures": 0,
        "failed_attempts": [], "invest_attempts": 0, "problems": [],
    }
    tracker = build_tracker(config, balance, geo_snapshot)
    try:
        tracker.sync_live_invested((i["originator"], i["amount"]) for i in fetch_loan_investments(session))
    except Exception:
        log.exception("Could not read the live investments - caps use the (possibly stale) geographic sheet this run.")

    _log_invest_diagnostics(
        "run_start", balance=balance, keep_uninvested=config.keep_uninvested,
        investable=config.investable_balance(balance), active_lenders=config.active_names(),
        secondary_lenders=config.secondary_names(), dry_run=DRY_RUN, min_investment=MIN_INVESTMENT_AMOUNT,
    )
    headers = {"Anti-Csrf-Token": get_csrf_token(session)}
    lenders = fetch_lenders(session)
    today = date.today()
    excluded: set = set()
    skipped_markets: set = set()
    if config.secondary_names() and time.time() < float(state.get("secondary_blocked_until") or 0):
        log.warning("Secondary market purchases paused after a failed purchase flow, primary market only.")
        skipped_markets.add("secondary")

    for loop_pass, markets in market_passes(config, skipped=skipped_markets):
        try:
            keep_going = _invest_pass(
                session, config, state, stats, tracker, headers, lenders, today, excluded, skipped_markets,
                markets, loop_pass == 1,
            )
        except Exception as exc:
            if loop_pass == 1:
                raise
            # Returned, not raised: the purchases of the earlier passes must still be reported.
            stats["problems"].append(str(exc))
            stats["loop_failed"] = True
            _log_invest_diagnostics("run_error", error=str(exc), traceback=traceback.format_exc())
            log.exception("Unexpected error during the Mintos auto-invest loop.")
            break
        invest_history.flush("Mintos")
        if not keep_going or config.investable_balance(stats["balance_after"]) < MIN_INVESTMENT_AMOUNT:
            break
    return stats


def _invest_pass(session: requests.Session, config: PlatformConfig, state: dict, stats: dict, tracker, headers: dict,
                 lenders: list, today: date, excluded: set, skipped_markets: set, markets: set,
                 first_reading: bool) -> bool:
    """Reads the listings of `markets` and buys what the plan allows. False: no further pass in this run."""
    # The loop repeats this many times: the full listings are only kept for its first pass.
    trace = _log_invest_diagnostics if first_reading else (lambda *_args, **_fields: None)
    fatal = False
    for pass_number in range(1, MAX_PASSES + 1):
        first_pass = first_reading and pass_number == 1
        open_names = tracker.investable_names(
            MIN_INVESTMENT_AMOUNT, list(dict.fromkeys(config.active_names() + config.secondary_names())),
        )
        ids_by_name = {name: resolve_lender_ids(name, lenders) for name in open_names}
        if first_pass:
            report_missing_loans(
                "Mintos", {name: bool(ids) for name, ids in ids_by_name.items()},
                state.setdefault("missing_gates", {}), all_names=open_names,
            )

        # lookup: id -> (lending company, rate, market, principal bought per euro paid)
        candidates, lookup, raw, share_prices, rejected_shares = [], {}, {}, {}, []
        for name, ids in ids_by_name.items():
            if not ids:
                continue
            loan = config.loans[name]
            if loan.active and "primary" in markets and "primary" not in skipped_markets:
                notes = fetch_primary_notes(session, headers, ids)
                if notes is None:
                    stats["problems"].append(f"{name}: listing du marché primaire illisible")
                    _log_invest_diagnostics("listing_failed", lender=name, lender_ids=ids)
                    notes = []
                rejections = []
                for note in notes:
                    isin = note.get("isin")
                    if not isin or isin in excluded:
                        continue
                    reason = note_rejection_reason(note, loan, today)
                    if reason is not None:
                        rejections.append({"isin": isin, "rate": note.get("interestRate"), "reason": reason})
                        continue
                    available = note_available_eur(note)
                    if available <= 0:
                        continue
                    rate = _to_float(note.get("interestRate"))
                    candidates.append(Candidate(
                        isin, name, available, rate, note_remaining_days(note, today),
                        # Bought at par: the rate is the yield, compared with the secondary market's.
                        yield_rate=rate if config.secondary_names() else None,
                    ))
                    lookup[isin] = (name, rate, "primary", 1.0)
                    raw[isin] = note
                log.info("%s: %d primary note(s), %d rejected by the sheet rules.", name, len(notes), len(rejections))
                trace(
                    "listing", pass_number=pass_number, lender=name, lender_ids=ids, notes=len(notes),
                    rejected=len(rejections), rejections=rejections[:MAX_DIAGNOSTICS_ROWS],
                )
            if loan.secondary_active and "secondary" in markets and "secondary" not in skipped_markets:
                shares = fetch_secondary_shares(session, headers, ids)
                if shares is None:
                    stats["problems"].append(f"{name}: listing du marché secondaire illisible")
                    _log_invest_diagnostics("listing_failed", lender=name, lender_ids=ids, secondary=True)
                    shares = []
                rejections = []
                for share in shares:
                    share_id = share["shareId"]
                    if share_id in excluded:
                        continue
                    reason = share_rejection_reason(share, loan, today)
                    if reason is not None:
                        rejections.append({
                            "share": share_id, "isin": share.get("isin"), "rate": share.get("interestRate"),
                            "premium": share.get("premiumOrDiscount"), "reason": reason,
                        })
                        rejected_shares.append(share)
                        continue
                    price = floor_cents(_money(share["sharePrice"]))
                    rate = _to_float(share.get("interestRate"))
                    candidates.append(Candidate(
                        share_id, name, price, rate, note_remaining_days(share, today),
                        yield_rate=_to_float(share.get("weightedAverageYieldToMaturity")), prefiltered=True,
                    ))
                    ratio = _money(share["shareAmount"]) / _money(share["sharePrice"])
                    lookup[share_id] = (name, rate, "secondary", ratio)
                    raw[share_id] = share
                    share_prices[share_id] = price
                log.info("%s: %d share(s) on sale, %d rejected by the sheet rules.", name, len(shares), len(rejections))
                trace(
                    "listing", pass_number=pass_number, secondary=True, lender=name, lender_ids=ids,
                    shares=len(shares), rejected=len(rejections), rejections=rejections[:MAX_DIAGNOSTICS_ROWS],
                )

        trace(
            "candidates", pass_number=pass_number, count=len(candidates),
            candidates=[
                {"id": c.id, "lender": c.loan_name, "market": lookup[c.id][2], "available_eur": c.available,
                 "rate": c.rate, "yield": c.yield_rate, "days": c.days}
                for c in candidates[:MAX_DIAGNOSTICS_ROWS]
            ],
        )
        if not candidates:
            log.info("No eligible Mintos note - nothing to invest this run.")
            break
        budget = config.investable_balance(stats["balance_after"])
        plan = cents_plan(
            plan_allocations(candidates, tracker, budget, MIN_INVESTMENT_AMOUNT), lookup, config, share_prices,
        )
        if plan or first_reading:
            _log_invest_diagnostics("plan", pass_number=pass_number, budget=budget, plan=plan)
        if not plan:
            log.info("%d candidate note(s), nothing fundable (investable=%.2f EUR).", len(candidates), budget)
            break
        log.info("Investment plan (ISIN or share -> EUR): %s", plan)
        if DRY_RUN:
            log.info("Dry run - nothing bought.")
            break
        if time.time() < float(state.get("purchase_blocked_until") or 0):
            log.warning("Purchases paused after a failed purchase flow, skipping.")
            break

        succeeded, failed, fatal = {}, {}, False
        # Primary first: the secondary purchase flow is not verified yet and must not hold it back.
        for market in ("primary", "secondary"):
            part = {key: amount for key, amount in plan.items() if lookup[key][2] == market}
            if not part or fatal:
                continue
            secondary = market == "secondary"
            try:
                if secondary:
                    with _capture_exchanges(session):
                        done, errors, fatal = buy_notes(session, headers, part, state, secondary=True)
                else:
                    done, errors, fatal = buy_notes(session, headers, part, state)
            except CartBusyError as exc:
                log.warning("%s: not touching the cart, %s purchase skipped this run.", exc, market)
                skipped_markets.add(market)
                continue
            except Exception as exc:
                if not secondary:
                    raise
                log.exception("Unexpected error during the Mintos secondary purchase.")
                _log_invest_diagnostics("secondary_error", error=str(exc), traceback=traceback.format_exc())
                done, errors, fatal = {}, dict.fromkeys(part, str(exc)), True
            if secondary:
                _capture_secondary_context(session, [raw[key] for key in part], rejected_shares)
            stats["invest_attempts"] += len(part)
            succeeded.update(done)
            failed.update(errors)
            if fatal:
                state["secondary_blocked_until" if secondary else "purchase_blocked_until"] = (
                    time.time() + PURCHASE_BLOCK_SECONDS
                )
                _log_invest_diagnostics("purchase_flow_failed", market=market, failed=errors)

        for key, amount in succeeded.items():
            name, rate, market, ratio = lookup[key]
            secondary = market == "secondary"
            stats["invested"].append({
                "loan": f"{name} (secondaire)" if secondary else name, "amount": float(amount), "rate": rate,
                "market": "secondaire" if secondary else "primaire",
                "term_days": note_remaining_days(raw[key], today),
                "premium": _to_float(raw[key].get("premiumOrDiscount")),
            })
            invest_history.record(
                name, amount, rate, note_remaining_days(raw[key], today),
                market="secondaire" if secondary else "primaire",
                premium=_to_float(raw[key].get("premiumOrDiscount")) if secondary else None,
                principal=amount * ratio, ref=raw[key].get("isin") or key,
            )
            stats["balance_after"] -= amount
            tracker.add(name, amount * ratio)
        real_balance = _balance_available(session)
        _log_invest_diagnostics(
            "balance_after", pass_number=pass_number, computed=stats["balance_after"], real=real_balance,
            succeeded=succeeded, failed=failed,
        )
        if real_balance is not None:
            stats["balance_after"] = real_balance
        for key, reason in failed.items():
            name, _rate, market, _ratio = lookup[key]
            excluded.add(key)
            stats["failures"] += 1
            label = f"{name} (secondaire, {raw[key].get('isin')})" if market == "secondary" else f"{name} ({key})"
            stats["failed_attempts"].append({"label": label, "amount": plan[key], "reason": reason})
        if fatal:
            break
        if not failed or config.investable_balance(stats["balance_after"]) < MIN_INVESTMENT_AMOUNT:
            break
    # An unreadable listing or a broken / paused purchase flow would only repeat itself.
    return not (DRY_RUN or fatal or stats["problems"] or time.time() < float(state.get("purchase_blocked_until") or 0))


# ------------------------------------------------------------------------- run

class LoginRequired(Exception):
    """No valid persisted session: a real browser login is needed."""


def open_session() -> tuple:
    """(session, account summary): the persisted session when it still works
    (the cookie slides forward at every call), else a real Chrome login with
    MINTOS_EMAIL/PASSWORD/TOTP_SECRET like the diversification report - only
    in the second pass (MINTOS_LOGIN_PASS=1), since it needs a virtual display.
    The first pass raises LoginRequired instead."""
    session = requests.Session()

    def login():
        if not LOGIN_PASS:
            raise LoginRequired()
        # Imported here: pulls Playwright, only needed for a real login.
        from diversification.mintos_get_session import build_session_from_cookies, login_and_get_cookies

        try:
            cookies = login_and_get_cookies()
        except SystemExit:
            raise RuntimeError(
                "Connexion à Mintos impossible depuis ce runner (CAPTCHA ou échec de connexion), "
                "voir les logs et la capture mintos_challenge.png du workflow."
            )
        session.cookies.clear()
        session.cookies.update(build_session_from_cookies(cookies).cookies)
        session.headers.update({"User-Agent": "Mozilla/5.0"})
        return None, {}

    summary, _extra = get_or_refresh_session(
        session, SESSION_STATE_FILE, fetch_fn=lambda extra: check_session(session),
        login_fn=login, platform_name="Mintos",
    )
    return session, summary


def _alert_once(state: dict, message: str, robot_config=None, run_started_at: datetime | None = None) -> None:
    if time.time() - float(state.get("session_alert_at") or 0) < SESSION_ALERT_INTERVAL_SECONDS:
        return
    state["session_alert_at"] = time.time()
    diagnostics = _collect_run_invest_diagnostics(run_started_at) if run_started_at else None
    send_mintos_invest_summary_email({}, error=message, diagnostics_text=diagnostics, robot_config=robot_config)


def run() -> None:
    run_started_at = datetime.now(timezone.utc)
    state = load_state(STATE_FILE, DEFAULT_STATE)
    if RESET_PURCHASE_BLOCK and (state.get("purchase_blocked_until") or state.get("secondary_blocked_until")):
        log.info("Purchase pause lifted manually.")
        state["purchase_blocked_until"] = state["secondary_blocked_until"] = 0
        save_state(STATE_FILE, state)
    if not LOGIN_PASS:
        # Second pass (after a login) skips these: already done by the first one.
        disabled, wait_range = begin_run("Mintos", MINTOS_CRON_JOB_ID, CRON_SCHEDULE_STATE_FILE)
        if disabled:
            return
        apply_startup_jitter(CRON_SCHEDULE_STATE_FILE, wait_range)

    session, balance, config = None, None, None
    try:
        session, summary = open_session()
        balance = summary["available"]
        log.info("Account balance: %.2f €", balance)
    except LoginRequired:
        log.info("No valid Mintos session: exiting with code %d so the workflow retries with a real login.", NEED_LOGIN_EXIT_CODE)
        sys.exit(NEED_LOGIN_EXIT_CODE)
    except Exception as exc:
        log.exception("Could not open a Mintos session.")
        _log_invest_diagnostics("session_error", error=str(exc), traceback=traceback.format_exc())
        if not MORE_ATTEMPTS:
            _alert_once(state, str(exc), run_started_at=run_started_at)

    invest_failed = False
    if session is None or balance is None:
        log.info("Skipping auto-invest: no authenticated session/balance available this run.")
    elif balance < MIN_INVESTMENT_AMOUNT:
        log.info("Auto-invest bot stopping: balance (%.2f EUR) is below the minimum investment amount (%.2f EUR).", balance, MIN_INVESTMENT_AMOUNT)
    else:
        try:
            config = get_platform_config("Mintos")
        except Exception as exc:
            log.exception("Could not read the Mintos configuration from the 'config robots' sheet.")
            _log_invest_diagnostics("config_error", error=str(exc), traceback=traceback.format_exc())
            _alert_once(state, f"Lecture de la config Mintos impossible : {exc}", run_started_at=run_started_at)

        if config is None:
            pass
        elif config.disabled:
            log.info("Skipping auto-invest: no Mintos lending company is active in the 'config robots' sheet.")
        elif config.investable_balance(balance) < MIN_INVESTMENT_AMOUNT:
            log.info("Auto-invest bot stopping: balance (%.2f EUR) minus the amount kept uninvested (%.2f EUR) is below the minimum.", balance, config.keep_uninvested)
        else:
            geo_snapshot = None
            try:
                geo_snapshot = get_geo_platform_snapshot("Mintos", "Nectaro")
            except Exception:
                log.exception("Could not read the Mintos geographic snapshot, caps are computed from the balance only this run.")

            invest_error = None
            try:
                stats = invest_notes(session, balance, config, geo_snapshot, state)
            except Exception as exc:
                invest_error = str(exc)
                invest_failed = True
                stats = {"balance_after": balance, "invest_attempts": 0, "invested": [], "failures": 0}
                _log_invest_diagnostics("run_error", error=invest_error, traceback=traceback.format_exc())
                log.exception("Unexpected error during the Mintos auto-invest step.")
            invest_failed = invest_failed or stats.get("loop_failed", False)
            invest_history.flush("Mintos")
            balance = stats.get("balance_after", balance)

            problems = stats.get("problems") or []
            if problems:
                invest_error = " ; ".join(filter(None, [invest_error, *problems]))
            if stats.get("invest_attempts", 0) > 0 or invest_error:
                log.info("Auto-invest run finished: %s", stats)
                send_mintos_invest_summary_email(
                    stats, error=invest_error,
                    diagnostics_text=_collect_run_invest_diagnostics(run_started_at), robot_config=config,
                )
            else:
                log.info("Auto-invest: no fundable note found this run for the selected lending companies.")

    if session is not None:
        try:
            save_session_state(session, SESSION_STATE_FILE)
        except OSError:
            log.exception("Could not persist the Mintos session.")

    if balance is not None:
        investable = config.investable_balance(balance) if config else balance
        sufficient = investable >= 10
        minutes = resolve_schedule_minutes("Mintos", sufficient, config)
        if minutes is not None:
            ensure_schedule_interval(
                minutes, cron_job_id=MINTOS_CRON_JOB_ID, state_file=CRON_SCHEDULE_STATE_FILE, sufficient=sufficient,
            )

    save_state(STATE_FILE, state)

    if session is None or (invest_failed and config.any_loop):
        # No session, or a loop cut short: fail the run (the workflow tries again on a new runner, then the
        # loop is relaunched).
        sys.exit(1)


if __name__ == "__main__":
    run()
