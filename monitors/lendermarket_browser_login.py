"""Lendermarket's password step in a real Chrome: the login form requires a Cloudflare Turnstile token (seen
2026-12-30), which a pure HTTP login cannot provide.

Chrome is a plain process (on a runner: under xvfb-run, see the workflows) and the script detaches from it while the
security check runs, as it does not pass while Playwright is attached. On a runner, the login goes out through Proton
VPN (the check does not pass from plain runner IPs), and the form is only measured with Playwright: the page is then
reloaded, so that the check runs on a page never attached to, and filled with real X events (xdotool). Each attempt
uses other Chrome flags (CHROME_VARIANTS), the log tells which one passed. Locally the check is left to the user. The
2FA step and everything after stay pure HTTP (see lendermarket_invest_bot.login()).

Like Swaper's: the profile is kept between runs (encrypted in the Actions cache, emptied after a failed login, see
scripts/chrome_profile_cache.sh), so the site sees the same browser again.
"""

import contextlib
import logging
import os
import random
import subprocess
import time

from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError, sync_playwright

from shared.browser_stealth import close_real_chrome, human_mouse_wander, human_pause, human_type
from shared.ci_chrome import (
    IN_CI, _wait_for_debug_port, capture_evidence, chrome_ci_flags, click_screen, find_chrome, glide_mouse,
    set_login_output, wait_for_site_page,
)

log = logging.getLogger("lendermarket_browser_login")

LOGIN_PAGE = "https://app.lendermarket.com/fr/connexion"
DEBUG_PORT = 9336
SECURITY_CHECK_SECONDS = 25
# One per login attempt: (label, flags removed from chrome_ci_flags()), as what the check objects to is not known.
CHROME_VARIANTS = (
    ("runner flags", ()),
    ("no software WebGL", ("--use-angle=gl", "--ignore-gpu-blocklist")),
    ("with sandbox", ("--no-sandbox",)),
)
# The cookie banner covers the form: not loading it accepts nothing.
NO_COOKIE_BANNER_FLAG = "--host-resolver-rules=MAP *.usercentrics.eu ~NOTFOUND"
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


class _CheckNotPassed(RuntimeError):
    """This attempt could not send the login: the next one may."""


def _security_widget_box(page) -> dict:
    # Found through the frames: the widget's iframe sits in a closed shadow root, out of reach of CSS selectors.
    for _ in range(30):
        for frame in page.frames:
            if not frame.url.startswith("https://challenges.cloudflare.com/"):
                continue
            box = frame.frame_element().bounding_box()
            # Cloudflare also adds 1x1 frames.
            if box and box["height"] > 50:
                return box
        page.wait_for_timeout(1000)
    raise _CheckNotPassed("No security check widget found on the login page.")


def _form_positions(page) -> dict:
    """Screen positions of the two fields and of the security check's checkbox. Nothing is scrolled, so that they
    still hold once the page is reloaded."""
    page.wait_for_selector("#password", timeout=30000)
    widget = _security_widget_box(page)
    origin = _viewport_origin(page)
    if not origin:
        raise _CheckNotPassed("The page could not be located on the screen.")

    def on_screen(box: dict, offset_x: float) -> tuple:
        return round(origin[0] + box["x"] + offset_x), round(origin[1] + box["y"] + box["height"] / 2)

    positions = {"checkbox": on_screen(widget, CHECKBOX_OFFSET_X)}
    for name in ("email", "password"):
        box = page.locator(f"#{name}").bounding_box()
        positions[name] = on_screen(box, box["width"] / 2)
    return positions


def _xdotool(*args: str, stdin: str | None = None) -> None:
    subprocess.run(["xdotool", *args], input=stdin, text=True, check=False)


def _click_near(position: tuple) -> None:
    click_screen(position[0] + random.randint(-4, 4), position[1] + random.randint(-4, 4))


def _fill_untouched_page(email: str, password: str) -> None:
    with sync_playwright() as playwright:
        browser, page = _attach(playwright)
        positions = _form_positions(page)
        browser.close()  # detaches before the reload
    log.info("Form measured at %s, reloading the page.", positions)
    _xdotool("key", "F5")
    time.sleep(SECURITY_CHECK_SECONDS)
    for name, value in (("email", email), ("password", password)):
        _click_near(positions[name])
        _xdotool("key", "ctrl+a")
        # Through stdin: the password must not show in the process list.
        _xdotool("type", "--delay", str(random.randint(80, 160)), "--file", "-", stdin=value)
        human_pause()
    # Harmless if the check already passed by itself.
    _click_near(positions["checkbox"])
    time.sleep(SECURITY_CHECK_SECONDS)


def _fill_for_the_user(email: str, password: str) -> None:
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
    time.sleep(SECURITY_CHECK_SECONDS)


def _submit(email: str, password: str, api_base: str, attempt: int) -> tuple:
    with sync_playwright() as playwright:
        browser, page = _attach(playwright)
        page.evaluate("document.querySelector('#usercentrics-cmp-ui')?.remove()")
        filled = page.input_value("#email") == email and page.input_value("#password") == password
        log.info(
            "Before submitting: page loaded by %s, form filled: %s.",
            page.evaluate("performance.getEntriesByType('navigation')[0]?.type"), filled,
        )
        if not filled:
            page.fill("#email", email)
            page.fill("#password", password)
        page.route("**/users/v1/auth/login", _block_without_token)
        page.on("requestfailed", lambda r: "/users/v1/auth/login" in r.url and log.warning(
            "Login request failed: %s", r.failure,
        ))
        try:
            with page.expect_response(
                lambda r: "/users/v1/auth/login" in r.url and r.request.method == "POST", timeout=30000,
            ) as submitted:
                page.click("button#submit")
        except PlaywrightTimeoutError:
            # Emptied first: the screenshot is uploaded by the workflow.
            page.fill("#email", "")
            page.fill("#password", "")
            log.warning("Login form shows: %r", page.locator("form").inner_text())
            capture_evidence(f"lendermarket_challenge_{attempt}.png", page=page)
            browser.close()
            raise _CheckNotPassed("No login response: the security check did not pass.") from None
        response = submitted.value
        if not response.ok:
            raise RuntimeError(f"Lendermarket refused the login (status={response.status}): {response.text()[:300]}")
        return response.json(), response.headers.get("date"), browser.contexts[0].cookies(api_base)


def _quit_chrome(process) -> None:
    """Quits cleanly so the profile is complete on disk for the next attempt or the workflow's archive."""
    if process.poll() is None:
        with contextlib.suppress(PlaywrightError), sync_playwright() as playwright:
            close_real_chrome(playwright.chromium.connect_over_cdp(f"http://localhost:{DEBUG_PORT}"))
    try:
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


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


def _attempt_login(email: str, password: str, api_base: str, attempt: int, removed_flags: tuple) -> tuple:
    flags = [flag for flag in chrome_ci_flags() if flag not in removed_flags]
    if IN_CI:
        flags.append(NO_COOKIE_BANNER_FLAG)
    process = subprocess.Popen([
        find_chrome(), f"--remote-debugging-port={DEBUG_PORT}", f"--user-data-dir={PROFILE_DIR}",
        "--no-first-run", "--no-default-browser-check", *flags,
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
        (_fill_untouched_page if IN_CI else _fill_for_the_user)(email, password)
        return _submit(email, password, api_base, attempt)
    finally:
        _quit_chrome(process)


def _login_in_chrome(email: str, password: str, api_base: str) -> tuple:
    set_login_output("failure")
    for attempt, (variant, removed_flags) in enumerate(CHROME_VARIANTS, start=1):
        log.info("Login attempt %d/%d (%s).", attempt, len(CHROME_VARIANTS), variant)
        try:
            result = _attempt_login(email, password, api_base, attempt, removed_flags)
        except (_CheckNotPassed, PlaywrightError) as exc:
            log.warning("Login attempt %d/%d (%s) failed: %s", attempt, len(CHROME_VARIANTS), variant,
                        str(exc).splitlines()[0])
            continue
        log.info("Login attempt %d/%d (%s) passed.", attempt, len(CHROME_VARIANTS), variant)
        set_login_output("success")
        return result
    raise RuntimeError("Lendermarket's security check did not pass: no login request could be sent.")
