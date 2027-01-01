"""PeerBerry invest bot, driven by the "config robots" sheet (shared/robot_config.py) like the other bots: one run
per cron-job.org trigger, which keeps reading the market while "Durée de boucle" lasts.

API used (plain HTTP, login in monitors/peerberry_monitor.py):
  - GET /v2/investor/profile -> `publicId`, needed by the listing.
  - GET /v1/{publicId}/loans -> the loans on sale, fewer than 100 a page.
  - GET /v1/investor/overview -> `availableMoney`; /overview/originators -> amount invested per loan originator.
  - GET /v1/globals -> every loan originator of the site.
  - POST /v1/loans/{loanId} {"amount": "<string>"} -> purchase (shape captured from the site, 2026-07-22).
The access token lasts 1 h: one new login on HTTP 401.

Full request/response of every purchase and error goes to DIAGNOSTICS_FILE only (the repository is public), and the
entries of the run are attached to the recap email.

Required env vars: PEERBERRY_EMAIL, PEERBERRY_PASSWORD, GOOGLE_SHEET_ID, GOOGLE_CREDENTIALS, SMTP_*, EMAIL_TO.
Optional: PEERBERRY_TOTP_SECRET, CRON_JOB_API_KEY, PEERBERRY_CRON_JOB_ID, MIN_INVESTMENT_AMOUNT (10),
PEERBERRY_BOT_MODE ("dry" = plan only).
"""

import json
import logging
import os
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()

from monitors.peerberry_monitor import API_BASE, _HEADERS, _login_for_cache, login
from shared.cron_schedule import apply_startup_jitter, ensure_schedule_interval
from shared.google_sheet import get_geo_platform_snapshot
from shared.invest_history import invest_history
from shared.login_guard import exit_if_login_failed
from shared.missing_loans import report_missing_loans
from shared.notifier import send_peerberry_invest_summary_email
from shared.robot_config import (
    Candidate, begin_run, build_tracker, get_platform_config, loop_passes, match_name, months_from_days,
    plan_allocations,
)
from shared.session_cache import get_or_refresh_session, save_session_state
from shared.state import load_state, save_state

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("peerberry_invest_bot")

PEERBERRY_CRON_JOB_ID = os.environ.get("PEERBERRY_CRON_JOB_ID")
DRY_RUN = os.environ.get("PEERBERRY_BOT_MODE", "live").strip().lower() == "dry"
MIN_INVESTMENT_AMOUNT = float(os.environ.get("MIN_INVESTMENT_AMOUNT", "10"))

FOLDER = Path(__file__).parent
SESSION_STATE_FILE = FOLDER / "peerberry_invest_session_state.json"  # shared with the market probe
CRON_SCHEDULE_STATE_FILE = FOLDER / "peerberry_cron_schedule_state.json"
STATE_FILE = FOLDER / "peerberry_invest_state.json"
DIAGNOSTICS_FILE = FOLDER / "peerberry_invest_bot_diagnostics.log"

LOANS_PAGE_SIZE = 40
REQUEST_TIMEOUT_SECONDS = 10
# A refused purchase (loan taken by someone else, amount changed) is tried again after a short wait, not for ever.
FAILED_LOAN_COOLDOWN_SECONDS = 3
MAX_LOAN_FAILURES = 3
# While looping: how often repayments and investments made elsewhere (auto-invest, by hand) are read again.
REFRESH_SECONDS = 60
MAX_CONSECUTIVE_ERRORS = 5
MAX_DIAGNOSTICS_EMAIL_CHARS = 2_000_000


def _log_diagnostics(tag: str, **fields) -> None:
    entry = {"timestamp": datetime.now(timezone.utc).isoformat(), "tag": tag, **fields}
    try:
        with DIAGNOSTICS_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, default=str, ensure_ascii=False) + "\n")
    except OSError:
        log.exception("Could not write to %s", DIAGNOSTICS_FILE)


def _collect_run_diagnostics(since: datetime) -> str | None:
    """Entries of DIAGNOSTICS_FILE written since `since` (the file keeps the past runs too)."""
    lines = []
    try:
        with DIAGNOSTICS_FILE.open(encoding="utf-8") as f:
            for line in f:
                try:
                    if datetime.fromisoformat(json.loads(line)["timestamp"]) >= since:
                        lines.append(line.rstrip("\n"))
                except (ValueError, KeyError):
                    continue
    except OSError:
        return None
    text = "\n".join(lines)
    return text[-MAX_DIAGNOSTICS_EMAIL_CHARS:] or None


def _request(session: requests.Session, method: str, path: str, **kwargs) -> requests.Response:
    kwargs = {"headers": _HEADERS, "timeout": REQUEST_TIMEOUT_SECONDS, **kwargs}
    r = session.request(method, f"{API_BASE}{path}", **kwargs)
    if r.status_code == 401:
        log.info("Access token expired, logging in again.")
        login(session)
        save_session_state(session, SESSION_STATE_FILE)
        r = session.request(method, f"{API_BASE}{path}", **kwargs)
    return r


def _get_json(session: requests.Session, path: str, params: dict | None = None):
    r = _request(session, "GET", path, params=params)
    r.raise_for_status()
    return r.json()


def _number(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def fetch_public_id(session: requests.Session) -> str:
    return _get_json(session, "/v2/investor/profile")["publicId"]


def fetch_balance(session: requests.Session) -> float:
    return float(_get_json(session, "/v1/investor/overview")["availableMoney"])


def fetch_invested(session: requests.Session) -> list:
    """[(loan originator, amount invested)] of the account."""
    return [
        (entry["originator"], _number(entry.get("amount")) or 0.0)
        for entry in _get_json(session, "/v1/investor/overview/originators") or [] if entry.get("originator")
    ]


def fetch_loans(session: requests.Session, public_id: str, min_rate: float | None = None) -> list:
    """Every loan on sale, last of the site's listing first: people click from the top of their screen, the loans
    further down are less contested."""
    params = {"sort": "-loanId", "pageSize": LOANS_PAGE_SIZE}
    if min_rate is not None:
        params["minInterestRate"] = min_rate
    loans, offset = {}, 0
    while True:
        data = _get_json(session, f"/v1/{public_id}/loans", {**params, "offset": offset})
        page = data.get("data") or []
        loans.update((loan["loanId"], loan) for loan in page)
        offset += len(page)
        if not page or offset >= (data.get("total") or 0):
            return list(loans.values())[::-1]


def _candidates(config, loans: list, failed: dict) -> tuple:
    """(candidates of the active loan originators, {loanId: (name in the sheet, loan)}). `failed`: {loanId:
    (number of refused purchases, time of the last one)}."""
    candidates, lookup = [], {}
    now = time.monotonic()
    for loan in loans:
        loan_id = loan["loanId"]
        failures, failed_at = failed.get(loan_id, (0, 0.0))
        if failures >= MAX_LOAN_FAILURES or (failures and now - failed_at < FAILED_LOAN_COOLDOWN_SECONDS):
            continue
        config_loan = config.find_loan(loan.get("loanOriginator"))
        if config_loan is None or not config_loan.active or loan.get("allowedToInvest") is False:
            continue
        days = _number(loan.get("remainingTerm"))
        if config_loan.term_rejection_reason(months_from_days(days)) is not None:
            continue
        candidates.append(Candidate(
            loan_id, config_loan.name, _number(loan.get("availableToInvest")) or 0.0,
            _number(loan.get("interestRate")), days,
            min_amount=_number(loan.get("minimumInvestmentAmount")) or 0.0,
        ))
        lookup[loan_id] = (config_loan.name, loan)
    return candidates, lookup


def _format_amount(amount: float) -> str:
    """As the site sends it: "10", "140.91"."""
    return f"{amount:.2f}".rstrip("0").rstrip(".")


def attempt_investment(session: requests.Session, loan: dict, amount: float) -> tuple:
    """(None, False) when bought, else (reason, may_retry). No retry without an answer: the purchase may have gone
    through."""
    payload = {"amount": _format_amount(amount)}
    try:
        r = _request(session, "POST", f"/v1/loans/{loan['loanId']}", json=payload)
    except requests.RequestException as exc:
        _log_diagnostics(
            "invest_attempt_exception", loan=loan, payload=payload, error=str(exc), traceback=traceback.format_exc(),
        )
        return f"exception : {exc}", False
    _log_diagnostics("invest_attempt", loan=loan, payload=payload, status=r.status_code, response=r.text[:5000])
    if r.ok:
        return None, False
    return f"HTTP {r.status_code} : {' '.join(r.text.split())[:300]}", True


def _report_unknown(session: requests.Session, config, state: dict) -> None:
    """Mails once the active loan originators that the site doesn't list."""
    try:
        listed = [originator["title"] for originator in _get_json(session, "/v1/globals")["originators"]]
    except (requests.RequestException, ValueError, KeyError):
        log.exception("Could not read the loan originators of the site.")
        return
    names = config.active_names()
    report_missing_loans(
        "Peerberry", {name: match_name(name, listed) is not None for name in names},
        state.setdefault("missing_gates", {}), all_names=names,
    )


def invest(session: requests.Session, public_id: str, config, tracker, stats: dict, balance: float, state: dict) -> None:
    """Reads the market and buys what the plan allows, again and again while "Durée de boucle" lasts."""
    failed: dict = {}
    errors = 0
    refreshed_at = time.monotonic()
    for loop_pass in loop_passes(config):
        try:
            if time.monotonic() - refreshed_at >= REFRESH_SECONDS:
                balance = stats["balance_after"] = fetch_balance(session)
                tracker.sync_live_invested(fetch_invested(session))
                refreshed_at = time.monotonic()
            budget = config.investable_balance(balance)
            if budget < MIN_INVESTMENT_AMOUNT:
                break
            loans = fetch_loans(session, public_id, config.lowest_min_rate())
        except requests.RequestException as exc:
            errors += 1
            if loop_pass == 1 or errors >= MAX_CONSECUTIVE_ERRORS:
                raise
            log.warning("Could not read PeerBerry (%d/%d): %s", errors, MAX_CONSECUTIVE_ERRORS, exc)
            continue
        errors = 0
        if loop_pass == 1:
            log.info("%d loan(s) on sale.", len(loans))
            _report_unknown(session, config, state)

        candidates, lookup = _candidates(config, loans, failed)
        plan = plan_allocations(candidates, tracker, budget, MIN_INVESTMENT_AMOUNT) if candidates else {}
        if DRY_RUN:
            log.info("Dry run - nothing bought, plan: %s", plan)
            break
        for loan_id, amount in plan.items():
            name, loan = lookup[loan_id]
            stats["attempts"] += 1
            reason, may_retry = attempt_investment(session, loan, amount)
            if reason is None:
                balance -= amount
                tracker.add(name, amount)
                rate, days = _number(loan.get("interestRate")), _number(loan.get("remainingTerm"))
                stats["successes"] += 1
                stats["invested"].append({"loan": name, "amount": amount, "rate": rate, "term_days": days})
                invest_history.record(name, amount, rate, days, ref=loan_id)
                log.info("Bought %.2f EUR of loan %s (%s).", amount, loan_id, name)
            else:
                failures = failed.get(loan_id, (0, 0.0))[0] + 1 if may_retry else MAX_LOAN_FAILURES
                failed[loan_id] = (failures, time.monotonic())
                stats["failures"] += 1
                stats["failed_attempts"].append({"label": name, "amount": amount, "reason": reason})
                log.warning("Purchase of loan %s (%.2f EUR) failed: %s", loan_id, amount, reason.split(" : ")[0])
                refreshed_at = float("-inf")  # the balance may not be what we think
        stats["balance_after"] = balance
        invest_history.flush("PeerBerry")


def run() -> None:
    # Before the startup wait: schedule check against the sheet + stop if no loan originator is active.
    disabled, wait_range = begin_run("Peerberry", PEERBERRY_CRON_JOB_ID, CRON_SCHEDULE_STATE_FILE)
    if disabled:
        return

    run_started_at = datetime.now(timezone.utc)
    apply_startup_jitter(CRON_SCHEDULE_STATE_FILE, wait_range)
    stats = {"attempts": 0, "successes": 0, "failures": 0, "invested": [], "failed_attempts": []}
    config = None
    error = None
    try:
        session = requests.Session()
        (public_id, balance), _extra = get_or_refresh_session(
            session, SESSION_STATE_FILE,
            fetch_fn=lambda extra: (fetch_public_id(session), fetch_balance(session)),
            login_fn=lambda: _login_for_cache(session),
            platform_name="PeerBerry",
        )
        stats["balance_after"] = balance
        log.info("PeerBerry uninvested balance: %.2f EUR", balance)
        # Read before any early return, so the schedule always follows the balance.
        config_error = None
        try:
            config = get_platform_config("Peerberry")
        except Exception as exc:
            config_error = exc
            log.exception("Could not read the PeerBerry configuration from the 'config robots' sheet.")
        investable = config.investable_balance(balance) if config else balance
        sufficient = investable >= MIN_INVESTMENT_AMOUNT
        if config:
            ensure_schedule_interval(
                config.schedule_minutes(sufficient),
                cron_job_id=PEERBERRY_CRON_JOB_ID, state_file=CRON_SCHEDULE_STATE_FILE, sufficient=sufficient,
            )
        if not sufficient:
            log.info("Investable balance %.2f EUR is below the minimum investment amount - nothing to do.", investable)
            return
        if config is None:
            raise config_error
        if not config.active_names():
            log.info("No PeerBerry loan originator is active in the config sheet.")
            return

        try:
            geo_snapshot = get_geo_platform_snapshot("Peerberry", "Swaper")
        except Exception:
            log.exception("Geographic snapshot unavailable - caps computed from the balance only.")
            geo_snapshot = None
        tracker = build_tracker(config, balance, geo_snapshot)
        try:
            tracker.sync_live_invested(fetch_invested(session))
        except Exception:
            log.exception("Could not read the live investments - caps use the (possibly stale) geographic sheet this run.")

        state = load_state(STATE_FILE, {})
        try:
            invest(session, public_id, config, tracker, stats, balance, state)
        finally:
            save_state(STATE_FILE, state)
    except Exception as exc:
        error = str(exc)
        _log_diagnostics("run_error", error=error, traceback=traceback.format_exc())
        log.exception("PeerBerry invest bot failed.")
    finally:
        invest_history.flush("PeerBerry")
        _log_diagnostics("run_summary", stats=stats, error=error)
        if error or stats["attempts"]:
            send_peerberry_invest_summary_email(
                stats, error=error, diagnostics_text=_collect_run_diagnostics(run_started_at), robot_config=config,
            )
    if error:
        sys.exit(1)


if __name__ == "__main__":
    run()
    exit_if_login_failed()
