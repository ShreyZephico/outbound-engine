"""Minimal, restart-safe scheduler. No cron daemon needed: a background thread ticks every 30s,
runs daily jobs once per local date (catching up if the server was down at the scheduled time),
checks the Zoho inbox every couple of minutes, and drains the event + scheduled-email queues every tick."""
from __future__ import annotations

import logging
import os
import socket
import threading
import time
from datetime import datetime
from typing import Callable

import httpx

from . import send_guard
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
        self._lock_fh = None
        self.state = "not started"   # running | locked out | stopped
        self.last_tick = 0.0         # time.monotonic() of the last finished tick (health check)

    # ------------------------------------------------------------ single instance
    def acquire_lock(self) -> bool:
        """Exclusive, non-blocking flock on SCHEDULER_LOCK_FILE (default data/scheduler.lock). The OS frees it
        when the process dies, so a crash never leaves a stale lock. Two containers that share the data folder
        on one host see the same lock."""
        path = self.eng.s.scheduler_lock_file
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            import fcntl
        except ImportError:  # Windows dev machines: no flock; production runs on Linux
            log.warning("file locking not available on this OS: single-instance guard is off")
            return True
        fh = open(path, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.seek(0)
            holder = fh.read().strip()
            fh.close()
            self._holder = holder
            return False
        fh.seek(0)
        fh.truncate()
        fh.write(f"pid {os.getpid()} on {socket.gethostname()}\n")
        fh.flush()
        self._lock_fh = fh
        return True

    def start(self) -> bool:
        if not self.acquire_lock():
            self.state = "locked out"
            msg = (f"A second copy of the engine tried to start its scheduler, but another copy already runs it "
                   f"({getattr(self, '_holder', '') or 'lock held'}). This copy will NOT send or read email. "
                   f"Stop the extra copy: two schedulers would send duplicate emails.")
            log.error(msg)
            try:
                self.eng.notify.send(msg, urgent=True)
            except Exception as e:
                log.warning("could not alert Slack: %s", e)
            return False
        send_guard.recover_interrupted(self.eng)
        self._thread = threading.Thread(target=self._loop, name="outbound-scheduler", daemon=True)
        self._thread.start()
        self.state = "running"
        log.warning("scheduler started (sourcing %s, guardrails %s, tz %s)", self.eng.s.sourcing_time,
                    self.eng.s.guardrails_time, self.eng.s.schedule_timezone)
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        self.state = "stopped"
        if self._lock_fh:
            self._lock_fh.close()  # releases the flock
            self._lock_fh = None

    def healthy(self, max_silence: float = 600.0) -> bool:
        """The thread is alive and finished a tick recently (a hung Zoho call would show up here)."""
        if self.state != "running" or not self._thread or not self._thread.is_alive():
            return False
        return self.last_tick == 0.0 or time.monotonic() - self.last_tick < max_silence

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:  # never let the loop die
                log.exception("tick failed: %s", e)
            self.last_tick = time.monotonic()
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
