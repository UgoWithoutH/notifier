"""Lande Finance (lande.finance) account balance + this month's interest
fetcher.

Same family as mintos_diversification.py: pure `requests` (no Playwright at
runtime), authenticated with 3 session cookies captured by the separate
lande_get_session.py helper (see that file's docstring: it runs locally or in
the "lande" job of diversification-protected.yml). No email is sent - same as every other
diversification script; feeds fill_current_month_amounts() (see
google_sheet.py) so it can be filled into the Google Sheet.

Why login needs a real browser (mirrors Mintos, but for a different underlying
reason): lande.finance's login page is protected by a Cloudflare Turnstile
"I'm not a robot" managed challenge that DETECTS Playwright/CDP-driven
automation and loops the challenge forever - confirmed 2026-07-29 across
TWO separate mitigation attempts (plain bundled Chromium; real Chrome via
`channel="chrome"` PLUS this repo's shared/browser_stealth.py patches -
navigator.webdriver override, realistic UA/viewport, human-like mouse
movement), both failed identically (URL's `__cf_chl_rt_tk` challenge token
changes on every retry, session never reaches /investor). This matches the
same class of blocker already documented for Go & Grow's Keycloak login
before its pure-HTTP rewrite: the CDP automation protocol itself is the
detected signal, not a UA/fingerprint-level tell fixable via JS patches.
WORKAROUND THAT WORKS (verified 2026-07-29): launch the user's REAL Chrome
as a plain OS subprocess (NOT through Playwright's launch mechanism at
all, so none of Playwright's automation flags/CDP launch signature are
present) with `--remote-debugging-port`, let the user log in 100%
manually locally (the Turnstile challenge passes normally in this genuinely
non-automated browser; on GitHub Actions the same real Chrome runs under
xvfb and shared/ci_chrome.py clicks the Turnstile checkbox with xdotool, see
the "lande" job of diversification-protected.yml), THEN attach Playwright via `connect_over_cdp()`
purely to read the resulting cookies - see lande_get_session.py. Once
past login, the actual DATA endpoints are NOT bot-protected at all: a
plain `requests.Session()` seeded with the captured cookies (cf_clearance,
lande_session, XSRF-TOKEN) gets normal 200 responses with zero further
challenge (verified live 2026-07-29 - same "browser-only-for-the-hard-part,
pure-HTTP-for-the-easy-part" split already used for Mintos, for a
different underlying gate).

Session cookies (LANDE_CF_CLEARANCE / LANDE_LANDE_SESSION /
LANDE_XSRF_TOKEN env vars): unlike Mintos's self-renewing cookies, Lande's
`cf_clearance`/session lifetimes are NOT specifically characterized here -
if a run fails with the "session expired" message below, just re-run
lande_get_session.py (locally or via the workflow) to get fresh values.

Data sources (server-rendered HTML - lande.finance is a Laravel app, NOT a
JSON API - confirmed via the XSRF-TOKEN/lande_session cookie naming and
verified live 2026-07-29):
- `GET https://lande.finance/fr/investor/transactions?search=1&
  start_date=<DD.MM.YYYY>&end_date=<DD.MM.YYYY>&page=<N>` -> paginated
  (15 rows/page, confirmed via the page's own "Showing X to Y of Z"
  footer) list of `<article>` blocks, one per transaction. Each interest
  entry looks like:
  `<span class="capitalize">Intérêt</span>...<span class="text-brand-green">
  +€&nbsp;1.14</span>` (loan link + date also present, not needed here).
  Other transaction types seen: "Principal", "Demande de retrait"
  (withdrawal request) - ignored, only "Intérêt"-labelled entries are
  summed for gross interest. No separate withholding-tax transaction type
  was found on this account (net == gross, tax = 0.0, same convention as
  Swaper/Loanch/Iuvo/etc. for platforms with no tax breakdown). Pagination
  continues until a page returns zero `<article>` blocks (or fewer than a
  full page's worth).
- **"total" (the account balance figure) comes from the "Compte de
  résultat" (tax report) button, same period as the interest above** -
  found 2026-08-04 (correcting the earlier note here that assumed this was
  unusable): the button's real link is
  `GET https://lande.finance/fr/investor/transactions/tax-report?search=1&
  start_date=<DD.MM.YYYY>&end_date=<DD.MM.YYYY>` and IS a real
  `application/pdf` response (confirmed via Playwright's
  `context.request.get()`, which - unlike `page.goto()` - returns the raw
  PDF bytes instead of Chrome's built-in PDF-viewer's empty embedder
  shell). Parsed with PyMuPDF (`fitz`, new dependency) - the PDF's plain
  text includes a line "2. Account value at the end of the period"
  immediately followed by a line like "946.57 EUR" - that's the figure
  used for "total", NOT the investor overview page's always-CURRENT
  `id="total_balance"` value (which was used before this fix, but is wrong
  for any REPORT_DATE-driven past month - it only ever reflects today's
  live balance). Fetching the SAME period as the interest means requesting
  an old month (via REPORT_DATE/run_manual_platform.ps1's date prompt)
  now gives that month's real historical end-of-period balance instead of
  today's balance. Verified live 2026-08-04 (period 01.07.2026-31.07.2026):
  946.57 EUR, matching the previously-verified 2026-07-29 live balance.

Real bonus transactions DO occur on this account (confirmed live
2026-08-14, correcting the earlier claim here that none had been seen):
"Bonus d'affiliation" and "Bonus de parrainage" entries on the
transactions page, both positive amounts. `bonus_cashback_contest` still
defaults to 0.0 (no dedicated cashback-style transaction type has been
seen, only bonus) - the two real bonus types are instead folded into the
XIRR Bonus share below, same as Loanch's "prime"/Loanch's `total_bonus`.

Also computes a since-inception XIRR (money-weighted return) plus this
month's Cash drag and the XIRR Bonus / XIRR Cash drag / XIRR Taxes/Frais
pie-chart shares - added 2026-08-14 per explicit user request, mirroring
Afranga/Swaper/Lendermarket/PeerBerry/Loanch/Mintos's own XIRR blocks.
Unlike those platforms, Lande has no JSON transaction API - every
transaction type is scraped straight off the server-rendered
`<article>` blocks on /investor/transactions (same markup already used
by fetch_current_month_interest()), enumerated live 2026-08-14 by
paginating the ENTIRE account history (01.01.2015 to today): `Intérêt`
(interest, internal), `Principal` (principal repaid, internal),
`Investissement` (money moved into a loan, internal), `Demande de
retrait` (withdrawal - EXTERNAL cashflow), `Dépôt par virement bancaire`
(deposit - EXTERNAL cashflow), `Bonus d'affiliation` / `Bonus de
parrainage` (real bonus money, own XIRR Bonus share). Every entry's
amount is already SIGNED for its real cash-balance impact (green "+"
increases the wallet, red "-" decreases it - verified against the
"Fonds disponibles" figure), so `compute_average_idle_cash()` can
reconstruct a running daily wallet balance from scratch (starting at 0
on the very first transaction's date, same trick as
loanch_diversification.py - no separate opening-balance anchor needed).
No withholding-tax-style transaction has ever been observed on this
account - any future/unrecognized label (i.e. none of the 7 known ones
above) is tracked as "unclassified" and logged as a warning if ever
non-zero, rather than being folded into any XIRR Taxes/Frais share (see
the 2026-09-09 correction note below) - same defensive tracking as
Loanch's unclassified `transaction_type` bucket. Since this account's full history
is currently only ~11 pages (~160 rows), the full range is simply
re-fetched every run - no incremental cache file, unlike the much larger
Mintos/PeerBerry/Loanch ledgers (revisit this if Lande's history ever
grows large enough to make that slow).

Added 2026-08-19: XIRR Intérêts, the counterfactual XIRR share
attributable to real net interest received since inception (mirrors
loanch_diversification.py's/mintos_diversification.py's/
bienpreter_diversification.py's/afranga_diversification.py's/
iuvo_diversification.py's/lendermarket_diversification.py's own XIRR
Intérêts blocks). Like Loanch (and unlike Mintos), Lande has no separate
gross/withholding-tax split on interest (net == gross, tax = 0.0 - see
above), so "lifetime net interest" here is simply the sum of every
"Intérêt"-labelled entry's own signed amount since inception
(`lifetime_interest`, already computed in the Cash drag lifetime block
below for the lifetime yield rate - reused, not recomputed). Same
reasoning as the other platforms: "Intérêts" was previously only ever a
RESIDUAL on the spreadsheet/dashboard side (XIRR - XIRR Bonus - XIRR Cash
drag - XIRR Taxes/Frais), which can legitimately go negative or misleading
depending on the other shares' relative size - XIRR Intérêts instead
gives a genuine, independently-measured figure (same category of
computation as Bonus/Cash drag/Taxes, not a derived leftover), so the two
can be compared/sanity-checked against each other on the sheet/dashboard
side.

The "Répartition géographique" section has a "Lande" row followed by a
"non investi" row and one row PER ACTIVE LOAN (named by Lande loan id), like
Bienprêter's per-borrower rows: fill_lande_loan_geo_amounts() puts each
loan's remaining principal in its country column (ISO code from the
/fr/investor/investments table), writes a SOMME total per row, rewrites the
"Lande" row itself as sums of its sub-rows and deletes rows of loans no
longer active. All non-repaid payment_status filters are read because the
default view hides "Défaut" loans; the sum is cross-checked against
"Fonds investis" before anything is written.

Added 2026-09-07: the whole XIRR block (Cash drag, XIRR, XIRR Intérêts,
XIRR Bonus, XIRR Cash drag, XIRR Taxes/Frais) can now ALSO be computed for a
BACKFILLED (past) month, not just the live current one - mirroring
afranga_diversification.py's/mintos_diversification.py's own backfill
ports, but simpler here since `total` is already the real period-end value
from the tax-report PDF and `all_entries` is already filtered to `end_date`,
which respects REPORT_DATE. The historical wallet balance is reconstructed
by replaying the ledger's signed transaction amounts, so `total_invested` and
both Cash drag metrics are available for backfills too. For the live current
month, the independently fetched "Fonds disponibles" snapshot remains
authoritative and is cross-checked against that replay.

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
single "XIRR Taxes/Frais" share into "XIRR Taxes" and "XIRR Frais" -
Lande has NO withholding-tax-style transaction AND no distinct fee concept
of its own, so both are hardcoded to 0.0, not computed via Shapley.

Corrected 2026-09-09: the "unclassified" catch-all (any future/
unrecognized label) used to be folded into "XIRR Taxes" - dropped, since
that's not a confirmed real tax and mislabelling it as one is incorrect.
It has never been non-zero on this account; if it ever is, `run()` now
reports each such label (log.warning + e-mail via
_report_unclassified_labels(), see shared/flow_types.py) instead of silently
attributing it to Taxes. Live re-check 2026-12-16 (244 rows): only the 7
known labels are present.

run() accepts an optional pre-built `requests.Session` (see
lande_get_session.py) for a one-shot "log in by hand, then let this take
over" flow - the env vars below are only required when calling run() with
no session (the normal scheduled/headless case).

Required env vars:
    LANDE_CF_CLEARANCE, LANDE_LANDE_SESSION, LANDE_XSRF_TOKEN
                                            -> session cookies, see
                                               lande_get_session.py
    LANDE_USER_AGENT (optional)             -> User-Agent of the browser
                                               those cookies come from
    GOOGLE_SHEET_ID, GOOGLE_CREDENTIALS     -> used to write this month's
                                               totals to the Google Sheet via
                                               fill_current_month_amounts()
                                               (see google_sheet.py)
"""

import html
import os
import re
import sys
import logging
from html.parser import HTMLParser
from datetime import date, datetime, timedelta

import fitz
import requests
from dotenv import load_dotenv

from shared.google_sheet import (
    fill_current_month_amounts,
    fill_current_month_bonus_breakdown,
    fill_geographic_repartition_uninvested_amount,
    fill_lande_loan_geo_amounts,
    fill_remaining_duration_amounts,
)
from shared.rate_sheet import fill_rate_amounts
from shared.flow_types import report_unknown_flow_types
from shared.http_session import browser_session
from shared.remaining_duration import RateWeights, base_term_from_days, overdue_months_and_days, remaining_months_and_days
from shared.report_date import get_report_date, is_current_month
from shared.retry import retry_call
from shared.weighted_average import INVESTED_BALANCE_LABEL, NON_INVESTED_BALANCE_LABEL, compute_time_weighted_average
from shared.monthly_yield_waterfall import compute_monthly_yield_shares
from shared.xirr import compute_xirr
from shared.xirr_waterfall import compute_waterfall_xirr_shares

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("lande_diversification")

TRANSACTIONS_URL = "https://lande.finance/fr/investor/transactions"
TAX_REPORT_URL = "https://lande.finance/fr/investor/transactions/tax-report"
OVERVIEW_URL = "https://lande.finance/fr/investor"
INVESTMENTS_URL = "https://lande.finance/fr/investor/investments"
LANDE_ACTIVE_PAYMENT_STATUSES = ("current", "5-30", "31-60", "60", "default")
PLATFORM_LABEL = "Lande"
TRANSACTIONS_PAGE_SIZE = 15  # confirmed via the page's own "Showing X to Y of Z" footer
# Since-inception range used by the XIRR/Cash drag block below (see module
# docstring) - well before this account's real inception (~Sept 2025), just
# needs to be far enough back to capture the entire history.
SINCE_INCEPTION_START_DATE = "01.01.2015"

_TRANSACTION_LABEL_RE = re.compile(r'class="capitalize">([^<]+)<')
_TRANSACTION_DATE_RE = re.compile(r'<p class="mt-1 m-0 text-xs text-neutral-500">([\d.]+)</p>')
_TRANSACTION_AMOUNT_RE = re.compile(r'<span class="text-(?:brand-green|rose-600)">([+-])€[\s\xa0]*([\d.,\s\xa0]+?)</span>')
_LOAN_ID_RE = re.compile(r"/fr/investors/loans/(\d+)(?:$|[/?#])")
_EURO_AMOUNT_RE = re.compile(r"€\s*(-?[\d.,\s\xa0]+)")
_TABLE_DATE_RE = re.compile(r"^\d{2}\.\d{2}\.\d{4}$")

LANDE_COUNTRY_CODES = {
    "ZA": "Afrique du Sud", "DE": "Allemagne", "AR": "Argentine",
    "AU": "Australie", "BR": "Brésil", "BG": "Bulgarie", "CA": "Canada",
    "CN": "Chine", "CY": "Chypre", "CO": "Colombie", "KR": "Corée du Sud",
    "HR": "Croatie", "DK": "Danemark", "ES": "Espagne", "EE": "Estonie",
    "US": "États-Unis", "FI": "Finlande", "FR": "France", "IN": "Inde",
    "ID": "Indonésie", "IT": "Italie", "JP": "Japon", "KZ": "Kazakhstan",
    "LV": "Lettonie", "LT": "Lituanie", "MY": "Malaisie", "MX": "Mexique",
    "NL": "Pays Bas", "PL": "Pologne", "PE": "Pérou", "CZ": "République tchèque",
    "RO": "Roumanie", "GB": "Royaume-Uni", "SE": "Suède", "TW": "Taïwan",
    "TH": "Thaïlande",
}

LANDE_CF_CLEARANCE = os.environ.get("LANDE_CF_CLEARANCE")
LANDE_LANDE_SESSION = os.environ.get("LANDE_LANDE_SESSION")
LANDE_XSRF_TOKEN = os.environ.get("LANDE_XSRF_TOKEN")

_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"

SESSION_EXPIRED_MESSAGE = (
    "Lande session looks expired or invalid (got redirected to /login or "
    "couldn't find the expected data on the page). Run "
    "`python -m diversification.lande_get_session` to log in again (it is "
    "also what the \"lande\" job of diversification-protected.yml runs)."
)


def build_session() -> requests.Session:
    return build_session_from_cookies(
        {"cf_clearance": LANDE_CF_CLEARANCE, "lande_session": LANDE_LANDE_SESSION, "XSRF-TOKEN": LANDE_XSRF_TOKEN},
        os.environ.get("LANDE_USER_AGENT") or _USER_AGENT,
    )


def build_session_from_cookies(cookies: dict, user_agent: str, languages=None) -> requests.Session:
    # cf_clearance is bound to the User-Agent of the browser that passed Cloudflare.
    s = browser_session(
        user_agent, "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8", OVERVIEW_URL, languages,
    )
    for name in ("cf_clearance", "lande_session", "XSRF-TOKEN"):
        s.cookies.set(name, cookies[name], domain=".lande.finance", path="/")
    return s


def _check_authenticated(r: requests.Response) -> None:
    if r.status_code in (401, 403) or "/login" in r.url:
        raise RuntimeError(SESSION_EXPIRED_MESSAGE)


def _parse_amount(text: str) -> float:
    cleaned = text.replace("\xa0", "").replace(" ", "").replace(",", "").strip()
    return float(cleaned)


def fetch_account_value_at_period_end(session: requests.Session, start_date: str, end_date: str) -> float:
    """Fetch the account's balance as of the END of the given period (same
    French DD.MM.YYYY dates as fetch_current_month_interest()) via the
    "Compte de résultat" tax-report PDF. See module docstring for the
    verified URL/PDF-text format."""
    params = {"search": "1", "start_date": start_date, "end_date": end_date}
    log.info("GET %s (fetching tax report PDF for %s - %s)...", TAX_REPORT_URL, start_date, end_date)
    r = session.get(TAX_REPORT_URL, params=params, timeout=30)
    log.info("GET tax-report: status=%s content-type=%s", r.status_code, r.headers.get("content-type"))
    _check_authenticated(r)
    if not r.ok:
        raise RuntimeError(f"Tax report PDF request returned status {r.status_code}")

    with fitz.open(stream=r.content, filetype="pdf") as doc:
        text = "\n".join(page.get_text() for page in doc)

    match = re.search(r"account value at the end of the period\s*\n\s*(-?[\d.,\s]+?)\s*EUR", text, re.IGNORECASE)
    if not match:
        raise RuntimeError("Could not find 'Account value at the end of the period' in the tax report PDF.")

    try:
        return _parse_amount(match.group(1))
    except ValueError:
        raise RuntimeError(f"Could not parse account value out of {match.group(1)!r}.")


def _parse_transaction_article(body: str) -> dict | None:
    """Parse one <article> block's label/date/signed-amount - see module
    docstring for the verified markup and the 7 known labels. Returns None
    if any of the 3 pieces can't be found/parsed (defensive, should not
    normally happen)."""
    label_match = _TRANSACTION_LABEL_RE.search(body)
    date_match = _TRANSACTION_DATE_RE.search(body)
    amount_match = _TRANSACTION_AMOUNT_RE.search(body)
    if not label_match or not date_match or not amount_match:
        return None

    label = html.unescape(label_match.group(1))
    try:
        entry_date = datetime.strptime(date_match.group(1), "%d.%m.%Y").date()
    except ValueError:
        return None

    sign = -1 if amount_match.group(1) == "-" else 1
    try:
        amount = sign * _parse_amount(amount_match.group(2))
    except ValueError:
        return None

    return {"date": entry_date, "label": label, "amount": amount}


def fetch_transactions(session: requests.Session, start_date: str, end_date: str) -> list:
    """Fetch EVERY transaction row (all types, not just interest) in
    [start_date, end_date] (French DD.MM.YYYY), paginating the
    transactions page (generalized 2026-08-14 from what used to be
    fetch_current_month_interest()'s inline interest-only scan - see
    fetch_current_month_interest() below and module docstring's XIRR/Cash
    drag section). Returns a list of {"date": <date>, "label": <str,
    already HTML-unescaped>, "amount": <float, already SIGNED for its real
    cash-balance impact>}."""
    entries = []
    page = 1
    previous_articles = None
    while True:
        params = {"search": "1", "start_date": start_date, "end_date": end_date, "page": page}
        log.info("GET %s (page %s, fetching transactions %s - %s)...", TRANSACTIONS_URL, page, start_date, end_date)
        r = session.get(TRANSACTIONS_URL, params=params, timeout=20)
        log.info("GET transactions page %s: status=%s", page, r.status_code)
        _check_authenticated(r)
        if not r.ok:
            raise RuntimeError(f"Transactions page returned status {r.status_code}")

        articles = r.text.split("<article")[1:]
        if not articles:
            log.info("Page %s has no transactions - stopping pagination.", page)
            break

        if articles == previous_articles:
            raise RuntimeError(f"Transactions pagination is not advancing (page {page} repeats page {page - 1}).")
        previous_articles = articles
        page_parsed = 0
        for article in articles:
            body = article.split("</article>")[0]
            parsed = _parse_transaction_article(body)
            if parsed:
                entries.append(parsed)
                page_parsed += 1
            else:
                log.warning("Could not parse a transaction article on page %s - skipping it.", page)

        log.info("Page %s: %s transaction(s), %s parsed (running total: %s).", page, len(articles), page_parsed, len(entries))

        if len(articles) < TRANSACTIONS_PAGE_SIZE:
            # Fewer than a full page's worth of rows -> this was the last page.
            break
        page += 1

    return entries


def fetch_current_month_interest(session: requests.Session, start_date: str, end_date: str) -> float:
    """Fetch the given period's (same French DD.MM.YYYY dates as
    fetch_account_value_at_period_end()) gross interest received by
    summing every "Intérêt"-labelled entry's amount from fetch_transactions()."""
    entries = fetch_transactions(session, start_date, end_date)
    gross_interest = sum(e["amount"] for e in entries if _is_interest(e["label"]))
    return round(gross_interest, 2)


def _is_deposit(label: str) -> bool:
    return "dépôt" in label.lower() or "depot" in label.lower()


def _is_withdrawal(label: str) -> bool:
    return "retrait" in label.lower()


def _is_bonus(label: str) -> bool:
    """Real (not hypothetical) transaction types on this account -
    "Bonus d'affiliation" and "Bonus de parrainage" (confirmed live
    2026-08-14, see module docstring) - matched by the generic "bonus"
    keyword so any future bonus-style label is also caught (plus "cashback",
    since the overview page advertises cashback campaigns)."""
    l = label.lower()
    return "bonus" in l or "cashback" in l


def _is_interest(label: str) -> bool:
    return "intér" in label.lower() or "inter" in label.lower()


def _is_known_internal_movement(label: str) -> bool:
    """"Principal" (repaid principal) / "Investissement" (money moved into
    a loan) - internal movements between cash and the invested portfolio,
    already reflected via the running balance used by
    compute_average_idle_cash(), never external cashflows for XIRR."""
    l = label.lower()
    return "principal" in l or "investissement" in l


def _report_unclassified_labels(entries: list) -> None:
    unknown = {}
    for e in entries:
        label = e["label"]
        if (_is_interest(label) or _is_deposit(label) or _is_withdrawal(label) or _is_bonus(label)
                or _is_known_internal_movement(label)):
            continue
        stats = unknown.setdefault(label, [0, 0.0])
        stats[0] += 1
        stats[1] += e["amount"]
    report_unknown_flow_types("Lande", {
        k: f"{count} ligne(s), {total:.2f} EUR - non attribué à un poste XIRR/rendement"
        for k, (count, total) in unknown.items()
    })


def compute_average_idle_cash(entries: list, start_date, end_date) -> float:
    """Day-weighted average uninvested-cash/wallet balance over
    [start_date, end_date] (date objects), reconstructed from scratch off
    every transaction's own signed `amount` - same trick as
    loanch_diversification.py's equivalent (Lande has no separate
    "balance" field per transaction, unlike Mintos/PeerBerry). Since
    fetch_transactions() is always called back to
    SINCE_INCEPTION_START_DATE (i.e. real account inception, see module
    docstring), the running balance can simply start at 0 on the day of
    the account's very first transaction."""
    daily_deltas: dict = {}
    for entry in entries:
        entry_date = entry.get("date")
        if entry_date is None or entry_date > end_date:
            continue
        daily_deltas[entry_date] = daily_deltas.get(entry_date, 0.0) + entry["amount"]

    if not daily_deltas:
        return 0.0

    running_balance = 0.0
    total_balance = 0.0
    day_count = 0
    current = min(daily_deltas)
    while current <= end_date:
        running_balance += daily_deltas.get(current, 0.0)
        if current >= start_date:
            total_balance += running_balance
            day_count += 1
        current += timedelta(days=1)

    if day_count == 0:
        return running_balance
    return total_balance / day_count


def wallet_balance_as_of(entries: list, end_date) -> float:
    """Reconstruct the wallet balance immediately after ``end_date``."""
    return sum(
        entry["amount"]
        for entry in entries
        if entry.get("date") is not None and entry["date"] <= end_date
    )


def _outstanding_delta_for_entry(entry: dict) -> float:
    """Signed change to the INVESTED principal ("outstanding") one
    transaction row represents - reuses the same "Principal"/
    "Investissement" label classification as
    _is_known_internal_movement() above (the only 2 known label kinds
    that move money between the wallet and an active loan investment).
    `amount` is already signed for its cash-balance impact (see
    fetch_transactions()'s docstring) - "Investissement" debits the
    wallet to fund a loan (amount negative) and "Principal" (repaid
    principal) credits it back (amount positive), so in both cases the
    outstanding-principal effect is the exact MIRROR of the cash effect,
    same convention as loanch_diversification._outstanding_delta_for_entry().
    Every other label (Dépôt/Retrait/Intérêt/Bonus) only ever touches the
    wallet, never outstanding -> 0."""
    if _is_known_internal_movement(entry.get("label") or ""):
        return -entry["amount"]
    return 0.0


def compute_average_balances(
    entries: list, start_date, end_date,
    invested_closing_anchor: float = None, non_invested_closing_anchor: float = None,
) -> tuple:
    """Day-weighted average INVESTED ("outstanding") and NON-INVESTED
    (wallet cash) balances over [start_date, end_date] (`date` objects) -
    for the "solde moyen pondéré investi"/"solde moyen pondéré non
    investi" Sheet rows (added 2026-09-08). Reuses the SAME per-entry
    classifiers as compute_average_idle_cash()/_outstanding_delta_for_entry()
    above, just fed into the generic shared day-weighted-average helper.
    `entries` is expected to cover the account's FULL history (see
    SINCE_INCEPTION_START_DATE).

    Without an anchor, both averages are rebuilt from account inception
    (opening_balance=0.0), with no cross-check against a real balance.
    When `invested_closing_anchor`/`non_invested_closing_anchor` are given
    (derived from the real LIVE `total`/`available_funds` figures - `total`
    is a genuine historical figure for ANY period via the tax-report PDF,
    but `available_funds` ("Fonds disponibles") is LIVE-only, so both are
    only ever passed for the real current month), the period's own events
    are replayed BACKWARDS from that real value instead, bounding any
    drift risk to just this month's own entries.
    """
    invested_events = []
    non_invested_events = []
    for entry in entries:
        entry_date = entry.get("date")
        if entry_date is None:
            continue
        invested_events.append((entry_date, _outstanding_delta_for_entry(entry)))
        non_invested_events.append((entry_date, entry["amount"]))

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


def _fetch_overview_fund(session: requests.Session, label: str) -> float:
    r = session.get(OVERVIEW_URL, timeout=20)
    _check_authenticated(r)
    if not r.ok:
        raise RuntimeError(f"Investor overview page returned status {r.status_code}")

    match = re.search(re.escape(label) + r".*?€[\s\xa0]*([\d.,\s\xa0]+?)\s*</dd>", r.text, re.DOTALL)
    if not match:
        raise RuntimeError(f"Could not find {label!r} on the investor overview page.")

    return _parse_amount(match.group(1))


def fetch_available_funds(session: requests.Session) -> float:
    """Fetch the uninvested cash balance ("non investi") from the investor
    overview page's "Fonds disponibles" figure (verified live 2026-08-10):
    `GET /fr/investor` renders a "Valeur du compte" card with
    `id="total_balance"` (always-CURRENT, see module docstring) followed by
    a `<dl>` breaking it down into "Fonds disponibles" (uninvested cash) /
    "Fonds investis" / "Fonds réservés", which sum back to total_balance."""
    return _fetch_overview_fund(session, "Fonds disponibles")


class _InvestmentTableParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "tr":
            self.row = {"cells": [], "links": []}
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []
            self.row["cells"].append(self.cell)
        elif tag == "a" and self.row is not None:
            href = attributes.get("href")
            if href:
                self.row["links"].append(href)

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th"):
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.row["cells"] = [" ".join("".join(cell).split()) for cell in self.row["cells"]]
            self.rows.append(self.row)
            self.row = None


def fetch_active_loan_geo_amounts(session: requests.Session) -> tuple:
    """Fetch current Lande investments as ``(loan_amounts, loan_statuses, due_dates)``
    where ``loan_amounts`` is ``loan id -> country -> remaining principal``,
    ``loan_statuses`` is ``loan id -> payment_status filter`` and ``due_dates``
    is ``loan id -> "Paiement à venir" date`` (the missed payment's date for a
    late/defaulted loan).
    The site's current-investments table contains
    one parent row per loan followed by one detail row per investment
    contract; several contracts for the same loan are summed together.
    """
    loan_amounts = {}
    loan_statuses = {}
    due_dates = {}
    parent_rows = 0
    # Le tableau par défaut masque les prêts « Défaut » (vérifié en live) : on parcourt chaque filtre actif.
    for payment_status in LANDE_ACTIVE_PAYMENT_STATUSES:
        url = f"{INVESTMENTS_URL}?payment_status={payment_status}"
        log.info("GET %s (fetching investments for geographic breakdown)...", url)
        response = session.get(url, timeout=30)
        log.info("GET investments (%s): status=%s", payment_status, response.status_code)
        _check_authenticated(response)
        if not response.ok:
            raise RuntimeError(f"Lande investments page returned status {response.status_code}")
        page_amounts = {}
        parent_rows += _parse_investments_page(response.text, page_amounts, due_dates)
        loan_amounts.update(page_amounts)
        # Le filtre « current » liste aussi les prêts en retard : les filtres suivants, plus précis, écrasent son statut.
        for loan_id in page_amounts:
            loan_statuses[loan_id] = payment_status

    invested_funds = _fetch_overview_fund(session, "Fonds investis")
    parsed_total = sum(amount for countries in loan_amounts.values() for amount in countries.values())
    if abs(parsed_total - invested_funds) > 0.10:
        raise RuntimeError(
            f"Lande loans total {parsed_total:.2f} EUR != 'Fonds investis' {invested_funds:.2f} EUR - "
            "répartition non mise à jour pour ne supprimer aucune ligne à tort."
        )

    log.info(
        "Lande current investments: %d loan row(s), %d loan(s) with remaining principal (%.2f EUR).",
        parent_rows, len(loan_amounts), parsed_total,
    )
    return loan_amounts, loan_statuses, due_dates

def _fetch_loan_page(session: requests.Session, loan_id: str) -> str:
    response = session.get(f"https://lande.finance/fr/investors/loans/{loan_id}", timeout=30)
    _check_authenticated(response)
    response.raise_for_status()
    response.encoding = "utf-8"
    return response.text


def _parse_loan_maturity_date(page_html: str) -> date | None:
    parser = _InvestmentTableParser()
    parser.feed(page_html)
    dates = [
        datetime.strptime(row["cells"][1], "%d.%m.%Y").date()
        for row in parser.rows
        if len(row["cells"]) >= 5 and row["cells"][0].isdigit() and _TABLE_DATE_RE.match(row["cells"][1])
    ]
    return max(dates) if dates else None


_LOAN_RATE_RE = re.compile(r"Taux d'int[ée]r[êe]t\s*([\d]+(?:[.,]\d+)?)\s*%", re.IGNORECASE)


def _parse_loan_rate(page_html: str) -> float | None:
    """Annual interest rate (%) of a loan from its "Taux d'intérêt 13%" line (verified live 2026-10-26)."""
    text = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page_html)))
    match = _LOAN_RATE_RE.search(text.replace("’", "'"))
    return float(match.group(1).replace(",", ".")) if match else None


_LOAN_TERM_RE = re.compile(r"\bTerme\s*(\d+)\s*(m|mois|months?|j|jours?|d|days?)\b", re.IGNORECASE)


def _parse_loan_base_term(page_html: str) -> tuple | None:
    """Base term (months, days) of a loan from its "Terme 12m" line (verified live 2026-10-26); None if absent."""
    text = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page_html)))
    match = _LOAN_TERM_RE.search(text)
    if not match:
        return None
    value, unit = int(match.group(1)), match.group(2).lower()
    return (value, 0) if unit.startswith("m") else base_term_from_days(value)


def fetch_loan_maturity_date(session: requests.Session, loan_id: str) -> date | None:
    """Maturity date of a loan: the last date of the payment schedule
    ("Calendrier" table: # | Date | Principal | ...) on its project page
    /fr/investors/loans/<id> (verified live 2026-10-16; the investments
    table itself only shows the next payment). None if no schedule found."""
    return _parse_loan_maturity_date(_fetch_loan_page(session, loan_id))


def aggregate_remaining_durations(
    session: requests.Session, loan_amounts: dict, today: date, loan_statuses: dict | None = None, due_dates: dict | None = None,
    rates: RateWeights | None = None,
) -> dict:
    """Group loans by loan id (same key as the geographic breakdown rows),
    then by remaining term as of `today` (months, days):
    {loan_id: {(months, days): remaining principal}}. A loan that is late
    (any payment_status other than "current") or in default ("default") is
    grouped by how long ago its missed payment was due (the "Paiement à
    venir" date Lande shows) instead - see overdue_months_and_days().
    Loans whose maturity can't be determined are skipped (with a warning).
    `rates` (optional) collects each loan's interest rate (%) from its project page."""
    loan_statuses = loan_statuses or {}
    due_dates = due_dates or {}
    result = {}
    for loan_id, countries in loan_amounts.items():
        amount = sum(countries.values())
        status = loan_statuses.get(loan_id, "current")
        term = None
        page_html = None
        if status != "current" and loan_id in due_dates:
            term = overdue_months_and_days(today, due_dates[loan_id], default=status == "default")
        if term is None:
            try:
                page_html = _fetch_loan_page(session, loan_id)
                maturity = _parse_loan_maturity_date(page_html)
            except Exception:
                log.exception("Failed to fetch the maturity date of Lande loan %s.", loan_id)
                maturity = None
            if maturity is None:
                log.warning("No maturity date found for Lande loan %s (%.2f EUR) - skipped.", loan_id, amount)
                continue
            term = remaining_months_and_days(today, maturity)
        durations = result.setdefault(loan_id, {})
        durations[term] = durations.get(term, 0.0) + amount
        if rates is not None:
            try:
                if page_html is None:
                    page_html = _fetch_loan_page(session, loan_id)
                rates.add(
                    loan_id, term, amount, _parse_loan_rate(page_html),
                    base_term=_parse_loan_base_term(page_html),
                )
            except Exception:
                log.exception("Failed to fetch the interest rate of Lande loan %s.", loan_id)
    return result


def _parse_investments_page(page_html: str, loan_amounts: dict, due_dates: dict | None = None) -> int:
    """Ajoute dans `loan_amounts` les prêts non remboursés de la page ; retourne le nombre de lignes prêt.
    Si `due_dates` est fourni, y consigne la date « Paiement à venir » de chaque prêt (pour un prêt en
    retard ou en défaut, c'est la date du paiement manqué)."""
    parser = _InvestmentTableParser()
    parser.feed(page_html)
    current_loan = None
    parent_rows = 0

    def save_current_loan():
        if current_loan and current_loan["amount"] > 0:
            loan_amounts[current_loan["id"]] = {
                current_loan["country"]: current_loan["amount"]
            }
            if due_dates is not None and current_loan["due"]:
                due_dates[current_loan["id"]] = current_loan["due"]

    for row in parser.rows:
        loan_id = next(
            (match.group(1) for link in row["links"] if (match := _LOAN_ID_RE.search(link))),
            None,
        )
        if loan_id:
            save_current_loan()
            parent_rows += 1
            cells = row["cells"]
            status = cells[3].casefold() if len(cells) > 3 else ""
            country_code = cells[4].strip().upper() if len(cells) > 4 else ""
            if "rembours" in status:
                current_loan = None
                continue
            due_text = cells[5].strip() if len(cells) > 5 else ""
            current_loan = {
                "id": loan_id,
                "country": LANDE_COUNTRY_CODES.get(country_code, ""),
                "amount": 0.0,
                "due": datetime.strptime(due_text, "%d.%m.%Y").date() if _TABLE_DATE_RE.match(due_text) else None,
            }
            if country_code and not current_loan["country"]:
                log.warning("Unknown Lande country code %r for loan %s.", country_code, loan_id)
            continue

        if current_loan is None or len(row["cells"]) <= 3:
            continue
        if not any("contrat" in cell.casefold() for cell in row["cells"]):
            continue
        amount_match = _EURO_AMOUNT_RE.search(row["cells"][3])
        if amount_match:
            try:
                current_loan["amount"] += _parse_amount(amount_match.group(1))
            except ValueError:
                log.warning("Could not parse remaining principal for Lande loan %s.", current_loan["id"])

    save_current_loan()
    return parent_rows


def run(session: requests.Session | None = None) -> None:
    """Runs the full fetch + Google Sheet write.

    `session` lets a caller hand off an already-authenticated
    `requests.Session` (e.g. lande_get_session.py, right after a real
    manual login) instead of building one from the LANDE_CF_CLEARANCE/
    LANDE_LANDE_SESSION/LANDE_XSRF_TOKEN env vars - useful for a one-shot
    "log in by hand, then let the automation take over" flow. When
    omitted (the normal scheduled-run case), falls back to the env-var-
    based session as before.
    """
    if session is None:
        if not LANDE_CF_CLEARANCE or not LANDE_LANDE_SESSION or not LANDE_XSRF_TOKEN:
            log.error(
                "LANDE_CF_CLEARANCE, LANDE_LANDE_SESSION and LANDE_XSRF_TOKEN "
                "environment variables are required. %s",
                SESSION_EXPIRED_MESSAGE,
            )
            sys.exit(1)
        session = build_session()

    log.info("Starting Lande diversification run (pure HTTP, no Playwright).")

    report_date = get_report_date()
    start_date = report_date.replace(day=1).strftime("%d.%m.%Y")
    end_date = report_date.strftime("%d.%m.%Y")

    try:
        total = fetch_account_value_at_period_end(session, start_date, end_date)
    except Exception:
        log.exception("Failed to fetch Lande account value at period end.")
        sys.exit(1)

    log.info("Account value at period end (%s - %s): %.2f EUR", start_date, end_date, total)

    try:
        gross_interest_received = retry_call(
            lambda: fetch_current_month_interest(session, start_date, end_date), "this month's interest"
        )
    except Exception:
        log.exception("Failed to fetch Lande this month's interest - aborting rather than writing 0 to the Sheet.")
        sys.exit(1)

    log.info("This month's gross interest received: %.2f EUR", gross_interest_received)

    amounts = {
        "total": total,
        "gross_interest_received": gross_interest_received,
        "net_interest_received": gross_interest_received,
        "withholding_tax": 0.0,
        "bonus_cashback_contest": 0.0,
    }
    log.info("Amounts to write: %s", amounts)

    # No skip_total here (unlike every other *_diversification.py): "total"
    # already comes from the tax-report PDF for the SAME requested period
    # (see module docstring), so it's a real historical figure for a
    # REPORT_DATE-backfilled month too, not just a live snapshot.
    fill_current_month_amounts(platform=PLATFORM_LABEL, amounts=amounts)

    current_month = is_current_month()

    # "non investi" ("Fonds disponibles") et les prêts actifs sont des relevés LIVE (sans date) : mois courant uniquement.
    # La ligne "Lande" est une formule de somme de ses sous-lignes, gérée par fill_lande_loan_geo_amounts.
    available_funds = None
    if current_month:
        active_loan_amounts = None
        try:
            active_loan_amounts, loan_statuses, loan_due_dates = fetch_active_loan_geo_amounts(session)
            # Pas de statuts : retards/défauts ne sont plus rangés en sections ici, ils sont dans l'onglet "durée".
            geo_issues = fill_lande_loan_geo_amounts(active_loan_amounts)
            for issue in geo_issues:
                log.warning("Lande geographic breakdown: %s", issue)
        except Exception:
            log.exception("Failed to fetch/update Lande's active-loan geographic breakdown.")

        # Own try/except: the "durée" tab is a secondary view, its failure
        # must not fail the whole run.
        if active_loan_amounts is not None:
            try:
                rates = RateWeights()
                fill_remaining_duration_amounts(
                    PLATFORM_LABEL,
                    aggregate_remaining_durations(session, active_loan_amounts, report_date, loan_statuses, loan_due_dates, rates),
                    platform_level=True,
                    projects=True,
                    rates=rates,
                )
            except Exception:
                log.exception("Failed to update the 'durée' sheet for Lande.")
            else:
                try:
                    fill_rate_amounts(PLATFORM_LABEL, rates, platform_level=True, projects=True)
                except Exception:
                    log.exception("Failed to update the 'taux' sheet for Lande.")

        try:
            available_funds = fetch_available_funds(session)
            fill_geographic_repartition_uninvested_amount(PLATFORM_LABEL, available_funds)
        except Exception:
            log.exception("Failed to fetch/update Lande's 'non investi' row.")

    # Since-inception XIRR (money-weighted return) + this month's/that
    # backfilled month's Cash drag + the XIRR Bonus/Cash drag/Taxes-Frais/
    # Intérêts pie-chart shares - see module docstring for the scraped
    # transaction ledger this is built from. Added 2026-09-07: this now ALSO
    # runs for a backfilled (past) month, not just the live current one -
    # `total` (from the tax-report PDF) and `all_entries` (already filtered
    # to `end_date`, which respects REPORT_DATE) are BOTH already real
    # historical figures for any requested period, unlike Afranga/Mintos
    # which need a dedicated reconstruction - only Cash drag/XIRR Cash drag
    # stay current-month-only below, since they need the LIVE-only
    # `available_funds` ("Fonds disponibles" has no date param).
    today_date = report_date
    all_entries = None
    try:
        log.info("Fetching the since-inception transaction ledger (%s - %s)...", SINCE_INCEPTION_START_DATE, end_date)
        all_entries = fetch_transactions(session, SINCE_INCEPTION_START_DATE, end_date)
    except Exception:
        log.exception("Failed to fetch the transaction ledger - XIRR/Cash drag will not be updated.")

    wallet_balance_as_of_end = None
    if all_entries is not None:
        wallet_balance_as_of_end = wallet_balance_as_of(all_entries, today_date)
        if available_funds is not None and abs(wallet_balance_as_of_end - available_funds) > 0.05:
            log.warning(
                "Reconstructed Lande wallet balance %.2f EUR differs from live available funds %.2f EUR.",
                wallet_balance_as_of_end,
                available_funds,
            )

    # Day-weighted average invested/non-invested balances (new Sheet rows
    # "solde moyen pondéré investi"/"non investi", added 2026-09-08) -
    # computed whenever all_entries is available, independent of
    # current_month, so this also works for a REPORT_DATE-backfilled past
    # month. Uses the REAL number of days in the period, never a
    # hardcoded 30.
    avg_invested_balance = None
    avg_non_invested_balance = None
    if all_entries is not None:
        month_start_date = today_date.replace(day=1)
        avg_invested_balance, avg_non_invested_balance = compute_average_balances(
            all_entries, month_start_date, today_date,
            invested_closing_anchor=(total - available_funds) if current_month and available_funds is not None else None,
            non_invested_closing_anchor=available_funds if current_month else None,
        )
        log.info(
            "Solde moyen pondéré - investi: %.2f EUR, non investi: %.2f EUR (%s to %s).",
            avg_invested_balance, avg_non_invested_balance, month_start_date, today_date,
        )

    total_invested = (
        total - (available_funds if available_funds is not None else wallet_balance_as_of_end)
        if available_funds is not None or wallet_balance_as_of_end is not None
        else None
    )

    xirr_value = None
    signed_cashflows = None
    bonus_xirr_contribution = None
    since_inception_date = None
    lifetime_bonus = 0.0
    lifetime_interest = None
    taxes_xirr_contribution = 0.0  # Lande has no confirmed withholding-tax transaction type, see module docstring - genuinely 0, not a placeholder.
    frais_xirr_contribution = 0.0  # Lande has no distinct fee concept, see module docstring - genuinely 0, not a placeholder.
    interest_xirr_contribution = None
    rendement_brut_value = None
    monthly_yield_shares: dict = {}
    monthly_bonus = 0.0
    if all_entries:
        signed_cashflows = []
        deposit_dates = []
        for entry in all_entries:
            label = entry["label"]
            # `amount` is already signed for its cash-balance impact
            # (deposit positive, withdrawal negative) - negate for
            # XIRR's own convention (money going INTO the platform is
            # negative, money coming back OUT is positive).
            if _is_deposit(label):
                signed_cashflows.append((entry["date"], -entry["amount"]))
                deposit_dates.append(entry["date"])
            elif _is_withdrawal(label):
                signed_cashflows.append((entry["date"], -entry["amount"]))
            elif _is_bonus(label):
                lifetime_bonus += entry["amount"]
                if entry["date"] >= month_start_date:
                    monthly_bonus += entry["amount"]

        since_inception_date = min(deposit_dates) if deposit_dates else None
        signed_cashflows.append((today_date, total))

        xirr_value = compute_xirr(signed_cashflows)
        if xirr_value is None:
            log.warning("Could not compute XIRR from %d cashflow(s) - XIRR row will not be updated.", len(signed_cashflows) - 1)
        else:
            log.info(
                "Computed since-inception XIRR as of %s: %.2f%% (%d deposit/withdrawal cashflow(s), total value %.2f EUR).",
                today_date, xirr_value * 100, len(signed_cashflows) - 1, total,
            )

            # XIRR Intérêts only needs `total`/`all_entries` (not the
            # live-only `total_invested`) - computed here (moved
            # 2026-09-07 out of the Cash drag guard below) so it's still
            # available for a backfilled month with no live
            # `available_funds`. "XIRR Taxes" stays hardcoded 0.0 (no
            # withholding-tax-style transaction has ever been observed on
            # this account, see module docstring); any future/unrecognized
            # label (none of the 7 known ones) is tracked as
            # "unclassified" and only logged as a warning if ever
            # non-zero, NOT folded into Taxes (corrected 2026-09-09 - see
            # module docstring).
            if since_inception_date is not None:
                lifetime_interest = sum(e["amount"] for e in all_entries if _is_interest(e["label"]))
                _report_unclassified_labels(all_entries)

                # Waterfall decomposition (switched from Shapley
                # 2026-09-09, see shared/xirr_waterfall.py's module
                # docstring for why) - here computed WITHOUT Cash drag
                # (missed_earnings isn't known yet at this point) when
                # total_invested isn't available; overridden by a full
                # 4-step waterfall further below whenever Cash drag CAN
                # be computed.
                steps = [
                    ("XIRR Intérêts", lifetime_interest),
                    ("XIRR Bonus", lifetime_bonus),
                ]
                waterfall_shares = compute_waterfall_xirr_shares(
                    signed_cashflows[:-1], today_date, total, steps,
                    log=log, log_context="Lande (no cash drag)",
                )
                bonus_xirr_contribution = waterfall_shares.get("XIRR Bonus")
                interest_xirr_contribution = waterfall_shares.get("XIRR Intérêts")
                log.info(
                    "XIRR Waterfall shares (since-inception, no cash drag): %r",
                    {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
                )

    # Cash drag/Rendements % brut's DENOMINATOR uses the PREVIOUS calendar
    # month's average balances, not this month's - added 2026-09-15. Lande
    # pays interest with a one-month lag (a given month's accrued interest
    # is only credited/visible the FOLLOWING month), so the interest
    # actually received this month (gross_interest_received) was earned by
    # whatever capital was invested during the PRIOR month, not this one.
    # The NUMERATOR (gross_interest_received/bonus below) deliberately
    # stays on THIS month. Deliberately a SEPARATE pair of averages from
    # avg_invested_balance/avg_non_invested_balance above (which stays
    # THIS month - it feeds the standalone "solde moyen pondéré" Sheet
    # rows, unrelated to this fix). No anchors are passed: the live
    # balances are only a valid anchor for TODAY, not for the end of the
    # previous month. The lifetime XIRR Cash drag share below still uses
    # total_invested (no lifetime-average equivalent exists).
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

    cash_drag_brut_value = None
    cash_drag_net_value = None
    cash_drag_xirr_contribution = None
    if all_entries is not None and avg_invested_prev_month is not None and avg_invested_prev_month > 0:
        cash_weight = avg_non_invested_prev_month / (avg_non_invested_prev_month + avg_invested_prev_month)
        monthly_yield_rate = gross_interest_received / avg_invested_prev_month
        cash_drag_brut_value = cash_weight * monthly_yield_rate
        # Lande has no confirmed withholding-tax transaction type (see
        # module docstring) - net interest equals gross here, so "Cash
        # drag net" is identical to "Cash drag brut", not a placeholder.
        cash_drag_net_value = cash_drag_brut_value
        log.info(
            "Computed Cash drag: brut=net=%.2f%% (avg idle cash %.2f EUR, cash weight %.2f%%, monthly yield %.2f%%).",
            cash_drag_brut_value * 100, avg_non_invested_prev_month, cash_weight * 100, monthly_yield_rate * 100,
        )

        # Monthly gross-yield waterfall ("Rendements % brut" block, added
        # 2026-09-14) - the non-annualized, this-month-only sibling of the
        # since-inception XIRR waterfall below. See
        # shared/monthly_yield_waterfall.py's module docstring for why
        # this is a plain division (no IRR-solving needed). Lande has no
        # confirmed withholding-tax transaction type or distinct fee
        # concept (both brut % hardcoded 0.0, same reasoning as
        # taxes_xirr_contribution/frais_xirr_contribution above).
        avg_total_balance_month = avg_invested_prev_month + avg_non_invested_prev_month
        missed_earnings_month = cash_drag_brut_value * avg_total_balance_month
        monthly_yield_steps = [
            ("Intérêts brut %", gross_interest_received + missed_earnings_month),
            ("Cash drag brut %", -missed_earnings_month),
            ("Bonus brut %", monthly_bonus),
            ("Frais brut %", 0.0),
            ("Taxes brut %", 0.0),
        ]
        monthly_yield_shares = compute_monthly_yield_shares(
            avg_total_balance_month, monthly_yield_steps, log=log, log_context="Lande",
        )
        rendement_brut_value = sum(v for v in monthly_yield_shares.values() if v is not None)
        log.info(
            "Monthly gross-yield waterfall shares: Rendements %% brut=%.2f%% %r",
            rendement_brut_value * 100, {k: round(v * 100, 4) for k, v in monthly_yield_shares.items() if v is not None},
        )

        if (xirr_value is not None and signed_cashflows is not None and since_inception_date is not None
                and lifetime_interest is not None and total_invested is not None and total_invested > 0):
            avg_idle_cash_lifetime = compute_average_idle_cash(all_entries, since_inception_date, today_date)
            # Time-weighted like the idle cash: end-of-period balance understates the yield on a fast-growing account.
            avg_invested_lifetime = compute_average_balances(all_entries, since_inception_date, today_date)[0]
            if avg_invested_lifetime is None or avg_invested_lifetime <= 0:
                avg_invested_lifetime = total_invested
            cash_weight_lifetime = avg_idle_cash_lifetime / (avg_idle_cash_lifetime + avg_invested_lifetime)
            lifetime_yield_rate = lifetime_interest / avg_invested_lifetime
            cash_drag_lifetime_total = cash_weight_lifetime * lifetime_yield_rate
            missed_earnings = cash_drag_lifetime_total * (avg_idle_cash_lifetime + avg_invested_lifetime)

            _report_unclassified_labels(all_entries)

            # Waterfall decomposition (switched from Shapley 2026-09-09,
            # see shared/xirr_waterfall.py's module docstring for why) -
            # full 3-step walk, overriding the 2-step (no cash drag)
            # partial result computed further above. "XIRR Taxes"/"XIRR
            # Frais" stay hardcoded 0.0 (Lande has no confirmed tax or fee
            # concept, see module docstring) - not part of the steps.
            steps = [
                ("XIRR Intérêts", lifetime_interest + missed_earnings),
                ("XIRR Cash drag", -missed_earnings),
                ("XIRR Bonus", lifetime_bonus),
            ]
            waterfall_shares = compute_waterfall_xirr_shares(
                signed_cashflows[:-1], today_date, total, steps,
                log=log, log_context="Lande",
            )
            bonus_xirr_contribution = waterfall_shares.get("XIRR Bonus")
            cash_drag_xirr_contribution = waterfall_shares.get("XIRR Cash drag")
            interest_xirr_contribution = waterfall_shares.get("XIRR Intérêts")
            log.info(
                "XIRR Waterfall shares (since-inception, avg idle cash %.2f EUR, missed earnings ~%.2f EUR): %r",
                avg_idle_cash_lifetime, missed_earnings, {k: round(v * 100, 4) for k, v in waterfall_shares.items() if v is not None},
            )

    # "Cash drag"/"XIRR" and the XIRR Bonus/Cash drag/Taxes-Frais/
    # Intérêts pie-chart shares sit further below Lande's block (rows
    # already added by the user, verified live at rows 242-246 under
    # "Lande"), past "Bonus"/"cashback"/"Rendements %". Only included
    # when actually computed.
    # UPDATED 2026-08-19: "XIRR Intérêts" sits right after "XIRR
    # Taxes/Frais" (mirrors Loanch's/Mintos's/Bienprêter's/Afranga's/
    # Iuvo's/Lendermarket's own block layout) - this pushes the block
    # one row taller than it was before, so max_rows is bumped 12 -> 13
    # to keep the search bounded before the next platform block.
    # IMPORTANT: a "XIRR Intérêts" row must exist in the Lande block on
    # the sheet itself (right after "XIRR Taxes/Frais") for this new
    # value to actually land somewhere - this script fills an existing
    # row by label, it doesn't insert new labelled rows into this
    # block.
    bonus_breakdown = {}
    if all_entries is not None:
        bonus_breakdown["Bonus"] = round(monthly_bonus, 2)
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


if __name__ == "__main__":
    run()