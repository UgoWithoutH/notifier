"""Read the recent Trade Republic transactions (PEA and CTO) from the unofficial web API.

Same endpoints as app.traderepublic.com, adapted from maximeoc/personal-notifier (branch main_v2).
Secrets come from the environment (.env or to_ignore, never committed):
  TR_PHONE_NUMBER  phone number in international format (+33...)
  TR_PIN           Trade Republic PIN

Nothing is stored locally: like the OKX sync, a run reads the last LOOKBACK_DAYS days and the caller
compares them with the Google Sheet. To stay well under the API quota a run only:
  - logs in once and reads the timeline page by page, stopping at the first page older than the window;
  - asks for the detail of executed trades inside the window (the only events the journal needs), never of
    deposits, card payments, etc.;
  - tries each detail at most MAX_DETAIL_ATTEMPTS times;
  - waits between requests and stops after MAX_CONSECUTIVE_ERRORS failed details in a row (likely throttling).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import platform
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

import requests
import websockets
from dotenv import load_dotenv

log = logging.getLogger(__name__)

API_URL = "https://api.traderepublic.com"
WS_URL = "wss://api.traderepublic.com"
RECV_TIMEOUT = 30
LOGIN_TIMEOUT = 120
APP_VERSION = "2.2631.13"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/146.0.0.0 Safari/537.36"
)

# Trade Republic exposes the CTO as productType DEFAULT and the PEA as TAX_WRAPPER.
ACCOUNT_LABELS = {"DEFAULT": "CTO", "TAX_WRAPPER": "PEA"}
TRADE_EVENT_TYPES = ("TRADING_TRADE_EXECUTED", "TRADING_SAVINGSPLAN_EXECUTED", "SAVEBACK_AGGREGATE")

LOOKBACK_DAYS = int(os.environ.get("TR_LOOKBACK_DAYS") or 120)
REQUEST_DELAY = 0.3  # seconds between detail requests
MAX_DETAIL_ATTEMPTS = 3
MAX_CONSECUTIVE_ERRORS = 3


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Variable d'environnement manquante : {name} (à définir dans .env)")
    return value


def _login_headers() -> dict[str, str]:
    seed = "|".join([str(uuid.getnode()), platform.node(), platform.machine(), platform.system()])
    offset = datetime.now().astimezone().utcoffset()
    device = {
        "stableDeviceId": hashlib.sha512(seed.encode()).hexdigest(),
        "browser": "Chrome",
        "browserVersion": "146.0.0.0",
        "os": platform.system(),
        "osVersion": platform.release(),
        "timezone": "Europe/Paris",
        "timezoneOffset": -int(offset.total_seconds() // 60) if offset else 0,
        "screen": "1920x1080x24",
        "preferredLanguages": ["fr"],
        "numberOfCores": os.cpu_count() or 1,
    }
    return {
        "X-TR-Device-Info": base64.b64encode(json.dumps(device).encode()).decode(),
        "X-TR-App-Version": APP_VERSION,
        "X-Tr-Platform": "web-pro",
        "Accept-Language": "fr",
    }


def _process(session: requests.Session, process_id: str, headers: dict[str, str]) -> dict:
    response = session.get(
        f"{API_URL}/api/v2/auth/web/login/processes/{process_id}", headers=headers, timeout=30
    )
    if response.status_code >= 400:
        try:
            code = response.json()["errors"][0]["errorCode"]
        except (ValueError, KeyError, IndexError, TypeError):
            code = "?"
        raise SystemExit(f"Suivi de connexion Trade Republic refusé (HTTP {response.status_code}, {code}).")
    return response.json()


def login() -> requests.Session:
    """Log in (v2 web flow) and return a session holding the auth cookies."""
    phone_number = _require_env("TR_PHONE_NUMBER")
    pin = _require_env("TR_PIN")
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    headers = _login_headers()

    response = session.post(
        f"{API_URL}/api/v2/auth/web/login",
        json={"phoneNumber": phone_number, "pin": pin},
        headers=headers,
        timeout=30,
    )
    if response.status_code != 200:
        raise SystemExit(f"Connexion Trade Republic refusée (HTTP {response.status_code}).")
    process_id = response.json().get("processId")
    if not process_id:
        raise SystemExit("Connexion Trade Republic : processId absent, vérifier les identifiants.")

    process = _process(session, process_id, headers)
    if process.get("requiredAction") == "AUTHENTICATOR_VERIFICATION":
        code = input("Code de l'application d'authentification : ").strip()
        verify = session.post(
            f"{API_URL}/api/v2/auth/web/login/processes/{process_id}/authenticator-verification",
            json={"code": code},
            headers=headers,
            timeout=30,
        )
        if verify.status_code >= 400:
            raise SystemExit(f"Code d'authentification refusé (HTTP {verify.status_code}).")
        return session

    log.info("Confirme la connexion dans l'application Trade Republic (délai : %d s)...", LOGIN_TIMEOUT)
    deadline = time.time() + LOGIN_TIMEOUT
    while process.get("status") == "PENDING":
        if time.time() > deadline:
            raise SystemExit("Connexion non confirmée à temps.")
        time.sleep(2)
        process = _process(session, process_id, headers)
    if process.get("status") not in ("CONFIRMED", "COMPLETED"):
        raise SystemExit(f"Connexion refusée (statut {process.get('status')}).")
    return session


class _Socket:
    def __init__(self, websocket) -> None:
        self._ws = websocket
        self._next_id = 0

    async def request(self, payload: dict) -> dict:
        self._next_id += 1
        message_id = self._next_id
        await self._ws.send(f"sub {message_id} {json.dumps(payload)}")
        try:
            while True:
                message = await asyncio.wait_for(self._ws.recv(), RECV_TIMEOUT)
                prefix, _, rest = message.partition(" ")
                if prefix != str(message_id):
                    continue
                state, _, body = rest.partition(" ")
                if state == "E":
                    raise RuntimeError(f"Erreur API Trade Republic pour {payload['type']}: {body}")
                if state == "A":
                    return json.loads(body)
        finally:
            await self._ws.send(f"unsub {message_id}")


def _refresh_session(session: requests.Session) -> None:
    session.get(f"{API_URL}/api/v1/auth/web/session", timeout=30).raise_for_status()


def needs_detail(entry: dict) -> bool:
    return "detail" not in entry and entry["item"].get("eventType") in TRADE_EVENT_TYPES


def _cutoff(days: int) -> str:
    """First day (ISO, UTC) kept; one day of margin so that no Paris-time day is cut in two."""
    return (date.today() - timedelta(days=days + 1)).isoformat()


async def _read_timelines(socket: _Socket, accounts: list[dict], ledger: dict, cutoff: str) -> int:
    """Add the timeline items since `cutoff` (newest first, so paging stops there). Returns the number added."""
    variants = [("", {})] + [
        (
            ACCOUNT_LABELS.get(a.get("productType", ""), a.get("productType", "")),
            {"secAccNo": a["securitiesAccountNumber"]},
        )
        for a in accounts
    ]
    added = 0
    for account in accounts:
        if account.get("productType") not in ACCOUNT_LABELS:
            log.warning(
                "Compte de type inconnu (%s) : lu sous ce nom, à rattacher à PEA/CTO dans ACCOUNT_LABELS.",
                account.get("productType"),
            )
    for label, extra in variants:
        after = None
        while True:
            payload = {"type": "timelineTransactions", **extra}
            if after:
                payload["after"] = after
            try:
                page = await socket.request(payload)
            except RuntimeError as error:
                if not extra:
                    raise
                log.warning("Historique indisponible pour le compte %s (%s) : ses opérations ne sont pas lues.", label, error)
                break
            items = page.get("items", [])
            changed = False
            for item in items:
                if str(item.get("timestamp", ""))[:10] < cutoff:
                    continue
                entry = ledger.get(item["id"])
                if entry is None:
                    ledger[item["id"]] = {"account": label or None, "item": item}
                    added += 1
                    changed = True
                elif label and not entry.get("account"):
                    entry["account"] = label
                    changed = True
            after = (page.get("cursors") or {}).get("after")
            oldest = min((str(i.get("timestamp", "")) for i in items), default="")[:10]
            if not items or not after or not changed or oldest < cutoff:
                break
    relabel_by_cash_account(accounts, ledger)
    return added


def relabel_by_cash_account(accounts: list[dict], ledger: dict) -> None:
    """The timeline of one account may list the events of all of them: the cash account of each event decides."""
    labels = {
        str(a["cashAccountNumber"]): ACCOUNT_LABELS.get(a.get("productType", ""), a.get("productType", ""))
        for a in accounts
        if a.get("cashAccountNumber")
    }
    if not labels:
        log.warning(
            "accountPairs sans cashAccountNumber (clés : %s) : enveloppes PEA/CTO non vérifiées.",
            sorted({k for a in accounts for k in a}),
        )
        return
    for entry in ledger.values():
        label = labels.get(str(entry["item"].get("cashAccountNumber")))
        if label:
            entry["account"] = label


async def _read_details(socket: _Socket, ledger: dict) -> tuple[int, int]:
    """Fetch the detail of the executed trades of the window. Returns (received, failed)."""
    pending = [key for key, entry in ledger.items() if needs_detail(entry)]
    received = failed = consecutive_failures = 0
    for key in pending:
        entry = ledger[key]
        label = f"{entry['item'].get('title')} du {str(entry['item'].get('timestamp', ''))[:10]}"
        for attempt in range(1, MAX_DETAIL_ATTEMPTS + 1):
            try:
                entry["detail"] = await socket.request({"type": "timelineDetailV2", "id": key})
                received += 1
                consecutive_failures = 0
                break
            except RuntimeError as error:
                log.warning("Détail indisponible pour %s (tentative %d/%d) : %s", label, attempt, MAX_DETAIL_ATTEMPTS, error)
                await asyncio.sleep(REQUEST_DELAY * 5 * attempt)
        else:
            failed += 1
            consecutive_failures += 1
            log.error("Détail abandonné après %d échecs : %s ne sera pas ajouté au journal.", MAX_DETAIL_ATTEMPTS, label)
            if consecutive_failures >= MAX_CONSECUTIVE_ERRORS:
                log.error("Trop d'échecs consécutifs (limite de débit probable) : arrêt, à relancer plus tard.")
                break
        await asyncio.sleep(REQUEST_DELAY)
    return received, failed


async def _sync(session: requests.Session, days: int) -> dict:
    _refresh_session(session)
    cookies = "; ".join(
        f"{cookie.name}={cookie.value}" for cookie in session.cookies if cookie.domain.endswith("traderepublic.com")
    )
    async with websockets.connect(WS_URL, additional_headers={"Cookie": cookies}) as websocket:
        await websocket.send(
            "connect 31 "
            + json.dumps(
                {
                    "locale": "fr",
                    "platformId": "webtrading",
                    "platformVersion": "chrome - 94.0.4606",
                    "clientId": "app.traderepublic.com",
                    "clientVersion": "5582",
                }
            )
        )
        reply = await websocket.recv()
        if reply != "connected":
            raise RuntimeError(f"Connexion WebSocket refusée : {reply}")
        socket = _Socket(websocket)

        pairs = await socket.request({"type": "accountPairs"})
        ledger: dict = {}
        added = await _read_timelines(socket, pairs.get("accounts", []), ledger, _cutoff(days))
        received, failed = await _read_details(socket, ledger)
        log.info(
            "Trade Republic (%d derniers jours) : %d événement(s), %d détail(s) d'exécution reçu(s), %d échec(s).",
            days, added, received, failed,
        )
        return ledger


def fetch_recent(days: int | None = None) -> dict:
    """Log in and return {event id: {"account", "item", "detail"}} for the last `days` days (calls the API)."""
    load_dotenv()
    load_dotenv(Path(__file__).resolve().parents[1] / "to_ignore")  # secrets kept there; never overrides .env
    return asyncio.run(_sync(login(), days or LOOKBACK_DAYS))
