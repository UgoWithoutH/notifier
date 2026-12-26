"""Sonde du marché : relève les prêts proposés pour chaque société de la config
robot (active ou non), sans ses critères, et écrit les volumes du jour dans
l'onglet "marché robots". Un workflow par plateforme
(.github/workflows/*-market-probe.yml), séparé des bots pour ne pas les ralentir.

Usage : python -m monitors.market_probe <afranga|income|lendermarket|mintos|swaper>

La session de chaque plateforme est partagée avec son bot : la sonde la réutilise
tant qu'elle est valide, sinon elle se connecte et l'enregistre pour les deux
(Lendermarket : API publique, sans session). Après un échec de connexion, elle
n'essaie plus pendant LOGIN_PAUSE_SECONDS, pour ne pas faire bloquer le compte
(sauf si le site était injoignable ou en panne) : les runs qui ont besoin de se
connecter finissent alors en erreur, sans lire le marché.

Une lecture incomplète (moins de COMPLETE_RATIO des prêts annoncés par le site)
est écrite quand même, mais le run finit en erreur.

Fréquence : colonne "Temps planification sonde marché" de "config robots" (vide =
sonde désactivée). C'est la web app (Apps Script) qui l'applique au job
cron-job.org de la sonde, pas ce module.
Mintos : sans session valide, sort avec le code 75 et le workflow relance la sonde
avec un vrai Chrome (MINTOS_LOGIN_PASS=1), comme le bot.
"""

import contextlib
import json
import logging
import sys
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

import requests

from shared.market_log import market_log, record_market
from shared.robot_config import get_platform_config
from shared.session_cache import load_session_state, save_session_state
from shared.state import load_state, save_state

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("market_probe")

FOLDER = Path(__file__).parent
MINTOS_MAX_PAGES = 200
# Page asked to Swaper (10000 accepted, verified live 2026-12-26; the site's own page shows 13 loans).
SWAPER_PAGE_SIZE = 5000
# Income Marketplace always returns 20 loans per page, in 3-4 s whatever the page: pages are read in parallel
# (verified live 2026-12-26: 8 at once take 4 s, 20 at once make requests fail).
INCOME_PARALLEL_PAGES = 8
INCOME_REQUEST_TIMEOUT_MS = 60_000
# Loans are bought while the listing is read, so a few may be missed.
COMPLETE_RATIO = 0.98
# A term given in whole months must stay in its tranche: 2 months = "31-60 j", 3 months = "61-90 j".
TRANCHE_DAYS_PER_MONTH = 30
LOGIN_PAUSE_SECONDS = 6 * 3600

_POST_PAGES_JS = """
async ({url, numbers, token, body, timeout}) => Promise.all(numbers.map(async number => {
    try {
        const r = await fetch(url + number, {
            method: 'POST',
            headers: {'Accept': 'application/json', 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token},
            body: JSON.stringify(body),
            signal: AbortSignal.timeout(timeout)
        });
        return {status: r.status, text: await r.text()};
    } catch (e) {
        return {status: 0, text: String(e)};
    }
}))
"""


class LoginPaused(RuntimeError):
    pass


class IncompleteListing(RuntimeError):
    pass


def _check_complete(problems: list, name: str, read: int, total: int) -> None:
    if read < total * COMPLETE_RATIO:
        problems.append(f"{name}: {read} of {total} loans read")


def _announced_total(loans: list, total) -> int:
    """Number of loans announced by the site. Loans without it: the format changed, nothing proves all were read."""
    if loans and not total:
        raise IncompleteListing("the site no longer announces its number of loans")
    return int(total or 0)


def _raise_if_incomplete(problems: list) -> None:
    if problems:
        raise IncompleteListing("volume is partial - " + "; ".join(problems))


def _today() -> date:
    """Day of the sheet: the runners are in UTC, still the day before at the midnight run."""
    return datetime.now(ZoneInfo("Europe/Paris")).date()


def _site_unavailable(exc: Exception) -> bool:
    """The site was not reached or is down: says nothing about the credentials."""
    if isinstance(exc, requests.HTTPError):
        return exc.response is not None and exc.response.status_code >= 500
    return isinstance(exc, (requests.ConnectionError, requests.Timeout)) or "Page.goto:" in str(exc)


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
    try:
        yield
    except Exception as exc:
        if _site_unavailable(exc):
            state["login_paused_until"] = 0
        raise
    state["login_paused_until"] = 0


def probe_lendermarket(config, state: dict) -> None:
    from monitors import lendermarket_invest_bot as bot

    loans_by_name, _found, complete = bot.search_lender_loans(
        list(config.loans), state.setdefault("lender_search", {}), any_term=True,
    )
    for name, loans in loans_by_name.items():
        for loan in loans:
            available, rate = bot._loan_offer(loan)
            if loan.get("investableAmount") == 0:
                available = 0  # fully funded: _loan_offer() falls back to the whole loan amount
            days = 0 if loan.get("remainingTermInDays") == 0 else bot._term_days(loan)
            market_log.record("primaire", name, loan.get("uuid"), rate, days, available)
    _raise_if_incomplete([] if complete else ["a listing failed"])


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
            term = row.get("remaining_term")
            if term in (None, "") and not secondary:
                term = row.get("term")
            months = 0 if term == 0 else bot._number(term)  # _number(0) is None
            market_log.record(
                market, loan.name, row.get("market_secondary_id" if secondary else "loan_id"),
                bot._number(row.get("interest_rate")), months * TRANCHE_DAYS_PER_MONTH if months is not None else None,
                bot._number(row.get("max_principal")),
            )


def iter_income_pages(post_pages, relogin, name: str):
    """Yields `(loans, number of loans announced)` for every listing page of the originator `name`.
    `post_pages(body, numbers)` posts these pages at once and returns their `{status, text}`; `relogin()` is called
    when the ~24h token expires while reading.

    Sorted by amount, not by rate like the bot: the 21000 loans of an originator can all have the same rate, and the
    site then shuffles them from one page to the next (loans seen twice, others never)."""
    from monitors import income_marketplace_invest_bot as bot

    body = {
        "filters": [], "search": name, "minimum_investment": bot._format_amount(bot.MIN_INVESTMENT_AMOUNT),
        "sort": "investable_amount", "sort_dir": "desc",
    }
    page_count, first = 1, 1
    while first <= page_count:
        pending = list(range(first, min(first + INCOME_PARALLEL_PAGES, page_count + 1)))
        first += len(pending)
        relogged = False
        for attempt in range(1, bot.LIST_MAX_ATTEMPTS + 1):
            failed = {}
            for number, result in zip(pending, post_pages(body, pending)):
                if result["status"] != 200:
                    failed[number] = result
                    continue
                data = json.loads(result["text"])
                loans = data.get("loanList") or []
                total = _announced_total(loans, data.get("loanCount"))
                page_count = _announced_total(loans, data.get("pages"))
                yield loans, total
            if not failed:
                break
            statuses = sorted({result["status"] for result in failed.values()})
            log.warning("%s: pages %s: HTTP %s (attempt %d/%d).", name, list(failed), statuses, attempt, bot.LIST_MAX_ATTEMPTS)
            if attempt == bot.LIST_MAX_ATTEMPTS:
                number, result = next(iter(failed.items()))
                raise RuntimeError(f"{name}: page {number} returned HTTP {result['status']}: {result['text'][:300]}")
            if 401 in statuses and not relogged:
                relogin()
                relogged = True
            else:
                time.sleep(bot.LIST_RETRY_BASE_DELAY_SECONDS * attempt)
            pending = list(failed)


def probe_income(config, state: dict) -> None:
    from playwright.sync_api import sync_playwright

    from diversification.income_marketplace_diversification import _goto_login_page, _reuse_persisted_session, login
    from monitors import income_marketplace_invest_bot as bot
    from shared.browser_stealth import apply_stealth, get_context_options, get_launch_options

    today = _today()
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

        def post_pages(body: dict, numbers: list) -> list:
            return page.evaluate(_POST_PAGES_JS, {
                "url": bot.LOAN_LIST_URL, "numbers": numbers, "token": token, "body": body,
                "timeout": INCOME_REQUEST_TIMEOUT_MS,
            })

        def relogin() -> None:
            nonlocal token
            with _logging_in(state):
                token = login(page)
            context.storage_state(path=str(bot.STORAGE_STATE_FILE))

        problems = []
        for name, config_loan in config.loans.items():
            read, total = set(), 0
            for batch, total in iter_income_pages(post_pages, relogin, name):
                for loan in batch:
                    read.add(loan.get("loan_id"))
                    if config.find_loan(loan.get("loan_originator_name")) is config_loan and bot._is_investable(loan):
                        market_log.record(
                            "primaire", config_loan.name, loan.get("loan_id"),
                            bot._number(loan.get("loan_investor_interest_rate")),
                            bot._term_days(loan, config_loan, today), bot._number(loan.get("investable_amount")),
                        )
            log.info("%s: %d of %d loans read.", name, len(read), total)
            _check_complete(problems, name, len(read), total)
        _raise_if_incomplete(problems)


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
    today = _today()
    problems = []
    for name in config.loans:
        ids = bot.resolve_lender_ids(name, lenders)
        notes = bot.fetch_primary_notes(session, headers, ids, MINTOS_MAX_PAGES) if ids else []
        if notes is None:
            problems.append(f"{name}: the listing failed")
        for note in notes or []:
            if note.get("manualInvestmentAllowed"):
                market_log.record(
                    "primaire", name, note.get("isin"), bot._to_float(note.get("interestRate")),
                    bot.note_remaining_days(note, today), bot.note_available_eur(note),
                )
    # The cookie slides forward at every call: saved again for the bot.
    save_session_state(session, bot.SESSION_STATE_FILE)
    _raise_if_incomplete(problems)


def _swaper_term_days(loan: dict) -> float | None:
    from monitors import swaper_invest_bot as bot

    term = loan.get("term")
    if not loan.get("dueDate") and isinstance(term, dict) and str(term.get("unit")).upper() == "MONTHS":
        try:
            return float(term.get("value")) * TRANCHE_DAYS_PER_MONTH
        except (TypeError, ValueError):
            return None
    return bot._loan_term_days(loan)


def iter_swaper_loans(page, group: str):
    """Yields `(new loans, number of loans announced)` for every page of the originator `group`."""
    from monitors import swaper_invest_bot as bot

    read, number = set(), 0
    while True:
        number += 1
        payload = bot.fetch_loans(page, [], groups=[group], page_size=SWAPER_PAGE_SIZE, page_number=number)
        if not isinstance(payload, dict):
            raise IncompleteListing(f"unexpected Swaper answer: {str(payload)[:200]}")
        listed = bot.extract_loans(payload)
        total = _announced_total(listed, payload.get("totalRecords"))
        loans = [loan for loan in listed if loan.get("id", loan.get("loanId")) not in read]
        read.update(loan.get("id", loan.get("loanId")) for loan in loans)
        yield loans, total
        if not loans or len(read) >= total:
            return


def probe_swaper(config, state: dict) -> None:
    from playwright.sync_api import sync_playwright

    from monitors import swaper_invest_bot as bot
    from shared.ci_chrome import goto

    problems = []
    with sync_playwright() as p, bot.open_swaper_page(p, bot.STORAGE_STATE_FILE) as page:
        try:
            goto(page, bot.LOANS_PAGE_URL)
            page.wait_for_timeout(5000)
            if "/login" in page.url:
                with _logging_in(state):
                    bot.login_and_report(page)
            listed = bot.extract_loans(bot.fetch_loans(page, []))
            for name, group in bot._resolve_group_names(list(config.loans), listed).items():
                read, total = 0, 0
                for loans, total in iter_swaper_loans(page, group):
                    read += len(loans)
                    for loan in loans:
                        available, rate = bot._loan_offer(loan)
                        market_log.record(
                            "primaire", name, loan.get("id", loan.get("loanId")), rate, _swaper_term_days(loan), available,
                        )
                log.info("%s: %d of %d loans read.", name, read, total)
                _check_complete(problems, name, read, total)
        except bot.SwaperMaintenanceMode:
            state["login_paused_until"] = 0  # says nothing about the credentials
            log.warning("Swaper is in maintenance, market not read.")
            return
        page.context.storage_state(path=str(bot.STORAGE_STATE_FILE))
    _raise_if_incomplete(problems)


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
        log.error("%s: %s, market not read.", platform, exc)
        sys.exit(1)
    finally:
        save_state(state_file, state)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in PROBES:
        sys.exit(f"Usage: python -m monitors.market_probe <{'|'.join(PROBES)}>")
    run(sys.argv[1])
