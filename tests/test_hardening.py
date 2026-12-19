"""Production hardening: never send twice, one scheduler only, the daily cap for a warmed mailbox."""
from datetime import date, timedelta

import httpx
import pytest
from sqlalchemy import select

from outbound import send_guard
from outbound.clients.http import HttpClient, SendUncertain
from outbound.config import load_settings
from outbound.db import AuditLog, Database, InboundEvent, Lead, LeadStatus, Message, Reply, ScheduledAction, SendClaim
from outbound.engine import build_engine
from outbound.loops.guardrails import run_guardrails
from outbound.loops.replies import approve_action, process_pending_events, run_due_actions
from outbound.loops.sending import (SEQ, confirm_sequence_sent, daily_cap, followups_due_today, local_today,
                                    run_sequence_action, sent_today)
from outbound.loops.sourcing import push_lead, run_sourcing
from outbound.scheduler import Scheduler

from .test_loops import queued, reply, seq_actions, sourced


def _due_now(eng, limit):
    """Leads in the sequence with email 1 due now. Everyone in New York (10:00 there), so no business-hours wait."""
    run_sourcing(eng, limit=limit)
    if eng.s.dry_run:  # dry run stops at READY: start the sequence by hand, as a person would
        with eng.db.session() as s:
            ready = s.scalars(select(Lead.id).where(Lead.status == LeadStatus.READY)).all()
        for lid in ready:
            push_lead(eng, lid)
    with eng.db.session() as s:
        for l in s.scalars(select(Lead).where(Lead.status == LeadStatus.QUEUED)):
            l.timezone = "America/New_York"
        for a in s.scalars(select(ScheduledAction).where(ScheduledAction.kind == SEQ)):
            a.run_at = eng.now()
    return queued(eng)


def _one_lead_due(eng):
    lead = _due_now(eng, 1)[0]
    return seq_actions(eng)[0].id, lead


def _uncertain(**kw):
    raise SendUncertain("zoho-mail POST /messages: ReadTimeout")


# ------------------------------------------------------------------ never send twice
def test_uncertain_send_goes_to_review_and_is_never_retried(eng):
    aid, lead = _one_lead_due(eng)
    eng.mail.send = _uncertain
    assert run_sequence_action(eng, aid) == "needs_review"
    with eng.db.session() as s:
        assert s.get(ScheduledAction, aid).status == "needs_review"
        assert s.scalar(select(SendClaim.status).where(SendClaim.key == f"seq:{lead.id}:1")) == "needs_review"
    assert any("NOT be resent" in n for n in eng.notify.sent)
    for _ in range(5):  # hours of scheduler ticks: still nothing re-sent, nothing re-queued
        eng.clock[0] += timedelta(hours=1)
        assert all(r != "sent" for r in run_due_actions(eng))
    with eng.db.session() as s:
        assert s.scalar(select(Message).where(Message.direction == "out")) is None


def test_confirmed_sent_continues_the_sequence_without_resending(eng):
    aid, lead = _one_lead_due(eng)
    real_send = eng.mail.send
    eng.mail.send = _uncertain
    run_sequence_action(eng, aid)
    eng.mail.send = real_send
    claim = send_guard.needs_review(eng)[0]
    send_guard.resolve(eng, claim.id, was_sent=True)
    confirm_sequence_sent(eng, aid)
    assert eng.mail.sent == []                                  # nothing went to Zoho again
    acts = seq_actions(eng)
    assert [a.payload["step"] for a in acts] == [1, 2] and acts[1].status == "pending"
    with eng.db.session() as s:
        assert s.scalar(select(Message.step).where(Message.direction == "out")) == 1


def test_confirmed_not_sent_is_sent_exactly_once(eng):
    aid, lead = _one_lead_due(eng)
    real_send = eng.mail.send
    eng.mail.send = _uncertain
    run_sequence_action(eng, aid)
    eng.mail.send = real_send
    send_guard.resolve(eng, send_guard.needs_review(eng)[0].id, was_sent=False)
    assert run_due_actions(eng) == ["sent"]
    assert run_due_actions(eng) == []
    assert len(eng.mail.sent) == 1


def test_clear_refusal_is_retried(eng):
    aid, _ = _one_lead_due(eng)
    real_send = eng.mail.send

    def refused(**kw):
        raise RuntimeError("zoho 400: invalid address")
    eng.mail.send = refused
    assert run_sequence_action(eng, aid) == "retry"
    eng.mail.send = real_send
    eng.clock[0] += timedelta(minutes=11)
    assert run_due_actions(eng) == ["sent"] and len(eng.mail.sent) == 1


def test_same_step_twice_is_blocked_by_the_guard(eng):
    aid, lead = _one_lead_due(eng)
    assert run_sequence_action(eng, aid) == "sent"
    with eng.db.session() as s:  # a stray second action for the same lead + step (bug, restore, double click...)
        dup = ScheduledAction(kind=SEQ, lead_id=lead.id, run_at=eng.now(), status="pending", payload={"step": 1})
        s.add(dup)
        s.flush()
        dup_id = dup.id
    eng.clock[0] += timedelta(hours=1)
    assert run_sequence_action(eng, dup_id) == "duplicate"
    assert len(eng.mail.sent) == 1


def test_send_claim_key_is_unique_and_failed_can_be_reclaimed(eng):
    assert send_guard.claim(eng, "seq:1:1")
    assert not send_guard.claim(eng, "seq:1:1")          # in flight
    send_guard.mark_sent(eng, "seq:1:1", "m1")
    assert not send_guard.claim(eng, "seq:1:1")          # already sent
    assert send_guard.claim(eng, "seq:2:1")
    send_guard.mark_failed(eng, "seq:2:1", "400")
    assert send_guard.claim(eng, "seq:2:1")              # clear refusal: may try again
    send_guard.mark_review(eng, "seq:2:1", "timeout")
    assert not send_guard.claim(eng, "seq:2:1")          # unknown: never by itself


def test_restart_after_crash_mid_send_does_not_resend(eng):
    aid, lead = _one_lead_due(eng)
    # simulate a crash: claim committed + action running, but the process died before Zoho answered
    send_guard.claim(eng, f"seq:{lead.id}:1", lead_id=lead.id, action_id=aid, step=1)
    with eng.db.session() as s:
        s.get(ScheduledAction, aid).status = "running"
        other = ScheduledAction(kind="reengage", lead_id=lead.id, run_at=eng.now(), status="running",
                                payload={"body": "hi", "subject": "Re: x"})
        s.add(other)
        s.add(InboundEvent(event_type="reply_received", dedupe_key="x:1", payload={}, status="running"))
        s.flush()
        other_id = other.id
    out = send_guard.recover_interrupted(eng)
    assert out == {"needs_review": 1, "requeued": 1, "events": 1}
    with eng.db.session() as s:
        assert s.get(ScheduledAction, aid).status == "needs_review"
        assert s.get(ScheduledAction, other_id).status == "pending"   # never reached Zoho: safe to run again
    assert any("NOT resent" in n for n in eng.notify.sent)
    run_due_actions(eng)
    assert [m["subject"] for m in eng.mail.sent] == ["Re: x"]   # only the re-engagement; email 1 was not resent


def test_history_check_reports_duplicates_and_backfills_claims(tmp_path):
    db = Database(f"sqlite:///{tmp_path}/old.db")
    db.create_all()
    with db.session() as s:
        s.add(Lead(email="a@b.co"))
        s.flush()
        s.add_all([Message(lead_id=1, direction="out", step=1, text="x", provider_id="p1"),
                   Message(lead_id=1, direction="out", step=1, text="x", provider_id="p2"),
                   Message(lead_id=1, direction="out", step=2, text="x", provider_id="p3")])
    db.kv_set("send_claims_backfilled", False)
    db._backfill_send_claims()
    assert db.duplicate_sends() == [(1, 1, 2)]
    assert db.kv_get("duplicate_sends_found") == [[1, 1, 2]]
    with db.session() as s:
        assert sorted(s.scalars(select(SendClaim.key)).all()) == ["seq:1:1", "seq:1:2"]


def test_same_inbound_reply_is_processed_and_answered_once(eng):
    sourced(eng)
    e = queued(eng)[0].email
    reply(eng, e, "Does it integrate with HubSpot?")
    eng.db.kv_set("inbox_cursor_ms", 0)       # the poller sees the same email again (cursor reset, restart...)
    from outbound.loops.inbox import poll_inbox
    poll_inbox(eng)
    process_pending_events(eng)
    with eng.db.session() as s:
        assert s.scalar(select(Reply).where(Reply.lead_id.is_not(None))) is not None
        assert len(s.scalars(select(Reply)).all()) == 1
        acts = s.scalars(select(ScheduledAction).where(ScheduledAction.kind == "send_reply")).all()
        assert len(acts) == 1
        a = acts[0]
        twin = ScheduledAction(kind="send_reply", lead_id=a.lead_id, run_at=eng.now(), status="pending",
                               payload=dict(a.payload))  # a second draft answering the same email
        s.add(twin)
        a.run_at = eng.now()
    eng.clock[0] += timedelta(hours=3)
    run_due_actions(eng)
    assert sum(1 for m in eng.mail.sent if m["to"] == e) == 1


def test_manual_email_double_submit_is_refused(eng):
    from outbound.loops.replies import send_manual_email
    run_sourcing(eng, limit=1)
    lid = queued(eng)[0].id
    send_manual_email(eng, lid, "Meeting link", "Here is my calendar: cal.example/x")
    with pytest.raises(ValueError, match="already sent"):
        send_manual_email(eng, lid, "Meeting link", "Here is my calendar: cal.example/x")
    assert len(eng.mail.sent) == 1


# ------------------------------------------------------------------ HTTP: no blind retry of a send
def _client(handler, sleeps):
    return HttpClient("zoho-mail", "https://mail.test", {}, transport=httpx.MockTransport(handler),
                      sleep=sleeps.append, max_retries=3)


def test_send_read_timeout_is_uncertain_and_not_retried():
    calls, sleeps = [], []

    def handler(req):
        calls.append(1)
        raise httpx.ReadTimeout("slow", request=req)
    with pytest.raises(SendUncertain):
        _client(handler, sleeps).request("POST", "/messages", idempotent=False)
    assert len(calls) == 1


def test_send_5xx_is_uncertain_but_a_read_is_retried():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(502, text="bad gateway")
    with pytest.raises(SendUncertain):
        _client(handler, []).request("POST", "/messages", idempotent=False)
    assert len(calls) == 1
    calls.clear()
    with pytest.raises(Exception):
        _client(handler, []).request("GET", "/messages/view")
    assert len(calls) == 4


def test_send_connect_error_is_retried_because_nothing_arrived():
    calls = []

    def handler(req):
        calls.append(1)
        if len(calls) < 3:
            raise httpx.ConnectError("refused", request=req)
        return httpx.Response(200, json={"data": {"messageId": "1"}})
    assert _client(handler, []).request("POST", "/messages", idempotent=False)["data"]["messageId"] == "1"
    assert len(calls) == 3


# ------------------------------------------------------------------ single instance
def test_second_scheduler_cannot_start(eng, tmp_path):
    eng.s.scheduler_lock_file = tmp_path / "scheduler.lock"
    first, second = Scheduler(eng, interval=3600), Scheduler(eng, interval=3600)
    assert first.start() is True
    try:
        assert second.start() is False and second.state == "locked out"
        assert any("second copy" in n for n in eng.notify.sent)
    finally:
        first.stop()
    third = Scheduler(eng, interval=3600)       # lock is released when the first one stops
    assert third.start() is True
    third.stop()


def test_health_reports_scheduler_state(eng, tmp_path):
    from fastapi.testclient import TestClient
    from outbound.app import create_app
    eng.s.scheduler_lock_file = tmp_path / "scheduler.lock"
    holder = Scheduler(eng, interval=3600)
    holder.start()
    try:
        with TestClient(create_app(eng, start_scheduler=True)) as c:
            h = c.get("/health").json()
            assert h["ok"] is True and h["db"] == "ok" and h["scheduler"].startswith("locked out")
    finally:
        holder.stop()
    with TestClient(create_app(eng, start_scheduler=True)) as c:
        assert c.get("/health").json() == {"ok": True, "db": "ok", "scheduler": "running"}


# ------------------------------------------------------------------ daily cap for a warmed mailbox
def test_cap_schedule_40_plus_5_every_3_days_max_55(eng):
    today = local_today(eng)
    assert daily_cap(eng) == 40                                    # no real send yet
    for days, cap in [(0, 40), (2, 40), (3, 45), (5, 45), (6, 50), (9, 55), (30, 55)]:
        eng.db.kv_set("first_send_date", (today - timedelta(days=days)).isoformat())
        assert daily_cap(eng) == cap, days
    eng.s.warmup_start_date = (today - timedelta(days=6)).isoformat()   # explicit start date wins
    eng.db.kv_set("first_send_date", today.isoformat())
    assert daily_cap(eng) == 50


def test_dry_run_does_not_start_the_cap_clock(eng):
    eng.s.dry_run = True
    aid, _ = _one_lead_due(eng)
    assert run_sequence_action(eng, aid) == "sent"
    assert eng.db.kv_get("first_send_date") is None


def test_cap_clock_survives_a_restart(eng, tmp_path):
    aid, _ = _one_lead_due(eng)
    run_sequence_action(eng, aid)
    first = eng.db.kv_get("first_send_date")
    assert first == local_today(eng).isoformat()
    eng2 = build_engine(eng.s, mock=True, fake_brain=True)       # same database, new process
    eng2.now = eng.now
    assert eng2.db.kv_get("first_send_date") == first and daily_cap(eng2) == daily_cap(eng)


def test_followups_get_slots_before_new_leads(eng):
    eng.s.send_gap_seconds = (0, 0)
    eng.s.warmup_start = eng.s.daily_cap_max = 2
    leads = _due_now(eng, 4)
    assert len(leads) >= 3
    with eng.db.session() as s:  # two leads already had email 1; their email 2 is due later today
        for l in leads[:2]:
            for a in s.scalars(select(ScheduledAction).where(ScheduledAction.lead_id == l.id)):
                a.payload, a.run_at = {"step": 2}, eng.now() + timedelta(hours=2)
    assert followups_due_today(eng) == 2
    results = run_due_actions(eng)
    assert results == ["capped"] * (len(leads) - 2)          # new leads wait: the 2 slots are kept for follow-ups
    eng.clock[0] += timedelta(hours=2)
    assert run_due_actions(eng).count("sent") == 2
    assert sent_today(eng) == 2


def test_overflow_followups_move_to_next_day_not_dropped(eng):
    eng.s.send_gap_seconds = (0, 0)
    eng.s.warmup_start = eng.s.daily_cap_max = 1
    _due_now(eng, 2)
    with eng.db.session() as s:
        for a in s.scalars(select(ScheduledAction).where(ScheduledAction.kind == SEQ)):
            a.payload = {"step": 2}
    results = run_due_actions(eng)
    assert sorted(results) == ["capped", "sent"]
    capped = [a for a in seq_actions(eng) if a.status == "pending"][0]
    assert capped.last_error == "daily send limit reached" and capped.run_at.date() > eng.now().date()


def test_sends_are_spaced_out(eng):
    eng.s.send_gap_seconds = (120, 420)
    n = len(_due_now(eng, 3))
    results = run_due_actions(eng)
    assert results.count("sent") == 1 and results.count("spaced") == n - 1
    later = [a.run_at for a in seq_actions(eng) if a.status == "pending" and a.payload["step"] == 1]
    assert all(timedelta(seconds=120) <= t - eng.now() <= timedelta(seconds=420) for t in later)


def _history(eng, per_day, days, bounced=0, unsub=0):
    run_sourcing(eng, limit=1)
    with eng.db.session() as s:
        lid = s.scalar(select(Lead.id))
        for d in range(days):
            at = eng.now() - timedelta(days=d)
            s.add_all([Message(lead_id=lid, direction="out", step=1, text="x", at=at) for _ in range(per_day)])
        s.add_all([AuditLog(event="bounced", at=eng.now()) for _ in range(bounced)])
        s.add_all([AuditLog(event="unsubscribed", at=eng.now()) for _ in range(unsub)])


@pytest.mark.parametrize("per_day", [40, 55])
def test_breaker_trips_at_warmed_volume(eng, per_day):
    total = per_day * 4                                   # 3-day window + today
    _history(eng, per_day, 4, bounced=int(total * 0.035) + 1)
    assert run_guardrails(eng)["tripped"] and eng.db.kv_get("circuit_open")


@pytest.mark.parametrize("per_day", [40, 55])
def test_breaker_trips_on_unsubscribes_at_warmed_volume(eng, per_day):
    total = per_day * 4
    _history(eng, per_day, 4, unsub=int(total * 0.02) + 1)
    assert run_guardrails(eng)["tripped"]


def test_breaker_stays_closed_below_thresholds_at_warmed_volume(eng):
    _history(eng, 55, 4, bounced=int(220 * 0.02), unsub=int(220 * 0.01))
    assert run_guardrails(eng)["tripped"] == [] and not eng.db.kv_get("circuit_open")


# ------------------------------------------------------------------ backups
def test_backup_is_consistent_checked_and_pruned(eng, tmp_path):
    import gzip
    import os
    import sqlite3
    from outbound.backup import backup_sqlite, sqlite_path
    run_sourcing(eng, limit=1)
    dest = tmp_path / "backups"
    dest.mkdir()
    old = dest / "outbound-2020-01-01-0300.db.gz"
    old.write_bytes(b"x")
    os.utime(old, (0, 0))
    out = backup_sqlite(sqlite_path(eng.s.database_url), dest, keep_days=14)
    assert out.exists() and not old.exists()
    restored = tmp_path / "restored.db"
    restored.write_bytes(gzip.decompress(out.read_bytes()))
    with sqlite3.connect(restored) as c:
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert c.execute("select count(*) from leads").fetchone()[0] >= 1
