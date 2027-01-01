"""Afranga auto-invest bot (primary + secondary market), pure HTTP.

Configuration comes entirely from the "config robots" Google Sheet (see
shared/robot_config.py): "Actif" drives the primary market, "Actif marché
secondaire" (+ rate / remaining months / discount-premium bounds) the
secondary market. Caps (per country / per loan, in % of balance + invested)
apply to both.

Both markets are planned together with the shared rules (priority, caps, equal
split), like the Mintos bot: within them the best real yield first (primary:
interest rate; secondary: premium or discount spread over the remaining term,
see real_yield()), then the shortest remaining term. A listing with a yield of
0 or less is never bought. The secondary lines of the plan are bought first.

Endpoints (found 2026-10-07 by reading the pages' own JS, all JSON):
    GET  /profile/invest-sm/api/rows   secondary listings, Laravel-style filters
         interest_rate_percent[from|to], discount[from|to] (signed %, negative =
         discount), remaining_term[from|to] (months), originator_id[], limit, page
    GET  /profile/invest/api/rows      primary listings (interest_rate_percent, term)
         Both: `preview.interest_wht_per_eur` is the gross interest per EUR until
         maturity (= rate x days / 365 on every listing seen, 2026-12-28).
    POST /profile/cart/add-to-cart     JSON, header X-CSRF-TOKEN (token embedded in
         the market page's `investMarket(JSON.parse(...))` config)
    POST /profile/cart/<id>/destroy    removes a cart line
Review page (`order.review_url`) is only rendered with a non-empty cart; its
confirm endpoint is read from that page at run time. Secondary (verified from the
page's JS + a live probe, 2026-10-08): POST /profile/cart/api/buy-sm (`urls.buySm`),
JSON {"risk_confirmed": bool}, headers Accept: application/json, X-Requested-With:
XMLHttpRequest, X-CSRF-TOKEN (token from the page's `investConfirm` config); answers
{"status": "ok"|"redirect", "redirect": url} or {"status": "risk"} (resend with
risk_confirmed=true). Primary: legacy `pmForm` form POST (not verified).

MODE (env AFRANGA_BOT_MODE, default "live"; the workflow's manual-run "mode" input
can select "dry" or "probe"):
    live  - real purchases.
    dry   - plan only, no HTTP call that changes anything.
    probe - adds the first planned line of each market to the cart, captures the
            review page structure into the diagnostics (emailed), removes the
            line again. Never buys.

Required env vars: AFRANGA_EMAIL, AFRANGA_PASSWORD, AFRANGA_TOTP_SECRET (if 2FA),
GOOGLE_SHEET_ID, GOOGLE_CREDENTIALS, SMTP_* / EMAIL_TO.
Optional: CRON_JOB_API_KEY, AFRANGA_CRON_JOB_ID -> cron-job.org schedule: the "Temps
planification solde suffisant / insuffisant" columns of the Afranga row in "config robots"
(defaults: every 2 min when the balance >= minimum, once a day below), cached in a local
state file so the API is only called when the interval changes (see shared/cron_schedule.py).
"""

import json
import logging
import os
import re
import sys
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone
from math import ceil, floor
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()

from diversification.afranga_diversification import _HEADERS, fetch_investments, fetch_uninvested_balance, login
from shared.cron_schedule import apply_startup_jitter, ensure_schedule_interval
from shared.google_sheet import get_geo_platform_snapshot
from shared.invest_history import invest_history
from shared.missing_loans import TRANSIENT_GRACE_SECONDS, report_missing_loans
from shared.notifier import send_afranga_invest_summary_email
from shared.robot_config import (
    DAYS_PER_MONTH, Candidate, begin_run, build_tracker, get_platform_config, market_passes, plan_allocations,
)
from shared.session_cache import get_or_refresh_session
from shared.state import load_state, save_state

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("afranga_invest_bot")

BASE = "https://afranga.com"
SECONDARY_PAGE_URL = f"{BASE}/profile/invest-sm"
PRIMARY_PAGE_URL = f"{BASE}/profile/invest"

SESSION_STATE_FILE = Path(__file__).parent / "afranga_invest_session_state.json"
STATE_FILE = Path(__file__).parent / "afranga_invest_state.json"
DIAGNOSTICS_FILE = Path(__file__).parent / "afranga_invest_diagnostics.log"
CRON_SCHEDULE_STATE_FILE = Path(__file__).parent / "afranga_cron_schedule_state.json"
AFRANGA_CRON_JOB_ID = os.environ.get("AFRANGA_CRON_JOB_ID")

MODE = os.environ.get("AFRANGA_BOT_MODE", "live").strip().lower()
MIN_INVESTMENT_AMOUNT = float(os.environ.get("AFRANGA_MIN_INVESTMENT_AMOUNT", "10"))
PAGE_SIZE = 100
MAX_PASSES = 3
# Secondary: a partial purchase must be >= this and leave >= this; smaller listings are bought in full only.
SECONDARY_MIN_LEFT = 100.0
MAX_DIAGNOSTICS_EMAIL_CHARS = 2_000_000

_CONFIG_RE = re.compile(r"investMarket\(JSON\.parse\('(.*?)'\)\)\"", re.S)
_SECRET_RES = [
    re.compile(r'("csrf"\s*:\s*")[^"]+'),
    re.compile(r"(\\u0022csrf\\u0022:\\u0022)[^\\]+"),
    re.compile(r'(name="_token"\s+value=")[^"]+'),
    re.compile(r'("_token"\s*:\s*")[^"]+'),
    re.compile(r'(name="csrf-token"\s+content=")[^"]+'),
]


def _redact(text: str) -> str:
    for pattern in _SECRET_RES:
        text = pattern.sub(r"\1<redacted>", text)
    return text


def _log_diagnostics(tag: str, **fields) -> None:
    entry = {"timestamp": datetime.now(timezone.utc).isoformat(), "tag": tag, **fields}
    try:
        with DIAGNOSTICS_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, default=str, ensure_ascii=False) + "\n")
    except OSError:
        log.exception("Could not write to %s", DIAGNOSTICS_FILE)


def _collect_run_diagnostics(since: datetime, tags: set[str] | None = None) -> str | None:
    if not DIAGNOSTICS_FILE.exists():
        return None
    lines = []
    for line in DIAGNOSTICS_FILE.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
            if (
                datetime.fromisoformat(entry["timestamp"]) >= since
                and (tags is None or entry.get("tag") in tags)
            ):
                lines.append(line)
        except (json.JSONDecodeError, KeyError, ValueError):
            continue
    if not lines:
        return None
    text = "\n".join(lines)
    if len(text) > MAX_DIAGNOSTICS_EMAIL_CHARS:
        text = "(truncated, last part only)\n" + text[-MAX_DIAGNOSTICS_EMAIL_CHARS:]
    return text


def _floor2(value: float) -> float:
    return floor(value * 100 + 1e-9) / 100


def _ceil2(value: float) -> float:
    return ceil(value * 100 - 1e-6) / 100


def _number(text) -> float | None:
    cleaned = re.sub(r"[^\d.\-]", "", str(text or "").replace(",", "."))
    try:
        return float(cleaned)
    except ValueError:
        return None


def _extract_market_config(html: str) -> dict:
    match = _CONFIG_RE.search(html)
    if not match:
        raise RuntimeError("investMarket config not found in the market page.")
    return json.loads(json.loads('"' + match.group(1).replace("\\'", "'") + '"'))


@dataclass
class MarketRows:
    config: dict
    rows: list


def _ajax_headers(csrf: str | None = None) -> dict:
    headers = {**_HEADERS, "Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}
    if csrf:
        headers["X-CSRF-TOKEN"] = csrf
    return headers


def fetch_market(session: requests.Session, page_url: str, filters: dict) -> MarketRows:
    """Loads the market page (for its csrf/urls config) then every page of
    `<page>/api/rows` matching `filters` (already in Laravel query form)."""
    r = session.get(page_url, headers=_HEADERS, timeout=20)
    r.raise_for_status()
    config = _extract_market_config(r.text)

    rows = []
    page = 0
    while True:
        page += 1
        params = {**filters, "limit": str(PAGE_SIZE), "page": str(page)}
        resp = session.get(config["urls"]["rows"], params=params, headers=_ajax_headers(), timeout=20)
        resp.raise_for_status()
        body = resp.json()
        rows.extend(body.get("rows") or [])
        if page >= (body.get("last_page") or 1):
            return MarketRows(config, rows)


def _row_key(market: str, row: dict):
    return market, row.get("market_secondary_id") or row.get("loan_id")


def _range_filters(out: dict, name: str, low, high) -> None:
    if low is not None:
        out[f"{name}[from]"] = f"{low:g}"
    if high is not None:
        out[f"{name}[to]"] = f"{high:g}"


@dataclass
class Line:
    """One planned purchase (principal `amount`, paid `cost`)."""
    row: dict
    loan_name: str
    amount: float
    cost: float
    market: str
    yield_rate: float | None = None


def real_yield(row: dict) -> float | None:
    """Yearly yield in % of a listing, secondary premium included (None when it
    can't be computed). The gross interest per EUR over the rate gives the years
    left, over which the premium or discount is spread."""
    rate = _number(row.get("interest_rate"))
    premium = (row.get("premium") or 0.0) / 100.0
    if not premium:
        return rate
    interest = (row.get("preview") or {}).get("interest_wht_per_eur")  # before withholding tax
    if rate is None or not interest:
        return None
    return rate * (interest - premium) / (interest * (1 + premium))


def plan_purchases(secondary_rows: list, primary_rows: list, tracker, budget: float) -> list:
    """Plans both markets together with the shared rules (priority, caps, then
    best real yield, then shortest remaining term). Secondary candidates are
    expressed in EUR paid (principal x price), since that is what the budget
    pays. A secondary listing under SECONDARY_MIN_LEFT (or `full_exit_only`) is
    bought in full only; otherwise the purchase must be >= SECONDARY_MIN_LEFT
    and may not leave less than SECONDARY_MIN_LEFT behind."""
    config = tracker.config
    candidates, found = [], {}

    def add(market: str, row: dict, loan, available: float, months: float | None, **rules) -> None:
        key = _row_key(market, row)
        if key in found:  # pages can overlap when listings change while being read
            return
        found[key] = (row, loan.name)
        candidates.append(Candidate(
            key, loan.name, available, _number(row.get("interest_rate")),
            months * DAYS_PER_MONTH if months is not None else None, **rules,
        ))

    for row in secondary_rows:
        loan = config.find_loan((row.get("originator") or {}).get("name"))
        if loan is None:
            continue
        months = _number(row.get("remaining_term"))
        if loan.secondary_rejection_reason(_number(row.get("interest_rate")), row.get("premium"), months) is not None:
            continue
        yield_rate = real_yield(row)
        if yield_rate is None or yield_rate <= 0:
            continue
        factor = 1 + (row.get("premium") or 0.0) / 100.0
        principal = float(row["max_principal"])
        price = round(principal * factor + 1e-9, 2)
        # The platform rejects any purchase below MIN_INVESTMENT_AMOUNT, even a full exit of a tiny residual.
        floor_principal = max(float(row.get("min_principal") or 0), MIN_INVESTMENT_AMOUNT)
        if row.get("full_exit_only") or principal < SECONDARY_MIN_LEFT:
            if principal < floor_principal:
                continue
            min_cost, min_left = price, 0.0
        else:
            min_cost = _ceil2(max(floor_principal, SECONDARY_MIN_LEFT) * factor)
            min_left = _ceil2(SECONDARY_MIN_LEFT * factor)
        add("secondary", row, loan, price, months,
            yield_rate=yield_rate, prefiltered=True, min_amount=min_cost, min_remaining=min_left)

    for row in primary_rows:
        loan = config.find_loan((row.get("originator") or {}).get("name"))
        if loan is None:
            continue
        months = _number(row.get("remaining_term") or row.get("term"))
        if loan.term_rejection_reason(months) is not None:
            continue
        add("primary", row, loan, float(row["max_principal"]), months,
            # Bought at par: the rate is the yield, compared with the secondary market's.
            yield_rate=real_yield(row) if config.secondary_names() else None,
            min_amount=float(row.get("min_principal") or 0))

    plan = []
    for key, paid in plan_allocations(candidates, tracker, budget, MIN_INVESTMENT_AMOUNT).items():
        market = key[0]
        row, loan_name = found[key]
        amount = cost = paid
        if market == "secondary":
            factor = 1 + (row.get("premium") or 0.0) / 100.0
            principal = float(row["max_principal"])
            full = paid + 0.005 >= round(principal * factor + 1e-9, 2)
            amount = principal if full else _floor2(paid / factor)
            cost = round(amount * factor + 1e-9, 2)
        plan.append(Line(row, loan_name, amount, cost, market, real_yield(row)))
    return plan


def _add_to_cart(session: requests.Session, csrf: str, urls: dict, line: Line) -> tuple:
    """Returns `(ok, body, failure_reason)`."""
    if line.market == "secondary":
        row = line.row
        payload = {
            "market": "secondary_market", "type": "buy", "loan_id": row["loan_id"],
            "originator_id": row["originator"]["id"], "investment_id": row["investment_id"],
            "market_secondary_id": row["market_secondary_id"], "premium": row["premium"], "amount": line.amount,
        }
    else:
        payload = {"market": "primary_market", "type": "buy", "loan_id": line.row["loan_id"], "amount": line.amount}
    r = session.post(urls["add"], json=payload, headers=_ajax_headers(csrf), timeout=20)
    try:
        body = r.json()
    except ValueError:
        body = None
    ok = r.ok and isinstance(body, dict) and body.get("success") is not False
    _log_diagnostics("add_to_cart", market=line.market, payload=payload, status=r.status_code, ok=ok,
                     response=_redact(r.text[:5000]))
    reason = None if ok else f"ajout au panier refusé (HTTP {r.status_code}) : {' '.join(_redact(r.text[:300]).split())}"
    return ok, body, reason


def _capture_review_page(session: requests.Session, review_url: str, market: str) -> str:
    """Fetches the confirm page and logs what the buy step needs."""
    r = session.get(review_url, headers=_HEADERS, timeout=20)
    html = r.text
    form = re.search(r"<form[^>]*pmForm[^>]*>.*?</form>", html, re.S)
    confirm = re.search(r"investConfirm\(.{0,3000}", html, re.S)
    _log_diagnostics(
        "review_page", market=market, status=r.status_code, final_url=r.url, length=len(html),
        confirm_config=_redact(confirm.group(0)) if confirm else None,
        pm_form=_redact(form.group(0)[:4000]) if form else None,
        html_head=None if (confirm or form) else _redact(html[:3000]),
    )
    return html


def _confirm(session: requests.Session, review_html: str, market: str, csrf: str) -> bool:
    if market == "secondary":
        match = re.search(r"investConfirm\(JSON\.parse\('(.*?)'\)\)", review_html, re.S)
        config = None
        if match:
            config = json.loads(json.loads('"' + match.group(1).replace("\\'", "'") + '"'))
        buy_url = ((config or {}).get("urls") or {}).get("buySm")
        if not buy_url:
            raise RuntimeError("buySm url not found in the review page (see 'review_page' diagnostics).")
        token = (config or {}).get("csrf") or csrf
        for risk in (False, True):
            r = session.post(buy_url, json={"risk_confirmed": risk}, headers=_ajax_headers(token), timeout=30)
            try:
                body = r.json()
            except ValueError:
                body = {}
            _log_diagnostics("confirm_secondary", risk_confirmed=risk, status=r.status_code, response=_redact(r.text[:5000]))
            if body.get("status") in ("ok", "redirect"):
                if body.get("redirect"):
                    try:
                        done = session.get(body["redirect"], headers=_HEADERS, timeout=20)
                        _log_diagnostics("confirm_done_page", status=done.status_code, final_url=done.url,
                                         html=_redact(done.text[:3000]))
                    except requests.RequestException:
                        log.exception("Could not fetch the post-purchase page.")
                return True
            if body.get("status") != "risk":
                return False
        return False

    form = re.search(r"<form[^>]*pmForm[^>]*>.*?</form>", review_html, re.S)
    if not form:
        raise RuntimeError("pmForm not found in the primary review page (see 'review_page' diagnostics).")
    block = form.group(0)
    action = re.search(r'action="([^"]+)"', block)
    data = {}
    for tag in re.findall(r"<input[^>]*>", block):
        name = re.search(r'name="([^"]+)"', tag)
        if name:
            value = re.search(r'value="([^"]*)"', tag)
            data[name.group(1)] = value.group(1) if value else ""
    r = session.post(action.group(1) if action else PRIMARY_PAGE_URL, data=data, headers=_HEADERS, timeout=30,
                     allow_redirects=True)
    _log_diagnostics("confirm_primary", status=r.status_code, final_url=r.url, fields=sorted(data), response=_redact(r.text[:3000]))
    return r.ok and "/login" not in r.url


def _find_key(node, key):
    """Last value stored under `key` anywhere in a JSON structure."""
    found = None
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key:
                found = v
            sub = _find_key(v, key)
            found = sub if sub is not None else found
    elif isinstance(node, list):
        for item in node:
            sub = _find_key(item, key)
            found = sub if sub is not None else found
    return found


def _remove_from_cart(session: requests.Session, csrf: str, urls: dict, cart_loan_id) -> None:
    if not cart_loan_id:
        log.warning("Cart line id unknown, remove it manually from the Afranga cart.")
        return
    resp = session.post(urls["destroyLine"].replace("__ID__", str(cart_loan_id)), json={},
                        headers=_ajax_headers(csrf), timeout=20)
    _log_diagnostics("cart_cleanup", status=resp.status_code, response=_redact(resp.text[:1000]))


def execute_market(session: requests.Session, market: MarketRows, lines: list, tracker, stats: dict) -> list:
    """dry: nothing. probe: first line only, added then removed, never bought.
    live: add every line, then confirm the whole cart once. Returns the lines the
    platform refused at the add-to-cart step (loan taken / amount changed)."""
    if not lines or MODE == "dry":
        return []
    csrf, urls = market.config["csrf"], market.config["urls"]
    # A confirm buys the WHOLE cart: lines left by a crashed run / manual use must never be bought blindly.
    order = market.config.get("order") or {}
    stale_ids = [_find_key(line, "cart_loan_id") for line in order.get("lines") or []]
    if order.get("count") and (len(stale_ids) < order["count"] or not all(stale_ids)):
        raise RuntimeError("The Afranga cart is not empty and its lines can't be identified - empty it manually.")
    for cart_loan_id in stale_ids:
        log.warning("Removing stale cart line %s before planning purchases.", cart_loan_id)
        _remove_from_cart(session, csrf, urls, cart_loan_id)
    to_add = lines[:1] if MODE == "probe" else lines
    added = []
    review_url = market.config.get("order", {}).get("review_url")
    refused = []
    for line in to_add:
        stats["attempts"] += 1
        ok, body, reason = _add_to_cart(session, csrf, urls, line)
        if ok:
            added.append((line, _find_key((body or {}).get("line", body), "cart_loan_id")))
            review_url = _find_key(body, "review_url") or review_url
        else:
            refused.append(line)
            stats["failures"] += 1
            stats["failed_attempts"].append({"label": f"[{line.market}] {line.loan_name}", "amount": line.amount, "reason": reason})
    if not added:
        return refused

    try:
        review_html = _capture_review_page(session, review_url, lines[0].market)
        if MODE == "live":
            confirmed = _confirm(session, review_html, lines[0].market, csrf)
    except Exception:
        for _line, cart_loan_id in added:
            _remove_from_cart(session, csrf, urls, cart_loan_id)
        raise

    if MODE == "probe":
        stats["probed"] = True
        for _line, cart_loan_id in added:
            _remove_from_cart(session, csrf, urls, cart_loan_id)
        return refused

    if confirmed:
        for line, _id in added:
            stats["successes"] += 1
            stats["total_invested"] += line.cost
            stats["balance_after"] -= line.cost
            tracker.add(line.loan_name, line.amount)
            months = _number(line.row.get("remaining_term") or line.row.get("term"))
            stats["invested"].append(
                {"market": line.market, "loan": line.loan_name, "amount": line.amount, "cost": line.cost,
                 "rate": _number(line.row.get("interest_rate")), "premium": line.row.get("premium"),
                 "term_days": round(months * 30.4375) if months else None}
            )
            secondary = line.market == "secondary"
            invest_history.record(
                line.loan_name, line.cost, _number(line.row.get("interest_rate")),
                months * DAYS_PER_MONTH if months else None, market="secondaire" if secondary else "primaire",
                premium=line.row.get("premium") if secondary else None, principal=line.amount,
                ref=line.row.get("loan_id"),
            )
    else:
        stats["failures"] += len(added)
        for line, cart_loan_id in added:
            # The other market is confirmed next: these lines must not stay in the cart.
            _remove_from_cart(session, csrf, urls, cart_loan_id)
            stats["failed_attempts"].append({
                "label": f"[{line.market}] {line.loan_name}", "amount": line.amount,
                "reason": "confirmation du panier refusée (voir diagnostics 'confirm_*')",
            })
    return refused


def run_markets(session, tracker, config, stats: dict, budget: float, build, on_listing, excluded: set | None = None) -> bool:
    """Plans both markets together (`build(budget, excluded)` -> ({market:
    MarketRows}, lines)) and buys, one cart per market in the order of the dict.
    Lines refused when added to the cart (loan taken, amount changed) leave part
    of the budget unplaced: fresh listings are then read without them and the
    rest planned, up to MAX_PASSES. `excluded` keeps the refused lines from one
    call to the next. False when a confirmation was refused: trying again would
    only fail again."""
    excluded = set() if excluded is None else excluded
    for pass_number in range(1, MAX_PASSES + 1):
        markets, lines = build(budget, excluded)
        if pass_number == 1:
            on_listing(markets)
        stats["plan"] += [_line_summary(line) for line in lines]
        failures_before = stats["failures"]
        refused = []
        for name, market in markets.items():
            refused += execute_market(session, market, [line for line in lines if line.market == name], tracker, stats)
        budget = config.investable_balance(stats["balance_after"]) if MODE == "live" else budget - sum(line.cost for line in lines)
        excluded |= {_row_key(line.market, line.row) for line in refused}
        # A refused confirmation (not only refused lines) is not retried.
        confirm_refused = stats["failures"] - failures_before > len(refused)
        if MODE != "live" or not refused or pass_number == MAX_PASSES or confirm_refused or budget < MIN_INVESTMENT_AMOUNT:
            return not confirm_refused
        log.info("Part of the plan could not be placed - planning the remaining %.2f EUR (pass %d/%d).", budget, pass_number + 1, MAX_PASSES)


def run() -> None:
    # Before the startup wait: schedule check against the sheet + stop if no market is active.
    disabled, wait_range = begin_run("Afranga", AFRANGA_CRON_JOB_ID, CRON_SCHEDULE_STATE_FILE)
    if disabled:
        return

    run_started_at = datetime.now(timezone.utc)
    apply_startup_jitter(CRON_SCHEDULE_STATE_FILE, wait_range)
    stats = {
        "mode": MODE, "attempts": 0, "successes": 0, "failures": 0, "total_invested": 0.0,
        "invested": [], "plan": [], "probed": False, "failed_attempts": [],
    }
    error = None
    config = None
    try:
        session = requests.Session()
        balance, _extra = get_or_refresh_session(
            session, SESSION_STATE_FILE,
            fetch_fn=lambda extra: fetch_uninvested_balance(session),
            login_fn=lambda: (login(session), {}),
            platform_name="Afranga",
        )
        # login() returns None, so the balance is fetched by fetch_fn on the fresh session.
        stats["balance_before"] = stats["balance_after"] = balance
        log.info("Afranga mode=%s, uninvested balance: %.2f EUR", MODE, balance)
        # Read before any early return, so the schedule always follows the
        # balance; a read failure only matters once the balance is sufficient.
        config_error = None
        try:
            config = get_platform_config("Afranga")
        except Exception as exc:
            config_error = exc
            log.exception("Could not read the Afranga configuration from the 'config robots' sheet.")
        investable = config.investable_balance(balance) if config else balance
        sufficient = investable >= MIN_INVESTMENT_AMOUNT
        if config:
            ensure_schedule_interval(
                config.schedule_minutes(sufficient),
                cron_job_id=AFRANGA_CRON_JOB_ID, state_file=CRON_SCHEDULE_STATE_FILE, sufficient=sufficient,
            )
        if not sufficient:
            log.info(
                "Investable balance %.2f EUR (balance %.2f EUR minus %.2f EUR kept uninvested) is below the minimum investment amount - nothing to do.",
                investable, balance, config.keep_uninvested if config else 0.0,
            )
            return

        if config is None:
            raise config_error
        if not config.active_names() and not config.secondary_names():
            log.info("No Afranga loan is active (primary or secondary) in the config sheet.")
            return
        try:
            geo_snapshot = get_geo_platform_snapshot("Afranga", "Bienprêter")
        except Exception:
            log.exception("Geographic snapshot unavailable - caps computed from the balance only.")
            geo_snapshot = None
        tracker = build_tracker(config, balance, geo_snapshot)
        try:
            tracker.sync_live_invested((inv["originator"], inv["outstanding"]) for inv in fetch_investments(session))
        except Exception:
            log.exception("Could not read the live investments - caps use the (possibly stale) geographic sheet this run.")

        # Companies searched by their sheet name: mail (once) when none of the
        # fetched listings has a loan of a company flagged in the sheet.
        state = load_state(STATE_FILE, {"missing_loans": {}})
        all_names = sorted(set(config.active_names()) | set(config.secondary_names()))

        searches = []
        if config.secondary_names():
            filters = {}
            _range_filters(filters, "interest_rate_percent", config.lowest_min_rate(secondary=True), None)
            _range_filters(filters, "discount", *config.secondary_bounds("min_premium", "max_premium"))
            _range_filters(filters, "remaining_term", *config.secondary_bounds("min_months", "max_months"))
            searches.append(("secondary", SECONDARY_PAGE_URL, filters))
        open_primary = tracker.investable_names(MIN_INVESTMENT_AMOUNT)
        if open_primary:
            filters = {}
            _range_filters(filters, "interest_rate_percent", config.lowest_min_rate(names=set(open_primary)), None)
            searches.append(("primary", PRIMARY_PAGE_URL, filters))

        def check_originators(markets: dict) -> None:
            seen, expected = set(), set()
            for name, market in markets.items():
                expected |= set(config.secondary_names() if name == "secondary" else open_primary)
                for row in market.rows:
                    loan = config.find_loan((row.get("originator") or {}).get("name"))
                    if loan is not None:
                        seen.add(loan.name)
            if not expected:
                return
            report_missing_loans(
                "Afranga", {name: name in seen for name in sorted(expected)},
                state.setdefault("missing_loans", {}), all_names=all_names, grace_seconds=TRANSIENT_GRACE_SECONDS,
            )
            save_state(STATE_FILE, state)

        def build(pass_budget: float, excluded: set) -> tuple:
            markets, rows = {}, {"secondary": [], "primary": []}
            for name, page_url, filters in searches:
                if name not in reading:
                    continue
                markets[name] = fetch_market(session, page_url, filters)
                rows[name] = [row for row in markets[name].rows if _row_key(name, row) not in excluded]
            lines = plan_purchases(rows["secondary"], rows["primary"], tracker, pass_budget)
            for name, market in markets.items():
                log.info(
                    "%s: %d listing(s) fetched, %d planned.",
                    name.capitalize(), len(market.rows), sum(line.market == name for line in lines),
                )
            for line in lines:
                log.info(
                    "Planned: %s %s %.2f EUR, yield %s%%.", line.market, line.loan_name, line.cost,
                    "?" if line.yield_rate is None else f"{line.yield_rate:.2f}",
                )
            return markets, lines

        excluded: set = set()
        for loop_pass, reading in market_passes(config):
            keep_going = run_markets(
                session, tracker, config, stats, investable, build,
                check_originators if loop_pass == 1 else lambda _markets: None, excluded,
            )
            invest_history.flush("Afranga")
            investable = config.investable_balance(stats["balance_after"])
            if MODE != "live" or not keep_going or investable < MIN_INVESTMENT_AMOUNT:
                break
    except Exception as exc:
        error = str(exc)
        _log_diagnostics("run_error", error=error, traceback=traceback.format_exc())
        log.exception("Afranga invest bot failed.")
    finally:
        invest_history.flush("Afranga")
        _log_diagnostics("run_summary", stats=stats, error=error)
        had_problem = bool(error or stats["failures"])
        # Successful runs attach only the cart/confirmation exchanges; failures
        # retain the full run diagnostics for troubleshooting.
        if error or (MODE == "live" and stats["attempts"]):
            diagnostic_tags = None if had_problem else {
                "add_to_cart", "confirm_primary", "confirm_secondary",
            }
            send_afranga_invest_summary_email(
                stats, error=error,
                diagnostics_text=_collect_run_diagnostics(run_started_at, tags=diagnostic_tags),
                robot_config=config,
            )
    if error:
        sys.exit(1)


def _line_summary(line: Line) -> dict:
    row = line.row
    return {
        "market": line.market, "loan": line.loan_name, "amount": line.amount, "cost": line.cost,
        "rate": _number(row.get("interest_rate")), "premium": row.get("premium"),
        "remaining_months": _number(row.get("remaining_term") or row.get("term")),
        "yield": None if line.yield_rate is None else round(line.yield_rate, 2),
    }


if __name__ == "__main__":
    run()
