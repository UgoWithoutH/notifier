"""Sonde du marché : relève les prêts proposés pour chaque société de la config
robot (active ou non), sans ses critères, et écrit les volumes du jour dans
l'onglet "marché robots". Un workflow par plateforme
(.github/workflows/*-market-probe.yml), séparé des bots pour ne pas les ralentir.

Usage : python -m monitors.market_probe <afranga|income|lendermarket|mintos|swaper>

La session de chaque plateforme est partagée avec son bot : la sonde la réutilise
tant qu'elle est valide, sinon elle se connecte et l'enregistre pour les deux
(Lendermarket : API publique, sans session). Après un échec de connexion, elle
n'essaie plus pendant LOGIN_PAUSE_SECONDS, pour ne pas faire bloquer le compte.

Fréquence : colonne "Temps planification sonde marché" de "config robots" (vide =
sonde désactivée). C'est la web app (Apps Script) qui l'applique au job
cron-job.org de la sonde, pas ce module.
Mintos : sans session valide, sort avec le code 75 et le workflow relance la sonde
avec un vrai Chrome (MINTOS_LOGIN_PASS=1), comme le bot.
"""

import contextlib
import logging
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

import requests

from shared.market_log import market_log, record_market
from shared.robot_config import DAYS_PER_MONTH, get_platform_config
from shared.session_cache import load_session_state, save_session_state
from shared.state import load_state, save_state

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("market_probe")

FOLDER = Path(__file__).parent
MINTOS_MAX_PAGES = 200
# Page asked to Swaper (the site's own page only shows the first loans).
SWAPER_PAGE_SIZE = 200
LOGIN_PAUSE_SECONDS = 6 * 3600


class LoginPaused(RuntimeError):
    pass


def _check_login_allowed(state: dict) -> None:
    until = state.get("login_paused_until", 0)
    if time.time() < until:
        when = datetime.fromtimestamp(until, ZoneInfo("Europe/Paris"))
        raise LoginPaused(f"a login failed, no new attempt before {when:%d/%m %H:%M}")


@contextlib.contextmanager
def _logging_in(state: dict):
    """A login that fails pauses the next ones, so a refused password or code is not sent again and again."""
    _check_login_allowed(state)
    state["login_paused_until"] = time.time() + LOGIN_PAUSE_SECONDS
    yield
    state["login_paused_until"] = 0


def probe_lendermarket(config, state: dict) -> None:
    from monitors import lendermarket_invest_bot as bot

    loans_by_name, _found, complete = bot.search_lender_loans(
        list(config.loans), state.setdefault("lender_search", {}), any_term=True,
    )
    if not complete:
        log.warning("Lendermarket: listing incomplete, market volume is partial.")
    for name, loans in loans_by_name.items():
        for loan in loans:
            available, rate = bot._loan_offer(loan)
            market_log.record("primaire", name, loan.get("uuid"), rate, bot._term_days(loan), available)


def probe_afranga(config, state: dict) -> None:
    from diversification.afranga_diversification import login
    from monitors import afranga_invest_bot as bot

    session = requests.Session()
    valid = load_session_state(session, bot.SESSION_STATE_FILE) is not None and "/login" not in session.get(
        bot.PRIMARY_PAGE_URL, headers=bot._HEADERS, timeout=20,
    ).url
    if not valid:
        session = requests.Session()
        with _logging_in(state):
            login(session)
    save_session_state(session, bot.SESSION_STATE_FILE)
    for market, page_url in (("primaire", bot.PRIMARY_PAGE_URL), ("secondaire", bot.SECONDARY_PAGE_URL)):
        for row in bot.fetch_market(session, page_url, {}).rows:
            loan = config.find_loan((row.get("originator") or {}).get("name"))
            if loan is None:
                continue
            secondary = market == "secondaire"
            months = bot._number(row.get("remaining_term") if secondary else row.get("remaining_term") or row.get("term"))
            market_log.record(
                market, loan.name, row.get("market_secondary_id" if secondary else "loan_id"),
                bot._number(row.get("interest_rate")), months * DAYS_PER_MONTH if months is not None else None,
                bot._number(row.get("max_principal")),
            )


def probe_income(config, state: dict) -> None:
    from playwright.sync_api import sync_playwright

    from diversification.income_marketplace_diversification import _goto_login_page, _reuse_persisted_session, login
    from monitors import income_marketplace_invest_bot as bot
    from shared.browser_stealth import apply_stealth, get_context_options, get_launch_options

    today = datetime.now(timezone.utc).date()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, **get_launch_options())
        context = browser.new_context(
            storage_state=str(bot.STORAGE_STATE_FILE) if bot.STORAGE_STATE_FILE.exists() else None,
            **get_context_options(browser),
        )
        apply_stealth(context)
        page = context.new_page()
        _goto_login_page(page)
        token = _reuse_persisted_session(page)
        if not token:
            with _logging_in(state):
                token = login(page)
        context.storage_state(path=str(bot.STORAGE_STATE_FILE))
        for name, config_loan in config.loans.items():
            for batch in bot.iter_marketplace_pages(page, token, None, search=name):
                for loan in batch:
                    if config.find_loan(loan.get("loan_originator_name")) is config_loan and bot._is_investable(loan):
                        market_log.record(
                            "primaire", config_loan.name, loan.get("loan_id"),
                            bot._number(loan.get("loan_investor_interest_rate")),
                            bot._term_days(loan, config_loan, today), bot._number(loan.get("investable_amount")),
                        )


def probe_mintos(config, state: dict) -> None:
    from monitors import mintos_invest_bot as bot

    try:
        if bot.LOGIN_PASS:
            with _logging_in(state):
                session, _summary = bot.open_session()
        else:
            session, _summary = bot.open_session()
    except bot.LoginRequired:
        _check_login_allowed(state)
        log.info("No valid Mintos session: exiting with code %d so the workflow logs in.", bot.NEED_LOGIN_EXIT_CODE)
        sys.exit(bot.NEED_LOGIN_EXIT_CODE)
    headers = {"Anti-Csrf-Token": bot.get_csrf_token(session)}
    lenders = bot.fetch_lenders(session)
    today = date.today()
    for name in config.loans:
        ids = bot.resolve_lender_ids(name, lenders)
        for note in (bot.fetch_primary_notes(session, headers, ids, MINTOS_MAX_PAGES) if ids else []) or []:
            if note.get("manualInvestmentAllowed"):
                market_log.record(
                    "primaire", name, note.get("isin"), bot._to_float(note.get("interestRate")),
                    bot.note_remaining_days(note, today), bot.note_available_eur(note),
                )
    # The cookie slides forward at every call: saved again for the bot.
    save_session_state(session, bot.SESSION_STATE_FILE)


def probe_swaper(config, state: dict) -> None:
    from playwright.sync_api import sync_playwright

    from monitors import swaper_invest_bot as bot

    with sync_playwright() as p, bot.open_swaper_page(p, bot.STORAGE_STATE_FILE) as page:
        try:
            page.goto(bot.LOANS_PAGE_URL, wait_until="domcontentloaded")
            page.wait_for_timeout(5000)
            if "/login" in page.url:
                with _logging_in(state):
                    bot.login_and_report(page)
            listed = bot.extract_loans(bot.fetch_loans(page, []))
            for name, group in bot._resolve_group_names(list(config.loans), listed).items():
                try:
                    payload = bot.fetch_loans(page, [], groups=[group], page_size=SWAPER_PAGE_SIZE)
                except RuntimeError as exc:
                    if isinstance(exc, (bot.SwaperSessionExpired, bot.SwaperMaintenanceMode)):
                        raise
                    log.warning("Swaper refused a page of %d loans, reading the default page.", SWAPER_PAGE_SIZE)
                    payload = bot.fetch_loans(page, [], groups=[group])
                loans = bot.extract_loans(payload)
                total = payload.get("totalRecords") if isinstance(payload, dict) else None
                if total and total > len(loans):
                    log.warning("Swaper: only %d of %s loans of %r read, volume is partial.", len(loans), total, name)
                for loan in loans:
                    available, rate = bot._loan_offer(loan)
                    market_log.record(
                        "primaire", name, loan.get("id", loan.get("loanId")), rate, bot._loan_term_days(loan), available,
                    )
        except bot.SwaperMaintenanceMode:
            state["login_paused_until"] = 0  # says nothing about the credentials
            log.warning("Swaper is in maintenance, market not read.")
            return
        page.context.storage_state(path=str(bot.STORAGE_STATE_FILE))


# argument : (nom dans "config robots", sonde)
PROBES = {
    "afranga": ("Afranga", probe_afranga),
    "income": ("Income Marketplace", probe_income),
    "lendermarket": ("Lendermarket", probe_lendermarket),
    "mintos": ("Mintos", probe_mintos),
    "swaper": ("Swaper", probe_swaper),
}


def run(key: str) -> None:
    platform, probe = PROBES[key]
    config = get_platform_config(platform)
    if config.probe_minutes is None:
        log.info("%s: no probe frequency in 'config robots', market not read.", platform)
        return
    state_file = FOLDER / f"{key}_probe_state.json"
    state = load_state(state_file, {})
    try:
        record_market(platform, state.setdefault("market_log", {}), lambda: probe(config, state))
    except LoginPaused as exc:
        log.warning("%s: %s, market not read.", platform, exc)
    finally:
        save_state(state_file, state)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in PROBES:
        sys.exit(f"Usage: python -m monitors.market_probe <{'|'.join(PROBES)}>")
    run(sys.argv[1])
