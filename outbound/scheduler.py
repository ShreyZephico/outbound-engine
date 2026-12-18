"""Minimal, restart-safe scheduler. No cron daemon needed: a background thread ticks every 30s,
runs daily jobs once per local date (catching up if the server was down at the scheduled time),
checks the Zoho inbox every couple of minutes, and drains the event + scheduled-email queues every tick."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Callable

import httpx

from .engine import Engine
from .loops.guardrails import run_guardrails
from .loops.inbox import poll_inbox
from .loops.reminders import run_reminders
from .loops.replies import process_pending_events, run_due_actions
from .loops.sourcing import run_sourcing

log = logging.getLogger("outbound.scheduler")


class Scheduler:
    def __init__(self, eng: Engine, interval: float = 30.0):
        self.eng = eng
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_poll = 0.0
        self._last_keepalive = 0.0
        self._locks = {"sourcing": threading.Lock(), "guardrails": threading.Lock()}

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="outbound-scheduler", daemon=True)
        self._thread.start()
        log.info("scheduler started (sourcing %s, guardrails %s, tz %s)", self.eng.s.sourcing_time,
                 self.eng.s.guardrails_time, self.eng.s.schedule_timezone)

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:  # never let the loop die
                log.exception("tick failed: %s", e)
            self._stop.wait(self.interval)

    def _daily(self, name: str, at: str, fn: Callable[[], object], now_local: datetime) -> None:
        key = f"last_run_{name}"
        today = now_local.date().isoformat()
        if now_local.strftime("%H:%M") < at or self.eng.db.kv_get(key) == today:
            return
        lock = self._locks[name]
        if not lock.acquire(blocking=False):
            return
        self.eng.db.kv_set(key, today)

        def run():
            try:
                fn()
            except Exception as e:
                log.exception("%s failed: %s", name, e)
                self.eng.notify.send(f"{name} job crashed: {e}", urgent=True)
            finally:
                lock.release()
        threading.Thread(target=run, name=f"job-{name}", daemon=True).start()

    def _sourcing_after_guardrails(self) -> None:
        # if a guardrails run is in flight, wait for it so a freshly-tripped breaker is respected
        with self._locks["guardrails"]:
            pass
        run_sourcing(self.eng)

    def _keepalive(self) -> None:
        """Backup for hosts that put idle apps to sleep (e.g. Render free): call our own public /health.
        The request goes through the host proxy, so it counts as traffic. An external monitor
        (UptimeRobot, every 5 min) stays the primary; this only helps while the app is awake."""
        every = self.eng.s.keepalive_seconds
        url = self.eng.s.public_base_url
        if every <= 0 or "localhost" in url or "127.0.0.1" in url:
            return
        if time.monotonic() - self._last_keepalive < every:
            return
        self._last_keepalive = time.monotonic()
        try:
            httpx.get(url + "/health", timeout=10)
        except Exception as e:
            log.warning("keepalive ping failed: %s", e)

    def tick(self) -> None:
        now_local = datetime.now(self.eng.s.tz)
        self._daily("guardrails", self.eng.s.guardrails_time, lambda: run_guardrails(self.eng), now_local)
        self._daily("sourcing", self.eng.s.sourcing_time, self._sourcing_after_guardrails, now_local)
        if time.monotonic() - self._last_poll >= self.eng.s.inbox_poll_seconds:
            self._last_poll = time.monotonic()
            try:
                poll_inbox(self.eng)
            except Exception as e:  # Zoho hiccup: try again next time, never kill the loop
                log.warning("inbox poll failed: %s", e)
        self._keepalive()
        process_pending_events(self.eng)
        run_due_actions(self.eng)
        run_reminders(self.eng)
