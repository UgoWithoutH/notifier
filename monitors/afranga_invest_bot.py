"""Afranga auto-invest bot (primary + secondary market), pure HTTP.

Configuration comes entirely from the "config robots" Google Sheet (see
shared/robot_config.py): "Actif" drives the primary market, "Actif marché
secondaire" (+ rate / remaining months / discount-premium bounds) the
secondary market. "Répartition équivalente" only applies to the primary
market. Caps (per country / per loan, in % of balance + invested) apply to both.

Order of a run: secondary market first (priority loan first, then most discounted
listing, then shortest remaining term), then whatever budget is left on the primary market.

Endpoints (found 2026-10-07 by reading the pages' own JS, all JSON):
    GET  /profile/invest-sm/api/rows   secondary listings, Laravel-style filters
         interest_rate_percent[from|to], discount[from|to] (signed %, negative =
         discount), remaining_term[from|to] (months), originator_id[], limit, page,
         order[market_secondary][premium]=asc|desc (server-side sort, verified 2026-11-20)
    GET  /profile/invest/api/rows      primary listings (interest_rate_percent, term)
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
from math import floor, inf
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()

from diversification.afranga_diversification import _HEADERS, fetch_investments, fetch_uninvested_balance, login
from shared.cron_schedule import apply_startup_jitter, ensure_schedule_interval
from shared.google_sheet import get_geo_platform_snapshot
from shared.missing_loans import TRANSIENT_GRACE_SECONDS, report_missing_loans
from shared.notifier import send_afranga_invest_summary_email
from shared.robot_config import (
    DAYS_PER_MONTH, Candidate, begin_run, build_tracker, get_platform_config, plan_allocations,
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
# Server-side sort (verified 2026-11-20): the same key plan_secondary() uses, so reading can stop early.
SECONDARY_ORDER = {"order[market_secondary][premium]": "asc"}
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
    complete: bool = True


def _ajax_headers(csrf: str | None = None) -> dict:
    headers = {**_HEADERS, "Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}
    if csrf:
        headers["X-CSRF-TOKEN"] = csrf
    return headers


def fetch_market(session: requests.Session, page_url: str, filters: dict, enough=None) -> MarketRows:
    """Loads the market page (for its csrf/urls config) then the pages of
    `<page>/api/rows` matching `filters` (already in Laravel query form), until
    the last one or until `enough(rows_so_far)` is true (`complete` is then False)."""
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
        if enough is not None and enough(rows):
            return MarketRows(config, rows, complete=False)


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


def plan_secondary(rows: list, tracker, budget: float) -> list:
    """Highest priority loan first, then most discounted (most negative
    premium), then shortest remaining term. A listing under SECONDARY_MIN_LEFT
    (or `full_exit_only`) is bought in full only; otherwise the purchase must
    be >= SECONDARY_MIN_LEFT and may not leave less than SECONDARY_MIN_LEFT
    behind."""
    config = tracker.config
    candidates = []
    for row in rows:
        loan = config.find_loan((row.get("originator") or {}).get("name"))
        if loan is None:
            continue
        rate = _number(row.get("interest_rate"))
        months = _number(row.get("remaining_term"))
        if loan.secondary_rejection_reason(rate, row.get("premium"), months) is not None:
            continue
        candidates.append((row, loan, row.get("premium") or 0.0, months if months is not None else inf))
    candidates.sort(key=lambda item: (item[1].priority_rank, item[2], item[3]))

    plan, remaining = [], budget
    spent_loan: dict = {}
    spent_country: dict = {}
    for row, loan, premium, _months in candidates:
        factor = 1 + premium / 100.0
        max_principal = float(row["max_principal"])
        min_principal = float(row["min_principal"])
        country = tracker.country_of(loan.name)
        ceiling = min(
            max_principal,
            loan.max_amount if loan.max_amount else inf,
            tracker.loan_room(loan.name, spent_loan.get(loan.name, 0.0)),
            tracker.country_room(country, spent_country.get(country, 0.0)),
            remaining / factor,
        )
        amount = _floor2(ceiling)
        # The platform rejects any purchase below MIN_INVESTMENT_AMOUNT, even a full exit of a tiny residual.
        min_amount = max(min_principal, loan.min_amount or 0.0, MIN_INVESTMENT_AMOUNT)
        if row.get("full_exit_only") or max_principal < SECONDARY_MIN_LEFT:
            if amount + 0.005 < max_principal:
                continue
            amount = max_principal
        else:
            left = max_principal - amount
            if 0 < left < SECONDARY_MIN_LEFT:
                full_cost_ok = _floor2(min(ceiling, max_principal)) + 0.005 >= max_principal
                amount = max_principal if full_cost_ok else _floor2(max_principal - SECONDARY_MIN_LEFT)
            min_amount = max(min_amount, SECONDARY_MIN_LEFT)
        if amount < min_amount or amount <= 0:
            continue
        cost = round(amount * factor + 1e-9, 2)
        if cost > remaining + 1e-9:
            continue
        plan.append(Line(row, loan.name, amount, cost, "secondary"))
        remaining -= cost
        spent_loan[loan.name] = spent_loan.get(loan.name, 0.0) + amount
        if country:
            spent_country[country] = spent_country.get(country, 0.0) + amount
    return plan


def plan_primary(rows: list, tracker, budget: float) -> list:
    candidates, by_id = [], {}
    for row in rows:
        loan = tracker.config.find_loan((row.get("originator") or {}).get("name"))
        if loan is None:
            continue
        months = _number(row.get("remaining_term") or row.get("term"))
        if loan.term_rejection_reason(months) is not None:
            continue
        candidates.append(Candidate(
            row["loan_id"], loan.name, float(row["max_principal"]), _number(row.get("interest_rate")),
            months * DAYS_PER_MONTH if months is not None else None,
        ))
        by_id[row["loan_id"]] = row
    allocations = plan_allocations(candidates, tracker, budget, MIN_INVESTMENT_AMOUNT)
    plan = []
    for loan_id, amount in allocations.items():
        row = by_id[loan_id]
        if amount < float(row.get("min_principal") or 0):
            continue
        plan.append(Line(row, (tracker.config.find_loan(row["originator"]["name"])).name, amount, amount, "primary"))
    return plan


def _secondary_enough(tracker, budget: float, excluded: set):
    """Stop condition of the secondary listing: the budget is fully placed and
    every listing tied with the worst premium of the plan has been read."""
    def enough(rows: list) -> bool:
        # With several priority levels, a priority loan may sit at any premium: read everything.
        if len({loan.priority_rank for loan in tracker.config.loans.values() if loan.secondary_active}) > 1:
            return False
        premiums = [row.get("premium") or 0.0 for row in rows]
        if premiums != sorted(premiums):
            return False  # server order not honoured: read everything
        lines = plan_secondary([row for row in rows if _row_key("secondary", row) not in excluded], tracker, budget)
        if not lines or budget - sum(line.cost for line in lines) >= MIN_INVESTMENT_AMOUNT:
            return False
        return premiums[-1] > max(line.row.get("premium") or 0.0 for line in lines)
    return enough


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
    else:
        stats["failures"] += len(added)
        for line, _id in added:
            stats["failed_attempts"].append({
                "label": f"[{line.market}] {line.loan_name}", "amount": line.amount,
                "reason": "confirmation du panier refusée (voir diagnostics 'confirm_*')",
            })
    return refused


def run_market(session, tracker, config, stats: dict, budget: float, build, on_listing) -> float:
    """Plans and buys on one market (`build(budget, excluded)` -> (market, lines)).
    Lines refused when added to the cart (loan taken, amount changed) leave part
    of the budget unplaced: a fresh listing is then read without them and the
    rest planned, up to MAX_PASSES. Returns the budget left."""
    excluded: set = set()
    for pass_number in range(1, MAX_PASSES + 1):
        market, lines = build(budget, excluded)
        if pass_number == 1:
            on_listing(market)
        stats["plan"] += [_line_summary(line) for line in lines]
        failures_before = stats["failures"]
        refused = execute_market(session, market, lines, tracker, stats)
        budget = config.investable_balance(stats["balance_after"]) if MODE == "live" else budget - sum(line.cost for line in lines)
        excluded |= {_row_key(line.market, line.row) for line in refused}
        # A refused confirmation (not only refused lines) is not retried.
        if MODE != "live" or not refused or pass_number == MAX_PASSES or stats["failures"] - failures_before > len(refused) or budget < MIN_INVESTMENT_AMOUNT:
            break
        log.info("Part of the plan could not be placed - planning the remaining %.2f EUR (pass %d/%d).", budget, pass_number + 1, MAX_PASSES)
    return budget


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
        seen_names, checked_names = set(), set()
        all_names = sorted(set(config.active_names()) | set(config.secondary_names()))

        def check_originators(expected: list, market: MarketRows) -> None:
            for row in market.rows:
                loan = config.find_loan((row.get("originator") or {}).get("name"))
                if loan is not None:
                    seen_names.add(loan.name)
            # A partly read listing only settles the originators seen in it.
            checked_names.update(expected if market.complete else [name for name in expected if name in seen_names])
            if not checked_names:
                return
            report_missing_loans(
                "Afranga", {name: name in seen_names for name in checked_names},
                state.setdefault("missing_loans", {}), all_names=all_names, grace_seconds=TRANSIENT_GRACE_SECONDS,
            )
            save_state(STATE_FILE, state)

        budget = investable
        if config.secondary_names():
            filters = dict(SECONDARY_ORDER)
            _range_filters(filters, "interest_rate_percent", config.lowest_min_rate(secondary=True), None)
            _range_filters(filters, "discount", *config.secondary_bounds("min_premium", "max_premium"))
            _range_filters(filters, "remaining_term", *config.secondary_bounds("min_months", "max_months"))

            def build_secondary(pass_budget: float, excluded: set) -> tuple:
                market = fetch_market(session, SECONDARY_PAGE_URL, filters, _secondary_enough(tracker, pass_budget, excluded))
                rows = [row for row in market.rows if _row_key("secondary", row) not in excluded]
                lines = plan_secondary(rows, tracker, pass_budget)
                log.info(
                    "Secondary: %d listing(s) fetched%s, %d planned.",
                    len(market.rows), "" if market.complete else " (enough read)", len(lines),
                )
                return market, lines

            budget = run_market(
                session, tracker, config, stats, budget, build_secondary,
                lambda market: check_originators(config.secondary_names(), market),
            )

        open_primary = tracker.investable_names(MIN_INVESTMENT_AMOUNT)
        if open_primary and budget >= MIN_INVESTMENT_AMOUNT:
            filters = {}
            _range_filters(filters, "interest_rate_percent", config.lowest_min_rate(names=set(open_primary)), None)

            def build_primary(pass_budget: float, excluded: set) -> tuple:
                market = fetch_market(session, PRIMARY_PAGE_URL, filters)
                rows = [row for row in market.rows if _row_key("primary", row) not in excluded]
                lines = plan_primary(rows, tracker, pass_budget)
                log.info("Primary: %d listing(s) fetched, %d planned.", len(market.rows), len(lines))
                return market, lines

            run_market(
                session, tracker, config, stats, budget, build_primary,
                lambda market: check_originators(open_primary, market),
            )
    except Exception as exc:
        error = str(exc)
        _log_diagnostics("run_error", error=error, traceback=traceback.format_exc())
        log.exception("Afranga invest bot failed.")
    finally:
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
    }


if __name__ == "__main__":
    run()
