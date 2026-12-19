"""Shared HTTP wrapper: timeouts, retry with backoff on 429/5xx, readable errors."""
from __future__ import annotations

import logging
import time
from typing import Any

import httpx

log = logging.getLogger("outbound.http")


class ApiError(RuntimeError):
    def __init__(self, service: str, status: int, body: str, url: str):
        super().__init__(f"{service} {status} on {url}: {body[:500]}")
        self.service, self.status, self.body, self.url = service, status, body, url


class SendUncertain(RuntimeError):
    """A non-repeatable request (sending an email) may or may not have gone through: the connection broke
    after the request was sent, or the server answered 5xx. Retrying could send the email twice, so the caller
    must not retry by itself; a person checks the Sent folder and decides."""


# The request certainly never reached the server: safe to try again even for a send.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


class HttpClient:
    def __init__(self, service: str, base_url: str, headers: dict[str, str], *,
                 timeout: float = 30.0, max_retries: int = 4,
                 transport: httpx.BaseTransport | None = None, sleep=time.sleep):
        self.service = service
        self.max_retries = max_retries
        self._sleep = sleep
        self.client = httpx.Client(base_url=base_url, headers=headers, timeout=timeout, transport=transport)

    def request(self, method: str, path: str, *, idempotent: bool = True, **kw: Any) -> Any:
        """idempotent=False (sending an email): retry only when the request certainly did not arrive
        (connection refused, connect timeout, 429 rate limit). A read timeout, a dropped connection or a 5xx
        raises SendUncertain instead, because the email may already be out."""
        last: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                r = self.client.request(method, path, **kw)
            except httpx.TransportError as e:  # network blip
                if not idempotent and not isinstance(e, _NOT_SENT):
                    raise SendUncertain(f"{self.service} {method} {path}: {type(e).__name__}: {e}") from e
                last = e
                self._sleep(min(2 ** attempt, 30))
                continue
            if not idempotent and r.status_code >= 500:
                raise SendUncertain(f"{self.service} {method} {path}: HTTP {r.status_code}: {r.text[:300]}")
            if r.status_code == 429 or r.status_code >= 500:
                retry_after = r.headers.get("retry-after")
                wait = float(retry_after) if retry_after and retry_after.replace(".", "").isdigit() else min(2 ** attempt, 30)
                log.warning("%s %s %s -> %s, retrying in %.0fs", self.service, method, path, r.status_code, wait)
                last = ApiError(self.service, r.status_code, r.text, str(r.request.url))
                self._sleep(wait)
                continue
            if r.status_code >= 400:
                raise ApiError(self.service, r.status_code, r.text, str(r.request.url))
            if not r.content:
                return {}
            try:
                return r.json()
            except ValueError:
                return {"raw": r.text}
        assert last is not None
        raise last

    def get(self, path: str, **kw: Any) -> Any:
        return self.request("GET", path, **kw)

    def post(self, path: str, **kw: Any) -> Any:
        return self.request("POST", path, **kw)
