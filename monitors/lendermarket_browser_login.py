"""Lendermarket's password step in a real Chrome: the login form requires a Cloudflare Turnstile token (seen
2026-12-30), which a pure HTTP login cannot provide.

Chrome is a plain process (on a runner: under xvfb-run, see the workflows) and the script detaches from it while the
security check runs, as it does not pass while Playwright is attached. On a runner, the login goes out through Proton
VPN (the check does not pass from plain runner IPs) and the check's checkbox is clicked with real X events (xdotool),
as for Lande (harmless if it already passed); locally it is left to the user. The 2FA step and everything after stay
pure HTTP (see lendermarket_invest_bot.login()).

Like Swaper's: the profile is kept between runs (encrypted in the Actions cache, emptied after a failed login, see
scripts/chrome_profile_cache.sh), so the site sees the same browser again.
"""

import contextlib
import logging
import os
import random
import shutil
import subprocess
import time

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright

from shared.browser_stealth import close_real_chrome, human_mouse_wander, human_pause, human_type
from shared.ci_chrome import (
    IN_CI, _wait_for_debug_port, capture_evidence, chrome_ci_flags, click_screen, find_chrome, glide_mouse,
    set_login_output, wait_for_site_page,
)

log = logging.getLogger("lendermarket_browser_login")

LOGIN_PAGE = "https://app.lendermarket.com/fr/connexion"
DEBUG_PORT = 9336
SECURITY_CHECK_SECONDS = 25
SUBMIT_ATTEMPTS = 3
# From the left edge of the Turnstile widget to the centre of its checkbox.
CHECKBOX_OFFSET_X = 21
# Where the pointer is put to measure the page's position on the screen: inside the window, away from the widget.
CALIBRATION_POINT = (600, 600)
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
        log.info("Login request sent with its security token.")
        route.continue_()
    else:
        log.warning("No security token: login request blocked.")
        route.abort()


def _viewport_origin(page) -> tuple | None:
    """Screen position of the page's top left corner: the real pointer is moved and the page tells where it sees it,
    instead of relying on the window dimensions Chrome reports."""
    page.evaluate("addEventListener('mousemove', e => window.pointer = [e.clientX, e.clientY], true)")
    x, y = CALIBRATION_POINT
    glide_mouse(x, y)
    page.wait_for_timeout(500)
    seen = page.evaluate("window.pointer ?? null")
    if not seen:
        log.warning("The page did not see the pointer: cannot locate it on the screen.")
        return None
    return x - seen[0], y - seen[1]


def _checkbox_screen_position(page) -> tuple | None:
    """Screen position of the security check's checkbox, None if the page shows no widget."""
    # Found through the frames: the widget's iframe sits in a closed shadow root, out of reach of CSS selectors.
    for frame in page.frames:
        if not frame.url.startswith("https://challenges.cloudflare.com/"):
            continue
        widget = frame.frame_element()
        box = widget.bounding_box()
        # Cloudflare also adds 1x1 frames.
        if box and box["height"] > 50:
            widget.scroll_into_view_if_needed()
            box = widget.bounding_box()
            origin = _viewport_origin(page)
            if not origin:
                return None
            log.info(
                "Widget at %s, page at %s on the screen, window %s.", box, origin,
                page.evaluate("[screenX, screenY, outerWidth, outerHeight, innerWidth, innerHeight]"),
            )
            return (
                round(origin[0] + box["x"] + CHECKBOX_OFFSET_X), round(origin[1] + box["y"] + box["height"] / 2),
            )
    log.warning("No security check widget found on the login page.")
    return None


def _tick_security_checkbox() -> None:
    if not shutil.which("xdotool"):
        log.warning("xdotool not installed - cannot click the Cloudflare checkbox.")
        return
    with sync_playwright() as playwright:
        browser, page = _attach(playwright)
        page.evaluate("document.querySelector('#usercentrics-cmp-ui')?.remove()")
        position = _checkbox_screen_position(page)
        # A click that misses the widget is seen by the page, one inside it is not.
        page.evaluate("addEventListener('mousedown', e => window.missed = [e.clientX, e.clientY], true)")
        browser.close()  # detaches before the click
    if position:
        click_screen(position[0] + random.randint(-4, 4), position[1] + random.randint(-4, 4))
        log.info("Clicked the Cloudflare checkbox at %s.", position)
        time.sleep(SECURITY_CHECK_SECONDS)


@contextlib.contextmanager
def _login_vpn():
    """Brings up the VPN tunnel the workflow installed, if any, for the time of the login."""
    interface = os.environ.get("LOGIN_VPN_INTERFACE")
    if not interface:
        yield
        return
    subprocess.run(["sudo", "wg-quick", "up", interface], check=True)
    try:
        # Retried: the first request right after the tunnel comes up can fail.
        trace = subprocess.run(
            ["curl", "-sS", "--max-time", "30", "--retry", "5", "--retry-delay", "3", "--retry-all-errors",
             "https://www.cloudflare.com/cdn-cgi/trace"],
            check=True, capture_output=True, text=True,
        ).stdout
        log.info("Login through the VPN: %s", [line for line in trace.splitlines() if line.startswith(("loc=", "colo="))])
        yield
    finally:
        subprocess.run(["sudo", "wg-quick", "down", interface], check=False)


def browser_password_login(email: str, password: str, api_base: str) -> tuple:
    """`(login response body, its Date header, Chrome's cookies for `api_base`)`."""
    with _login_vpn():
        return _login_in_chrome(email, password, api_base)


def _login_in_chrome(email: str, password: str, api_base: str) -> tuple:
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
            if IN_CI:
                _tick_security_checkbox()
            with sync_playwright() as playwright:
                browser, page = _attach(playwright)
                page.evaluate("document.querySelector('#usercentrics-cmp-ui')?.remove()")
                page.route("**/users/v1/auth/login", _block_without_token)
                page.on("requestfailed", lambda r: "/users/v1/auth/login" in r.url and log.warning(
                    "Login request failed: %s", r.failure,
                ))
                missed = page.evaluate("window.missed ?? null")  # read before the submit button is clicked
                try:
                    with page.expect_response(
                        lambda r: "/users/v1/auth/login" in r.url and r.request.method == "POST", timeout=60000,
                    ) as submitted:
                        page.click("button#submit")
                except PlaywrightTimeoutError as exc:
                    log.warning(
                        "No login response (attempt %d/%d): %s Click seen by the page at %s.",
                        attempt, SUBMIT_ATTEMPTS, str(exc).splitlines()[0], missed,
                    )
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
