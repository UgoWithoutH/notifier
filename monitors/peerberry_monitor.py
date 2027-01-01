"""PeerBerry login and "Available for investment" balance, over pure HTTP.
Used by monitors/peerberry_invest_bot.py, the market probe and
diversification/peerberry_diversification.py. The module no longer monitors
anything: the invest bot replaced the balance e-mail it used to send.

Auth flow verified 2026-07-18 via a real browser network capture - NO
reCAPTCHA, NO CSRF cookie dance needed (much simpler than Lendermarket):
  1. POST https://api.peerberry.com/v1/investor/login  json=
     {"email", "password", "params": null} -> `{"tfa_is_active": true,
     "tfa_token": "<token>"}` if 2FA is enabled (or a direct
     `{"access_token": ...}` if it isn't - not observed on this account,
     tfa_is_active is always true here, so that path is untested).
  2. POST https://api.peerberry.com/v1/investor/login/2fa  json=
     {"code": <TOTP>, "tfa_token": <token from step 1>} -> `{"access_token":
     "<JWT>"}`.
  3. Every subsequent authenticated call just needs `Authorization: Bearer
     <access_token>` - this is the same JWT the real browser also stores in
     an `app_token` cookie via client-side JS, but sending it as a bearer
     header directly (as this module already did before, when reading it out
     of Playwright's cookie jar) works identically and skips the cookie
     entirely.

Balance verified against the real account on 2026-07-15: the Overview page
displays "Available for investment €4.25", sourced from
`GET https://api.peerberry.com/v1/investor/overview` ->
`{"availableMoney": "4.25", "invested": "10023.10", ...}` - `availableMoney`
matched the displayed figure exactly.

Required env vars:
    PEERBERRY_EMAIL, PEERBERRY_PASSWORD    -> PeerBerry account credentials
Optional:
    PEERBERRY_TOTP_SECRET                  -> base32 secret used to set up
                                               Google Authenticator, needed
                                               if 2FA is enabled on the account
"""

import os
import logging

import pyotp
import requests
from dotenv import load_dotenv

load_dotenv()

from shared.login_guard import tracked_login

log = logging.getLogger("peerberry_monitor")

API_BASE = "https://api.peerberry.com"
LOGIN_URL = f"{API_BASE}/v1/investor/login"
TFA_URL = f"{API_BASE}/v1/investor/login/2fa"
OVERVIEW_API_URL = f"{API_BASE}/v1/investor/overview"

PEERBERRY_EMAIL = os.environ.get("PEERBERRY_EMAIL")
PEERBERRY_PASSWORD = os.environ.get("PEERBERRY_PASSWORD")
PEERBERRY_TOTP_SECRET = os.environ.get("PEERBERRY_TOTP_SECRET")

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Content-Type": "application/json",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://peerberry.com/",
    "Origin": "https://peerberry.com",
    "Sec-Fetch-Site": "same-site",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
}


@tracked_login()
def login(session: requests.Session) -> str:
    """Log into PeerBerry via pure HTTP (email/password + TOTP 2FA if
    enabled) and return the `access_token` JWT, used as an `Authorization:
    Bearer <token>` header on every subsequent authenticated call.

    See the module docstring for the full auth flow, verified 2026-07-18 via
    a real browser network capture.
    """
    if not PEERBERRY_EMAIL or not PEERBERRY_PASSWORD:
        raise RuntimeError("PEERBERRY_EMAIL/PEERBERRY_PASSWORD environment variables are required.")

    r = session.post(
        LOGIN_URL,
        json={"email": PEERBERRY_EMAIL, "password": PEERBERRY_PASSWORD, "params": None},
        headers=_HEADERS,
        timeout=20,
    )
    if not r.ok:
        # Diagnostic-only logging (no secrets) to help tell apart a genuine
        # credential/API-shape problem from a bot-protection block (e.g. a
        # Cloudflare/WAF HTML challenge page instead of the expected JSON) -
        # same technique used to diagnose the Bricks/Lande Cloudflare blocks
        # elsewhere in this repo. Body is truncated, never logs the request.
        log.error(
            "Login POST to %s failed: status=%s server=%s cf-ray=%s content-type=%s body_preview=%r",
            LOGIN_URL,
            r.status_code,
            r.headers.get("Server"),
            r.headers.get("CF-RAY"),
            r.headers.get("Content-Type"),
            r.text[:500],
        )
    r.raise_for_status()
    data = r.json() or {}

    if data.get("tfa_is_active"):
        if not PEERBERRY_TOTP_SECRET:
            raise RuntimeError(
                "PeerBerry is asking for a 2FA code but PEERBERRY_TOTP_SECRET is not set. "
                "Set it to the base32 secret used to configure Google Authenticator."
            )
        log.info("2FA prompt detected, generating and submitting TOTP code...")
        code = pyotp.TOTP(PEERBERRY_TOTP_SECRET).now()
        r = session.post(
            TFA_URL,
            json={"code": code, "tfa_token": data["tfa_token"]},
            headers=_HEADERS,
            timeout=20,
        )
        if not r.ok:
            raise RuntimeError(f"PeerBerry rejected the TOTP code (status={r.status_code}): {r.text[:200]}")
        data = r.json() or {}

    access_token = data.get("access_token")
    if not access_token:
        raise RuntimeError("PeerBerry login succeeded but no access_token was returned.")
    session.headers["Authorization"] = f"Bearer {access_token}"
    log.info("Logged in successfully.")
    return access_token


def _login_for_cache(session: requests.Session) -> tuple:
    """`login_fn` adapter for get_or_refresh_session(): the bearer token lives on `session.headers`, so no `extra` is needed."""
    login(session)
    return None, {}


def fetch_available_money(session: requests.Session) -> float:
    """Fetch the "Available for investment" balance (`availableMoney`, EUR -
    see module docstring)."""
    r = session.get(OVERVIEW_API_URL, headers=_HEADERS, timeout=20)
    r.raise_for_status()
    payload = r.json() or {}
    try:
        available_money = float(payload.get("availableMoney"))
    except (TypeError, ValueError):
        available_money = 0.0
    return available_money
