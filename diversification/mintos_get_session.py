"""Helper: opens a new tab in your REAL Chrome (a plain OS
process, not launched through Playwright) on mintos.com and
automatically fills in your email/password (MINTOS_EMAIL/MINTOS_PASSWORD)
and, if a 2FA page appears, your TOTP code (MINTOS_TOTP_SECRET) - then
captures the resulting session cookies and immediately runs the full
mintos_diversification.py fetch + Google Sheet update using that fresh
session, with no copy-pasting required. The ONLY thing you might still
need to do by hand is solve a CAPTCHA puzzle, IF Mintos happens to show
one (see below) - everything else is automatic.

Why the CAPTCHA can't be automated (but everything else now is, as of
2026-07-29): Mintos's login is gated by Google reCAPTCHA Enterprise (site
key `6Ldx1tcpAAAAAHgB7BUqc2A4h1Jn8ECfq416N2wT`), confirmed ADAPTIVE/
risk-based - it can show a real interactive puzzle even for a fully
genuine login with correct credentials, unpredictably (verified live
2026-07-29: the exact same credentials triggered a real interactive
puzzle on one run). Per this repo's security policy, CAPTCHAs are never
solved/bypassed programmatically, so there is no reliable way to automate
that ONE step - if it appears, this script pauses and asks you to solve
it in the visible window, then continues automatically from there
(including automating the 2FA step that follows, so you don't need to
type your TOTP code either).

On a GitHub runner (the "mintos" job of .github/workflows/diversification.yml,
Chrome on a virtual display, behind a Cloudflare WARP IP - the puzzle was shown
7 times out of 7 from plain runner IPs) nobody can solve the puzzle: if it
appears, the script keeps a screenshot (mintos_challenge.png) and fails right
away (the "mintos_retry" job then makes one more attempt). It never tries to
solve or bypass it.

Real Chrome vs. Playwright-launched Chromium: a real Chrome started as a
normal process (with `--remote-debugging-port` and a persistent dedicated
profile) has no automation launch signature and keeps its cookies/history
between runs, which gives reCAPTCHA a much better trust signal than a blank
fresh Chromium every time. It is NOT your everyday Chrome profile: since
Chrome 136, `--remote-debugging-port` is ignored on the default profile, so
a separate profile (kept in your home folder) is used. If a Chrome with that
profile is already running on the debug port, a new tab is opened in it.

Usage: `python -m diversification.mintos_get_session`
0. The session saved by the invest bot or by a previous report
   (monitors/mintos_invest_session_state.json) is tried first: while it still
   works, steps 1 to 5 are skipped and Chrome is not opened.
1. A tab opens in real Chrome on the Mintos login page.
2. Email/password are filled and submitted automatically.
3. IF a CAPTCHA puzzle appears on THIS login/password page (unpredictable,
   detected by looking for the reCAPTCHA iframe), the script waits for you
   to solve it AND submit the form yourself in the window, and continues
   automatically as soon as the navigation happens (no Enter needed).
4. IF a 2FA page appears, the TOTP code is filled and submitted
   automatically (tries the current/previous/next 30s window for clock-
   drift safety, same pattern as afranga_diversification.py). IF a
   SEPARATE CAPTCHA puzzle appears on THIS 2FA page (checked independently
   of step 3's), the script pauses again the same way, then keeps trying
   TOTP candidates once you've submitted it.
5. The script detects the moment you're fully logged in (URL leaves
   /login entirely), automatically captures the PHPSESSID/MW_SESSION_ID
   session cookies, and immediately calls
   `mintos_diversification.run(session=...)` with them - the account's
   current data is fetched and written to the Google Sheet right away.
6. The cookie values are never printed. They are saved in the session file of
   step 0, which the workflows only cache encrypted
   (scripts/session_file_cache.sh).

The Mintos session cookie renews itself on every authenticated request (a
fresh `Set-Cookie` with a later `Expires` came back on every API call tested
2026-07-24), so as long as something using these cookies runs at least once
within roughly 15 minutes of the last use, the session should keep sliding
forward indefinitely without needing to re-run this script. If the
scheduled job's cadence is sparser than that, or the account gets logged out
for any other reason, the next scheduled run will fail with a clear
"session expired" error (see mintos_diversification.py) telling you to
re-run this script.

Required env vars: MINTOS_EMAIL, MINTOS_PASSWORD, MINTOS_TOTP_SECRET (used
only locally by this helper to fill the login/2FA forms - never sent
anywhere but Mintos's own login form) - GOOGLE_SHEET_ID/GOOGLE_CREDENTIALS
are still needed (transitively, by mintos_diversification.run()) to write
the fetched data to the Sheet.
"""

import os
import subprocess
import sys
import time
import logging
from pathlib import Path

import pyotp
import requests
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

load_dotenv()
# Loaded before the project imports below: shared.google_sheet reads its settings at import time.
load_dotenv(Path(__file__).resolve().parent.parent / "to_ignore")

from diversification.mintos_diversification import SESSION_STATE_FILE, fetch_account_summary
from diversification.mintos_diversification import run as run_diversification
from shared.browser_stealth import close_real_chrome, human_mouse_wander, human_pause, human_type
from shared.ci_chrome import IN_CI, capture_evidence, chrome_ci_flags, find_chrome
from shared.report_date import REPORT_DATE_ENV_VAR, get_report_date_list
from shared.session_cache import get_or_refresh_session

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("mintos_get_session")

LOGIN_URL = "https://www.mintos.com/fr/login/"
LOGIN_WAIT_TIMEOUT_MS = 15_000  # after auto-submitting credentials, how long to wait before assuming a CAPTCHA is blocking
# In CI nobody can solve a CAPTCHA puzzle: fail fast (with a screenshot) instead of waiting.
MANUAL_WAIT_TIMEOUT_MS = 0 if IN_CI else 300_000  # how long to wait for a human to solve a CAPTCHA / finish logging in (detected automatically, no Enter needed)
DEBUG_PORT = 9334  # distinct from lande_get_session.py's 9333 so both can run side by side
# Persistent (not TEMP) so cookies/history survive between runs and reCAPTCHA sees a lived-in profile.
PROFILE_DIR = os.path.join(os.path.expanduser("~"), ".mintos_get_session_chrome_profile")
CDP_URL = f"http://localhost:{DEBUG_PORT}"

MINTOS_EMAIL = os.environ.get("MINTOS_EMAIL")
MINTOS_PASSWORD = os.environ.get("MINTOS_PASSWORD")
MINTOS_TOTP_SECRET = os.environ.get("MINTOS_TOTP_SECRET")


def _debug_port_open() -> bool:
    try:
        return requests.get(f"{CDP_URL}/json/version", timeout=1).ok
    except requests.RequestException:
        return False


def _ensure_real_chrome_running() -> None:
    if _debug_port_open():
        log.info("Real Chrome already running on debug port %s - a new tab will be opened in it.", DEBUG_PORT)
        return
    chrome_path = find_chrome()
    log.info("Launching real Chrome (%s) with a persistent profile, remote debugging on :%s ...", chrome_path, DEBUG_PORT)
    subprocess.Popen([
        chrome_path,
        f"--remote-debugging-port={DEBUG_PORT}",
        f"--user-data-dir={PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        *chrome_ci_flags(),
        "about:blank",
    ])
    for _ in range(60):
        if _debug_port_open():
            return
        time.sleep(0.5)
    raise RuntimeError(
        f"Chrome did not expose the debug port {DEBUG_PORT}. If a Chrome using the profile "
        f"{PROFILE_DIR} is already open without it, close that window and retry."
    )


def _dismiss_cookie_banner(page) -> None:
    for selector in ("#onetrust-accept-btn-handler", "button:has-text('Tout accepter')", "button:has-text('Accept all')"):
        try:
            page.locator(selector).click(timeout=4000)
            return
        except PlaywrightTimeoutError:
            continue


def _reached_twofactor_or_past_login(url: str) -> bool:
    return "/login/twofactor" in url or "/login" not in url


def _captcha_visible(page) -> bool:
    """Detects Mintos's reCAPTCHA Enterprise challenge iframe on whichever
    page is currently shown, so login/2FA submission can tell a puzzle
    that's actually blocking progress apart from a plain slow response."""
    try:
        return page.locator("iframe[src*='recaptcha' i], iframe[title*='recaptcha' i]").first.is_visible()
    except Exception:
        return False


def _give_up_in_ci(page, reason: str) -> None:
    """On a runner nobody can finish the login by hand. A CAPTCHA puzzle is never solved or bypassed programmatically
    (repo policy): keep a screenshot and stop, so the failure is explicit."""
    if not IN_CI:
        return
    log.error("%s - not solvable on a runner (CAPTCHAs are never solved programmatically). Giving up.", reason)
    capture_evidence("mintos_challenge.png", page=page)
    sys.exit(1)


def _submit_credentials(page) -> None:
    human_type(page.locator("#login-username"), MINTOS_EMAIL)
    human_pause()
    human_type(page.locator("#login-password"), MINTOS_PASSWORD)
    human_pause(0.3, 0.9)
    page.locator("[data-testid='login-button']").click()
    try:
        page.wait_for_url(_reached_twofactor_or_past_login, timeout=LOGIN_WAIT_TIMEOUT_MS)
        return
    except PlaywrightTimeoutError:
        pass

    if _captcha_visible(page):
        log.warning("CAPTCHA puzzle detected on the login page (Mintos's reCAPTCHA is adaptive/unpredictable).")
        _give_up_in_ci(page, "CAPTCHA puzzle on the login page")
    else:
        log.warning("Still on the login page after submitting credentials (no CAPTCHA iframe detected - might just be slow).")
        _give_up_in_ci(page, "Still on the login page after submitting credentials")
    log.warning("Please solve the CAPTCHA puzzle (if shown) and submit the login form in the browser window - continuing automatically once the login goes through...")
    try:
        # The user's own submit click (after solving the puzzle) triggers the
        # navigation - wait for it instead of asking for an Enter key press.
        page.wait_for_url(_reached_twofactor_or_past_login, timeout=MANUAL_WAIT_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        log.warning("Still on the login page after waiting - will fall back to a fully manual login.")


def _submit_totp(page) -> bool:
    """Tries 3 candidate TOTP codes (current/previous/next 30s window, same
    resilience pattern as afranga_diversification.py/lendermarket_invest_bot.py)
    against the 2FA form. Returns True once the page moves off /twofactor.

    If a SEPARATE CAPTCHA puzzle shows up on this 2FA page (verified to be
    possible independently of the login-page one), pauses and asks the user
    to solve it and submit the form themselves, then waits for that
    navigation, instead of silently burning through TOTP candidates."""
    totp = pyotp.TOTP(MINTOS_TOTP_SECRET)
    now = int(time.time())
    for candidate in (totp.at(now), totp.at(now - 30), totp.at(now + 30)):
        human_type(page.get_by_label("Code à 6\xa0chiffres"), candidate)
        human_pause(0.3, 0.9)
        page.get_by_role("button", name="Se connecter").click()
        try:
            page.wait_for_url(lambda u: "/login/twofactor" not in u, timeout=8000)
            return True
        except PlaywrightTimeoutError:
            if not _captcha_visible(page):
                continue
            log.warning("CAPTCHA puzzle detected on the 2FA page.")
            _give_up_in_ci(page, "CAPTCHA puzzle on the 2FA page")
            log.warning("Please solve the CAPTCHA puzzle and submit the 2FA form in the browser window - continuing automatically once it goes through...")
            try:
                page.wait_for_url(lambda u: "/login/twofactor" not in u, timeout=MANUAL_WAIT_TIMEOUT_MS)
                return True
            except PlaywrightTimeoutError:
                continue
    return False


def build_session_from_cookies(cookies: dict) -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0"})
    session.cookies.set("PHPSESSID", cookies["PHPSESSID"], domain="www.mintos.com", path="/")
    session.cookies.set("MW_SESSION_ID", cookies["MW_SESSION_ID"], domain="www.mintos.com", path="/")
    return session


def _set_login_output(outcome: str) -> None:
    """Tells the workflow that Chrome was used and how the login ended: it then saves or empties the Chrome profile."""
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as output:
            output.write(f"login={outcome}\n")


def login_and_get_cookies() -> dict:
    """Logs into Mintos in real Chrome (see the module docstring) and returns
    the {"PHPSESSID", "MW_SESSION_ID"} cookies. Exits (SystemExit) when the
    login cannot be completed, e.g. a CAPTCHA puzzle on a runner."""
    _set_login_output("failure")
    _ensure_real_chrome_running()
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(CDP_URL)
        context = browser.contexts[0]
        page = context.new_page()

        log.info("Navigating to the Mintos login page...")
        page.goto(LOGIN_URL, wait_until="domcontentloaded")
        if "/login" in page.url:
            _dismiss_cookie_banner(page)
            human_mouse_wander(page)
        else:
            log.info("Already logged in (reused session) - skipping the login step.")

        if "/login" in page.url and MINTOS_EMAIL and MINTOS_PASSWORD:
            log.info("Filling email/password automatically...")
            _submit_credentials(page)

        totp_attempted = False
        if "/login/twofactor" in page.url and MINTOS_TOTP_SECRET:
            log.info("Filling 2FA code automatically...")
            totp_attempted = True
            if not _submit_totp(page):
                log.warning("All 3 TOTP candidates were rejected.")

        if "/login" in page.url:
            _give_up_in_ci(page, f"Still on {page.url} after the automatic login")
            log.warning("Still on %s - please finish logging in manually in the browser window - continuing automatically once done...", page.url)
            deadline = time.time() + MANUAL_WAIT_TIMEOUT_MS / 1000
            while "/login" in page.url:
                if time.time() > deadline:
                    log.error("Timed out waiting for the manual login to complete.")
                    sys.exit(1)
                # The user may reach the 2FA page late (e.g. after a slow CAPTCHA): fill the TOTP then.
                if "/login/twofactor" in page.url and MINTOS_TOTP_SECRET and not totp_attempted:
                    log.info("2FA page reached - filling 2FA code automatically...")
                    totp_attempted = True
                    if not _submit_totp(page):
                        log.warning("All 3 TOTP candidates were rejected - please enter the code manually.")
                    continue
                page.wait_for_timeout(1000)

        log.info("Login detected, current URL: %s", page.url)

        raw_cookies = context.cookies()
        wanted = {c["name"]: c["value"] for c in raw_cookies if c["name"] in ("PHPSESSID", "MW_SESSION_ID")}
        page.close()
        # Dedicated Chrome profile: quit it (closes every tab) now the cookies are read.
        close_real_chrome(browser)
        try:
            browser.close()
        except Exception:
            pass

    if "PHPSESSID" not in wanted or "MW_SESSION_ID" not in wanted:
        log.error("Could not find PHPSESSID/MW_SESSION_ID cookies after login - got: %r", list(wanted.keys()))
        sys.exit(1)

    _set_login_output("success")
    return wanted


def open_session() -> requests.Session:
    """The saved session while it still works (no login, hence no CAPTCHA), else a real Chrome login."""
    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0"})

    def login() -> tuple:
        cookies = login_and_get_cookies()
        session.cookies.clear()
        session.cookies.update(build_session_from_cookies(cookies).cookies)
        return None, {}

    get_or_refresh_session(
        session, SESSION_STATE_FILE, fetch_fn=lambda extra: fetch_account_summary(session),
        login_fn=login, platform_name="Mintos",
    )
    return session


def main() -> None:
    session = open_session()
    report_dates = get_report_date_list()
    log.info("Session ready - reusing it for %d month(s) (no re-login needed)...", len(report_dates))
    for i, report_date in enumerate(report_dates, start=1):
        if report_date:
            os.environ[REPORT_DATE_ENV_VAR] = report_date
        else:
            os.environ.pop(REPORT_DATE_ENV_VAR, None)
        log.info("[%d/%d] Running the Mintos diversification fetch for %s...", i, len(report_dates), report_date or "today")
        run_diversification(session=session)

    log.info("Done. Cookie values were not displayed.")


if __name__ == "__main__":
    main()
