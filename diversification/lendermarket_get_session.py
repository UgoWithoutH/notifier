"""Local helper: you log in to Lendermarket by hand in a real Chrome, then the
session is saved for lendermarket_invest_bot.py and
lendermarket_diversification.py.

The login form requires a Cloudflare Turnstile token (seen 2026-12-30), which
the pure-HTTP login() does not send. Nothing is attached to Chrome while you
log in: the tab URL is only read through the debug port's HTTP list, and
Playwright connects once you have left the login page, to read the cookies.

Usage: `python -m diversification.lendermarket_get_session [--push-secret]`
--push-secret also stores the session in the LENDERMARKET_SESSION GitHub
secret (`gh` CLI). The server drops a session left unused for 2 h: push it
when the bot is running, which keeps it alive.
"""

import logging
import os
import subprocess
import sys
import time
from urllib.parse import urlsplit

import requests
from playwright.sync_api import sync_playwright

from diversification.lendermarket_diversification import SESSION_STATE_FILE as REPORT_SESSION_FILE
from monitors import lendermarket_invest_bot as bot
from shared.browser_stealth import close_real_chrome
from shared.ci_chrome import find_chrome

log = logging.getLogger("lendermarket_get_session")

LOGIN_PAGE = "https://app.lendermarket.com/fr/connexion"
STATE_URL = f"{bot.API_BASE}/users/v1/auth/getState"
SESSION_COOKIES = ("users_session", "XSRF-TOKEN")
DEBUG_PORT = 9335
PROFILE_DIR = os.path.join(os.path.expanduser("~"), ".lendermarket_get_session_chrome_profile")
LOGIN_WAIT_TIMEOUT = 600


def _left_login_page() -> bool:
    """True once a Lendermarket tab shows something else than the login page (read without attaching to it)."""
    try:
        tabs = requests.get(f"http://localhost:{DEBUG_PORT}/json/list", timeout=2).json()
    except (requests.RequestException, ValueError):
        return False
    for tab in tabs:
        url = urlsplit(tab.get("url", ""))
        if tab.get("type") == "page" and url.hostname == "app.lendermarket.com":
            if not url.path.rstrip("/").endswith(("/connexion", "/login")):
                return True
    return False


def _find_investor_id(node) -> str | None:
    if isinstance(node, dict):
        if isinstance(node.get("investorId"), str):
            return node["investorId"]
        node = list(node.values())
    if isinstance(node, list):
        for child in node:
            found = _find_investor_id(child)
            if found:
                return found
    return None


def _read_session(playwright) -> tuple | None:
    """`(session, investor_id)` from Chrome's cookies, or None if they are not authenticated (yet)."""
    browser = playwright.chromium.connect_over_cdp(f"http://localhost:{DEBUG_PORT}")
    cookies = [c for c in browser.contexts[0].cookies(bot.API_BASE) if c["name"] in SESSION_COOKIES]
    session = requests.Session()
    for cookie in cookies:
        session.cookies.set(
            cookie["name"], cookie["value"], domain=cookie["domain"], path=cookie["path"], secure=cookie["secure"],
        )
    response = session.get(STATE_URL, headers=bot._xsrf_headers(session), timeout=20)
    investor_id = _find_investor_id(response.json()) if response.ok else None
    if not investor_id:
        log.info("Not authenticated yet (getState status=%s).", response.status_code)
        return None
    log.info("Session captured (cookies: %s).", ", ".join(sorted(c["name"] for c in cookies)))
    close_real_chrome(browser)
    return session, investor_id


def main() -> None:
    subprocess.Popen([
        find_chrome(),
        f"--remote-debugging-port={DEBUG_PORT}",
        f"--user-data-dir={PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        LOGIN_PAGE,
    ])
    log.info("Log in (email, password, 2FA) in the Chrome window; it closes by itself once done.")

    captured = None
    deadline = time.time() + LOGIN_WAIT_TIMEOUT
    with sync_playwright() as playwright:
        while captured is None and time.time() < deadline:
            time.sleep(3)
            if _left_login_page():
                captured = _read_session(playwright)
                if captured is None:
                    time.sleep(10)
    if captured is None:
        log.error("No authenticated session after %d s.", LOGIN_WAIT_TIMEOUT)
        sys.exit(1)

    session, investor_id = captured
    # Proves the cookies also work outside Chrome, as the bot and the report use them.
    bot._fetch_balance_payload(session, investor_id)
    for path in (bot.SESSION_STATE_FILE, REPORT_SESSION_FILE):
        bot.save_lendermarket_session(session, path, investor_id)
    log.info("Session accepted by the API and saved for the bot and the report.")
    if "--push-secret" in sys.argv:
        # Through stdin: the value never appears on a command line.
        subprocess.run(
            ["gh", "secret", "set", "LENDERMARKET_SESSION"],
            input=bot.SESSION_STATE_FILE.read_text(encoding="utf-8"), text=True, check=True,
        )
        log.info("LENDERMARKET_SESSION GitHub secret updated.")


if __name__ == "__main__":
    main()
