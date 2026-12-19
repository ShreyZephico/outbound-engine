from datetime import datetime, timedelta

from sqlalchemy import select

from outbound.db import AuditLog, Company, Lead, LeadStatus, Message, ScheduledAction, Suppression
from outbound.loops.guardrails import run_guardrails
from outbound.loops.inbox import poll_inbox
from outbound.loops.replies import (approve_action, ingest_event, process_event, process_pending_events,
                                    run_due_actions)
from outbound.loops.sending import SEQ, daily_cap
from outbound.loops.sourcing import push_lead, run_sourcing


def queued(eng):
    with eng.db.session() as s:
        return s.scalars(select(Lead).where(Lead.status == LeadStatus.QUEUED).order_by(Lead.id)).all()


def reply(eng, email, text):
    """A prospect answers: it lands in the (fake) Zoho inbox, the poller picks it up, the engine processes it."""
    eng.mail.simulate_inbound(email, text)
    if eng.db.kv_get("inbox_cursor_ms") is None:
        eng.db.kv_set("inbox_cursor_ms", 0)  # the fake inbox counts from 1000; a real server starts from "now"
    poll_inbox(eng)
    return process_pending_events(eng)


def sourced(eng, **kw):
    """Source leads, then park their email-sequence actions so reply tests only see reply actions."""
    st = run_sourcing(eng, **kw)
    with eng.db.session() as s:
        for a in s.scalars(select(ScheduledAction).where(ScheduledAction.kind == SEQ)):
            a.status = "parked"
    return st


def seq_actions(eng):
    with eng.db.session() as s:
        return s.scalars(select(ScheduledAction).where(ScheduledAction.kind == SEQ).order_by(ScheduledAction.id)).all()


def lead(eng, email):
    with eng.db.session() as s:
        return s.scalar(select(Lead).where(Lead.email == email))


def test_sourcing_qualifies_dedupes_and_pages(eng):
    st = run_sourcing(eng)
    assert st["leads_created"] == 10 and st["pushed"] >= 5 and st["discarded"] >= 1
    acts = seq_actions(eng)
    assert len(acts) == st["pushed"] and all(a.payload["step"] == 1 and a.status == "pending" for a in acts)
    assert eng.mail.sent == []  # queued, not sent yet: emails go out inside the prospect's business hours
    page_after = eng.db.kv_get("apollo_org_page")
    assert page_after == 2  # one 25-org page consumed
    n_calls = len(eng.apollo.calls)
    eng.clock[0] += timedelta(days=1)
    run_sourcing(eng, limit=5)
    # v1 bug: re-reading page 1 daily means every org is a duplicate. v2 continues from the saved page.
    next_org_call = next(c for c in eng.apollo.calls[n_calls:] if c[0] == "orgs")
    assert next_org_call == ("orgs", page_after)
    with eng.db.session() as s:
        domains = s.scalars(select(Company.domain)).all()
    assert len(domains) == len(set(domains))


def test_dry_run_never_pushes(eng):
    eng.s.dry_run = True
    st = run_sourcing(eng, limit=6)
    assert st["pushed"] == 0 and seq_actions(eng) == []
    with eng.db.session() as s:
        assert s.scalars(select(Lead).where(Lead.status == LeadStatus.READY)).first() is not None


def test_suppressed_domain_skipped(eng):
    with eng.db.session() as s:
        s.add(Suppression(value="northwindfreight.example", kind="domain"))
    run_sourcing(eng, limit=3)
    with eng.db.session() as s:
        assert s.scalar(select(Company).where(Company.domain == "northwindfreight.example")) is None


def test_reply_routing_end_to_end(eng):
    sourced(eng)
    q = queued(eng)
    e = [l.email for l in q]
    reply(eng, e[0], "Please unsubscribe me.")
    assert lead(eng, e[0]).status == LeadStatus.DO_NOT_CONTACT
    assert any("opted out" in n for n in eng.notify.sent)  # visible in Slack, not only in the app
    with eng.db.session() as s:
        assert s.scalar(select(Suppression).where(Suppression.value == e[0]))
    reply(eng, e[1], "I am out of office until 2026-12-14.")
    assert lead(eng, e[1]).status == LeadStatus.OOO
    assert any("out of office" in n for n in eng.notify.sent)
    reply(eng, e[2], "Does it integrate with HubSpot? How long is setup?")
    assert lead(eng, e[2]).status == LeadStatus.INFO_REPLY_PENDING
    reply(eng, e[3], "Let's talk - can we book a call Friday?")
    l3 = lead(eng, e[3])
    assert l3.status == LeadStatus.HANDED_OFF and l3.auto_reply_locked and l3.positive_reply
    assert any("HOT LEAD" in n for n in eng.notify.sent)

    # nothing sends before the human-like delay
    assert run_due_actions(eng) == []
    eng.clock[0] += timedelta(hours=2)
    assert run_due_actions(eng) == ["sent"]
    assert eng.mail.sent[-1]["to"] == e[2]
    assert lead(eng, e[2]).status == LeadStatus.INFO_REPLIED

    # a follow-up message in a human-owned thread is never auto-handled
    reply(eng, e[3], "Also, what does it cost?")
    assert any("human-owned thread" in n for n in eng.notify.sent)

    # OOO re-engagement fires the business day after return
    eng.clock[0] = datetime(2026, 12, 15, 22, 0)
    assert "sent" in run_due_actions(eng)
    assert eng.mail.sent[-1]["to"] == e[1]


def test_new_reply_cancels_pending_send(eng):
    sourced(eng)
    e = queued(eng)[0].email
    reply(eng, e, "Does it integrate with HubSpot?")
    reply(eng, e, "Actually never mind, not interested.")
    with eng.db.session() as s:
        acts = s.scalars(select(ScheduledAction).where(ScheduledAction.kind == "send_reply")).all()
    assert [a.status for a in acts] == ["cancelled"]
    eng.clock[0] += timedelta(hours=3)
    assert run_due_actions(eng) == [] and eng.mail.sent == []


def test_approval_flow_when_auto_reply_off(eng):
    eng.s.auto_reply_enabled = False
    sourced(eng)
    e = queued(eng)[0].email
    reply(eng, e, "Does it integrate with HubSpot?")
    with eng.db.session() as s:
        a = s.scalar(select(ScheduledAction).where(ScheduledAction.kind == "send_reply"))
    assert a.status == "awaiting_approval"
    eng.clock[0] += timedelta(hours=5)
    assert run_due_actions(eng) == []  # never sends unapproved
    approve_action(eng, a.id, "Hi,\n\nYes - HubSpot is native. Want a walkthrough?")
    assert run_due_actions(eng) == ["sent"]
    assert eng.mail.sent[-1]["text"].startswith("Hi,\n\nYes - HubSpot")


def test_low_confidence_goes_to_human(eng):
    sourced(eng)
    e = queued(eng)[0].email
    reply(eng, e, "hmm")
    assert lead(eng, e).status == LeadStatus.REPLIED
    assert any("Needs a human" in n for n in eng.notify.sent)


def test_duplicate_event_and_unknown_lead(eng):
    p = {"event_type": "reply_received", "lead_email": "ghost@nowhere.example", "text": "hi", "email_id": "x1"}
    ev, new = ingest_event(eng, p)
    assert new and process_event(eng, ev) == "done"
    assert ingest_event(eng, p) == (None, False)
    assert any("unknown address" in n for n in eng.notify.sent)


def test_bounce_event_suppresses(eng):
    sourced(eng)
    e = queued(eng)[0].email
    ev, _ = ingest_event(eng, {"event_type": "email_bounced", "lead_email": e, "email_id": "b1"})
    process_event(eng, ev)
    assert lead(eng, e).status == LeadStatus.BOUNCED
    assert any("bounced" in n for n in eng.notify.sent)
    with eng.db.session() as s:
        assert s.scalar(select(Suppression).where(Suppression.value == e))


def _fake_history(eng, sent, bounced):
    sourced(eng, limit=1)
    with eng.db.session() as s:
        lid = s.scalar(select(Lead.id))
        s.add_all([Message(lead_id=lid, direction="out", step=1, text="x", at=eng.now()) for _ in range(sent)])
        s.add_all([AuditLog(event="bounced", at=eng.now()) for _ in range(bounced)])


def test_circuit_breaker_stops_sending_and_sourcing(eng):
    _fake_history(eng, sent=200, bounced=9)
    g = run_guardrails(eng)
    assert g["tripped"] and eng.db.kv_get("circuit_open")
    assert run_sourcing(eng)["skipped"] == "circuit_open"
    # emails already scheduled are held back while the breaker is open
    with eng.db.session() as s:
        a = ScheduledAction(kind=SEQ, lead_id=queued(eng)[0].id, run_at=eng.now(), status="pending", payload={"step": 2})
        s.add(a)
    assert run_due_actions(eng) == ["paused"] and eng.mail.sent == []


def test_breaker_needs_minimum_sample(eng):
    _fake_history(eng, sent=20, bounced=3)
    g = run_guardrails(eng)
    assert g["tripped"] == [] and not eng.db.kv_get("circuit_open")


def test_failed_send_retries_then_alerts(eng):
    sourced(eng)
    e = queued(eng)[0].email
    reply(eng, e, "Does it integrate with HubSpot?")

    def boom(**kw):
        raise RuntimeError("zoho down")
    eng.mail.reply = boom
    for _ in range(3):
        eng.clock[0] += timedelta(hours=2)
        run_due_actions(eng)
    with eng.db.session() as s:
        assert s.scalar(select(ScheduledAction).where(ScheduledAction.kind == "send_reply")).status == "failed"
    assert any("failed 3x" in n for n in eng.notify.sent)


def test_not_now_followup_waits_for_approval_then_sends(eng):
    """'Not now' -> follow-up on the date they asked -> Claude drafts it -> waits for a human -> sends."""
    eng.s.auto_reply_enabled = False
    sourced(eng)
    e = queued(eng)[0].email
    reply(eng, e, "Not right now, please check back 2027-03-01.")
    assert lead(eng, e).status == LeadStatus.NOT_NOW
    with eng.db.session() as s:
        a = s.scalar(select(ScheduledAction).where(ScheduledAction.kind == "reengage"))
        aid, run_at = a.id, a.run_at
    assert run_at.date().isoformat() == "2027-03-01"

    # nothing happens before the date
    eng.clock[0] = run_at - timedelta(minutes=1)
    assert run_due_actions(eng) == []
    # on the date: Claude writes the draft, but it waits for approval (nothing sent)
    sent_before = len(eng.mail.sent)
    eng.clock[0] = run_at + timedelta(minutes=1)
    assert run_due_actions(eng) == ["awaiting_approval"]
    with eng.db.session() as s:
        a = s.get(ScheduledAction, aid)
        assert a.status == "awaiting_approval" and a.payload["body"]
    assert len(eng.mail.sent) == sent_before
    assert any("Re-engagement draft ready" in n for n in eng.notify.sent)

    # after a human approves, it goes out in the same thread and the lead is back in the sequence
    approve_action(eng, aid, None)
    eng.clock[0] += timedelta(hours=3)
    assert run_due_actions(eng) == ["sent"]
    assert eng.mail.sent[-1]["to"] == e
    assert lead(eng, e).status == LeadStatus.QUEUED


def test_reply_before_followup_date_cancels_it(eng):
    eng.s.auto_reply_enabled = False
    sourced(eng)
    e = queued(eng)[0].email
    reply(eng, e, "Not right now, please check back 2027-03-01.")
    reply(eng, e, "Actually, let's talk - can we book a call Friday?")
    with eng.db.session() as s:
        a = s.scalar(select(ScheduledAction).where(ScheduledAction.kind == "reengage"))
        assert a.status == "cancelled"


def test_daily_jobs_run_on_india_time(eng):
    from datetime import datetime as dt
    from zoneinfo import ZoneInfo
    from outbound.scheduler import Scheduler
    assert eng.s.schedule_timezone == "Asia/Kolkata" and eng.s.tz == ZoneInfo("Asia/Kolkata")
    sch = Scheduler(eng)
    ran = []
    sch._daily("sourcing", "06:00", lambda: ran.append(1), dt(2026, 12, 8, 5, 59, tzinfo=ZoneInfo("Asia/Kolkata")))
    assert eng.db.kv_get("last_run_sourcing") is None  # 05:59 IST: too early
    sch._daily("sourcing", "06:00", lambda: ran.append(1), dt(2026, 12, 8, 6, 0, tzinfo=ZoneInfo("Asia/Kolkata")))
    assert eng.db.kv_get("last_run_sourcing") == "2026-12-08"


# ------------------------------------------------------------------ the email sequence (Zoho)
def _run_until(eng, cond, hours=3, max_steps=200):
    for _ in range(max_steps):
        if cond():
            return
        eng.clock[0] += timedelta(hours=hours)
        run_due_actions(eng)
    raise AssertionError("condition never became true")


def test_sequence_sends_three_emails_in_one_thread_then_stops(eng):
    run_sourcing(eng, limit=1)
    lid = queued(eng)[0].id
    _run_until(eng, lambda: len(eng.mail.sent) == 3)
    first, second, third = eng.mail.sent
    assert first["reply_to"] is None and second["reply_to"] == first["id"] and third["reply_to"] == second["id"]
    assert second["subject"].startswith("Re: ") and third["subject"] == second["subject"]
    for m in eng.mail.sent:  # every email carries the signature and an unsubscribe line
        assert "unsubscribe" in m["text"].lower() and "Acme Pipeline" in m["text"]
    with eng.db.session() as s:
        steps = s.scalars(select(Message.step).where(Message.lead_id == lid, Message.direction == "out")
                          .order_by(Message.id)).all()
        acts = s.scalars(select(ScheduledAction).where(ScheduledAction.kind == SEQ)).all()
    assert steps == [1, 2, 3] and all(a.status == "done" for a in acts) and len(acts) == 3
    eng.clock[0] += timedelta(days=30)
    assert run_due_actions(eng) == [] and len(eng.mail.sent) == 3  # nothing after email 3


def test_reply_stops_the_sequence(eng):
    run_sourcing(eng, limit=1)
    e = queued(eng)[0].email
    _run_until(eng, lambda: len(eng.mail.sent) == 1)
    reply(eng, e, "Not interested, thanks.")
    eng.clock[0] += timedelta(days=30)
    run_due_actions(eng)
    assert len(eng.mail.sent) == 1
    assert [a.status for a in seq_actions(eng)] == ["done", "cancelled"]


def test_emails_wait_for_prospect_business_hours(eng):
    eng.clock[0] = datetime(2026, 12, 5, 12, 0)  # Saturday
    run_sourcing(eng, limit=3)
    assert run_due_actions(eng) == [] or set(run_due_actions(eng)) <= {"deferred"}
    assert eng.mail.sent == []


def test_daily_cap_and_warmup(eng):
    assert daily_cap(eng) == 40                        # already-warmed mailbox: day 1 = WARMUP_START
    eng.db.kv_set("first_send_date", (eng.now().date() - timedelta(days=4)).isoformat())
    assert daily_cap(eng) == 45                        # +5 after every 3 days
    eng.db.kv_set("first_send_date", (eng.now().date() - timedelta(days=400)).isoformat())
    assert daily_cap(eng) == eng.s.daily_cap_max == 55
    eng.db.kv_set("first_send_date", None)
    eng.s.warmup_start = 2
    eng.s.send_gap_seconds = (0, 0)  # test the cap alone, not the spacing between sends
    run_sourcing(eng)
    eng.clock[0] += timedelta(hours=26)
    results = run_due_actions(eng, limit=50)
    assert results.count("sent") <= 2 and "capped" in results
    assert len(eng.mail.sent) <= 2


def test_dry_run_sends_nothing_but_records_the_plan(eng):
    eng.s.dry_run = True
    run_sourcing(eng, limit=2)
    with eng.db.session() as s:
        lid = s.scalars(select(Lead.id).where(Lead.status == LeadStatus.READY)).first()
    push_lead(eng, lid)
    _run_until(eng, lambda: any(a.status == "done" for a in seq_actions(eng)))
    assert eng.mail.sent == []
    with eng.db.session() as s:
        m = s.scalar(select(Message))
    assert m.dry_run and m.step == 1 and m.provider_id is None


def test_inbox_poller_only_reads_prospects_and_bounces(eng):
    sourced(eng, limit=2)
    a, b = [l.email for l in queued(eng)]
    eng.mail.simulate_inbound("old@history.example", "an old email")
    assert poll_inbox(eng)["started"]            # first run: remember "now", ingest no history
    eng.db.kv_set("inbox_cursor_ms", 0)
    eng.mail.inbox.clear()
    eng.mail.simulate_inbound("boss@zephico.com", "payslip, private")            # not a prospect: never read
    eng.mail.simulate_inbound(a, "Please unsubscribe me")                          # a prospect
    eng.mail.simulate_inbound("x", f"Delivery to {b} failed: 550 user unknown",
                              subject="Undelivered Mail Returned to Sender", sender="mailer-daemon@zoho.in")
    out = poll_inbox(eng)
    assert out == {"new": 3, "replies": 1, "bounces": 1}
    process_pending_events(eng)
    assert lead(eng, a).status == LeadStatus.DO_NOT_CONTACT and lead(eng, b).status == LeadStatus.BOUNCED
    assert poll_inbox(eng)["new"] == 0           # the same mail is never processed twice
    with eng.db.session() as s:
        assert s.scalars(select(Message.text).where(Message.direction == "in")).all() == ["Please unsubscribe me"]


def test_allow_test_emails_overrides_suppressed_domain_only_for_listed_address(eng):
    run_sourcing(eng, limit=2)
    a, b = [l.email for l in queued(eng)]
    with eng.db.session() as s:
        for e in (a, b):
            s.add(Suppression(value=e.split("@")[1], kind="domain"))
    eng.s.allow_test_emails = a.upper()
    eng.clock[0] += timedelta(hours=26)
    run_due_actions(eng, limit=50)
    sent_to = {m["to"] for m in eng.mail.sent}
    assert b not in sent_to and sent_to <= {a}


def test_demo_addresses_are_never_emailed_in_live_mode(eng):
    run_sourcing(eng, limit=2)  # mock data uses *.example addresses
    eng.s.mock_mode = False
    eng.clock[0] += timedelta(hours=26)
    results = run_due_actions(eng, limit=50)
    assert set(results) == {"cancelled"} and eng.mail.sent == []


def test_unsubscribe_link_token(eng):
    from outbound.loops.sending import unsub_email_from_token, unsub_token
    t = unsub_token(eng, "Bob@X.com")
    assert unsub_email_from_token(eng, t) == "bob@x.com"
    assert unsub_email_from_token(eng, t[:-2] + "zz") is None and unsub_email_from_token(eng, "garbage") is None


# ------------------------------------------------------------------ Slack visibility
def test_slack_sees_every_step_of_the_sequence(eng):
    run_sourcing(eng, limit=1)
    assert any("Sequence started" in n and "Email 1 goes out" in n for n in eng.notify.sent)
    _run_until(eng, lambda: len(eng.mail.sent) == 3)
    msgs = "\n".join(eng.notify.sent)
    assert "Email 1 of 3 sent" in msgs and "Email 2 is scheduled for" in msgs
    assert "Email 2 of 3 sent" in msgs and "Email 3 of 3 sent" in msgs and "last email of the sequence" in msgs


def test_slack_reminders_heads_up_nudge_and_morning_digest(eng):
    from outbound.loops.reminders import run_reminders
    eng.s.auto_reply_enabled = False
    sourced(eng, limit=2)
    a_email, b_email = [l.email for l in queued(eng)]
    # a follow-up scheduled well ahead gets exactly one heads-up shortly before it is due
    with eng.db.session() as s:
        lid = s.scalar(select(Lead.id).where(Lead.email == a_email))
        act = ScheduledAction(kind=SEQ, lead_id=lid, run_at=eng.now() + timedelta(hours=5), status="pending",
                              payload={"step": 2}, created_at=eng.now())
        s.add(act)
    eng.clock[0] += timedelta(hours=4, minutes=40)
    assert run_reminders(eng)["heads_up"] == 1
    assert any("Reminder: Email 2" in n for n in eng.notify.sent)
    assert run_reminders(eng)["heads_up"] == 0          # never twice
    # an email created for 10 minutes from now needs no separate reminder (the 'scheduled' note already told you)
    with eng.db.session() as s:
        s.add(ScheduledAction(kind=SEQ, lead_id=lid, run_at=eng.now() + timedelta(minutes=10), status="pending",
                              payload={"step": 3}, created_at=eng.now()))
    assert run_reminders(eng)["heads_up"] == 0
    # a draft that waits too long for approval is nudged once
    reply(eng, b_email, "Does it integrate with HubSpot?")
    eng.clock[0] += timedelta(hours=eng.s.approval_nag_hours + 1)
    assert run_reminders(eng)["approval_nudges"] == 1 and run_reminders(eng)["approval_nudges"] == 0
    assert any("Still waiting for your approval" in n for n in eng.notify.sent)
    # one digest per day, from the digest time on (clock is IST + 5:30)
    eng.clock[0] = datetime(2026, 12, 9, 3, 0)   # 8:30 AM IST: too early
    assert run_reminders(eng)["digest"] == 0
    eng.clock[0] = datetime(2026, 12, 9, 3, 31)  # 9:01 AM IST
    assert run_reminders(eng)["digest"] == 1 and run_reminders(eng)["digest"] == 0
    assert any("Good morning" in n and "waiting for your approval" in n for n in eng.notify.sent)


def test_as_soon_as_possible_means_now_inside_working_hours_else_next_morning(eng):
    from outbound.loops.sending import queue_lead
    run_sourcing(eng, limit=2)
    with eng.db.session() as s:
        ids = s.scalars(select(Lead.id).order_by(Lead.id).limit(2)).all()
        for i in ids:
            l = s.get(Lead, i)
            l.status, l.timezone = LeadStatus.READY, "America/New_York"
        for a in s.scalars(select(ScheduledAction)):
            a.status = "cancelled"
    # Wednesday 10:00 in New York: inside 9-17, so it goes out immediately (next scheduler tick)
    a1 = queue_lead(eng, ids[0])
    # Wednesday 20:00 in New York: outside working hours, so it waits for the next morning
    eng.clock[0] = datetime(2026, 12, 3, 1, 0)
    a2 = queue_lead(eng, ids[1])
    with eng.db.session() as s:
        r1, r2 = s.get(ScheduledAction, a1).run_at, s.get(ScheduledAction, a2).run_at
    assert r1 == datetime(2026, 12, 2, 15, 0)
    assert r2 > datetime(2026, 12, 3, 13, 59)  # Thursday 9:00 New York is 14:00 UTC, plus a little jitter
    assert eng.clock[0] < r2


# ------------------------------------------------------------------ manual email (human writes, no Claude)
def test_manual_email_goes_in_the_same_thread_and_the_human_owns_it(eng):
    import pytest
    from outbound.loops.replies import send_manual_email
    run_sourcing(eng, limit=1)
    e = queued(eng)[0].email
    lid = queued(eng)[0].id
    reply(eng, e, "Let's talk - can we book a call Friday?")
    inbound_id = eng.mail.inbox[-1]["id"]
    brain_calls = eng.brain.usage["calls"]
    r = send_manual_email(eng, lid, "", "Monday 3 PM works. Google Meet: https://meet.google.com/abc-defg-hij")
    sent = eng.mail.sent[-1]
    assert sent["to"] == e and sent["reply_to"] == inbound_id            # same thread as their reply
    assert "meet.google.com/abc-defg-hij" in sent["text"] and "Acme Pipeline" in sent["text"]  # body + signature
    assert eng.brain.usage["calls"] == brain_calls                          # no Claude involved
    l = lead(eng, e)
    assert l.status == LeadStatus.HANDED_OFF and l.auto_reply_locked
    with eng.db.session() as s:
        m = s.scalars(select(Message).where(Message.lead_id == lid).order_by(Message.id.desc())).first()
        assert m.direction == "out" and m.step is None and not m.dry_run and m.provider_id == sent["id"]
        assert not s.scalars(select(ScheduledAction).where(ScheduledAction.status.in_(["pending", "awaiting_approval"]))).all()
        assert s.scalar(select(AuditLog).where(AuditLog.event == "manual_email_sent"))
    assert any("Manual email sent" in n for n in eng.notify.sent) and r["subject"].lower().startswith("re:")
    # their next answer is tracked, but stays with the human (Claude does not answer it)
    reply(eng, e, "Great, see you then")
    assert any("human-owned thread" in n for n in eng.notify.sent)
    with eng.db.session() as s:
        assert s.scalars(select(Message.direction).where(Message.lead_id == lid).order_by(Message.id)).all()[-3:] == ["in", "out", "in"]
    # nothing else goes out automatically afterwards
    eng.clock[0] += timedelta(days=30)
    run_due_actions(eng)
    assert len(eng.mail.sent) == 1  # only the manual one: the sequence was cancelled before email 1 went out
    with pytest.raises(ValueError):
        send_manual_email(eng, lid, "x", "   ")


def test_manual_email_refuses_opted_out_and_respects_test_mode(eng):
    import pytest
    from outbound.loops.replies import send_manual_email
    run_sourcing(eng, limit=2)
    a, b = queued(eng)
    reply(eng, a.email, "Please unsubscribe me.")
    with pytest.raises(ValueError):
        send_manual_email(eng, a.id, "hi", "Hello again")
    eng.s.dry_run = True
    before = len(eng.mail.sent)
    assert send_manual_email(eng, b.id, "Hello", "Quick note")["dry_run"] is True
    assert len(eng.mail.sent) == before
    with eng.db.session() as s:
        assert s.scalars(select(Message).where(Message.lead_id == b.id, Message.step.is_(None))).first().dry_run


def test_cc_on_a_manual_email():
    import pytest
    from outbound.textutil import parse_cc
    assert parse_cc("A@x.com; b@y.com,  a@x.com\nc@z.org", exclude=("c@z.org",)) == ["a@x.com", "b@y.com"]
    with pytest.raises(ValueError):
        parse_cc("not-an-email")


def test_manual_email_with_cc_is_sent_and_recorded(eng):
    from outbound.loops.replies import send_manual_email
    run_sourcing(eng, limit=1)
    lid, e = queued(eng)[0].id, queued(eng)[0].email
    send_manual_email(eng, lid, "Meeting", "Here is the link", cc="boss@acme.example, " + e)
    assert eng.mail.sent[-1]["cc"] == "boss@acme.example"                   # the lead itself is not CC'd to itself
    with eng.db.session() as s:
        assert s.scalars(select(Message).where(Message.lead_id == lid).order_by(Message.id.desc())).first().cc == "boss@acme.example"


def test_hand_written_email_keeps_its_own_signature_and_plus_addresses_route_replies(eng):
    from outbound.loops.sending import compose
    body = "Hi,\nHello there.\n\nBest,\nRam\nBusiness head"
    out = compose(eng, body, "x@y.com", own_signature=True)
    assert out.count("Ram") == 1 and "Acme Pipeline" not in out and "unsubscribe" in out   # no doubled signature
    run_sourcing(eng, limit=2)
    leads = queued(eng)
    with eng.db.session() as s:
        for i, l in enumerate(s.scalars(select(Lead).where(Lead.id.in_([x.id for x in leads])))):
            l.email = f"ram{'+' + str(i) if i else ''}@mailbox.example"       # two leads, one real mailbox
    a, b = "ram@mailbox.example", "ram+1@mailbox.example"
    eng.clock[0] += timedelta(days=1)
    with eng.db.session() as s:   # the second lead was emailed last
        for who, minutes in ((a, 0), (b, 5)):
            s.add(Message(lead_id=lead(eng, who).id, direction="out", step=1, subject="x", text="x", at=eng.now() + timedelta(minutes=minutes)))
    eng.mail.simulate_inbound(a, "Interested, tell me more")
    eng.db.kv_set("inbox_cursor_ms", 0)
    poll_inbox(eng); process_pending_events(eng)
    with eng.db.session() as s:
        got = s.scalars(select(Message).where(Message.direction == "in")).all()
        assert len(got) == 1 and got[0].lead_id == lead(eng, b).id           # went to the lead we emailed last


def test_cc_on_every_email_of_the_sequence(eng):
    run_sourcing(eng, limit=1, push=False)
    with eng.db.session() as s:
        lid = s.scalars(select(Lead).where(Lead.status == LeadStatus.READY)).first().id
        email = s.get(Lead, lid).email
    push_lead(eng, lid, None, ["boss@acme.example", "ops@acme.example"])
    for _ in range(8):
        eng.clock[0] += timedelta(days=2)
        run_due_actions(eng)
    mine = [m for m in eng.mail.sent if m["to"] == email]
    assert len(mine) == 3 and all(m["cc"] == "boss@acme.example, ops@acme.example" for m in mine)
    with eng.db.session() as s:
        assert {m.cc for m in s.scalars(select(Message).where(Message.lead_id == lid, Message.direction == "out"))} == {"boss@acme.example, ops@acme.example"}
