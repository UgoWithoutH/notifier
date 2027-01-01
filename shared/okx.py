"""Client minimal (lecture seule) de l'API REST OKX v5.

Les comptes européens dépendent du domaine eea.okx.com : la même clé API est refusée
("API key doesn't exist") sur www.okx.com. Le domaine peut être surchargé avec OKX_BASE_URL.
"""
import base64
import hashlib
import hmac
import logging
import os
import time
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import urlencode

import requests

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://eea.okx.com"
RATE_LIMIT_CODE = "50011"
PAGE_SIZE = 100
FUNDING_BILLS_PATH = "/api/v5/asset/bills-history"
MIN_INTERVAL_SECONDS = 0.6  # les endpoints "bills" sont limités à quelques requêtes par seconde
MAX_ATTEMPTS = 6
REQUEST_TIMEOUT_SECONDS = 30
MAX_MINUTE_STALENESS_MS = 6 * 3600 * 1000  # au-delà, le cours à la minute est jugé périmé -> repli sur la clôture du jour


class OkxError(RuntimeError):
    pass


class OkxClient:
    def __init__(self, api_key=None, secret_key=None, passphrase=None, base_url=None):
        self.api_key = api_key or os.environ["OKX_API_KEY"]
        self.secret_key = secret_key or os.environ["OKX_SECRET_KEY"]
        self.passphrase = passphrase or os.environ["OKX_PASSPHRASE"]
        self.base_url = (base_url or os.environ.get("OKX_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self._last_call = 0.0

    def _headers(self, request_path: str) -> dict:
        now = datetime.now(timezone.utc)
        timestamp = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
        digest = hmac.new(self.secret_key.encode(), f"{timestamp}GET{request_path}".encode(), hashlib.sha256).digest()
        return {
            "OK-ACCESS-KEY": self.api_key,
            "OK-ACCESS-SIGN": base64.b64encode(digest).decode(),
            "OK-ACCESS-TIMESTAMP": timestamp,
            "OK-ACCESS-PASSPHRASE": self.passphrase,
            "Content-Type": "application/json",
        }

    def get(self, path: str, params: dict | None = None) -> list:
        """GET signé ; retourne le champ "data" et réessaie (backoff) quand OKX limite le débit."""
        request_path = path + (f"?{urlencode(params)}" if params else "")
        wait = 2.0

        for attempt in range(1, MAX_ATTEMPTS + 1):
            pause = MIN_INTERVAL_SECONDS - (time.monotonic() - self._last_call)
            if pause > 0:
                time.sleep(pause)

            response = requests.get(self.base_url + request_path, headers=self._headers(request_path),
                                    timeout=REQUEST_TIMEOUT_SECONDS)
            self._last_call = time.monotonic()

            try:
                payload = response.json()
            except ValueError:
                payload = {}
            code = str(payload.get("code", ""))

            if code == "0":
                return payload.get("data", [])

            retryable = code == RATE_LIMIT_CODE or response.status_code in (429, 502, 503, 504)
            if retryable and attempt < MAX_ATTEMPTS:
                log.warning("OKX %s : %s (tentative %s/%s), nouvelle tentative dans %ss",
                            path, payload.get("msg") or response.status_code, attempt, MAX_ATTEMPTS, wait)
                time.sleep(wait)
                wait *= 2
                continue

            raise OkxError(f"OKX {path} : HTTP {response.status_code}, code={code or '?'}, msg={payload.get('msg', '')}")

        raise OkxError(f"OKX {path} : échec après {MAX_ATTEMPTS} tentatives")

    def get_all(self, path: str, params: dict | None = None, cursor: str = "billId") -> list:
        """Parcourt toutes les pages (du plus récent au plus ancien) via le paramètre `after`.

        `begin` (ms) est appliqué ici et non envoyé à OKX : avec lui, bills-archive renvoie les 100 mouvements les plus
        proches de cette date et la page suivante est vide, ce qui fait perdre les plus récents.
        """
        params = {**(params or {}), "limit": str(PAGE_SIZE)}
        begin = int(params.pop("begin", 0))
        if path == FUNDING_BILLS_PATH:
            params["pagingType"] = "2"  # sinon `after` est lu comme un horodatage, pas comme un billId
        rows: list = []

        while True:
            page = self.get(path, params)
            rows.extend(row for row in page if not begin or int(row["ts"]) >= begin)
            if len(page) < PAGE_SIZE or (begin and int(page[-1]["ts"]) < begin):
                return rows
            params["after"] = page[-1][cursor]

    def daily_closes(self, inst_id: str, since_ms: int) -> dict:
        """Cours de clôture quotidiens (UTC) de `inst_id` depuis `since_ms`, indexés par "AAAA-MM-JJ"."""
        params = {"instId": inst_id, "bar": "1D", "limit": str(PAGE_SIZE)}
        closes: dict = {}

        while True:
            page = self.get("/api/v5/market/history-candles", params)
            for candle in page:
                day = datetime.fromtimestamp(int(candle[0]) / 1000, timezone.utc).strftime("%Y-%m-%d")
                closes[day] = float(candle[4])
            if len(page) < PAGE_SIZE or int(page[-1][0]) <= since_ms:
                return closes
            params["after"] = page[-1][0]

    def minute_close(self, inst_id: str, ts_ms: int) -> float | None:
        """Clôture de la bougie d'une minute contenant `ts_ms`, ou celle de la dernière minute échangée avant.

        None si le dernier échange connu date de plus de MAX_MINUTE_STALENESS_MS (marché peu liquide).
        """
        minute_end_ms = (ts_ms // 60_000 + 1) * 60_000  # `after` exclut cette borne : on obtient la bougie qui contient ts_ms
        page = self.get("/api/v5/market/history-candles",
                        {"instId": inst_id, "bar": "1m", "limit": "1", "after": str(minute_end_ms)})
        if not page or ts_ms - int(page[0][0]) > MAX_MINUTE_STALENESS_MS:
            return None
        return float(page[0][4])

    def daily_closes_eur(self, ccy: str, since_ms: int) -> dict:
        return self.daily_closes(f"{ccy}-EUR", since_ms)

    def eur_balance(self) -> Decimal:
        """Euros non investis chez OKX : compte de trading + compte de financement."""
        total = Decimal(0)
        for account in self.get("/api/v5/account/balance", {"ccy": "EUR"}):
            total += sum((Decimal(detail["cashBal"] or 0) for detail in account.get("details", []) if detail["ccy"] == "EUR"), Decimal(0))
        total += sum((Decimal(row["bal"] or 0) for row in self.get("/api/v5/asset/balances", {"ccy": "EUR"})), Decimal(0))
        return total
