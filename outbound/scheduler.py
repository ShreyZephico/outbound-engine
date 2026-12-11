"""Minimal, restart-safe scheduler. No cron daemon needed: a background thread ticks every 30s,
runs daily jobs once per local date (catching up if the server was down at the scheduled time),
and drains the webhook + scheduled-action queues every tick."""
from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Callable

from .engine import Engine
from .loops.guardrails import run_guardrails
from .loops.replies import process_pending_events, run_due_actions
from .loops.sourcing import run_sourcing

log = logging.getLogger("outbound.scheduler")


class Scheduler:
    def __init__(self, eng: Engine, interval: float = 30.0):
        self.eng = eng
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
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

    def tick(self) -> None:
        now_local = datetime.now(self.eng.s.tz)
        self._daily("guardrails", self.eng.s.guardrails_time, lambda: run_guardrails(self.eng), now_local)
        self._daily("sourcing", self.eng.s.sourcing_time, self._sourcing_after_guardrails, now_local)
        process_pending_events(self.eng)
        run_due_actions(self.eng)
