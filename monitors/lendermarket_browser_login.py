"""Lendermarket's password step in a real Chrome: the login form requires a Cloudflare Turnstile token (seen
2026-12-30), which a pure HTTP login cannot provide.

Chrome is a plain process (on a runner: under xvfb-run, see the workflows) and the script detaches from it while the
security check runs, as it does not pass while Playwright is attached. Nothing is clicked in the check itself. The
2FA step and everything after stay pure HTTP (see lendermarket_invest_bot.login()).
"""

import logging
import shutil
import subprocess
import tempfile
import time

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright

from shared.browser_stealth import close_real_chrome, human_pause, human_type
from shared.ci_chrome import _wait_for_debug_port, capture_evidence, chrome_ci_flags, find_chrome, wait_for_site_page

log = logging.getLogger("lendermarket_browser_login")

LOGIN_PAGE = "https://app.lendermarket.com/fr/connexion"
DEBUG_PORT = 9336
SECURITY_CHECK_SECONDS = 25
SUBMIT_ATTEMPTS = 3


def _attach(playwright) -> tuple:
    browser = playwright.chromium.connect_over_cdp(f"http://localhost:{DEBUG_PORT}")
    pages = [page for context in browser.contexts for page in context.pages]
    return browser, next(page for page in pages if "lendermarket.com" in page.url)


def browser_password_login(email: str, password: str, api_base: str) -> tuple:
    """`(login response body, its Date header, Chrome's cookies for `api_base`)`."""
    profile = tempfile.mkdtemp(prefix="lendermarket_login_")
    process = subprocess.Popen([
        find_chrome(), f"--remote-debugging-port={DEBUG_PORT}", f"--user-data-dir={profile}",
        "--no-first-run", "--no-default-browser-check", *chrome_ci_flags(), LOGIN_PAGE,
    ])
    try:
        _wait_for_debug_port(DEBUG_PORT)
        if not wait_for_site_page(DEBUG_PORT, "lendermarket.com/", 120, "Lendermarket", settle=10):
            raise RuntimeError("The Lendermarket login page never showed up.")
        with sync_playwright() as playwright:
            browser, page = _attach(playwright)
            page.wait_for_selector("#password", timeout=30000)
            # The cookie banner covers the button; removing it accepts nothing.
            page.evaluate("document.querySelector('#usercentrics-cmp-ui')?.remove()")
            human_type(page.locator("#email"), email)
            human_pause()
            human_type(page.locator("#password"), password)
            browser.close()  # detaches only

        for attempt in range(1, SUBMIT_ATTEMPTS + 1):
            time.sleep(SECURITY_CHECK_SECONDS)
            with sync_playwright() as playwright:
                browser, page = _attach(playwright)
                page.evaluate("document.querySelector('#usercentrics-cmp-ui')?.remove()")
                try:
                    with page.expect_response(
                        lambda r: "/users/v1/auth/login" in r.url and r.request.method == "POST", timeout=20000,
                    ) as submitted:
                        page.click("button#submit")
                except PlaywrightTimeoutError:
                    log.warning("Security check not passed yet (attempt %d/%d).", attempt, SUBMIT_ATTEMPTS)
                    if attempt == SUBMIT_ATTEMPTS:
                        # Emptied first: the screenshot is uploaded by the workflow.
                        page.fill("#email", "")
                        page.fill("#password", "")
                        capture_evidence("lendermarket_challenge.png", page=page)
                    browser.close()
                    continue
                response = submitted.value
                if not response.ok:
                    raise RuntimeError(f"Lendermarket refused the login (status={response.status}): {response.text()[:300]}")
                result = response.json(), response.headers.get("date"), browser.contexts[0].cookies(api_base)
                close_real_chrome(browser)
                return result
        raise RuntimeError("Lendermarket's security check did not pass: no login request could be sent.")
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
        shutil.rmtree(profile, ignore_errors=True)
