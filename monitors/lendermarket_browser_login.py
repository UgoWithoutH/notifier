"""Lendermarket's password step in a real Chrome: the login form requires a Cloudflare Turnstile token (seen
2026-12-30), which a pure HTTP login cannot provide.

Chrome is a plain process (on a runner: under xvfb-run, see the workflows) and the script detaches from it while the
security check runs, as it does not pass while Playwright is attached. Nothing is clicked in the check itself. The
2FA step and everything after stay pure HTTP (see lendermarket_invest_bot.login()).

Like Swaper's: the profile is kept between runs (encrypted in the Actions cache, emptied after a failed login, see
scripts/chrome_profile_cache.sh), so the site sees the same browser again.
"""

import logging
import os
import subprocess
import time

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright

from shared.browser_stealth import close_real_chrome, human_mouse_wander, human_pause, human_type
from shared.ci_chrome import (
    _wait_for_debug_port, capture_evidence, chrome_ci_flags, find_chrome, set_login_output, wait_for_site_page,
)

log = logging.getLogger("lendermarket_browser_login")

LOGIN_PAGE = "https://app.lendermarket.com/fr/connexion"
DEBUG_PORT = 9336
SECURITY_CHECK_SECONDS = 25
SUBMIT_ATTEMPTS = 3
# Name expected by scripts/chrome_profile_cache.sh.
PROFILE_DIR = os.path.join(os.path.expanduser("~"), ".lendermarket_get_session_chrome_profile")


def _attach(playwright) -> tuple:
    browser = playwright.chromium.connect_over_cdp(f"http://localhost:{DEBUG_PORT}")
    pages = [page for context in browser.contexts for page in context.pages]
    return browser, next(page for page in pages if "lendermarket.com" in page.url)


def _block_without_token(route) -> None:
    """The site submits the form even when the security check gave no token, and such a login is refused as wrong
    credentials: it is not sent at all."""
    if (route.request.post_data_json or {}).get("turnstileToken"):
        route.continue_()
    else:
        log.warning("No security token: login request blocked.")
        route.abort()


def browser_password_login(email: str, password: str, api_base: str) -> tuple:
    """`(login response body, its Date header, Chrome's cookies for `api_base`)`."""
    set_login_output("failure")
    process = subprocess.Popen([
        find_chrome(), f"--remote-debugging-port={DEBUG_PORT}", f"--user-data-dir={PROFILE_DIR}",
        "--no-first-run", "--no-default-browser-check", *chrome_ci_flags(),
        "--window-size=1920,1080", "--lang=fr-FR", "about:blank",
    ], env={**os.environ, "TZ": "Europe/Paris"})
    try:
        _wait_for_debug_port(DEBUG_PORT)
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(f"http://localhost:{DEBUG_PORT}")
            context = browser.contexts[0]
            # A session still alive in the profile would skip the login form.
            context.clear_cookies(name="users_session")
            context.pages[0].goto(LOGIN_PAGE, wait_until="commit")
            browser.close()  # detaches only
        if not wait_for_site_page(DEBUG_PORT, "lendermarket.com/", 120, "Lendermarket", settle=10):
            set_login_output("unreachable")
            raise RuntimeError("The Lendermarket login page never showed up.")
        with sync_playwright() as playwright:
            browser, page = _attach(playwright)
            page.wait_for_selector("#password", timeout=30000)
            # The cookie banner covers the button; removing it accepts nothing.
            page.evaluate("document.querySelector('#usercentrics-cmp-ui')?.remove()")
            human_mouse_wander(page)
            human_type(page.locator("#email"), email)
            human_pause()
            human_type(page.locator("#password"), password)
            browser.close()

        for attempt in range(1, SUBMIT_ATTEMPTS + 1):
            time.sleep(SECURITY_CHECK_SECONDS)
            with sync_playwright() as playwright:
                browser, page = _attach(playwright)
                page.evaluate("document.querySelector('#usercentrics-cmp-ui')?.remove()")
                page.route("**/users/v1/auth/login", _block_without_token)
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
                        log.warning("Login form shows: %r", page.locator("form").inner_text())
                        capture_evidence("lendermarket_challenge.png", page=page)
                        close_real_chrome(browser)
                    browser.close()
                    continue
                response = submitted.value
                if not response.ok:
                    raise RuntimeError(
                        f"Lendermarket refused the login (status={response.status}): {response.text()[:300]}"
                    )
                result = response.json(), response.headers.get("date"), browser.contexts[0].cookies(api_base)
                # Quit cleanly so the profile is complete on disk when the workflow archives it.
                close_real_chrome(browser)
                set_login_output("success")
                return result
        raise RuntimeError("Lendermarket's security check did not pass: no login request could be sent.")
    finally:
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
