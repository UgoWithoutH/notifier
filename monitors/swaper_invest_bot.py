"""Swaper investment bot.

Logs into swaper.com in the real Google Chrome with a persistent profile, driven by Playwright (see
open_swaper_page(): Chrome must be installed, and a window opens when run locally), fetches the available loans and the
uninvested account balance via the site's own API (using the authenticated
browser session so cookies are sent automatically), and invests it in the
manual loans available (see below). The only email is a recap, sent when an
investment was attempted this run or an error occurred after the login (a failed
login sends none: swaper-invest-bot.yml retries it once on another runner).

Required env vars:
    SWAPER_EMAIL, SWAPER_PASSWORD          -> Swaper account credentials
    SMTP_HOST, SMTP_USER, SMTP_PASSWORD,   -> outgoing mail server
    EMAIL_TO                               -> notification recipient
Optional:
    SMTP_PORT (default 587), EMAIL_FROM (default SMTP_USER)
    SWAPER_TOTP_SECRET                     -> base32 secret used to set up
                                               Google Authenticator, needed
                                               if 2FA is enabled on the account
    SWAPER_CRON_JOB_ID                     -> cron-job.org job id: used to
                                               speed up/slow down the external
                                               trigger's own schedule based on
                                               balance (see ensure_schedule_interval())

REAL auto-invest bot (added 2026-07-25, explicit user decision - real money,
no more click-and-abort safety net): does a SINGLE discovery+invest pass per
run, same principle as lendermarket_invest_bot.py's invest_selected_lenders()
(removed 2026-09-10, was previously a continuous in-run loop added
2026-08-01 - explicit user request to drop it: "je ne veux pas de boucle qui
check en boucle"). If nothing is available/investable this run, the run
simply stops and the next externally-triggered run (cron-job.org) checks
again - no waiting/retrying inside the same process. If an unexpected error
occurs anywhere during login/discovery/investing, the bot stops immediately
(never keeps retrying blindly) and, once logged in, the run's summary email is STILL sent at
the end no matter what (with the error included in its body) - see
`run_error` in `run()`.
For each available loan (in listing
order), it fills the row's amount input with min(money left, loan's own
amount) and clicks its real "+" icon - a REAL click that really reaches
Swaper's server (nothing is blocked/aborted anymore). The real request AND
response of each investment call are passively captured by the already-
registered `_record_api_response()` listener. A summary
(shared.notifier.send_swaper_investment_summary_email()) is emailed every
time at least one investment was attempted (not one-time - real money moves
every time). Swaper DOES show a `#loan-confirmation-slider` confirmation
modal after clicking "+" (first observed 2026-08-01 - the module used to
assume no such modal existed) - `_invest_available_loans()` now clicks its
real "Confirm" button too (explicit user decision 2026-08-01: "le bot doit
investir", real money) instead of stopping there. If the modal's "Confirm"
button can't be found/clicked, or any other unrecognized UI appears,
investing still stops immediately rather than guessing, and the modal's
HTML is included in the summary for manual review.

CURRENT BEHAVIOR (supersedes every sheet/split description below): the robot
is configured entirely by the "config robots" Google Sheet (see
shared/robot_config.py: active originators, min/max rate, per-country and
per-originator caps in % of balance + invested, min/max amount per
investment, equal split flag), with already-invested amounts read from
"Répartition géographique" (shared.google_sheet.get_geo_platform_snapshot()).
The investment amounts of a run come from robot_config.plan_allocations();
the functions/sheet readers named below that no longer exist
(get_selected_swaper_loan_originators(), get_swaper_min_interest_rate(),
get_swaper_country_allocations(), get_swaper_originator_caps(),
_compute_swaper_loan_shares()) are kept in this text for history only.

Per-originator filtering + budget split (added 2026-07-25, same day, per
explicit user request - mirrors the PeerBerry/Lendermarket "x" flag
convention in the Google Sheet): instead of investing into the aggregate/
unfiltered loan list, only the loan originators flagged with "x" in the
Google Sheet (shared.google_sheet.get_selected_swaper_loan_originators(),
reading the block between the "Swaper" and "Crowdlending savings" cells)
are considered. Each selected originator is checked individually for
CURRENT loan availability via `fetch_loans_for_originator()`, which uses
swaper.com's own "Loan originators" filter - NOT by driving the site's
custom JS multiselect dropdown widget (reverse-engineering its click/
toggle behaviour turned out to be unreliable - see repo memory), but by
intercepting the page's own outgoing `/rest/public/loans` request via
`page.route()` and rewriting its JSON body to add
`"groups": [originator_name]` before letting it through unmodified
otherwise (confirmed via real DevTools captures, provided directly by the
user, that the endpoint accepts the originator's plain display name
directly - not an opaque id). The available balance is then split EVENLY
across only the originators that currently have >=1 loan available (see
`_split_budget_across_available_originators()`: 1 originator with loans ->
gets the full balance, 2 -> 50/50 each, etc. - per explicit user spec), and
`_invest_available_loans()` is called once per such originator with its
own budget cap.

Per-loan share computation, no sub-minimum leftover (added 2026-07-25,
same day, explicit user request - "je ne veux pas de reste < 10e"):
within one originator's own budget, loans are no longer filled greedily
in listing order (which could strand an unusable remainder below
MIN_INVESTMENT_AMOUNT once the last loan couldn't fully absorb what was
left). `_compute_swaper_loan_shares()` (same algorithm as the former
`_compute_loan_shares()` of lendermarket_invest_bot.py, since removed) instead
splits an originator's budget EQUALLY across its own currently available
loans, capping any loan whose own `amount` is smaller than its equal
share (redistributing the excess across the other loans in the same
pass), and drops loans from consideration if the equal share would fall
below the minimum (funding fewer loans instead, each still getting at
least the minimum) - so a budget only goes unspent within one originator
if that originator's own loans genuinely can't absorb it all (originators
remain fully independent of each other, no cross-originator
redistribution, matching the same accepted design already used for
Lendermarket's lenders). `_invest_available_loans()` now takes this
precomputed `{loan_id: amount}` share map directly and targets each
loan's specific row by its visible `number` (rather than always
`rows.first`, which assumed - only true for the old greedy-fill logic -
that an invested loan's row always disappears/reorders predictably;
under equal-split most loans are only PARTIALLY invested and stay
visible, so the specific row must be targeted precisely).

The earlier one-time "invest-structure exploration" capture (HTML dump of
the loans page + a dedicated one-time email, added 2026-07-23 to help
figure out how to build the invest bot before it existed) was removed on
2026-07-25 once the real bot above was built and confirmed working - it
ended up implemented via real Playwright UI clicks, not a reconstructed
HTTP call, so that exploration data was no longer needed. The passive
`/rest/` API call capture (`_record_api_response()`/`captured_api_calls`)
is KEPT - it now only feeds the real investment summary email, to verify
each real investment call actually succeeded.

Balance-independent per-originator availability check (added 2026-07-26,
explicit user request - "j'ai pas besoin d'attendre d'avoir des sous sur
mon compte pour te donner tout ce dont tu auras besoin"): each selected
originator's current loan availability is now checked via
`fetch_loans_for_originator()` EVERY run regardless of the account
balance - only the actual investing step (budget split + real clicks)
stays gated behind `balance_now >= MIN_INVESTMENT_AMOUNT`. This means the
passive `/rest/` capture above always has loans-listing/filter API calls
to show, even on a run with nothing to invest. A diagnostics email
(`shared.notifier.send_swaper_api_structure_email()`) ships that captured
structure without waiting for a real investment, gated on there being at
least one loan available for a selected originator AND balance >=
MIN_INVESTMENT_AMOUNT (2026-07-26 follow-up requests) - it's skipped if a
real investment summary email was sent instead this run (a strict
superset). No anti-spam cooldown (removed 2026-07-26, explicit user
request) - it's sent every run those conditions hold. The real
invest-call structure itself still can't be observed without a real
investment actually happening (real money moving, per the 2026-07-25
decision to drop click-and-abort captures).

Sheet-driven minInterestRate + per-country cap (added 2026-07-31, mirrors
the same feature already built for Lendermarket): `shared.google_sheet.
get_swaper_min_interest_rate()`/`get_swaper_country_allocations()` read
the same cell layout convention as PeerBerry/Lendermarket (cell 1 column
left of "Swaper" itself = minInterestRate, 2 columns left = per-country
cap threshold %). Unlike PeerBerry/Lendermarket, Swaper's
`/rest/public/loans` endpoint has no known/verified server-side
interest-rate filter param, so `_filter_loans_by_min_interest_rate()`
applies it client-side on each fetched loan's `interestRatePerYear`
instead. The per-country cap is checked ONCE per run (not continuously
re-polled, same one-shot design as Lendermarket's): an originator whose
mapped country is already at/above `threshold_percentage`% of the total
Swaper budget (balance + every country's already-invested amount) is
excluded entirely from this run's budget split, tracked in
`country_blocked_originators` and shown in
`send_swaper_investment_summary_email()`'s body alongside the
minInterestRate used and a per-country invested/threshold breakdown. Both
Sheet reads are soft-fail (fall back to the module default / disable
country blocking on a read error), same pattern as every other soft-fail
Sheet read in this repo.

Greedy fill-in-order across originators + loans (changed 2026-09-19,
explicit user request after reviewing a real investment summary email
where a 136.82 EUR balance only got 13.57 EUR + 63.53 EUR invested because
of the 2026-07-25 equal-split design: "je ne veux pas de part égale, il
met tout le solde qu'il peut sur les prêts qu'il trouve et si plusieurs
prêts il met ce qu'il peut sur le premier ensuite le deuxième etc"). Both
the per-originator split (`_split_budget_across_available_originators()`,
removed) and the per-loan equal split (`_compute_swaper_loan_shares()`'s
old algorithm) are gone. Originators with >=1 loan available are now
visited in their natural order (`_available_originators_in_order()` -
the order they were discovered in, i.e. the Google Sheet's selected-
originators order), each offered the FULL remaining balance rather than
a fixed pre-split share. Within one originator, `_compute_swaper_loan_shares()`
now fills its available loans GREEDILY in listing order: loan 1 gets
min(remaining_budget, loan 1's own `amount`), loan 2 gets
min(what's left, loan 2's own `amount`), etc., stopping once the budget
drops below MIN_INVESTMENT_AMOUNT or loans run out. Whatever budget a
given originator's loans can't absorb carries over to the next originator
(`remaining_budget` in `run()`), instead of being stranded as that
originator's own unspent leftover. Net effect: as much of the balance as
possible gets placed, and within any originator earlier-listed loans are
filled before later ones instead of everyone getting an equal slice. A
same-day follow-up request ("je ne veux plus le Priorité par originator
enlève le") dropped an initial version of this change that also
prioritized "Wandoo Finance Group" ahead of every other originator - that
priority ordering (`PRIORITY_LOAN_ORIGINATORS`/`_order_originators_by_priority()`)
was removed again a few minutes later; originators are visited in plain
discovery order, with no special-cased name.

Post-login flow switched to pure HTTP (added 2026-08-01, explicit user
request for speed - "login en playwright et après le reste en pur http"):
`login()` still drives a real Playwright browser (the only step genuinely
gated by Swaper's reCAPTCHA v3, confirmed 2026-07-26 - see repo memory),
but everything afterward (loan-listing/filter polling AND the real invest
calls) now goes through a plain `requests.Session()` seeded with the
login's cookies (`_build_http_session()`), instead of driving the UI via
`page.goto()`/clicks. `fetch_loans()` is now a single function (an HTTP
POST, optionally filtered via `groups`) replacing the old
`fetch_loans()`/`fetch_loans_for_originator()`/`fetch_loans_fast()` trio -
there's no more "slow reload vs fast in-page fetch" distinction since a
plain request is already fast. `_invest_available_loans()` no longer
clicks the amount input/"+" icon/Confirm button - it replicates the 2 real
calls a real investment fires (confirmed from a real successful capture,
2026-08-01): `GET /rest/public/profile/is-manual-investment-approved`
(must return `true`) then `POST /rest/public/loans/{id}/buy` with
`{"amount": <float>}` - there is NO separate "confirm" API call, the
browser's confirmation modal is purely a UI safety step, so these 2 calls
are the whole real flow, not a guess. The browser/context stay open for
the whole run only to persist `storage_state` at the end.

REVERTED (2026-08-01, later same day, real GitHub Actions failure): the
plain `requests.Session()` approach above is now BLOCKED by Cloudflare -
a real run got `403 Forbidden` on the very first `fetch_loans()` call
right after a successful Playwright login, and the SAME 403 recurred
identically after `_relogin_and_rebuild_session()` logged back in again
(login itself succeeded both times - "Reused a previous session, already
logged in" - only the plain-HTTP calls failed). This is the exact same
fingerprint-based Cloudflare bot-fight-mode pattern already documented in
repo memory for Bricks (a naive non-browser client gets blocked even with
valid session cookies, while the identical call through a real automated
Chromium succeeds) - swaper.com is also Cloudflare-fronted (`Server:
cloudflare`, `CF-RAY` present on the 403 responses). FIX: every post-login
call (`fetch_loans()`, the manual-investment-approval check, the buy call)
now goes through `page.evaluate(fetch(...))` - the real browser's own
fetch(), same-origin, cookies attached automatically - instead of a
separate `requests.Session()`. `_build_http_session()`/`_xsrf_headers()`
were replaced by `page.goto()`-driven navigation for the loans listing and
real UI clicks for investing (see `fetch_loans()`/`_invest_available_loans()`);
`login()`
stays exactly as before (still the only step needing a real browser for
its own reCAPTCHA-related reasons). No more session cookie syncing needed
at the end of the run since the browser context IS the source of truth
throughout.

Since 2026-12-23 that browser is no longer Playwright's headless Chromium but the real Chrome, like the Twino, Lande
and Mintos logins: its profile is kept between runs (on GitHub, encrypted in the Actions cache and shared with the
diversification report, emptied after a failed login) so reCAPTCHA sees the same browser again.
"""


import contextlib
import json
import os
import re
import sys
import time
import logging
from datetime import date, datetime, timezone
from pathlib import Path

import pyotp
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

from shared.notifier import send_swaper_investment_summary_email, swaper_actual_amount
from shared.state import load_state, save_state
from shared.cron_schedule import ensure_schedule_interval, apply_startup_jitter
from shared.google_sheet import get_geo_platform_snapshot
from shared.invest_history import invest_history
from shared.login_guard import exit_if_login_failed, tracked_login
from shared.missing_loans import TRANSIENT_GRACE_SECONDS, report_missing_loans
from shared.robot_config import (
    Candidate, begin_run, build_tracker, get_platform_config, match_name, months_from_days, plan_allocations,
    resolve_schedule_minutes,
)
from shared.browser_stealth import human_pause, human_mouse_wander, human_type
from shared.ci_chrome import goto, is_network_error, real_chrome, set_login_output

DEFAULT_STATE = {
    "missing_loans": {},
}

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("swaper_monitor")

LOGIN_URL = "https://swaper.com/en/login"
STATE_FILE = Path(__file__).parent / "swaper_state.json"
STORAGE_STATE_FILE = Path(__file__).parent / "swaper_storage_state.json"
# Same naming as the other real-Chrome logins: scripts/chrome_profile_cache.sh relies on it.
CHROME_PROFILE_DIR = os.path.join(os.path.expanduser("~"), ".swaper_get_session_chrome_profile")
CHROME_DEBUG_PORT = 9555
CRON_SCHEDULE_STATE_FILE = Path(__file__).parent / "cron_schedule_state.json"

SWAPER_EMAIL = os.environ.get("SWAPER_EMAIL")
SWAPER_PASSWORD = os.environ.get("SWAPER_PASSWORD")
SWAPER_TOTP_SECRET = os.environ.get("SWAPER_TOTP_SECRET")
SWAPER_CRON_JOB_ID = os.environ.get("SWAPER_CRON_JOB_ID")

# Minimum amount (EUR) Swaper's manual loans accept per investment - below
# this, don't even attempt a click (mirrors MIN_INVESTMENT_AMOUNT in
# monitors/peerberry_invest_bot.py).
MIN_INVESTMENT_AMOUNT = float(os.environ.get("MIN_INVESTMENT_AMOUNT", "10"))

# "dry" (selected through the workflow's manual-run "mode" input) plans the
# investments but buys nothing; scheduled runs are always "live".
DRY_RUN = os.environ.get("SWAPER_BOT_MODE", "live").strip().lower() == "dry"

# Loans-listing page navigated to directly (fetch_loans() lets the real
# Angular app fire the API call itself - see that function's docstring for
# why a manually-built request gets 403).
LOANS_PAGE_URL = "https://swaper.com/en/loans"
LOANS_URL = "https://swaper.com/rest/public/loans"

TWO_FACTOR_ATTEMPTS = 3
TWO_FACTOR_REDIRECT_TIMEOUT_MS = 15000
TWO_FACTOR_PROMPT_TIMEOUT_MS = 30000
LOGIN_REDIRECT_TIMEOUT_MS = 30000
LOGIN_ATTEMPTS = 3
# Total tries (not extra retries) when Swaper answers "username or password
# incorrect": kept at 2 so a genuinely wrong password only costs one extra
# attempt per run (account lock-out risk).
LOGIN_CREDENTIALS_ATTEMPTS = 2


class SwaperSessionExpired(RuntimeError):
    """Raised by the post-login page.evaluate(fetch()) calls
    (fetch_loans()/_invest_available_loans()) when Swaper responds 401/403 -
    distinguished from other failures so run()'s invest loop can tell "the
    login session went stale mid-run" apart from a genuine API/validation
    error, and react by logging back in again (see run()'s
    `_relogin()`/`_with_relogin_retry()`) instead of just giving up for the
    rest of the loop.
    """


class SwaperInvalidCredentials(RuntimeError):
    """Swaper answered the login POST with
    EXCEPTION_THE_USERNAME_OR_PASSWORD_IS_INCORRECT (real GitHub Actions
    failures, 2026-11-24). login() retries it only once (see
    LOGIN_CREDENTIALS_ATTEMPTS) to limit the risk of locking the account."""


class SwaperMaintenanceMode(RuntimeError):
    """Raised when Swaper's whole site is in maintenance mode (real GitHub
    Actions failure, 2026-08-03: a reused session redirected to
    https://swaper.com/en/maintenance and the loans API then returned HTTP
    503). This is a transient external outage, not a bug - run() catches it
    separately (explicit user decision) and skips the rest of the run
    cleanly: no summary/error email, no failure exit code, so a maintenance
    window doesn't get treated/alarmed like a real error.
    """



def handle_two_factor(page) -> None:
    """If Swaper prompts for a Google Authenticator code after submitting
    credentials, generate a fresh TOTP code from SWAPER_TOTP_SECRET (the same
    base32 secret that was scanned into the authenticator app) and submit it.

    Verified against the real 2FA screen on 2026-07-06: the code input is
    `input[name='code']`, there's a "Trust this browser and skip 2FA for 30
    days" checkbox (ticked here so the persisted session, see
    STORAGE_STATE_FILE, avoids repeating 2FA on the next scheduled runs), and
    the same "Log In" div is reused to submit the code.
    """
    otp_input = page.locator("input[name='code']")
    # Real GitHub Actions failure, 2026-11-05: after submitting credentials
    # no 2FA prompt was seen within the old fixed 8s wait, and the page then
    # never left /login within 20s either (slow login response / 2FA form
    # appearing late). Now: wait up to TWO_FACTOR_PROMPT_TIMEOUT_MS for
    # EITHER the 2FA input to show up OR the redirect away from /login.
    deadline = time.time() + TWO_FACTOR_PROMPT_TIMEOUT_MS / 1000
    while True:
        if "/login" not in page.url:
            return  # logged in without 2FA
        try:
            if otp_input.is_visible():
                break
        except Exception:
            pass
        if time.time() >= deadline:
            return  # no 2FA prompt shown, login()'s final wait reports the outcome
        time.sleep(0.5)

    if not SWAPER_TOTP_SECRET:
        raise RuntimeError(
            "Swaper is asking for a 2FA code but SWAPER_TOTP_SECRET is not set. "
            "Set it to the base32 secret used to configure Google Authenticator."
        )

    log.info("2FA prompt detected, generating and submitting TOTP code...")
    totp = pyotp.TOTP(SWAPER_TOTP_SECRET)

    # Real GitHub Actions failure, 2026-10-29: the code was submitted but the
    # page never left /login within 20s (code rejected, e.g. stale/already
    # used, or a transient server error) and the whole run failed with a bare
    # wait_for_url timeout. Now: wait for the redirect after each submit and,
    # if the 2FA form is still showing, retry with a code from a NEW 30s
    # window (resubmitting the same code would be rejected as a replay).
    last_code = None
    for attempt in range(1, TWO_FACTOR_ATTEMPTS + 1):
        code = totp.now()
        if code == last_code:
            wait_s = 30 - (time.time() % 30) + 1
            log.info("Waiting %.0fs for the next TOTP window before retrying 2FA.", wait_s)
            time.sleep(wait_s)
            code = totp.now()

        otp_input.fill("")
        human_type(otp_input, code)
        human_pause()

        if attempt == 1:
            # Only click once: it's a toggle, a second click would untick it.
            try:
                page.get_by_text("Trust this browser").click(timeout=3000)
            except PlaywrightTimeoutError:
                log.warning("Could not find the 'trust this browser' checkbox, continuing anyway.")

        # Guard against the 30s TOTP window rolling over while we were typing
        # the code / clicking "trust this browser" - suspected cause of a
        # GitHub Actions failure on 2026-07-09 where the whole 2FA sequence
        # completed without any Playwright error, but the page never left
        # /login (i.e. the code was silently rejected as stale). If a
        # freshly-generated code differs from what's currently filled in,
        # clear the field and retype it right before submitting.
        fresh_code = totp.now()
        if fresh_code != code:
            log.info("TOTP code rolled over to a new 30s window while typing, retyping the fresh code.")
            otp_input.fill("")
            human_type(otp_input, fresh_code)
            human_pause()
            code = fresh_code
        last_code = code

        page.locator("div.button.clickable", has_text="Log In").click()

        try:
            page.wait_for_url(lambda url: "/login" not in url, timeout=TWO_FACTOR_REDIRECT_TIMEOUT_MS)
            return
        except PlaywrightTimeoutError:
            try:
                page_text = " ".join(page.locator("body").inner_text(timeout=2000).split())[:300]
            except Exception:
                page_text = "<unavailable>"
            log.warning(
                "2FA attempt %d/%d did not leave /login (url=%s). Page text: %s",
                attempt, TWO_FACTOR_ATTEMPTS, page.url, page_text,
            )
            if not otp_input.is_visible():
                return  # form is gone: let login()'s final wait report the failure


class _NavigatedAwayFromLogin(Exception):
    """Internal signal raised by _type_with_retry() when the page redirects
    away from /login WHILE we're retrying a login-field interaction - real
    GitHub Actions failure, 2026-08-03 (later): the early "/login not in
    page.url" reuse-check in login() ran too early (Swaper's Angular app
    hadn't yet asynchronously decided a restored session was valid), so
    login() proceeded to type credentials into a login form that then got
    silently replaced by a redirect to /dashboard/... mid-retry - every
    subsequent click just timed out against a page that no longer has that
    input, wasting the full 3-attempt/90s retry budget before failing the
    whole run. login() catches this and treats it as "already logged in".
    """


def _type_with_retry(page, selector: str, text: str, attempts: int = 3) -> None:
    """Same as human_type(), but re-resolves `selector` and retries on a
    PlaywrightTimeoutError - added 2026-08-03 after a real GitHub Actions
    failure where the email input kept reporting "element is not
    stable"/"element was detached from the DOM, retrying" for the full 30s
    default timeout (Swaper's Angular login page apparently still
    re-rendering/replacing its form nodes shortly after
    domcontentloaded/the cookie-banner click, before settling)."""
    last_exc = None
    for attempt in range(1, attempts + 1):
        try:
            human_type(page.locator(selector), text)
            return
        except PlaywrightTimeoutError as exc:
            if "/login" not in page.url:
                raise _NavigatedAwayFromLogin() from exc
            last_exc = exc
            log.warning(
                "Timed out interacting with %s (attempt %d/%d), retrying: %s",
                selector, attempt, attempts, exc,
            )
            human_pause(1.0, 2.0)
    raise last_exc


@tracked_login(ignore=(SwaperMaintenanceMode,))
def login(page) -> None:
    """Log in to Swaper, retrying the whole attempt (with cookies cleared)
    when the page silently stays on /login: real GitHub Actions failures,
    2026-11-24 (Swaper monitor + diversification, 6 of 8 hourly runs), where
    the credentials were typed but neither a 2FA prompt nor a redirect ever
    showed up - intermittent, and the next fresh attempt usually works."""
    timeouts = 0
    rejections = 0
    while True:
        try:
            _login_attempt(page)
            return
        except PlaywrightTimeoutError:
            timeouts += 1
            if timeouts >= LOGIN_ATTEMPTS:
                raise
            log.warning("Login attempt %d/%d failed, retrying from a clean session.", timeouts, LOGIN_ATTEMPTS)
            pause = (5.0, 10.0)
        except SwaperInvalidCredentials:
            # Swaper also returns this for the same, known-good credentials
            # when its reCAPTCHA scores a GitHub runner badly (real runs,
            # 2026-11-28: same secrets failed, then passed minutes later), so
            # retry once after a longer pause instead of failing immediately.
            rejections += 1
            if rejections >= LOGIN_CREDENTIALS_ATTEMPTS:
                raise
            log.warning(
                "Swaper rejected the credentials (attempt %d/%d), retrying once from a clean session.",
                rejections, LOGIN_CREDENTIALS_ATTEMPTS,
            )
            pause = (30.0, 60.0)
        forget_session(page)
        human_pause(*pause)


def forget_session(page) -> None:
    """Drops the Swaper session of the profile: login() reuses it as long as the site does not ask to log in."""
    try:
        # Swaper's own only: Google's cookies are the reCAPTCHA history the profile is kept for.
        page.context.clear_cookies(domain=re.compile(r"(^|\.)swaper\.com$"))
        page.evaluate("() => { localStorage.clear(); sessionStorage.clear(); }")
    except Exception:
        pass


def _login_attempt(page) -> None:
    """Single login attempt using the credentials (and TOTP secret, if 2FA is
    enabled) from env vars.

    Selectors verified against the real login form on 2026-07-06: the email
    and password inputs have stable `name` attributes, but the submit control
    is a styled `<div class="button clickable ... disabled">` (not a real
    `<button>`), which loses its `disabled` class once both fields are filled.
    """
    log.info("Navigating to login page...")
    goto(page, LOGIN_URL)

    # Dismiss the Cookiebot consent banner if it shows up.
    try:
        page.get_by_role("button", name="Allow all cookies").click(timeout=5000)
    except PlaywrightTimeoutError:
        pass

    # If a previous session was restored (see STORAGE_STATE_FILE) and is still
    # valid, Swaper redirects away from /login immediately - nothing else to do.
    if "/login" not in page.url:
        if "maintenance" in page.url:
            raise SwaperMaintenanceMode(f"Swaper is in maintenance mode (redirected to {page.url}).")
        log.info("Reused a previous session, already logged in at %s", page.url)
        return

    # Let the Angular form finish rendering/settling (the cookie-banner click
    # above can also trigger a reload) before interacting with it - avoids
    # the "element is not stable"/"detached from the DOM" churn seen when
    # typing starts too early.
    try:
        page.locator("input[name='email']").wait_for(state="visible", timeout=15000)
    except PlaywrightTimeoutError:
        pass  # fall through to the retrying type helper below regardless
    human_pause(0.5, 1.0)
    human_mouse_wander(page)

    log.info("Filling in credentials...")
    try:
        _type_with_retry(page, "input[name='email']", SWAPER_EMAIL)
        human_pause()
        _type_with_retry(page, "input[name='password']", SWAPER_PASSWORD)
        human_pause()
    except _NavigatedAwayFromLogin:
        if "maintenance" in page.url:
            raise SwaperMaintenanceMode(f"Swaper is in maintenance mode (redirected to {page.url}).")
        log.info(
            "Page navigated away from /login while filling credentials (session was "
            "restored asynchronously), already logged in at %s", page.url,
        )
        return
    submit = page.locator("div.button.clickable", has_text="Log In")
    try:
        log.info(
            "Submitting login form (submit classes=%r).",
            submit.first.get_attribute("class", timeout=2000),
        )
    except Exception:
        pass

    credentials_rejected = []

    def _log_post(response) -> None:
        if response.request.method != "POST":
            return
        body = ""
        if "/rest/public/login" in response.url and response.status >= 400:
            try:
                body = response.text()[:500]
            except Exception:
                body = "<unavailable>"
            if "USERNAME_OR_PASSWORD_IS_INCORRECT" in body:
                credentials_rejected.append(body)
        log.info("Login diagnostics: POST %s -> HTTP %s %s", response.url, response.status, body)

    def _log_failed(request) -> None:
        log.info("Login diagnostics: request failed %s %s (%s)", request.method, request.url, request.failure)

    page.on("response", _log_post)
    page.on("requestfailed", _log_failed)
    try:
        submit.click()

        page.wait_for_timeout(3000)
        if credentials_rejected:
            raise SwaperInvalidCredentials(
                "Swaper rejected the credentials (EXCEPTION_THE_USERNAME_OR_PASSWORD_IS_INCORRECT) - "
                "update the SWAPER_EMAIL/SWAPER_PASSWORD secrets."
            )

        handle_two_factor(page)

        # Wait until we've left the login page (successful redirect to dashboard).
        try:
            page.wait_for_url(lambda url: "/login" not in url, timeout=LOGIN_REDIRECT_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            try:
                # The first ~300 chars are only the site header/banners, so keep
                # enough to see any error message shown under the form.
                page_text = " ".join(page.locator("body").inner_text(timeout=2000).split())[:1500]
            except Exception:
                page_text = "<unavailable>"
            log.error("Login did not leave /login (url=%s). Page text: %s", page.url, page_text)
            raise
    finally:
        page.remove_listener("response", _log_post)
        page.remove_listener("requestfailed", _log_failed)
    log.info("Logged in successfully, current URL: %s", page.url)


@contextlib.contextmanager
def open_swaper_page(playwright, storage_state_file: Path):
    """The page every Swaper run logs in and works in: like Twino, Lande and Mintos, the real Chrome with a persistent
    profile (kept between runs by the workflows on GitHub), so reCAPTCHA sees the same browser again. It is never
    headless: a window opens locally, and the workflows provide xvfb."""
    with real_chrome(
        playwright, CHROME_PROFILE_DIR, CHROME_DEBUG_PORT,
        flags=("--window-size=1920,1080", "--lang=en-US"), timezone="Europe/Paris",
    ) as context:
        if storage_state_file.exists():
            # Session cookies do not survive a Chrome restart. Only the missing ones are added: the profile's own
            # may be newer than this file, the bot and the report sharing it.
            saved = json.loads(storage_state_file.read_text(encoding="utf-8"))["cookies"]
            kept = {(c["name"], c["domain"], c["path"]) for c in context.cookies()}
            missing = [c for c in saved if (c["name"], c["domain"], c["path"]) not in kept]
            if missing:
                context.add_cookies(missing)
        yield context.pages[0] if context.pages else context.new_page()


def login_and_report(page) -> None:
    """login(), telling the workflow how it ended: it then keeps or empties the Chrome profile."""
    try:
        login(page)
    except SwaperMaintenanceMode:
        raise  # says nothing about the profile: leave the saved one as it is
    except Exception as exc:
        set_login_output("unreachable" if is_network_error(exc) else "failure")
        raise
    set_login_output("success")


def _record_http_call(captured: list, method: str, url: str, request_headers: dict, request_body, result: dict) -> None:
    """Builds the same shaped diagnostics entry (redacted request/response
    headers, raw bodies) as before so
    `send_swaper_investment_summary_email()`/`send_swaper_api_structure_email()`
    need no changes - `result` is `{"status": int, "headers": dict, "text": str}`.
    """
    entry = {
        "method": method,
        "url": url,
        "request_headers": _redact_sensitive_headers(dict(request_headers)),
        "request_post_data": request_body,
        "status": result.get("status"),
    }
    try:
        entry["response_headers"] = _redact_sensitive_headers(dict(result.get("headers") or {}))
    except Exception:
        entry["response_headers"] = None
    entry["body"] = (result.get("text") or "")[:20000]
    captured.append(entry)


@contextlib.contextmanager
def _originator_filter(page, groups: list = None, page_size: int = None, page_number: int = 1):
    """Rewrite every outgoing `POST /rest/public/loans` of the SPA so it
    carries `"groups": [...]` and, with `page_size`, asks for the page
    `page_number` of that size (no-op when neither is given). Kept active
    while investing too: after each buy the SPA silently re-fetches the list
    with `groups: []`, which replaced the filtered rows by other originators'
    loans and made every remaining loan of the plan "not found" (live-verified
    2026-11-09: only the first loan of each run was ever bought)."""
    def _patch_body(route):
        try:
            body = json.loads(route.request.post_data or "{}")
        except Exception:
            body = {}
        if groups:
            body["groups"] = groups
        if page_size and "pageSize" in body:
            body.update(pageSize=page_size, page=page_number)
        route.continue_(post_data=json.dumps(body))

    if not groups and not page_size:
        yield
        return
    page.route("**/rest/public/loans", _patch_body)
    try:
        yield
    finally:
        page.unroute("**/rest/public/loans", _patch_body)


def fetch_loans(
    page, captured_api_calls: list, groups: list = None, page_size: int = None, page_number: int = 1,
) -> dict:
    """Fetch the loans list by letting Swaper's own Angular SPA fire its
    REAL request (`page.goto()` to the loans page) - NOT a manually
    reconstructed fetch call (confirmed 2026-08-01, later same day: a
    manually-built request gets HTTP 403 regardless of whether it's built
    via `requests` or via `page.evaluate(fetch(...))` - this exact risk was
    already flagged on 2026-07-25 for this same endpoint: "a fully manual
    reconstructed request gets 403/415", but was apparently forgotten when
    the pure-HTTP migration shipped). Verified response shape:
    `{accountBalance, totalRecords, page, results}`.

    `groups` filters to a single loan originator by its exact display name
    (confirmed via real DevTools captures, 2026-07-25 - e.g.
    `["Wandoo Finance Group"]`, not an opaque id): rather than building the
    request from scratch, a `page.route()` interceptor rewrites the SPA's
    own outgoing request BODY to add `"groups": [...]` before letting it
    through unmodified otherwise - every header the real app computed
    itself (x-xsrf-token/referer/cookies/swaper-client) is preserved
    untouched. Every call (filtered or not) is recorded into
    `captured_api_calls`, feeding the investment summary/diagnostics
    emails.
    """
    with _originator_filter(page, groups, page_size, page_number):
        with page.expect_response(
            lambda r: r.url == LOANS_URL and r.request.method == "POST"
        ) as response_info:
            page.goto(LOANS_PAGE_URL, wait_until="domcontentloaded")
        response = response_info.value

    request = response.request
    text = response.text()
    result = {"status": response.status, "headers": dict(response.headers), "text": text}
    _record_http_call(captured_api_calls, "POST", LOANS_URL, dict(request.headers), request.post_data, result)
    if response.status in (401, 403):
        raise SwaperSessionExpired(f"Loans API returned status {response.status} - session likely expired")
    if response.status == 503:
        raise SwaperMaintenanceMode("Loans API returned status 503 - Swaper is likely in maintenance mode.")
    if not response.ok:
        raise RuntimeError(
            f"Loans API returned status {response.status}" + (f" for groups {groups!r}" if groups else "")
        )
    return json.loads(text or "null")


def extract_loans(payload) -> list:
    """Normalize the API response into a flat list of loan dicts.

    Verified response shape: {"accountBalance": ..., "totalRecords": ...,
    "page": ..., "results": [{"id": ..., "number": ..., "status": ...,
    "amount": ..., "interestRatePerYear": ..., "term": {...}, ...}, ...]}
    """
    if isinstance(payload, dict):
        items = payload.get("results") or []
    elif isinstance(payload, list):
        items = payload
    else:
        items = []

    return [item for item in items if item.get("id") is not None or item.get("loanId") is not None]


def extract_balance(payload) -> float:
    """Extract the uninvested account balance (EUR) from the API response."""
    if isinstance(payload, dict):
        balance = payload.get("accountBalance")
        if isinstance(balance, (int, float)):
            return float(balance)
    return 0.0


def _filter_loans_by_min_interest_rate(loans: list, min_interest_rate: float) -> list:
    """Client-side minimum-interest-rate filter (added 2026-07-31, from
    get_swaper_min_interest_rate() - same Sheet cell convention as
    PeerBerry's/Lendermarket's own minInterestRate). Unlike those two
    platforms, Swaper's `/rest/public/loans` endpoint has no known/verified
    server-side interest-rate filter parameter (only `groups`, used by
    `fetch_loans_for_originator()`, is confirmed) - so this filters the
    already-fetched loans locally on their own `interestRatePerYear` field
    instead of adding an unverified request param. A `min_interest_rate` of
    0 (or falsy) is a no-op, returning `loans` unchanged.
    """
    if not min_interest_rate:
        return loans
    kept = []
    for loan in loans:
        try:
            rate = float(loan.get("interestRatePerYear") or 0)
        except (TypeError, ValueError):
            rate = 0.0
        if rate >= min_interest_rate:
            kept.append(loan)
    return kept


# Candidate field names tried (in order) to attribute a loan back to its
# originator when using the combined multi-group fetch below - the real
# field name is unconfirmed (no live loan data available to inspect at the
# time this was written, see repo memory).
_ORIGINATOR_FIELD_CANDIDATES = ("company", "loanOriginator", "originator", "originatorName", "group")


def _resolve_group_names(sheet_names: list, loans: list) -> dict:
    """{sheet name: Swaper group name to send as `groups`}. The `groups` filter
    needs the exact originator name: when a sheet name doesn't match exactly
    but (case/accents/partial) matches a group seen on the unfiltered `loans`,
    that group's real name is used instead. Anything unresolved keeps the sheet
    name as typed."""
    resolved = {name: name for name in sheet_names}
    field = next((c for c in _ORIGINATOR_FIELD_CANDIDATES if loans and all(c in loan for loan in loans)), None)
    if field is None:
        return resolved
    groups = sorted({str(loan[field]).strip() for loan in loans if loan.get(field)})
    for name in sheet_names:
        group = match_name(name, groups)
        if group is not None and group not in resolved.values():
            resolved[name] = group
    return resolved


def fetch_loans_by_selected_originators(page, captured_api_calls: list, selected_originators: list, min_interest_rate: float):
    """Fetch ALL selected originators' loans in a SINGLE `fetch_loans()` call
    (`groups` accepts multiple originator names at once, same as Auto-Invest
    EASY's own `defaultGroups` array - confirmed by the user) instead of one
    navigation per originator - cuts the discovery loop from O(N) page
    reloads to O(1).

    Only trusted if every returned loan can be confidently attributed back
    to one of the requested originators via a recognizable field (tried in
    order, see `_ORIGINATOR_FIELD_CANDIDATES`) - returns `None` (the caller
    falls back to the slower, proven one-call-per-originator method) if that
    can't be established, since silently misgrouping or dropping a real loan
    is worse than the wasted time of the slow path. An empty result needs no
    field to trust (nothing to group), so it's always accepted as-is.

    Returns `{originator_name: [loan, ...]}` on success, `None` on failure.
    """
    payload = fetch_loans(page, captured_api_calls, groups=selected_originators)
    loans = _filter_loans_by_min_interest_rate(extract_loans(payload), min_interest_rate)

    grouped = {name: [] for name in selected_originators}
    if not loans:
        return grouped

    field = next((c for c in _ORIGINATOR_FIELD_CANDIDATES if all(c in loan for loan in loans)), None)
    if field is None:
        log.warning("Combined multi-originator fetch: no recognizable originator field on the response - falling back.")
        return None

    lowered_names = {name.lower(): name for name in selected_originators}
    for loan in loans:
        matched_name = lowered_names.get(str(loan.get(field) or "").strip().lower())
        if matched_name is None:
            log.warning(
                "Combined multi-originator fetch: loan %s has unrecognized %r value %r - falling back.",
                loan.get("number") or loan.get("id"), field, loan.get(field),
            )
            return None
        grouped[matched_name].append(loan)

    return grouped


def _available_originators_in_order(originator_loans: dict) -> list:
    """Order the loan originators that currently have >=1 loan available,
    keeping their original `originator_loans` order (i.e. the order the
    Google Sheet's selected originators were discovered in this run) - NO
    priority originator anymore (added 2026-09-19, then removed again the
    same day per explicit user request: "je ne veux plus le Priorité par
    originator enlève le"). Originators with no loans currently available
    (empty list) are excluded.

    `originator_loans`: {originator_name: [loan, ...]}.

    Returns an ordered list of originator names to invest into this run,
    fully-funding one before moving to the next (see run()'s invest loop -
    the whole remaining budget is offered to each originator in this
    order, not a fixed pre-split share - that part of the 2026-09-19
    change is kept, only the Wandoo-first priority was reverted).
    """
    return [name for name, loans in originator_loans.items() if loans]



def _redact_sensitive_headers(headers: dict) -> dict:
    """Return a copy of `headers` with session/auth values (cookies,
    bearer/auth tokens, the CSRF token) replaced by a placeholder -
    everything else (content-type, custom API headers, etc.) needed to
    replicate a call is kept as-is, INCLUDING THE HEADER NAMES of the
    redacted ones (e.g. seeing `x-xsrf-token` is present, just not its live
    value, is exactly what's needed to know a future pure-HTTP bot must
    derive that header from a same-named cookie - see fetch_loans()'s
    docstring). Avoids putting live session credentials into an emailed
    diagnostics attachment; the shape of the request (headers present,
    body) is what matters for building the bot later, not the live token.
    """
    redacted = {}
    for name, value in headers.items():
        if name.lower() in ("cookie", "authorization", "set-cookie", "x-xsrf-token"):
            redacted[name] = "[REDACTED - sensitive session/auth value, not needed to see the request shape]"
        else:
            redacted[name] = value
    return redacted


def _record_api_response(captured: list, response) -> None:
    """Passively captures every `/rest/` API call fired by real UI clicks
    (registered on `page.on("response", ...)` only AFTER `login()` has fully
    returned - never during credentials/2FA - with a belt-and-braces skip of
    any URL containing login/auth/password, per this repo's documented
    security lesson about interceptors leaking credentials). Never blocks
    anything - purely observational, feeding the investment summary email.
    """
    url = response.url
    if "swaper.com" not in url or "/rest/" not in url:
        return
    lowered = url.lower()
    if "login" in lowered or "auth" in lowered or "password" in lowered:
        return

    request = response.request
    entry = {
        "method": request.method,
        "url": url,
        "request_headers": _redact_sensitive_headers(dict(request.headers)),
        "request_post_data": request.post_data,
        "status": response.status,
    }
    try:
        entry["response_headers"] = _redact_sensitive_headers(dict(response.headers))
    except Exception:
        entry["response_headers"] = None
    try:
        entry["body"] = response.text()[:20000]
    except Exception:
        entry["body"] = None
    captured.append(entry)


def _extract_balance_from_attempts(attempts: list):
    """Reads the post-investment balance directly out of the real `buy`
    call's response body (already captured via `_record_api_response()`,
    shape `{"investment": {...}, "user": {"accountBalance": ...}}`) instead
    of firing an extra `fetch_loans()` navigation just to learn it - saves a
    full page reload after every successful invest pass. Returns `None` if
    no confirmed attempt's buy response can be parsed this way (caller
    falls back to a real refresh).
    """
    for attempt in reversed(attempts):
        if not attempt.get("confirmed"):
            continue
        for call in reversed(attempt.get("confirm_api_calls") or []):
            if call.get("method") != "POST" or "/buy" not in (call.get("url") or ""):
                continue
            try:
                body = json.loads(call.get("body") or "null") or {}
            except Exception:
                continue
            balance = (body.get("user") or {}).get("accountBalance")
            if isinstance(balance, (int, float)):
                return float(balance)
    return None


def _record_history(attempts: list) -> None:
    """Ajoute à l'historique les achats confirmés, sauf ceux que l'appel `buy` a refusés."""
    for attempt in attempts:
        if not attempt.get("confirmed") or attempt.get("error") or attempt.get("not_approved"):
            continue
        buys = [
            call for call in attempt.get("confirm_api_calls") or []
            if call.get("method") == "POST" and "/buy" in (call.get("url") or "")
        ]
        if buys and not any(200 <= int(call.get("status") or 0) < 300 for call in buys):
            continue
        amount = swaper_actual_amount(attempt)
        invest_history.record(
            attempt.get("originator"), attempt.get("amount") if amount is None else amount,
            attempt.get("rate"), attempt.get("term_days"),
            ref=attempt.get("loan_number") or attempt.get("loan_id"),
            note="montant demandé, non vérifié" if amount is None else "",
        )


def _loan_offer(loan: dict) -> tuple:
    """(amount still buyable, interest rate) of a marketplace loan."""
    shares_for_sale = loan.get("totalSellSharesAmount")
    try:
        available = float(shares_for_sale if shares_for_sale is not None else loan.get("amount") or 0)
    except (TypeError, ValueError):
        available = 0.0
    try:
        rate = float(loan.get("interestRatePerYear"))
    except (TypeError, ValueError):
        rate = None
    return available, rate


def _invest_available_loans(page, loans: list, shares: dict, captured_api_calls: list, groups: list = None) -> list:
    """See `_invest_loans_via_ui()`. `groups` keeps the originator filter
    applied to the SPA's list refreshes that follow every buy."""
    with _originator_filter(page, groups):
        return _invest_loans_via_ui(page, loans, shares, captured_api_calls)


def _loan_term_days(loan: dict) -> float | None:
    """Duration in days of a marketplace loan: the remaining time to its `dueDate`
    when present, else its `term` ({"unit": "MONTHS"|"DAYS", "value": N}). None if unreadable."""
    try:
        due = date.fromisoformat(str(loan.get("dueDate"))[:10])
        return float((due - date.today()).days)
    except ValueError:
        pass
    term = loan.get("term")
    if isinstance(term, dict):
        try:
            value = float(term.get("value"))
        except (TypeError, ValueError):
            return None
        unit = str(term.get("unit") or "").upper()
        if unit == "MONTHS":
            return value * 30.4375
        if unit == "DAYS":
            return value
    return None


def _invest_loans_via_ui(page, loans: list, shares: dict, captured_api_calls: list) -> list:
    """Actually invest into available manual loans, using the exact
    per-loan amounts precomputed by `_compute_swaper_loan_shares()` (loans
    with no entry in `shares`, e.g. below the minimum, are skipped).

    REAL clicks, REAL money (2026-07-25, explicit user decision to make this
    the production invest bot - see module docstring). Reverted 2026-08-01
    (later same day, real GitHub Actions failure) from manually-reconstructed
    `page.evaluate(fetch())` calls back to driving the actual UI: a safe
    throwaway test (nonexistent loan_id + a below-minimum amount, so no real
    money could ever move) confirmed Swaper's WAF returns 403 for a manually
    built request to BOTH `is-manual-investment-approved` AND `.../buy`, the
    exact same block already found on `fetch_loans()` - the real click flow
    is the only way these calls actually succeed. Both real requests fire as
    a side effect of the click sequence below and are captured passively by
    the `page.on("response", ...)` listener registered in `run()` (see
    `_record_api_response()`) - this function makes no HTTP calls itself.
    Ported verbatim from the last pre-pure-HTTP commit (`cc26b84`) rather
    than re-guessed, since that version was already live-verified.

    Each loan's row is targeted by its visible `number` (NOT always
    `rows.first`) since a loan given only a PARTIAL share (the normal case
    under equal-split) stays visible afterwards rather than
    disappearing/reordering - skipped (not fatal) if its row can't be found
    at all. Swaper shows a `#loan-confirmation-slider.open` confirmation
    modal after clicking "+"; the modal detection itself uses a generic
    CSS query (modal/dialog/toast/snackbar/popup/confirm classes) rather
    than hardcoding that one ID, since that selector is unverified against
    every possible UI variant - the row's own outerHTML right after the
    click is ALSO always captured as a fallback, so whatever appeared is
    visible in the summary email even if not recognized as a "modal" here.
    Stops attempting further loans as soon as a modal was shown but
    couldn't be confirmed (real money on the line, never guesses which
    button to click) - keeps going to the next loan only if clicking "+"
    never produced any recognizable modal at all.

    Returns a list of attempt dicts: {loan_id, loan_number, amount,
    modal_html, row_html_after_click, confirmed, confirm_api_calls, error}.
    """
    attempts = []
    for loan in loans:
        loan_id = loan.get("id")
        amount = shares.get(loan_id)
        loan_label = loan.get("number") or loan_id

        if not amount or amount < MIN_INVESTMENT_AMOUNT:
            continue

        # The list is re-fetched by the SPA after every buy: give the row a
        # moment to reappear instead of failing on a transient empty table.
        row = page.locator("tr.loan-row", has_text=str(loan_label))
        try:
            row.first.wait_for(state="visible", timeout=10000)
        except PlaywrightTimeoutError:
            log.warning("Could not find the row for loan %s on the page - skipping it.", loan_label)
            continue
        row = row.first

        log.info("Investing %.2f EUR into loan %s (REAL money, real click).", amount, loan_label)
        try:
            amount_input = row.locator(".field.currency input").first
            amount_input.click()
            amount_input.fill(f"{amount:.2f}")
            row.locator(".icon-plus").first.click(timeout=10000)
            try:
                page.locator("#loan-confirmation-slider.open").wait_for(state="visible", timeout=8000)
            except PlaywrightTimeoutError:
                pass
            # The modal can open as an empty shell (no .modal-footer/Confirm
            # button yet) while Swaper runs an async approval check first -
            # real production failure (loan BLS-305654) before this wait was
            # added. Silently gives up after 15s, same as the wait above.
            try:
                page.locator(".modal-footer .button.clickable", has_text="Confirm").wait_for(state="visible", timeout=15000)
            except PlaywrightTimeoutError:
                pass
        except Exception:
            # Nothing was confirmed at this point (no modal/Confirm click yet),
            # so no money is at stake: keep going with the next loan.
            log.exception("Exception while attempting to invest in loan %s - skipping it.", loan_label)
            attempts.append({
                "loan_id": loan_id, "loan_number": loan.get("number"), "amount": amount,
                "rate": loan.get("interestRatePerYear"), "error": True,
            })
            continue

        modal_html = None
        try:
            modal_html = page.evaluate(
                "() => { const m = document.querySelector("
                "'.modal, [class*=modal], [role=dialog], [class*=dialog], "
                "[class*=toast], [class*=snackbar], [class*=popup], [class*=confirm]"
                "'); return m && m.offsetParent !== null ? m.outerHTML : null; }"
            )
        except Exception:
            pass

        row_html_after_click = None
        try:
            row_html_after_click = row.evaluate("el => el.outerHTML")
        except Exception:
            pass

        confirmed = False
        confirm_api_calls = []
        if modal_html:
            calls_before_confirm = len(captured_api_calls)
            try:
                confirm_button = page.locator(".modal-footer .button.clickable", has_text="Confirm").first
                confirm_button.click(timeout=10000)
                try:
                    page.locator("#loan-confirmation-slider.open").wait_for(state="hidden", timeout=8000)
                except PlaywrightTimeoutError:
                    pass
                confirmed = True
                # The buy response can land after the modal closes; wait for it so it isn't dropped.
                for _ in range(20):
                    if any(
                        c.get("method") == "POST" and "/buy" in (c.get("url") or "")
                        for c in captured_api_calls[calls_before_confirm:]
                    ):
                        break
                    page.wait_for_timeout(500)
                # Let the SPA's post-buy list refresh land before touching the next row.
                for _ in range(10):
                    if any(
                        c.get("method") == "POST" and c.get("url") == LOANS_URL
                        for c in captured_api_calls[calls_before_confirm:]
                    ):
                        break
                    page.wait_for_timeout(500)
                page.wait_for_timeout(500)
            except Exception:
                log.exception(
                    "Could not click the Confirm button for loan %s - stopping here rather than guessing.",
                    loan_label,
                )
            confirm_api_calls = captured_api_calls[calls_before_confirm:]
            if confirm_api_calls:
                for call in confirm_api_calls:
                    log.info(
                        "REAL INVEST API CALL for loan %s: %s %s -> HTTP %s | body: %s",
                        loan_label, call.get("method"), call.get("url"), call.get("status"),
                        (call.get("body") or "")[:2000],
                    )
            else:
                log.warning(
                    "Clicked Confirm for loan %s but no new /rest/ API call was captured afterward.",
                    loan_label,
                )

        attempts.append({
            "loan_id": loan_id,
            "loan_number": loan.get("number"),
            "amount": amount,
            "rate": loan.get("interestRatePerYear"),
            "term_days": _loan_term_days(loan),
            "modal_html": modal_html,
            "row_html_after_click": row_html_after_click,
            "confirmed": confirmed,
            "confirm_api_calls": confirm_api_calls,
        })

        if modal_html and not confirmed:
            break

    return attempts


def run() -> None:
    # Before the startup wait: schedule check against the sheet + stop if no market is active.
    disabled, wait_range = begin_run("Swaper", SWAPER_CRON_JOB_ID, CRON_SCHEDULE_STATE_FILE)
    if disabled:
        return

    if not SWAPER_EMAIL or not SWAPER_PASSWORD:
        log.error("SWAPER_EMAIL and SWAPER_PASSWORD environment variables are required.")
        sys.exit(1)

    apply_startup_jitter(CRON_SCHEDULE_STATE_FILE, wait_range)

    state = load_state(STATE_FILE, DEFAULT_STATE)

    # Pre-declared with safe defaults (added 2026-08-01, explicit user
    # request: "si y'a une erreur ou autre il faut arrêter le bot et à la
    # fin du run quoi qu'il arrive envoyer le mail") - so that if login()/
    # fetch_loans() or anything else below raises BEFORE these get their
    # real values, the summary-email code after the `with` block still has
    # something safe to work with instead of raising a NameError that would
    # itself skip sending the email.
    run_error = None
    logged_in = False
    payload = None
    captured_api_calls = []
    investment_attempts = []
    min_interest_rate = 0
    country_cap_label = None
    country_blocked_originators = []
    originator_cap_status = {}
    originator_cap_blocked = []
    originator_loans = {}
    robot_config = None

    with sync_playwright() as p, open_swaper_page(p, STORAGE_STATE_FILE) as page:
        context = page.context

        try:
            login_and_report(page)
            logged_in = True
            # Registered only AFTER login() fully returns, never during
            # credentials/2FA - see _record_api_response()'s docstring.
            page.on("response", lambda response: _record_api_response(captured_api_calls, response))

            def _relogin() -> None:
                # The browser/page are kept alive for the whole run anyway
                # (see the storage_state persistence at the end), so a mid-run
                # session expiry (explicit user request: "et si la session
                # expire ça refait le login") can be recovered from without
                # restarting the whole process - every call reads cookies
                # fresh from the same page/context, no separate session
                # object to rebuild.
                log.warning("Swaper session appears to have expired mid-run - logging back in again.")
                login(page)

            def _with_relogin_retry(call):
                try:
                    return call()
                except SwaperSessionExpired:
                    _relogin()
                    return call()

            payload = _with_relogin_retry(lambda: fetch_loans(page, captured_api_calls))

            # REAL investment attempt (2026-07-25, explicit user decision -
            # see module docstring). Per-originator investing (added later
            # the same day, per explicit user request): rather than
            # investing into the aggregate/unfiltered loan list, only the
            # loan originators flagged with "x" in the Google Sheet (see
            # shared.google_sheet.get_selected_swaper_loan_originators(),
            # mirroring the PeerBerry/Lendermarket sheet convention) are
            # considered, and each is checked individually for CURRENT loan
            # availability via fetch_loans(page, ..., groups=[name])
            # (the site's "Loan originators" filter, driven through the
            # API's "groups" field - see that function's docstring). The
            # available balance is then split EVENLY across only the
            # originators that currently have >=1 loan available (see
            # _split_budget_across_available_originators()'s docstring for
            # the exact rule), and _invest_available_loans() is called once
            # per such originator with its own budget cap (pure HTTP calls,
            # see that function's docstring for the 2026-08-01 switch off
            # Playwright clicks).
            loans_now = extract_loans(payload)
            balance_now = extract_balance(payload)

            if balance_now < MIN_INVESTMENT_AMOUNT:
                # Stop the whole run right here (2026-08-01, explicit user
                # request) - no Sheet reads, no per-originator availability
                # discovery, no invest loop at all when there isn't even enough
                # to fund a single manual investment. investment_attempts/
                # originator_loans/country_status keep their safe pre-declared
                # defaults, so the summary-email logic below behaves exactly as
                # if this run had nothing to invest.
                log.info(
                    "Balance %.2f EUR is below the minimum (%.2f EUR) at the start of this run - "
                    "stopping here, no discovery or investing this run.",
                    balance_now, MIN_INVESTMENT_AMOUNT,
                )
            else:
                # The whole robot configuration (active originators, rate bounds,
                # caps, min/max amounts, equal split) comes from the "config
                # robots" sheet (shared/robot_config.py); the amounts already
                # invested (per country / originator) from "Répartition
                # géographique". The config is required (read failure = no
                # auto-invest this run); the geographic snapshot is soft-fail:
                # without it, caps are computed from the balance only.
                config = None
                try:
                    config = get_platform_config("Swaper")
                except Exception:
                    log.exception("Could not read the Swaper configuration from the 'config robots' sheet.")

                robot_config = config
                selected_originators = config.active_names() if config else []
                # Lowest "Taux min" among active originators: only a coarse
                # pre-filter for the fetched loans (0 = none); each loan is
                # checked against its own originator's min/max rate when the
                # investment plan is computed.
                min_interest_rate = (config.lowest_min_rate() or 0) if config else 0
                country_cap_label = config.country_cap_label() if config else None

                geo_snapshot = None
                if config:
                    try:
                        geo_snapshot = get_geo_platform_snapshot("Swaper", "Crowdlending savings")
                    except Exception:
                        log.exception("Could not read the Swaper geographic snapshot from the Google Sheet, country/originator caps are computed from the balance only this run.")
                tracker = build_tracker(config, balance_now, geo_snapshot) if config else None
                if tracker:
                    try:
                        # Imported here: the diversification module itself imports this one.
                        from diversification.swaper_diversification import fetch_open_investments

                        tracker.sync_live_invested(
                            ((inv.get("group") or "").strip(), float(inv.get("ownAmount") or 0.0)) for inv in fetch_open_investments(page)
                        )
                    except Exception:
                        log.exception("Could not read the live open investments - caps use the (possibly stale) geographic sheet this run.")

                country_blocked_originators = []
                originator_cap_blocked = []
                relevant_countries = (
                    {tracker.country_of(name) for name in selected_originators} - {None} if tracker else set()
                )
                if tracker:
                    log.info(
                        "Caps (%% of total budget %.2f EUR, or fixed amount): country=%s, originators=%s ; already invested per country: %s",
                        tracker.total_budget, country_cap_label,
                        {n: l.cap_label() for n, l in config.loans.items() if l.active and l.has_cap},
                        tracker.country_invested,
                    )

                originator_loans = {}
                if not selected_originators:
                    log.info("No Swaper loan originator is flagged with 'x' in the Google Sheet - skipping auto-invest.")
                else:
                    # Single discovery+invest pass per run (changed 2026-09-10,
                    # explicit user request: "je ne veux pas de boucle qui check
                    # en boucle... si rien n'est trouv\u00e9 on s'arr\u00eate et on
                    # attend le prochain run" - same principle as
                    # lendermarket_invest_bot.py's invest_selected_lenders()).
                    # Previously (2026-08-01 through 2026-09-10) this looped
                    # continuously inside the same Playwright session while the
                    # balance stayed >= the minimum - that behavior was removed.
                    # If nothing is available/investable this run, it just
                    # stops here and the next externally-triggered run
                    # (cron-job.org) checks again.
                    try:
                        # Availability is checked for every selected originator
                        # REGARDLESS of balance (added 2026-07-26, explicit user
                        # request: "j'ai pas besoin d'attendre d'avoir des sous sur
                        # mon compte pour te donner tout ce dont tu auras besoin") -
                        # this is what feeds the one-time API-structure diagnostics
                        # email below even when there's nothing to actually invest
                        # yet. Only the real investing step further below stays
                        # gated behind the minimum balance. The minInterestRate is
                        # applied client-side here too (see
                        # _filter_loans_by_min_interest_rate()'s docstring).
                        log.info(
                            "%d loan originator(s) selected in the Google Sheet (%s) - checking current "
                            "availability for each (min interest rate: %s%%).",
                            len(selected_originators), ", ".join(selected_originators), min_interest_rate,
                        )
                        originator_loans = {}
                        group_of = _resolve_group_names(selected_originators, loans_now)
                        for sheet_name, group in group_of.items():
                            if group != sheet_name:
                                log.info("Sheet originator %r matches Swaper's group %r.", sheet_name, group)
                        sheet_of = {group: sheet_name for sheet_name, group in group_of.items()}
                        fast_grouped = None
                        try:
                            fast_grouped = _with_relogin_retry(
                                lambda: fetch_loans_by_selected_originators(
                                    page, captured_api_calls, list(group_of.values()), min_interest_rate
                                )
                            )
                        except Exception:
                            log.exception("Combined multi-originator fetch failed - falling back to per-originator fetches.")

                        if fast_grouped is not None:
                            for group, loans_for_name in fast_grouped.items():
                                name = sheet_of[group]
                                if loans_for_name:
                                    originator_loans[name] = loans_for_name
                                    log.info("Originator %r currently has %d loan(s) available (fast combined fetch).", name, len(loans_for_name))
                                else:
                                    log.info("Originator %r currently has no loans available (fast combined fetch).", name)
                        else:
                            for name in selected_originators:
                                try:
                                    originator_payload = _with_relogin_retry(
                                        lambda name=name: fetch_loans(page, captured_api_calls, groups=[group_of[name]])
                                    )
                                except Exception:
                                    log.exception("Failed to fetch filtered loans for originator %r - skipping it.", name)
                                    continue
                                loans_for_name = _filter_loans_by_min_interest_rate(
                                    extract_loans(originator_payload), min_interest_rate
                                )
                                if loans_for_name:
                                    originator_loans[name] = loans_for_name
                                    log.info("Originator %r currently has %d loan(s) available.", name, len(loans_for_name))
                                else:
                                    log.info("Originator %r currently has no loans available.", name)

                        report_missing_loans(
                            "Swaper",
                            {name: bool(originator_loans.get(name)) for name in selected_originators},
                            state.setdefault("missing_loans", {}),
                            all_names=selected_originators,
                            grace_seconds=TRANSIENT_GRACE_SECONDS,
                        )

                        pass_attempts = []
                        budget_now = config.investable_balance(balance_now)
                        if budget_now < MIN_INVESTMENT_AMOUNT:
                            log.info(
                                "Investable balance %.2f EUR (balance %.2f EUR minus %.2f EUR kept uninvested) is below the "
                                "minimum (%.2f EUR) - availability was still checked above for diagnostics, but skipping "
                                "the actual auto-invest step.",
                                budget_now, balance_now, config.keep_uninvested, MIN_INVESTMENT_AMOUNT,
                            )
                        else:
                            # Per-country / per-originator caps ("Pourcentage max du
                            # solde par pays" / "par loan", relative to balance +
                            # everything already invested): an originator already
                            # at/above one of them is excluded from this run (same
                            # treatment as "0 loans available").
                            for name in list(originator_loans.keys()):
                                country = tracker.country_of(name)
                                if tracker.country_room(country) <= 0:
                                    log.info(
                                        "Originator %r (country %r) is blocked this run: already at/above the %s country cap.",
                                        name, country, country_cap_label,
                                    )
                                    if name not in country_blocked_originators:
                                        country_blocked_originators.append(name)
                                    del originator_loans[name]
                                    continue
                                if tracker.loan_room(name) <= 0:
                                    log.info("Originator %r is blocked this run: already at/above its own cap.", name)
                                    if name not in originator_cap_blocked:
                                        originator_cap_blocked.append(name)
                                    del originator_loans[name]

                            # Re-fetch (not just re-apply the filter) right before
                            # investing - the discovery-time list can already be
                            # stale by now since Swaper's manual inventory is
                            # extremely transient (a loan can be grabbed by someone
                            # else, or a new one can appear, within seconds).
                            candidates = []
                            loans_by_name = {}
                            for name in _available_originators_in_order(originator_loans):
                                try:
                                    refreshed_payload = _with_relogin_retry(
                                        lambda name=name: fetch_loans(page, captured_api_calls, groups=[group_of[name]])
                                    )
                                except Exception:
                                    log.exception("Failed to re-fetch loans for originator %r before investing - skipping it.", name)
                                    continue
                                current_loans = _filter_loans_by_min_interest_rate(
                                    extract_loans(refreshed_payload), min_interest_rate
                                )
                                if not current_loans:
                                    log.info("Originator %r no longer has any loan available right before investing - skipping.", name)
                                    continue
                                loans_by_name[name] = current_loans
                                for loan in current_loans:
                                    loan_id = loan.get("id")
                                    if loan_id is None:
                                        continue
                                    # "amount" is the whole loan (e.g. 1000 EUR); the part
                                    # actually still buyable is "totalSellSharesAmount" -
                                    # Swaper silently truncates a bigger buy to it.
                                    available, rate = _loan_offer(loan)
                                    days = _loan_term_days(loan)
                                    if config.loans[name].term_rejection_reason(months_from_days(days)) is not None:
                                        continue
                                    candidates.append(Candidate(loan_id, name, available, rate, days))

                            # One allocation across ALL candidate loans: per-originator
                            # rate bounds, min/max amount, caps and the "Répartition
                            # équivalente" flag (see shared/robot_config.py).
                            plan = plan_allocations(
                                candidates, tracker, budget_now, MIN_INVESTMENT_AMOUNT,
                                min_remaining=MIN_INVESTMENT_AMOUNT,
                            )
                            log.info("Investment plan (loan id -> EUR): %s", plan)
                            shares_by_name = {}
                            for candidate in candidates:
                                if candidate.id in plan:
                                    shares_by_name.setdefault(candidate.loan_name, {})[candidate.id] = plan[candidate.id]

                            for name, shares in shares_by_name.items():
                                log.info("Investing %.2f EUR into originator %r's loan(s).", sum(shares.values()), name)
                                if DRY_RUN:
                                    log.info("Dry run - nothing bought.")
                                    continue
                                try:
                                    attempts = _with_relogin_retry(
                                        lambda: _invest_available_loans(
                                            page, loans_by_name[name], shares, captured_api_calls, groups=[group_of[name]]
                                        )
                                    )
                                except Exception:
                                    log.exception("Failed to invest into originator %r's loan(s) - skipping it this run.", name)
                                    continue
                                for attempt in attempts:
                                    attempt["originator"] = name
                                    # Caps are updated after every attempt that
                                    # wasn't an outright error, so later investments
                                    # in the same run see them.
                                    if not attempt.get("error"):
                                        tracker.add(name, attempt.get("amount") or 0.0)
                                _record_history(attempts)
                                pass_attempts.extend(attempts)

                        investment_attempts.extend(pass_attempts)

                        if pass_attempts:
                            if any(a.get("confirmed") for a in pass_attempts):
                                # Refresh the balance used for the rest of this run
                                # (notification email etc.). The real buy response
                                # already embeds the post-investment balance
                                # (user.accountBalance) - use that directly instead
                                # of an extra full page reload when possible,
                                # falling back to a real refresh only if that can't
                                # be extracted.
                                fresh_balance = _extract_balance_from_attempts(pass_attempts)
                                if fresh_balance is not None:
                                    balance_now = fresh_balance
                                    log.info("Balance updated from the buy response: %.2f EUR (skipped an extra fetch).", balance_now)
                                else:
                                    payload = _with_relogin_retry(lambda: fetch_loans(page, captured_api_calls))
                                    balance_now = extract_balance(payload)
                            # else: nothing confirmed this run - balance/loans are
                            # unchanged, no refresh needed at all.
                        else:
                            log.info("Nothing to invest this run - stopping, the next scheduled run will check again.")
                    except Exception as exc:
                        # Unexpected error during discovery/investing (not one of
                        # the already-handled per-originator fetch/invest failures
                        # above, which just `continue` past that one originator) -
                        # stop the bot immediately rather than keep retrying
                        # blindly (see run_error's usage below - the summary email
                        # is still sent regardless).
                        log.exception("Unexpected error during the invest pass - stopping.")
                        run_error = str(exc)

                # Per-country status snapshot for the summary email (added
                # 2026-07-31, mirrors send_lendermarket_invest_summary_email()'s
                # "=== Seuil par pays ===" section) - built AFTER the invest loop
                # above so it reflects this run's own successful attempts too.
                country_status = tracker.country_status(relevant_countries) if tracker else {}
                originator_cap_status = tracker.loan_cap_status() if tracker else {}
        except SwaperMaintenanceMode as exc:
            # Transient external outage (site-wide maintenance), not a bug -
            # explicit user decision (2026-08-03): skip the rest of this run
            # cleanly, with no summary/error email and no failed exit code
            # (run_error stays None), so a maintenance window doesn't get
            # treated/alarmed like a real error.
            log.warning("Swaper appears to be in maintenance mode (%s) - skipping the rest of this run.", exc)
        except Exception as exc:
            # Any failure here (login, initial fetch, or anything above not
            # already caught by the invest loop's own try/except) stops the
            # bot immediately - the summary email is still sent afterward no
            # matter what (explicit user request), with this error included.
            log.exception("Failed to log in or fetch loans, or an unexpected error occurred.")
            run_error = str(exc)

        # Persist cookies/local storage so the next run can skip login (and
        # 2FA, thanks to the "trust this browser" checkbox) while the session
        # remains valid - only on a clean run, never after an error (the
        # session may be in a broken/partial state). Every call in this run
        # went through the same Playwright context, so its cookie jar
        # already reflects any mid-run rotation (e.g. XSRF-TOKEN) with no
        # separate syncing needed.
        if run_error is None:
            try:
                context.storage_state(path=str(STORAGE_STATE_FILE))
            except Exception:
                log.exception("Failed to persist storage state.")

    invest_history.flush("Swaper")
    loans = extract_loans(payload)
    balance = extract_balance(payload)

    log.info("Balance %s, %d loan(s) available.", "positive" if balance > 0 else "zero/unavailable", len(loans))

    # The only Swaper email: sent when an investment was attempted this run
    # or an error occurred (explicit user request, 2026-10-21). None for a
    # failed login: the workflow retries it on another runner.
    if investment_attempts or (run_error and logged_in):
        log.info(
            "Sending Swaper investment summary email (%d attempt(s) this run, error=%s).",
            len(investment_attempts), run_error,
        )
        send_swaper_investment_summary_email(
            investment_attempts,
            error=run_error,
            robot_config=robot_config,
        )

    # Cron-job.org schedule speed-up/slow-down (re-enabled 2026-09-09, see
    # shared/cron_schedule.py's own docstring) - poll faster while there's
    # money to invest. The two intervals come from the "Temps planification
    # solde (in)suffisant" columns of the Swaper row in "config robots"
    # (both required).
    sufficient = (robot_config.investable_balance(balance) if robot_config else balance) >= 10
    minutes = resolve_schedule_minutes("Swaper", sufficient, robot_config)
    if minutes is not None:
        ensure_schedule_interval(
            minutes,
            cron_job_id=SWAPER_CRON_JOB_ID, state_file=CRON_SCHEDULE_STATE_FILE, sufficient=sufficient,
        )

    save_state(STATE_FILE, state)

    if run_error:
        # Deferred from the with-block above so the summary email is always
        # sent first (explicit user request) - only now does this mark the
        # GitHub Actions job itself as failed.
        log.error("Exiting with a failure status this run due to: %s", run_error)
        sys.exit(1)


if __name__ == "__main__":
    run()
    exit_if_login_failed()