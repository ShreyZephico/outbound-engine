from datetime import datetime, timedelta

from sqlalchemy import select

from outbound.db import Company, Lead, LeadStatus, ScheduledAction, Suppression
from outbound.loops.guardrails import run_guardrails
from outbound.loops.replies import approve_action, ingest_webhook, process_event, run_due_actions
from outbound.loops.sourcing import run_sourcing


def queued(eng):
    with eng.db.session() as s:
        return s.scalars(select(Lead).where(Lead.status == LeadStatus.QUEUED).order_by(Lead.id)).all()


def reply(eng, email, text):
    p = eng.instantly.simulate_inbound(email, text)
    ev, new = ingest_webhook(eng, p)
    assert new
    return process_event(eng, ev), p


def lead(eng, email):
    with eng.db.session() as s:
        return s.scalar(select(Lead).where(Lead.email == email))


def test_sourcing_qualifies_dedupes_and_pages(eng):
    st = run_sourcing(eng)
    assert st["leads_created"] == 10 and st["pushed"] >= 5 and st["discarded"] >= 1
    assert len(eng.instantly.leads) == st["pushed"]
    cv = next(iter(eng.instantly.leads.values()))["custom_variables"]
    assert {"subject_line", "email_step_1", "email_step_2", "email_step_3"} <= set(cv)
    assert "<br><br>" in cv["email_step_1"]  # html body format
    page_after = eng.db.kv_get("apollo_org_page")
    assert page_after == 2  # one 25-org page consumed
    n_calls = len(eng.apollo.calls)
    eng.clock[0] += timedelta(days=1)
    st2 = run_sourcing(eng, limit=5)
    # v1 bug: re-reading page 1 daily means every org is a duplicate. v2 continues from the saved page.
    next_org_call = next(c for c in eng.apollo.calls[n_calls:] if c[0] == "orgs")
    assert next_org_call == ("orgs", page_after)
    with eng.db.session() as s:
        domains = s.scalars(select(Company.domain)).all()
    assert len(domains) == len(set(domains))


def test_dry_run_never_pushes(eng):
    eng.s.dry_run = True
    st = run_sourcing(eng, limit=6)
    assert st["pushed"] == 0 and eng.instantly.leads == {}
    with eng.db.session() as s:
        assert s.scalars(select(Lead).where(Lead.status == LeadStatus.READY)).first() is not None


def test_suppressed_domain_skipped(eng):
    with eng.db.session() as s:
        s.add(Suppression(value="northwindfreight.example", kind="domain"))
    run_sourcing(eng, limit=3)
    with eng.db.session() as s:
        assert s.scalar(select(Company).where(Company.domain == "northwindfreight.example")) is None


def test_reply_routing_end_to_end(eng):
    run_sourcing(eng)
    q = queued(eng)
    e = [l.email for l in q]
    reply(eng, e[0], "Please unsubscribe me.")
    assert lead(eng, e[0]).status == LeadStatus.DO_NOT_CONTACT and e[0] in eng.instantly.blocked
    reply(eng, e[1], "I am out of office until 2026-12-14.")
    assert lead(eng, e[1]).status == LeadStatus.OOO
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
    assert eng.instantly.sent_replies[-1]["to"] == e[2]
    assert lead(eng, e[2]).status == LeadStatus.INFO_REPLIED

    # a follow-up message in a human-owned thread is never auto-handled
    status, _ = reply(eng, e[3], "Also, what does it cost?")
    assert any("human-owned thread" in n for n in eng.notify.sent)

    # OOO re-engagement fires the business day after return
    eng.clock[0] = datetime(2026, 12, 15, 22, 0)
    assert "sent" in run_due_actions(eng)
    assert eng.instantly.sent_replies[-1]["to"] == e[1]


def test_new_reply_cancels_pending_send(eng):
    run_sourcing(eng)
    e = queued(eng)[0].email
    reply(eng, e, "Does it integrate with HubSpot?")
    reply(eng, e, "Actually never mind, not interested.")
    with eng.db.session() as s:
        acts = s.scalars(select(ScheduledAction)).all()
    assert [a.status for a in acts] == ["cancelled"]
    eng.clock[0] += timedelta(hours=3)
    assert run_due_actions(eng) == [] and eng.instantly.sent_replies == []


def test_approval_flow_when_auto_reply_off(eng):
    eng.s.auto_reply_enabled = False
    run_sourcing(eng)
    e = queued(eng)[0].email
    reply(eng, e, "Does it integrate with HubSpot?")
    with eng.db.session() as s:
        a = s.scalar(select(ScheduledAction))
    assert a.status == "awaiting_approval"
    eng.clock[0] += timedelta(hours=5)
    assert run_due_actions(eng) == []  # never sends unapproved
    approve_action(eng, a.id, "Hi,\n\nYes - HubSpot is native. Want a walkthrough?")
    assert run_due_actions(eng) == ["sent"]
    assert eng.instantly.sent_replies[-1]["text"].startswith("Hi,\n\nYes - HubSpot")


def test_low_confidence_goes_to_human(eng):
    run_sourcing(eng)
    e = queued(eng)[0].email
    reply(eng, e, "hmm")
    assert lead(eng, e).status == LeadStatus.REPLIED
    assert any("Needs a human" in n for n in eng.notify.sent)


def test_duplicate_webhook_and_unknown_lead(eng):
    p = {"event_type": "reply_received", "lead_email": "ghost@nowhere.example", "reply_text": "hi", "email_id": "x1"}
    ev, new = ingest_webhook(eng, p)
    assert new and process_event(eng, ev) == "done"
    assert ingest_webhook(eng, p) == (None, False)
    assert any("unknown address" in n for n in eng.notify.sent)


def test_bounce_event_suppresses(eng):
    run_sourcing(eng)
    e = queued(eng)[0].email
    ev, _ = ingest_webhook(eng, {"event_type": "email_bounced", "lead_email": e, "id": "b1"})
    process_event(eng, ev)
    assert lead(eng, e).status == LeadStatus.BOUNCED
    with eng.db.session() as s:
        assert s.scalar(select(Suppression).where(Suppression.value == e))


def test_circuit_breaker_pauses_and_blocks_sourcing(eng):
    eng.instantly.analytics_override = {"sent": 200, "bounced": 9, "unsubscribed": 0, "replies": 2}
    g = run_guardrails(eng)
    assert g["tripped"] and eng.instantly.campaign_status == "paused"
    assert run_sourcing(eng)["skipped"] == "circuit_open"


def test_breaker_needs_minimum_sample(eng):
    eng.instantly.analytics_override = {"sent": 20, "bounced": 3, "unsubscribed": 0, "replies": 0}
    g = run_guardrails(eng)
    assert g["tripped"] == [] and eng.instantly.campaign_status == "active"


def test_failed_send_retries_then_alerts(eng):
    run_sourcing(eng)
    e = queued(eng)[0].email
    reply(eng, e, "Does it integrate with HubSpot?")

    def boom(**kw):
        raise RuntimeError("instantly down")
    eng.instantly.reply = boom
    for _ in range(3):
        eng.clock[0] += timedelta(hours=2)
        run_due_actions(eng)
    with eng.db.session() as s:
        assert s.scalar(select(ScheduledAction)).status == "failed"
    assert any("failed 3x" in n for n in eng.notify.sent)


def test_not_now_followup_waits_for_approval_then_sends(eng):
    """'Not now' -> follow-up on the date they asked -> Claude drafts it -> waits for a human -> sends."""
    eng.s.auto_reply_enabled = False
    run_sourcing(eng)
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
    sent_before = len(eng.instantly.sent_replies)
    eng.clock[0] = run_at + timedelta(minutes=1)
    assert run_due_actions(eng) == ["awaiting_approval"]
    with eng.db.session() as s:
        a = s.get(ScheduledAction, aid)
        assert a.status == "awaiting_approval" and a.payload["body"]
    assert len(eng.instantly.sent_replies) == sent_before
    assert any("Re-engagement draft ready" in n for n in eng.notify.sent)

    # after a human approves, it goes out in the same thread and the lead is back in the campaign
    approve_action(eng, aid, None)
    eng.clock[0] += timedelta(hours=3)
    assert run_due_actions(eng) == ["sent"]
    assert eng.instantly.sent_replies[-1]["to"] == e
    assert lead(eng, e).status == LeadStatus.QUEUED


def test_reply_before_followup_date_cancels_it(eng):
    eng.s.auto_reply_enabled = False
    run_sourcing(eng)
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
