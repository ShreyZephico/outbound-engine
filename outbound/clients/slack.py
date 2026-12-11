"""Slack incoming-webhook notifier. Falls back to the log when no webhook is configured."""
from __future__ import annotations

import logging

import httpx

log = logging.getLogger("outbound.notify")


class Notifier:
    def __init__(self, webhook_url: str = "", transport: httpx.BaseTransport | None = None):
        self.url = webhook_url
        self.sent: list[str] = []  # kept for tests / demo output
        self._client = httpx.Client(timeout=10, transport=transport) if webhook_url else None

    def send(self, text: str, *, urgent: bool = False) -> None:
        msg = (":rotating_light: " if urgent else "") + text
        self.sent.append(msg)
        log.info("NOTIFY %s", msg.replace("\n", " | ")[:400])
        if not self._client:
            return
        try:
            self._client.post(self.url, json={"text": msg})
        except httpx.HTTPError as e:  # never let a notification failure break a loop
            log.error("Slack notification failed: %s", e)
