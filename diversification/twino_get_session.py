"""Helper (local or GitHub Actions): logs in to twino.eu with a REAL Chrome and
runs the full twino_diversification.py fetch + Google Sheet update with that
session.

Same approach as lande_get_session.py (see its docstring for the full
explanation): twino.eu sits behind a Cloudflare challenge that blocks
Playwright-launched browsers, so Chrome is started as a plain
`subprocess.Popen(...)` with `--remote-debugging-port` and a dedicated
persistent `--user-data-dir`, and Playwright only attaches with
`connect_over_cdp()` once the login page is displayed (verified locally
2026-12-18: Cloudflare passes by itself in this setup, no manual click needed;
if it asks for one, solve it by hand in the window - the script waits).

Flow:
1. Real Chrome opens on https://www.twino.eu/en/login/.
2. Once the page is displayed, the Usercentrics cookie banner is dismissed
   ("Save Settings"), then email + password (TWINO_EMAIL/TWINO_PASSWORD) are
   submitted, followed by the 2FA code (TWINO_TOTP_SECRET, 3 candidate codes:
   current / previous / next 30s window). Anything unexpected is left to you:
   finish the login by hand in the same window, the script continues by itself.
3. The two session cookies (`hazelcast.sessionId`, `cf_clearance`) and the
   browser's User-Agent (cf_clearance is bound to it) are read, Chrome is
   closed, and `twino_diversification.run(session=...)` is called once per
   month of REPORT_DATE_MONTHS/REPORT_DATE (today by default). Cookie values
   are never printed; they stay in the Chrome profile, which the workflow
   keeps encrypted between runs (scripts/chrome_profile_cache.sh).

Usage: `python -m diversification.twino_get_session` (also run by
run_manual_platform.ps1).

GitHub Actions: the "twino" job of diversification-protected.yml runs this same script
under `xvfb-run` (Chrome must NOT be headless) with the runner's own Google
Chrome and the TWINO_* repository secrets. Nobody can help there, so waits are
shortened. From a runner's datacenter IP Cloudflare shows a "Verify you are
human" checkbox that doesn't pass by itself: _click_challenge_checkbox() clicks
it with real X events (xdotool). The check stopped passing from plain runner IPs
(2026-12-18), then from Cloudflare WARP ones, so the "twino" jobs connect Proton
VPN first (see the "Connect Proton VPN (WireGuard)" step of the workflow, secret
PROTON_WG_CONFIG). If it ever stops passing, the job fails with the tabs seen and
a screenshot of the page.

Required env vars (read from .env, then from the gitignored `to_ignore`
file): TWINO_EMAIL, TWINO_PASSWORD, TWINO_TOTP_SECRET, plus
GOOGLE_SHEET_ID/GOOGLE_CREDENTIALS for the Sheet update.
"""

import logging
import os
import subprocess
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()
# Loaded before the project imports below: shared.google_sheet reads its settings at import time.
load_dotenv(Path(__file__).resolve().parent.parent / "to_ignore")

import pyotp
import requests
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from diversification.twino_diversification import build_session_from_cookies, run as run_diversification
from shared.browser_stealth import close_real_chrome, human_mouse_wander, human_pause, human_type
from shared.ci_chrome import (
    IN_CI, capture_evidence, chrome_ci_flags, click_checkbox_candidates, find_chrome, set_login_output, wait_for_site_page,
)
from shared.report_date import REPORT_DATE_ENV_VAR, get_report_date_list

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("twino_get_session")

LOGIN_URL = "https://www.twino.eu/en/login/"
AUTHENTICATED_PATH = "/auth/"
# In CI nobody can solve a challenge or finish a login by hand: fail fast instead of waiting.
CLOUDFLARE_WAIT_TIMEOUT = 120 if IN_CI else 300
MANUAL_WAIT_TIMEOUT = 0 if IN_CI else 300  # seconds to wait for a human to finish logging in (detected automatically)
DEBUG_PORT = 9444
# Persistent (not TEMP) so cookies/history survive between runs and Cloudflare sees a lived-in profile.
PROFILE_DIR = os.path.join(os.path.expanduser("~"), ".twino_get_session_chrome_profile")

TWINO_EMAIL = os.environ.get("TWINO_EMAIL")
TWINO_PASSWORD = os.environ.get("TWINO_PASSWORD")
TWINO_TOTP_SECRET = os.environ.get("TWINO_TOTP_SECRET")


def _debug_port_open() -> bool:
    try:
        return requests.get(f"http://localhost:{DEBUG_PORT}/json/version", timeout=1).ok
    except requests.RequestException:
        return False


def _wait_for_page(timeout: float) -> bool:
    # A not-yet-loaded tab shows the bare hostname as its title.
    return wait_for_site_page(DEBUG_PORT, "twino.eu/", timeout, "Twino", extra_challenge_titles=("www.twino.eu",))


def _is_authenticated(page) -> bool:
    return AUTHENTICATED_PATH in page.url


def _dismiss_cookie_banner(page) -> None:
    # The Usercentrics banner otherwise intercepts the clicks on the login form.
    try:
        page.get_by_role("button", name="Save Settings").click(timeout=5000)
    except PlaywrightTimeoutError:
        pass


def _wait_for_login_form(page) -> None:
    """The tab title can look like a regular page while a Cloudflare challenge is still showing: if the login form is
    not there, click the checkbox (CI) and keep waiting; keep a screenshot if it never comes."""
    for attempt in range(3):
        try:
            page.locator("input[type=email]").wait_for(state="visible", timeout=20000)
            return
        except PlaywrightTimeoutError:
            log.warning("Login form not visible (title %r, url %s).", page.title(), page.url)
            if attempt == 0 and IN_CI:
                capture_evidence("twino_challenge.png", page=page)
            if IN_CI:
                click_checkbox_candidates(lambda: False)


def _submit_credentials(page) -> None:
    _wait_for_login_form(page)
    human_type(page.locator("input[type=email]"), TWINO_EMAIL)
    human_pause()
    human_type(page.locator("input[type=password]"), TWINO_PASSWORD)
    human_pause(0.3, 0.9)
    page.locator("button[type=submit]").click()


def _submit_totp(page) -> bool:
    """Tries 3 candidate TOTP codes (current/previous/next 30s window). True once the page reaches the investor area."""
    totp = pyotp.TOTP(TWINO_TOTP_SECRET)
    now = int(time.time())
    for candidate in (totp.at(now), totp.at(now - 30), totp.at(now + 30)):
        try:
            page.locator("input[placeholder=code]").fill("", timeout=15000)
        except PlaywrightTimeoutError:
            return _is_authenticated(page)
        human_type(page.locator("input[placeholder=code]"), candidate)
        human_pause(0.3, 0.9)
        page.locator("button[type=submit]").click()
        try:
            page.wait_for_url(lambda u: AUTHENTICATED_PATH in u, timeout=10000)
            return True
        except PlaywrightTimeoutError:
            continue
    return False


def main() -> None:
    if not TWINO_EMAIL or not TWINO_PASSWORD:
        log.error("TWINO_EMAIL and TWINO_PASSWORD environment variables are required.")
        sys.exit(1)

    set_login_output("failure")
    chrome_path = find_chrome()
    log.info("Launching real Chrome (%s) with a persistent profile, remote debugging on :%s ...", chrome_path, DEBUG_PORT)
    subprocess.Popen([
        chrome_path,
        f"--remote-debugging-port={DEBUG_PORT}",
        f"--user-data-dir={PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        *chrome_ci_flags(),
        LOGIN_URL,
    ])
    for _ in range(60):
        if _debug_port_open():
            break
        time.sleep(0.5)
    else:
        log.error(
            "Chrome did not expose the debug port %s. If a Chrome using the profile %s is already open "
            "without it, close that window and retry.", DEBUG_PORT, PROFILE_DIR,
        )
        sys.exit(1)

    if not _wait_for_page(CLOUDFLARE_WAIT_TIMEOUT):
        log.error("Timed out waiting for the Cloudflare check to be passed / the Twino page to appear.")
        # Blocked before the login page: keep the saved profile, an empty one passes no better.
        set_login_output("unreachable")
        if IN_CI:
            capture_evidence("twino_challenge.png", port=DEBUG_PORT)
        sys.exit(1)

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://localhost:{DEBUG_PORT}")
        context = browser.contexts[0]
        page = context.pages[0] if context.pages else context.new_page()
        human_mouse_wander(page)

        if _is_authenticated(page):
            log.info("Already logged in (reused profile).")
        else:
            _dismiss_cookie_banner(page)
            log.info("Filling email/password automatically...")
            _submit_credentials(page)
            if not _is_authenticated(page) and TWINO_TOTP_SECRET:
                log.info("Filling 2FA code automatically...")
                if not _submit_totp(page):
                    log.warning("All 3 TOTP candidates were rejected.")

        if not _is_authenticated(page):
            log.warning("Not logged in yet (current URL: %s) - please finish logging in manually in the browser window...", page.url)
            deadline = time.time() + MANUAL_WAIT_TIMEOUT
            while not _is_authenticated(page):
                if time.time() > deadline:
                    log.error("Timed out waiting for the manual login to complete.")
                    sys.exit(1)
                page.wait_for_timeout(1000)

        raw_cookies = context.cookies()
        user_agent = page.evaluate("() => navigator.userAgent")
        languages = page.evaluate("() => navigator.languages")
        # Dedicated Chrome profile: quit it (closes every tab) now the cookies are read.
        close_real_chrome(browser)
        try:
            browser.close()
        except Exception:
            pass

    wanted = {c["name"]: c["value"] for c in raw_cookies if c["name"] in ("hazelcast.sessionId", "cf_clearance")}
    missing = [name for name in ("hazelcast.sessionId", "cf_clearance") if name not in wanted]
    if missing:
        log.error("Could not find cookie(s) %s after login - got: %r", missing, list(wanted.keys()))
        sys.exit(1)
    set_login_output("success")

    session = build_session_from_cookies(wanted["hazelcast.sessionId"], wanted["cf_clearance"], user_agent, languages)
    report_dates = get_report_date_list()
    log.info("Session captured - reusing it for %d month(s) (no re-login needed)...", len(report_dates))
    for i, report_date in enumerate(report_dates, start=1):
        if report_date:
            os.environ[REPORT_DATE_ENV_VAR] = report_date
        else:
            os.environ.pop(REPORT_DATE_ENV_VAR, None)
        log.info("[%d/%d] Running the Twino diversification fetch for %s...", i, len(report_dates), report_date or "today")
        run_diversification(session=session)

    log.info("Done. Cookie values were not displayed.")


if __name__ == "__main__":
    main()
