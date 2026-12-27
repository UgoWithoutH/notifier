"""Sonde du marché : relève les prêts proposés pour chaque société de la colonne
"Sonde sociétés de prêt" de "config robots" (ligne de la plateforme), sans les
critères du robot, et écrit les volumes du jour dans l'onglet "marché robots".
Un workflow par plateforme (.github/workflows/*-market-probe.yml), séparé des
bots pour ne pas les ralentir.

Un nom introuvable sur la plateforme est signalé par mail, une seule fois :
Mintos et Afranga dès le premier run (liste complète des sociétés),
Lendermarket après un scan du marché, Income Marketplace et Swaper après 6 h
sans aucun prêt (un nom inconnu ne s'y distingue pas d'une société sans prêt).
Une société où l'on est investi ("répartition géographique") est toujours
considérée comme connue sur ces trois plateformes.

Usage : python -m monitors.market_probe <afranga|income|lendermarket|mintos|swaper>

La session de chaque plateforme est partagée avec son bot : la sonde la réutilise
tant qu'elle est valide, sinon elle se connecte et l'enregistre pour les deux
(Lendermarket : API publique, sans session).
Mintos et Swaper : un essai raté est relancé sur un runner neuf (3 essais pour
Mintos, 2 pour Swaper).

Une lecture incomplète (moins de COMPLETE_RATIO des prêts annoncés par le site)
est écrite quand même, mais le run finit en erreur.

Fréquence : colonne "Temps planification sonde marché" de "config robots" (vide =
sonde désactivée). La web app (Apps Script) l'applique au job cron-job.org de la
sonde dès l'enregistrement ; comme le bot, ce module le remet aussi à jour quand
la feuille diffère du dernier planning gardé dans son state (CRON_JOB_API_KEY et
<PLATEFORME>_PROBE_CRON_JOB_ID). Une sonde désactivée ne se lançant plus, seule
la web app la réactive.
Marchés lus : colonnes "Sonde marché primaire / secondaire" ("x"). Le secondaire
n'existe que pour Afranga et Mintos.
Plage horaire et attente avant démarrage : colonnes "Sonde plage horaire début /
fin" et "Sonde attente borne inférieure / supérieure", indépendantes de celles
du robot. Comme pour le bot, la 2e passe de connexion Mintos ne les réapplique
pas.
Mintos : sans session valide, sort avec le code 75 et le workflow relance la sonde
avec un vrai Chrome (MINTOS_LOGIN_PASS=1), comme le bot.
"""

import difflib
import json
import logging
import os
import sys
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

import requests

from scripts.name_matching import GEO_SHEET_NAME, geo_platform_names, invested_lines, key as name_key
from shared.cron_schedule import apply_startup_jitter, ensure_schedule_interval, format_run_window, in_run_window
from shared.google_sheet import _call_with_retry, get_worksheet_by_name
from shared.market_log import market_log, record_market
from shared.missing_loans import TRANSIENT_GRACE_SECONDS, report_missing_loans
from shared.notifier import send_unknown_probe_companies_email
from shared.robot_config import CONFIG_SHEET_NAME, get_platform_config, match_name, months_from_days
from shared.session_cache import load_session_state, save_session_state
from shared.state import load_state, save_state

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("market_probe")

FOLDER = Path(__file__).parent
MINTOS_MAX_PAGES = 200
# Lendermarket and Income Marketplace have no secondary market; Swaper lists resold loans with the others.
SECONDARY_PLATFORMS = {"Afranga", "Mintos"}
# Page asked to Swaper (10000 accepted, verified live 2026-12-26; the site's own page shows 13 loans).
SWAPER_PAGE_SIZE = 5000
# Income Marketplace always returns 20 loans per page, in 3-4 s whatever the page: pages are read in parallel
# (verified live 2026-12-26: 8 at once take 4 s, 20 at once make requests fail).
INCOME_PARALLEL_PAGES = 8
INCOME_REQUEST_TIMEOUT_MS = 60_000
# Loans are bought while the listing is read, so a few may be missed.
COMPLETE_RATIO = 0.98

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


# Each probe fills `found` ({probed name: exists on the platform}, only for the names it could settle) and `known`
# (company names seen on the platform, to suggest the closest one for an unknown name).


def probe_lendermarket(config, state: dict, found: dict, known: set) -> None:
    from monitors import lendermarket_invest_bot as bot

    search_state = state.setdefault("lender_search", {})
    loans_by_name, settled, complete = bot.search_lender_loans(config.probe_companies, search_state, any_term=True)
    if complete:
        found.update(settled)
    known.update(lender["displayName"] for lender in search_state.get("catalog", {}).values() if lender.get("displayName"))
    today = _today()
    for name, loans in loans_by_name.items():
        for loan in loans:
            available, rate = bot._loan_offer(loan)
            if loan.get("investableAmount") == 0:
                available = 0  # fully funded: _loan_offer() falls back to the whole loan amount
            days = 0 if loan.get("remainingTermInDays") == 0 else bot._term_days(loan)
            market_log.record("primaire", name, loan.get("uuid"), rate, months_from_days(days, today), available)
    _raise_if_incomplete([] if complete else ["a listing failed"])


def probe_afranga(config, state: dict, found: dict, known: set) -> None:
    from diversification.afranga_diversification import fetch_originator_names, login
    from monitors import afranga_invest_bot as bot

    session = requests.Session()
    valid = load_session_state(session, bot.SESSION_STATE_FILE) is not None and "/login" not in session.get(
        bot.PRIMARY_PAGE_URL, headers=bot._HEADERS, timeout=20,
    ).url
    if not valid:
        session = requests.Session()
        login(session)
    save_session_state(session, bot.SESSION_STATE_FILE)
    for market, enabled, page_url in (
        ("primaire", config.probe_primary, bot.PRIMARY_PAGE_URL),
        ("secondaire", config.probe_secondary, bot.SECONDARY_PAGE_URL),
    ):
        if not enabled:
            continue
        for row in bot.fetch_market(session, page_url, {}).rows:
            originator = (row.get("originator") or {}).get("name")
            if originator:
                known.add(originator)
            name = match_name(originator, config.probe_companies)
            if name is None:
                continue
            secondary = market == "secondaire"
            term = row.get("remaining_term")
            if term in (None, "") and not secondary:
                term = row.get("term")
            months = 0 if term == 0 else bot._number(term)  # _number(0) is None
            market_log.record(
                market, name, row.get("market_secondary_id" if secondary else "loan_id"),
                bot._number(row.get("interest_rate")), months, bot._number(row.get("max_principal")),
                # At par like the bot: _number(0) is None, which would leave the sheet cell empty.
                premium=(bot._number(row.get("premium")) or 0.0) if secondary else None,
            )
    listed = fetch_originator_names()
    known.update(listed)
    for name in config.probe_companies:
        if match_name(name, known) is not None:
            found[name] = True
        elif listed:
            found[name] = False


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


def probe_income(config, state: dict, found: dict, known: set) -> None:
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
            token = login(page)
        context.storage_state(path=str(bot.STORAGE_STATE_FILE))

        def post_pages(body: dict, numbers: list) -> list:
            return page.evaluate(_POST_PAGES_JS, {
                "url": bot.LOAN_LIST_URL, "numbers": numbers, "token": token, "body": body,
                "timeout": INCOME_REQUEST_TIMEOUT_MS,
            })

        def relogin() -> None:
            nonlocal token
            token = login(page)
            context.storage_state(path=str(bot.STORAGE_STATE_FILE))

        problems = []
        for name in config.probe_companies:
            # "Early buyback" of the robot config, if the company is in it, so the durations match the bot's.
            robot_loan = config.find_loan(name)
            early_buyback = bool(robot_loan and robot_loan.early_buyback)
            read, total = set(), 0
            for batch, total in iter_income_pages(post_pages, relogin, name):
                for loan in batch:
                    read.add(loan.get("loan_id"))
                    originator = loan.get("loan_originator_name")
                    if originator:
                        known.add(originator)
                    if match_name(originator, config.probe_companies) != name:
                        continue
                    found[name] = True
                    if bot._is_investable(loan):
                        end = bot._term_end(loan, early_buyback)
                        market_log.record(
                            "primaire", name, loan.get("loan_id"),
                            bot._number(loan.get("loan_investor_interest_rate")),
                            months_from_days((end - today).days if end else None, today),
                            bot._number(loan.get("investable_amount")),
                        )
            found.setdefault(name, False)
            log.info("%s: %d of %d loans read.", name, len(read), total)
            _check_complete(problems, name, len(read), total)
        _raise_if_incomplete(problems)


def iter_mintos_notes(session, headers: dict, market: str, company_ids: list):
    """Yields `(new notes, number of notes announced)` for every page of the `market` ("primary" / "secondary")
    listing."""
    from monitors import mintos_invest_bot as bot

    # Several investors can sell shares of the same note.
    key = "shareId" if market == "secondary" else "isin"
    read = set()
    for number in range(1, MINTOS_MAX_PAGES + 1):
        r = session.post(
            f"{bot.API_BASE}/note-series/{market}", headers=headers, timeout=60,
            json=bot.listing_body(company_ids, number),
        )
        bot._check_authenticated(r)
        if not r.ok:
            raise IncompleteListing(f"the {market} listing returned HTTP {r.status_code}")
        data = r.json() or {}
        pagination = data.get("pagination") or {}
        listed = data.get("items") or []
        total = _announced_total(listed, pagination.get("total"))
        notes = [note for note in listed if note.get(key) not in read]
        read.update(note.get(key) for note in notes)
        yield notes, total
        if not pagination.get("hasNextPage"):
            return


def probe_mintos(config, state: dict, found: dict, known: set) -> None:
    from monitors import mintos_invest_bot as bot

    try:
        session, _summary = bot.open_session()
    except bot.LoginRequired:
        log.info("No valid Mintos session: exiting with code %d so the workflow logs in.", bot.NEED_LOGIN_EXIT_CODE)
        sys.exit(bot.NEED_LOGIN_EXIT_CODE)
    headers = {"Anti-Csrf-Token": bot.get_csrf_token(session)}
    lenders = bot.fetch_lenders(session)
    today = _today()
    problems = []
    markets = [
        market for market, enabled in (("primary", config.probe_primary), ("secondary", config.probe_secondary))
        if enabled
    ]
    known.update(lender["name"] for lender in lenders if lender.get("name"))
    for name in config.probe_companies:
        ids = bot.resolve_lender_ids(name, lenders)
        if lenders:
            found[name] = bool(ids)
        for market in markets if ids else []:
            read, total = 0, 0
            try:
                for notes, total in iter_mintos_notes(session, headers, market, ids):
                    read += len(notes)
                    for note in notes:
                        if note.get("assetType", "loans") != "loans" or not note.get("manualInvestmentAllowed"):
                            continue
                        secondary = market == "secondary"
                        share = note.get("shareAmount") or {}
                        market_log.record(
                            "secondaire" if secondary else "primaire", name,
                            note.get("shareId" if secondary else "isin"), bot._to_float(note.get("interestRate")),
                            months_from_days(bot.note_remaining_days(note, today), today),
                            (bot._to_float(share.get("amount")) if share.get("currency") == "EUR" else None)
                            if secondary else bot.note_available_eur(note),
                            premium=(bot._to_float(note.get("premiumOrDiscount")) or 0.0) if secondary else None,
                        )
            except IncompleteListing as exc:
                problems.append(f"{name}: {exc}")
                continue
            log.info("%s: %d of %d %s notes read.", name, read, total, market)
            _check_complete(problems, f"{name} ({market})", read, total)
    # The cookie slides forward at every call: saved again for the bot.
    save_session_state(session, bot.SESSION_STATE_FILE)
    _raise_if_incomplete(problems)


def _swaper_term_months(loan: dict) -> float | None:
    from monitors import swaper_invest_bot as bot

    term = loan.get("term")
    if not loan.get("dueDate") and isinstance(term, dict) and str(term.get("unit")).upper() == "MONTHS":
        try:
            return float(term.get("value"))
        except (TypeError, ValueError):
            return None
    return months_from_days(bot._loan_term_days(loan))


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


def probe_swaper(config, state: dict, found: dict, known: set) -> None:
    from playwright.sync_api import sync_playwright

    from monitors import swaper_invest_bot as bot
    from shared.ci_chrome import goto

    problems = []
    with sync_playwright() as p, bot.open_swaper_page(p, bot.STORAGE_STATE_FILE) as page:
        try:
            goto(page, bot.LOANS_PAGE_URL)
            page.wait_for_timeout(5000)
            if "/login" in page.url:
                bot.login_and_report(page)
            listed = bot.extract_loans(bot.fetch_loans(page, [], page_size=SWAPER_PAGE_SIZE))
            known.update(
                str(loan[field]).strip() for loan in listed for field in bot._ORIGINATOR_FIELD_CANDIDATES if loan.get(field)
            )
            for name, group in bot._resolve_group_names(config.probe_companies, listed).items():
                read, total = 0, 0
                for loans, total in iter_swaper_loans(page, group):
                    read += len(loans)
                    for loan in loans:
                        available, rate = bot._loan_offer(loan)
                        market_log.record(
                            "primaire", name, loan.get("id", loan.get("loanId")), rate, _swaper_term_months(loan), available,
                        )
                found[name] = total > 0
                log.info("%s: %d of %d loans read.", name, read, total)
                _check_complete(problems, name, read, total)
        except bot.SwaperMaintenanceMode:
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
# Platforms where a company without loans can look unknown: one invested in is known, and the value is the wait
# before reporting the others.
AMBIGUOUS_PLATFORMS = {"Income Marketplace": TRANSIENT_GRACE_SECONDS, "Lendermarket": 0, "Swaper": TRANSIENT_GRACE_SECONDS}


def _invested_companies(platform: str) -> list:
    """Companies of `platform` with money invested in "répartition géographique": they exist on the site."""
    spreadsheet = get_worksheet_by_name(CONFIG_SHEET_NAME).spreadsheet
    grid = _call_with_retry(_call_with_retry(spreadsheet.worksheet, GEO_SHEET_NAME).get_all_values)
    platforms = {name_key(name): name for name in geo_platform_names(spreadsheet)}
    return [name for platform_key, name in invested_lines(grid, platforms, {}) if platform_key == name_key(platform)]


def _report_unknown(platform: str, names: list, found: dict, known: set, gates: dict) -> None:
    """Mails once the probed companies that don't exist on the platform. Never raises: the probe's own error, if any,
    must stay the one of the run."""
    if not found:
        return
    try:
        if platform in AMBIGUOUS_PLATFORMS and not all(found.values()):
            invested = _invested_companies(platform)
            known = known | set(invested)
            found = {name: ok or match_name(name, invested, partial=False) is not None for name, ok in found.items()}

        def send(platform_name, unknown, _detail):
            by_key = {name_key(company): company for company in sorted(known)}
            suggestions = {}
            for name in unknown:
                close = difflib.get_close_matches(name_key(name), by_key, n=1, cutoff=0.6)
                suggestions[name] = by_key[close[0]] if close else None
            return send_unknown_probe_companies_email(platform_name, unknown, suggestions)

        report_missing_loans(
            platform, found, gates, all_names=names, grace_seconds=AMBIGUOUS_PLATFORMS.get(platform, 0), send=send,
        )
    except Exception:
        log.exception("%s: could not check the unknown company names.", platform)


def run(key: str) -> None:
    platform, probe = PROBES[key]
    config = get_platform_config(platform)
    if config.probe_minutes is None:
        log.info("%s: no probe frequency in 'config robots', market not read.", platform)
        return
    state_file = FOLDER / f"{key}_probe_state.json"
    first_pass = os.environ.get("MINTOS_LOGIN_PASS") != "1"
    if first_pass:
        # Like the bot: the cron job is updated when the sheet differs from the last schedule kept in the state.
        ensure_schedule_interval(
            config.probe_minutes, os.environ.get(f"{platform.upper().replace(' ', '_')}_PROBE_CRON_JOB_ID"),
            state_file, window=config.probe_window,
        )
    if not (config.probe_primary or (config.probe_secondary and platform in SECONDARY_PLATFORMS)):
        log.info("%s: no market selected for the probe in 'config robots', nothing read.", platform)
        return
    if not config.probe_companies:
        log.info("%s: no company selected for the probe in 'config robots', nothing read.", platform)
        return
    # Like the bot: the Mintos login pass skips what the first pass already did.
    if first_pass:
        if not in_run_window(config.probe_window):
            log.info("%s: outside the probe time window (%s), market not read.", platform, format_run_window(config.probe_window))
            return
        low, high = config.probe_wait_min_minutes, config.probe_wait_max_minutes
        if low is not None and high is not None:
            apply_startup_jitter(state_file, (min(low, high), max(low, high)))
        elif low is not None or high is not None:
            log.warning("%s: the probe wait needs both bounds, starting without waiting.", platform)
    state = load_state(state_file, {})
    state.pop("login_paused_until", None)  # left in the cached states by the removed login pause
    found, known = {}, set()
    try:
        record_market(platform, state.setdefault("market_log", {}), lambda: probe(config, state, found, known))
    finally:
        _report_unknown(platform, config.probe_companies, found, known, state.setdefault("unknown_companies", {}))
        save_state(state_file, state)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in PROBES:
        sys.exit(f"Usage: python -m monitors.market_probe <{'|'.join(PROBES)}>")
    run(sys.argv[1])
