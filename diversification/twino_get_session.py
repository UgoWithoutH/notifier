"""LOCAL-ONLY helper: logs in to twino.eu with your REAL Chrome and runs the
full twino_diversification.py fetch + Google Sheet update with that session.

Same approach as lande_get_session.py (see its docstring for the full
explanation): twino.eu sits behind a Cloudflare challenge that blocks
Playwright-launched browsers, so Chrome is started as a plain
`subprocess.Popen(...)` with `--remote-debugging-port` and a dedicated
persistent `--user-data-dir`, and Playwright only attaches with
`connect_over_cdp()` once the login page is displayed (verified 2026-12-18:
Cloudflare passes by itself in this setup, no manual click needed; if it
asks for one, solve it by hand in the window - the script waits).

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
   stay in memory and are never printed or persisted.

Usage: `python -m diversification.twino_get_session` (also run by
run_manual_platform.ps1).

GitHub Actions: the "twino" job of diversification.yml runs this same script
under `xvfb-run` (Chrome must NOT be headless) with the runner's own Google
Chrome and the TWINO_* repository secrets. Nobody can help there, so waits are
shortened and a Cloudflare challenge that doesn't pass by itself fails the job
with the tabs seen in the log. UNVERIFIED from a runner's datacenter IP: Cloudflare
may refuse it, in which case run the helper locally instead.

Required env vars (read from .env, then from the gitignored `to_ignore`
file): TWINO_EMAIL, TWINO_PASSWORD, TWINO_TOTP_SECRET, plus
GOOGLE_SHEET_ID/GOOGLE_CREDENTIALS for the Sheet update.
"""

import json
import logging
import os
import shutil
import subprocess
import sys
import time
import urllib.request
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
from shared.report_date import REPORT_DATE_ENV_VAR, get_report_date_list

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("twino_get_session")

LOGIN_URL = "https://www.twino.eu/en/login/"
AUTHENTICATED_PATH = "/auth/"
IN_CI = os.environ.get("GITHUB_ACTIONS") == "true"
# In CI nobody can solve a challenge or finish a login by hand: fail fast instead of waiting.
CLOUDFLARE_WAIT_TIMEOUT = 120 if IN_CI else 300
MANUAL_WAIT_TIMEOUT = 0 if IN_CI else 300  # seconds to wait for a human to finish logging in (detected automatically)
DEBUG_PORT = 9444
CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
]
# Persistent (not TEMP) so cookies/history survive between runs and Cloudflare sees a lived-in profile.
PROFILE_DIR = os.path.join(os.path.expanduser("~"), ".twino_get_session_chrome_profile")
CHALLENGE_TITLES = ("un instant", "just a moment", "attention required", "performing", "www.twino.eu")
# Centre of the "Verify you are human" checkbox in the page's viewport (1280 px wide window), see _click_challenge_checkbox.
CHALLENGE_CHECKBOX_VIEWPORT_POS = (213, 337)

TWINO_EMAIL = os.environ.get("TWINO_EMAIL")
TWINO_PASSWORD = os.environ.get("TWINO_PASSWORD")
TWINO_TOTP_SECRET = os.environ.get("TWINO_TOTP_SECRET")


def _find_chrome() -> str:
    for path in CHROME_CANDIDATES:
        if os.path.exists(path):
            return path
    found = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
    if found:
        return found
    raise RuntimeError(
        f"Could not find Chrome in any of: {CHROME_CANDIDATES}. "
        "Install Google Chrome, or edit CHROME_CANDIDATES in this file with your real chrome path."
    )


def _chrome_ci_flags() -> list:
    # The runner's Chrome runs as a container user without the setuid sandbox and with a small /dev/shm.
    flags = ["--no-sandbox", "--disable-dev-shm-usage", "--window-size=1280,900"] if IN_CI else []
    return flags + os.environ.get("TWINO_CHROME_EXTRA_FLAGS", "").split()


def _debug_port_open() -> bool:
    try:
        return requests.get(f"http://localhost:{DEBUG_PORT}/json/version", timeout=1).ok
    except requests.RequestException:
        return False


def _page_titles() -> list:
    try:
        with urllib.request.urlopen(f"http://localhost:{DEBUG_PORT}/json", timeout=2) as resp:
            targets = json.load(resp)
    except (OSError, ValueError):
        return []
    return [t for t in targets if t.get("type") == "page" and "twino.eu/" in t.get("url", "")]


def _page_displayed() -> bool:
    """Reads Chrome's plain HTTP debug endpoint (/json) - NO CDP session is attached, since attaching while
    Cloudflare's challenge is running can make it loop. True once a twino.eu tab shows a non-challenge title."""
    targets = _page_titles()
    return bool(targets) and not targets[0].get("title", "").lower().startswith(CHALLENGE_TITLES)


def _click_challenge_checkbox() -> None:
    """CI only: Cloudflare shows a "Verify you are human" checkbox (seen in the screenshot of the failed runs) at a fixed
    spot of the page, left-aligned. Chrome runs on a virtual display without window manager, so the height of its toolbar
    is unknown: real X clicks (xdotool, not CDP, which Turnstile detects) are tried on a few candidate offsets - on the
    blank challenge page the wrong ones are harmless."""
    if not shutil.which("xdotool"):
        log.warning("xdotool not installed - cannot click the Cloudflare checkbox.")
        return
    for toolbar_offset in range(60, 181, 20):
        if _page_displayed():
            return
        y = CHALLENGE_CHECKBOX_VIEWPORT_POS[1] + toolbar_offset
        subprocess.run(["xdotool", "mousemove", "--sync", str(CHALLENGE_CHECKBOX_VIEWPORT_POS[0]), str(y)], check=False)
        time.sleep(0.4)
        subprocess.run(["xdotool", "click", "1"], check=False)
        time.sleep(1.5)
    log.info("Clicked the Cloudflare checkbox candidates.")


def _wait_for_page(timeout: float, settle: float = 2) -> bool:
    start = time.time()
    deadline = start + timeout
    clicks = 0
    log.info("Waiting for the Cloudflare check to pass (solve it by hand in Chrome if it asks)...")
    while time.time() < deadline:
        if _page_displayed():
            time.sleep(settle)
            if _page_displayed():
                log.info("Twino page displayed - continuing automatically.")
                return True
        if IN_CI and clicks < 3 and time.time() - start > 15 + 25 * clicks:
            clicks += 1
            _click_challenge_checkbox()
        time.sleep(0.5)
    log.error("Tabs seen when giving up: %r", [(t.get("title"), t.get("url")) for t in _page_titles()])
    return False


def _is_authenticated(page) -> bool:
    return AUTHENTICATED_PATH in page.url


def _dismiss_cookie_banner(page) -> None:
    # The Usercentrics banner otherwise intercepts the clicks on the login form.
    try:
        page.get_by_role("button", name="Save Settings").click(timeout=5000)
    except PlaywrightTimeoutError:
        pass


def _submit_credentials(page) -> None:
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


def _capture_challenge_evidence() -> None:
    """Last-resort diagnostics when Cloudflare never lets the page through: screenshot (uploaded as an artifact by the
    workflow) and the visible text of the tab. Attaching over CDP is fine here, the run is failing anyway."""
    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://localhost:{DEBUG_PORT}")
            page = browser.contexts[0].pages[0]
            page.screenshot(path=str(Path(__file__).resolve().parent / "twino_challenge.png"))
            log.error("Visible text of the tab: %r", page.inner_text("body", timeout=5000)[:600])
    except Exception as exc:
        log.error("Could not capture the challenge page: %s", exc)


def main() -> None:
    if not TWINO_EMAIL or not TWINO_PASSWORD:
        log.error("TWINO_EMAIL and TWINO_PASSWORD environment variables are required.")
        sys.exit(1)

    chrome_path = _find_chrome()
    log.info("Launching real Chrome (%s) with a persistent profile, remote debugging on :%s ...", chrome_path, DEBUG_PORT)
    subprocess.Popen([
        chrome_path,
        f"--remote-debugging-port={DEBUG_PORT}",
        f"--user-data-dir={PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        *_chrome_ci_flags(),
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
        if IN_CI:
            _capture_challenge_evidence()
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

    session = build_session_from_cookies(wanted["hazelcast.sessionId"], wanted["cf_clearance"], user_agent)
    if os.environ.get("TWINO_SESSION_ONLY") == "1":
        # CI experiments (twino_ci_experiment.yml): prove the login works from the runner, without touching the Sheet.
        log.info("TWINO_SESSION_ONLY=1: login OK, session valid=%s - nothing fetched or written.", bool(session))
        return
    report_dates = get_report_date_list()
    log.info("Session captured - reusing it for %d month(s) (no re-login needed)...", len(report_dates))
    for i, report_date in enumerate(report_dates, start=1):
        if report_date:
            os.environ[REPORT_DATE_ENV_VAR] = report_date
        else:
            os.environ.pop(REPORT_DATE_ENV_VAR, None)
        log.info("[%d/%d] Running the Twino diversification fetch for %s...", i, len(report_dates), report_date or "today")
        run_diversification(session=session)

    log.info("Done. The authenticated session was kept in memory; cookie values were not displayed or persisted.")


if __name__ == "__main__":
    main()
