"""Helpers shared by the real-Chrome logins (Twino, Lande, Mintos, Swaper) so they also run on a GitHub Actions runner.

On a runner (Linux, datacenter IP, no display) the real Google Chrome is started as a plain process on a virtual
display (`xvfb-run`, Chrome must NOT be headless - see the "twino" job of .github/workflows/diversification-protected.yml) and
nobody can help, so:
- Cloudflare's "Verify you are human" checkbox, which shows up for datacenter IPs and never passes by itself, is
  clicked with real X events (xdotool, not CDP: Turnstile detects CDP-driven clicks) - verified 2026-12-18 on Twino;
- when the page never gets through, a screenshot and the visible text are kept for the workflow to upload.
Locally (not in CI) none of this is active: the user solves any challenge by hand, exactly as before.
"""

import contextlib
import json
import logging
import os
import random
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError, sync_playwright

from shared.browser_stealth import close_real_chrome, human_pause

log = logging.getLogger("ci_chrome")

IN_CI = os.environ.get("GITHUB_ACTIONS") == "true"
CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
]
GOTO_ATTEMPTS = 3
CHALLENGE_TITLES = ("un instant", "just a moment", "attention required", "performing")
# Centre of the "Verify you are human" checkbox in the page's viewport (1280 px wide window).
CHECKBOX_VIEWPORT_POS = (213, 337)
# Screenshots of a login that never passed, uploaded as artifacts by the workflows.
EVIDENCE_DIR = Path(__file__).resolve().parent.parent / "diversification"


def set_login_output(outcome: str) -> None:
    """Tells the workflow that Chrome was used and how the login ended: it then saves the Chrome profile ("success"),
    empties it ("failure") or keeps the saved one ("unreachable": the login page was never reached)."""
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as output:
            output.write(f"login={outcome}\n")


def is_network_error(exc: Exception) -> bool:
    """Chrome could not load the page at all: says nothing about the credentials or the profile."""
    return "net::ERR_" in str(exc)


def goto(page, url: str) -> None:
    """page.goto(), retried on Chrome's transient network errors (real GitHub Actions failure, 2026-12-26:
    net::ERR_CERT_VERIFIER_CHANGED, right after Chrome started)."""
    for attempt in range(1, GOTO_ATTEMPTS + 1):
        try:
            page.goto(url, wait_until="domcontentloaded")
            return
        except PlaywrightError as exc:
            if not is_network_error(exc) or attempt == GOTO_ATTEMPTS:
                raise
            log.warning("Could not load %s (attempt %d/%d), retrying: %s", url, attempt, GOTO_ATTEMPTS, exc)
            human_pause(2.0, 4.0)


def find_chrome() -> str:
    for path in CHROME_CANDIDATES:
        if os.path.exists(path):
            return path
    found = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
    if found:
        return found
    raise RuntimeError(
        f"Could not find Chrome in any of: {CHROME_CANDIDATES}. "
        "Install Google Chrome, or add your real chrome path to CHROME_CANDIDATES in shared/ci_chrome.py."
    )


def chrome_ci_flags() -> list:
    """The runner's Chrome runs as a container user without the setuid sandbox and with a small /dev/shm. The basic
    password store keeps the cookies of a saved profile readable on the next runner. The runner has no GPU, so Chrome
    blocklists WebGL, which Cloudflare can read as a bot: the last two flags render it in software (Mesa)."""
    if not IN_CI:
        return []
    return [
        "--no-sandbox", "--disable-dev-shm-usage", "--window-size=1280,900", "--password-store=basic",
        "--use-angle=gl", "--ignore-gpu-blocklist",
    ]


def _wait_for_debug_port(port: int, timeout: float = 30) -> None:
    deadline = time.time() + timeout
    while True:
        try:
            with urllib.request.urlopen(f"http://localhost:{port}/json/version", timeout=1):
                return
        except OSError:
            if time.time() > deadline:
                raise RuntimeError(f"Chrome did not expose the debug port {port}.")
            time.sleep(0.5)


@contextlib.contextmanager
def real_chrome(playwright, profile_dir: str, port: int, flags: tuple = (), timezone: str | None = None):
    """Starts the real Chrome on `profile_dir` and yields its context, attached over CDP. Quits it on exit, so the
    profile is complete on disk when the workflow archives it."""
    env = {**os.environ, "TZ": timezone} if timezone else None
    process = subprocess.Popen([
        find_chrome(), f"--remote-debugging-port={port}", f"--user-data-dir={profile_dir}",
        "--no-first-run", "--no-default-browser-check", *chrome_ci_flags(), *flags, "about:blank",
    ], env=env)
    browser = None
    try:
        _wait_for_debug_port(port)
        browser = playwright.chromium.connect_over_cdp(f"http://localhost:{port}")
        yield browser.contexts[0]
    finally:
        if browser is not None:
            close_real_chrome(browser)
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()


def site_tabs(port: int, domain: str) -> list:
    """Tabs of the Chrome listening on `port` whose URL contains `domain`, read from its plain HTTP debug endpoint
    (/json) - NO CDP session is attached, since attaching while Cloudflare's challenge runs can make it loop."""
    try:
        with urllib.request.urlopen(f"http://localhost:{port}/json", timeout=2) as resp:
            targets = json.load(resp)
    except (OSError, ValueError):
        return []
    return [t for t in targets if t.get("type") == "page" and domain in t.get("url", "")]


def page_displayed(port: int, domain: str, extra_challenge_titles: tuple = ()) -> bool:
    """True once a tab of `domain` shows a non-challenge title. `extra_challenge_titles` : titles to treat as a
    challenge too (e.g. the bare hostname, which is what a not-yet-loaded tab shows)."""
    tabs = site_tabs(port, domain)
    return bool(tabs) and not tabs[0].get("title", "").lower().startswith(CHALLENGE_TITLES + extra_challenge_titles)


def _mouse_position() -> tuple:
    result = subprocess.run(["xdotool", "getmouselocation", "--shell"], capture_output=True, text=True, check=False)
    values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    return int(values.get("X", 0)), int(values.get("Y", 0))


def glide_mouse(x: int, y: int) -> None:
    """Moves the pointer to (x, y) as a hand would: along a slightly curved path, accelerating then slowing down."""
    start_x, start_y = _mouse_position()
    dx, dy = x - start_x, y - start_y
    # Two control points of a cubic Bezier curve, pushed sideways from the straight line.
    bend1, bend2 = random.uniform(-0.2, 0.2), random.uniform(-0.1, 0.1)
    c1 = (start_x + dx * 0.3 - dy * bend1, start_y + dy * 0.3 + dx * bend1)
    c2 = (start_x + dx * 0.7 - dy * bend2, start_y + dy * 0.7 + dx * bend2)
    steps = random.randint(20, 35)
    for step in range(1, steps + 1):
        t = step / steps
        t = t * t * (3 - 2 * t)
        u = 1 - t
        px, py = (
            round(u ** 3 * a + 3 * u * u * t * b + 3 * u * t * t * c + t ** 3 * d)
            for a, b, c, d in zip((start_x, start_y), c1, c2, (x, y))
        )
        subprocess.run(["xdotool", "mousemove", str(max(px, 0)), str(max(py, 0))], check=False)
        time.sleep(random.uniform(0.005, 0.02))


def click_screen(x: int, y: int) -> None:
    """Clicks at a screen position with real X events."""
    glide_mouse(x, y)
    human_pause(0.15, 0.5)
    subprocess.run(["xdotool", "mousedown", "1"], check=False)
    human_pause(0.06, 0.14)
    subprocess.run(["xdotool", "mouseup", "1"], check=False)


def on_challenge_page(port: int, domain: str) -> bool:
    tabs = site_tabs(port, domain)
    return bool(tabs) and tabs[0].get("title", "").lower().startswith(CHALLENGE_TITLES)


def capture_challenge_screen(name: str, on_challenge) -> None:
    """Screenshot of the virtual display (diversification/<name>), without attaching to Chrome. Kept only if the
    challenge is shown both before and after it: the artifacts are public and later pages show account data."""
    if not shutil.which("import") or not on_challenge():
        return
    path = EVIDENCE_DIR / name
    subprocess.run(["import", "-window", "root", str(path)], check=False)
    if not on_challenge():
        path.unlink(missing_ok=True)


def click_checkbox_candidates(is_displayed, after_click=None) -> None:
    """Chrome runs on a virtual display without window manager, so the height of its toolbar (the offset between the
    screen and the page's viewport) is unknown: a click is tried on a few candidate offsets. On the blank challenge page
    the wrong ones are harmless. Stops as soon as `is_displayed()` is true. `after_click(x, y)` is called while the
    widget is still reacting to the click."""
    if not shutil.which("xdotool"):
        log.warning("xdotool not installed - cannot click the Cloudflare checkbox.")
        return
    for toolbar_offset in range(60, 181, 20):
        if is_displayed():
            return
        x = CHECKBOX_VIEWPORT_POS[0] + random.randint(-6, 6)
        y = CHECKBOX_VIEWPORT_POS[1] + toolbar_offset + random.randint(-4, 4)
        click_screen(x, y)
        if after_click:
            time.sleep(0.7)
            after_click(x, y)
        human_pause(1.5, 2.2)
    log.info("Clicked the Cloudflare checkbox candidates.")


def wait_for_site_page(port: int, domain: str, timeout: float, label: str, extra_challenge_titles: tuple = (), settle: float = 2) -> bool:
    """Waits (without attaching) until the Cloudflare check is passed and a tab of `domain` is displayed. In CI the
    checkbox is clicked (3 attempts, from 15 s on); locally the user solves it by hand."""
    start = time.time()
    clicks = 0

    def displayed():
        return page_displayed(port, domain, extra_challenge_titles)

    log.info("Waiting for the Cloudflare check to pass (solve it by hand in Chrome if it asks)...")
    while time.time() < start + timeout:
        if displayed():
            time.sleep(settle)
            if displayed():
                log.info("%s page displayed (title %r) - continuing automatically.", label, (site_tabs(port, domain) or [{}])[0].get("title"))
                return True
        if IN_CI and clicks < 3 and time.time() - start > 15 + 25 * clicks:
            clicks += 1
            # The clicked position is in the file name: the screenshot does not show the pointer.
            click_checkbox_candidates(displayed, lambda x, y: capture_challenge_screen(
                f"{label.lower()}_click_{clicks}_x{x}_y{y}.png", lambda: on_challenge_page(port, domain),
            ))
        time.sleep(0.5)
    log.error("Tabs seen when giving up: %r", [(t.get("title"), t.get("url")) for t in site_tabs(port, domain)])
    return False


def capture_evidence(name: str, page=None, port=None) -> None:
    """Screenshot (saved as diversification/<name>, uploaded as an artifact by the workflow) and visible text of the
    tab, for a login that is failing anyway. Give either an attached Playwright `page`, or the debug `port` of a Chrome
    to attach to."""
    path = EVIDENCE_DIR / name
    try:
        if page is not None:
            _capture(page, path)
            return
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://localhost:{port}")
            _capture(browser.contexts[0].pages[-1], path)
    except Exception as exc:
        log.error("Could not capture the page: %s", exc)


def _capture(page, path: Path) -> None:
    page.screenshot(path=str(path))
    log.error("Visible text of the tab (%s): %r", page.url, page.inner_text("body", timeout=5000)[:600])
