"""`requests.Session` for the pure-HTTP fetches that follow a real-browser login (Twino, Lande): the requests carry
the headers of that browser and are spaced out instead of being fired back to back."""

import logging
import random
import time

import requests

log = logging.getLogger("http_session")

MIN_DELAY_SECONDS = 0.8
MAX_DELAY_SECONDS = 2.5
DEFAULT_RETRY_AFTER_SECONDS = 30
MAX_RETRY_AFTER_SECONDS = 120
DEFAULT_LANGUAGES = ("en-US", "en")


class PacedSession(requests.Session):
    """Waits a random delay between two requests, and once on HTTP 429 (honouring Retry-After) before retrying."""

    def __init__(self):
        super().__init__()
        self._last_request_end = None

    def request(self, method, url, *args, **kwargs):
        response = self._paced_request(method, url, *args, **kwargs)
        if response.status_code == 429:
            delay = _retry_after_seconds(response)
            log.warning("HTTP 429 (too many requests) - waiting %.0fs before retrying.", delay)
            time.sleep(delay)
            response = self._paced_request(method, url, *args, **kwargs)
        return response

    def _paced_request(self, method, url, *args, **kwargs):
        if self._last_request_end is not None:
            wait = self._last_request_end + random.uniform(MIN_DELAY_SECONDS, MAX_DELAY_SECONDS) - time.monotonic()
            if wait > 0:
                time.sleep(wait)
        try:
            return super().request(method, url, *args, **kwargs)
        finally:
            self._last_request_end = time.monotonic()


def _retry_after_seconds(response: requests.Response) -> float:
    try:
        seconds = float(response.headers.get("Retry-After", ""))
    except ValueError:
        return DEFAULT_RETRY_AFTER_SECONDS
    return min(max(seconds, 0.0), MAX_RETRY_AFTER_SECONDS)


def accept_language(languages) -> str:
    """`navigator.languages` formatted like Chrome's Accept-Language header."""
    return ",".join(
        language if i == 0 else f"{language};q={max(10 - i, 1) / 10}"
        for i, language in enumerate(languages or DEFAULT_LANGUAGES)
    )


def browser_session(user_agent: str, accept: str, referer: str, languages=None) -> PacedSession:
    session = PacedSession()
    session.headers.update({
        "User-Agent": user_agent,
        "Accept": accept,
        "Accept-Language": accept_language(languages),
        "Referer": referer,
    })
    return session
