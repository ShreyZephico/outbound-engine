"""Loop C: inbox events -> Claude triage -> routing; plus the scheduled-action / approval queue."""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .. import send_guard
from ..clients.http import SendUncertain
from ..db import InboundEvent, Lead, LeadStatus, Message, Reply, ScheduledAction, Suppression
from ..engine import Engine
from ..textutil import parse_cc, strip_quoted
from ..timing import add_business_days, lead_tz, parse_date, schedule_on_date, schedule_reply
from .sending import SEQ, compose, is_allowed_test, record_message, run_sequence_action, thread_for, when_text

log = logging.getLogger("outbound.replies")

POSITIVE = {"INFO_REQUEST", "HIGH_INTENT", "REFERRAL"}


# ------------------------------------------------------------------ ingestion
def ingest_event(eng: Engine, payload: dict) -> tuple[int | None, bool]:
    """Persist first, process second. Returns (event_id, is_new). Seeing the same email twice is a no-op."""
    et = str(payload.get("event_type") or payload.get("event") or "unknown")
    key = payload.get("email_id") or payload.get("id") or hashlib.sha1(
        json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
    try:
        with eng.db.session() as s:
            ev = InboundEvent(event_type=et, dedupe_key=f"{et}:{key}"[:255], payload=payload)
            s.add(ev)
            s.flush()
            return ev.id, True
    except IntegrityError:
        return None, False


def process_pending_events(eng: Engine, limit: int = 50) -> int:
    with eng.db.session() as s:
        ids = s.scalars(select(InboundEvent.id).where(
            (InboundEvent.status == "pending") | ((InboundEvent.status == "failed") & (InboundEvent.attempts < 5))
        ).order_by(InboundEvent.id).limit(limit)).all()
    for i in ids:
        process_event(eng, i)
    return len(ids)


def process_event(eng: Engine, event_id: int) -> str:
    with eng.db.session() as s:
        ev = s.get(InboundEvent, event_id)
        if ev.status in ("done", "ignored", "running"):
            return ev.status
        ev.status, ev.attempts = "running", ev.attempts + 1
        et, payload = ev.event_type, dict(ev.payload)
    try:
        if et == "reply_received":
            result = handle_reply(eng, parse_reply_payload(payload))
        elif et == "email_bounced":
            result = _mark_bad_address(eng, payload, LeadStatus.BOUNCED, "bounced")
        elif et == "lead_unsubscribed":
            result = _mark_bad_address(eng, payload, LeadStatus.DO_NOT_CONTACT, "unsubscribed")
        else:
            result = "ignored"
        status, err = ("ignored" if result == "ignored" else "done"), None
    except Exception as e:  # keep the event for retry by the scheduler tick
        log.exception("event %s failed: %s", event_id, e)
        status, err = "failed", str(e)[:2000]
    with eng.db.session() as s:
        ev = s.get(InboundEvent, event_id)
        ev.status, ev.error, ev.processed_at = status, err, eng.now()
        if status == "failed" and ev.attempts >= 5:
            eng.notify.send(f"Inbox event {event_id} failed 5 times: {err}", urgent=True)
    return status


def parse_reply_payload(p: dict) -> dict[str, Any]:
    return {
        "lead_email": (p.get("lead_email") or "").lower(),
        "text": strip_quoted(str(p.get("text") or "")),
        "subject": p.get("subject") or "",
        "email_id": p.get("email_id"),
    }


def _mark_bad_address(eng: Engine, p: dict, status: str, reason: str) -> str:
    email = (p.get("lead_email") or "").lower()
    if not email:
        return "ignored"
    with eng.db.session() as s:
        lead = s.scalar(select(Lead).where(Lead.email == email))
        if lead:
            lead.status = status
            _cancel_open_actions(s, lead.id, reason)
        if not s.scalar(select(Suppression).where(Suppression.value == email)):
            s.add(Suppression(value=email, kind="email", reason=reason))
    eng.db.audit(reason, lead.id if lead else None, email=email)
    eng.notify.send(f"{email} {reason}: removed from the sequence and suppressed.")
    return "done"


# ------------------------------------------------------------------ routing
def _lead_ctx(lead: Lead) -> dict:
    return {"first_name": lead.first_name, "last_name": lead.last_name, "title": lead.title,
            "company": lead.company.name if lead.company else None, "status": lead.status,
            "angle": lead.angle, "original_subject": (lead.copy or {}).get("subject_line")}


def _cancel_open_actions(session, lead_id: int, why: str) -> int:
    rows = session.scalars(select(ScheduledAction).where(
        ScheduledAction.lead_id == lead_id,
        ScheduledAction.status.in_(["pending", "awaiting_approval"]))).all()
    for a in rows:
        a.status, a.last_error = "cancelled", why
    return len(rows)


def _re(subject: str | None) -> str:
    s = (subject or "").strip()
    return s if s.lower().startswith("re:") else f"Re: {s}" if s else "Re:"


def handle_reply(eng: Engine, r: dict[str, Any]) -> str:
    if not r["lead_email"] or not r["text"]:
        return "ignored"
    with eng.db.session() as s:
        lead = s.scalar(select(Lead).where(Lead.email == r["lead_email"]))
        if lead is None:
            eng.notify.send(f"Reply from unknown address {r['lead_email']} (not in DB). Subject: {r['subject']}\n"
                            f"> {r['text'][:400]}")
            s.add(Reply(lead_id=None, email_id=r["email_id"], subject=r["subject"], text=r["text"]))
            return "unknown_lead"
        if r["email_id"] and s.scalar(select(Reply).where(Reply.email_id == r["email_id"])):
            return "duplicate"
        reply = Reply(lead_id=lead.id, email_id=r["email_id"], subject=r["subject"], text=r["text"])
        s.add(reply)
        s.flush()
        reply_id, lead_id = reply.id, lead.id
        lead.first_reply_at = lead.first_reply_at or eng.now()
        cancelled = _cancel_open_actions(s, lead.id, "superseded by a newer reply")
        locked = lead.auto_reply_locked or lead.status in (LeadStatus.HANDED_OFF, LeadStatus.DO_NOT_CONTACT)
        lead_ctx, email, name = _lead_ctx(lead), lead.email, lead.full_name or lead.email
    record_message(eng, lead_id, "in", r["subject"], r["text"], r["email_id"])
    if cancelled:
        eng.db.audit("actions_cancelled", lead_id, count=cancelled)
    if locked:
        eng.db.audit("reply_received", lead_id, note="human-owned thread")
        eng.notify.send(f"New message from {name} <{email}> in a human-owned thread:\n> {r['text'][:500]}")
        return "locked"

    thread = thread_for(eng, lead_id, exclude_provider_id=r["email_id"])
    cls = eng.brain.classify(lead_ctx, thread, r["text"])
    intent = cls.intent
    if intent != "HARD_NO" and cls.confidence < eng.s.classify_min_confidence:
        intent = "OTHER"  # unsure -> a human decides
    with eng.db.session() as s:
        rep = s.get(Reply, reply_id)
        rep.intent, rep.confidence, rep.classification = intent, cls.confidence, cls.model_dump()
        lead = s.get(Lead, lead_id)
        if intent in POSITIVE:
            lead.positive_reply = True
    eng.db.audit("reply_classified", lead_id, intent=intent, model_intent=cls.intent, confidence=cls.confidence)

    ctx = {"lead_id": lead_id, "email": email, "name": name, "reply": r, "cls": cls, "thread": thread,
           "lead_ctx": lead_ctx}
    return {
        "HARD_NO": _route_hard_no, "OUT_OF_OFFICE": _route_ooo, "NOT_NOW": _route_not_now,
        "REFERRAL": _route_referral, "INFO_REQUEST": _route_info, "HIGH_INTENT": _route_high_intent,
    }.get(intent, _route_other)(eng, ctx)


def _set_status(eng: Engine, lead_id: int, status: str, lock: bool | None = None) -> None:
    with eng.db.session() as s:
        lead = s.get(Lead, lead_id)
        lead.status = status
        if lock is not None:
            lead.auto_reply_locked = lock


def _route_hard_no(eng: Engine, c: dict) -> str:
    with eng.db.session() as s:
        if not s.scalar(select(Suppression).where(Suppression.value == c["email"])):
            s.add(Suppression(value=c["email"], kind="email", reason="hard no"))
    _set_status(eng, c["lead_id"], LeadStatus.DO_NOT_CONTACT, lock=True)
    eng.notify.send(f"{c['name']} opted out. The sequence is stopped and they will never be emailed again.\n"
                    f"> {c['reply']['text'][:300]}")
    return "HARD_NO"


def _schedule_reengage(eng: Engine, c: dict, on: date, reason: str) -> int:
    with eng.db.session() as s:
        lead = s.get(Lead, c["lead_id"])
        tz = lead_tz(lead.timezone, eng.s.default_timezone)
        a = ScheduledAction(created_at=eng.now(), kind="reengage", lead_id=lead.id, run_at=schedule_on_date(on, tz, eng.s.business_hours, eng.rng),
                            status="pending", payload={
                                "reason": reason, "reply_to": c["reply"]["email_id"],
                                "subject": _re(c["reply"]["subject"] or (lead.copy or {}).get("subject_line"))})
        s.add(a)
        s.flush()
        return a.id


def _route_ooo(eng: Engine, c: dict) -> str:
    back = parse_date(c["cls"].return_date) or (eng.now().date() + timedelta(days=7))
    resume = add_business_days(max(back, eng.now().date()), 1)
    _schedule_reengage(eng, c, resume, f"out of office until {back.isoformat()}")
    _set_status(eng, c["lead_id"], LeadStatus.OOO)
    eng.notify.send(f"{c['name']} is out of office until {back.isoformat()}; the sequence is paused and a follow-up "
                    f"is scheduled for {resume.isoformat()}.")
    return "OUT_OF_OFFICE"


def _route_not_now(eng: Engine, c: dict) -> str:
    when = parse_date(c["cls"].reengage_date) or (eng.now().date() + timedelta(days=90))
    when = max(when, eng.now().date() + timedelta(days=14))
    _schedule_reengage(eng, c, when, f"asked us to come back later: {c['cls'].summary}")
    _set_status(eng, c["lead_id"], LeadStatus.NOT_NOW)
    eng.notify.send(f"{c['name']} said not now; auto re-engage scheduled for {when.isoformat()}.\n> {c['reply']['text'][:300]}")
    return "NOT_NOW"


def _create_approval(eng: Engine, c: dict, body: str, *, kind_note: str, flags: list[str] | None = None) -> int:
    with eng.db.session() as s:
        lead = s.get(Lead, c["lead_id"])
        a = ScheduledAction(created_at=eng.now(), kind="send_reply", lead_id=lead.id, run_at=eng.now(), status="awaiting_approval",
                            payload={"body": body, "note": kind_note, "flags": flags or [],
                                     "reply_to": c["reply"]["email_id"],
                                     "subject": _re(c["reply"]["subject"])})
        s.add(a)
        s.flush()
        return a.id


def _route_referral(eng: Engine, c: dict) -> str:
    cls = c["cls"]
    ref = ", ".join(x for x in [cls.referral_name, cls.referral_title, cls.referral_email] if x) or "(no details)"
    aid = _create_approval(eng, c, cls.suggested_reply, kind_note="referral thank-you")
    _set_status(eng, c["lead_id"], LeadStatus.REFERRAL, lock=True)
    eng.notify.send(f"Referral from {c['name']} -> {ref}. Reach out personally (not auto-added, for consent).\n"
                    f"> {c['reply']['text'][:300]}\nThank-you draft: {eng.link(f'/approvals/{aid}')}")
    return "REFERRAL"


def _route_info(eng: Engine, c: dict) -> str:
    cls, r = c["cls"], c["reply"]
    kb_text = eng.kb.context_for(r["text"] + "\n" + "\n".join(cls.questions))
    draft = eng.brain.draft_reply(c["lead_ctx"], c["thread"], r["text"], kb_text)
    if not draft.can_answer_from_kb or draft.risk_flags:
        aid = _create_approval(eng, c, draft.reply_body, kind_note="info request — needs review",
                               flags=draft.risk_flags or ["KB could not fully answer"])
        _set_status(eng, c["lead_id"], LeadStatus.INFO_REPLY_PENDING)
        eng.notify.send(f"{c['name']} asked something the KB can't safely answer "
                        f"({', '.join(draft.risk_flags) or 'missing info'}).\n> {r['text'][:400]}\n"
                        f"Review draft: {eng.link(f'/approvals/{aid}')}")
        return "INFO_REQUEST:review"
    if eng.s.auto_reply_enabled:
        with eng.db.session() as s:
            lead = s.get(Lead, c["lead_id"])
            tz = lead_tz(lead.timezone, eng.s.default_timezone)
            run_at = schedule_reply(eng.now(), tz, eng.s.reply_delay_minutes, eng.s.business_hours, eng.rng)
            s.add(ScheduledAction(created_at=eng.now(), kind="send_reply", lead_id=lead.id, run_at=run_at, status="pending",
                                  payload={"body": draft.reply_body, "note": "auto info reply",
                                           "kb_facts": draft.kb_facts_used, "reply_to": r["email_id"],
                                           "subject": _re(r["subject"])}))
            lead.status = LeadStatus.INFO_REPLY_PENDING
        eng.notify.send(f"{c['name']} asked: {'; '.join(cls.questions) or r['text'][:200]}\n"
                        f"An answer from the knowledge base is scheduled for {when_text(eng, run_at)}.")
        return "INFO_REQUEST:scheduled"
    aid = _create_approval(eng, c, draft.reply_body, kind_note="info request")
    _set_status(eng, c["lead_id"], LeadStatus.INFO_REPLY_PENDING)
    eng.notify.send(f"{c['name']} asked: {'; '.join(cls.questions) or r['text'][:200]}\n"
                    f"Draft ready (from KB): {eng.link(f'/approvals/{aid}')}")
    return "INFO_REQUEST:approval"


def _route_high_intent(eng: Engine, c: dict) -> str:
    cls, r = c["cls"], c["reply"]
    aid = _create_approval(eng, c, cls.suggested_reply, kind_note="HIGH INTENT — human owns this thread")
    _set_status(eng, c["lead_id"], LeadStatus.HANDED_OFF, lock=True)
    eng.notify.send(
        f"HOT LEAD: {c['name']} <{c['email']}> — {cls.summary}\n> {r['text'][:600]}\n"
        f"Suggested reply (edit + send): {eng.link(f'/approvals/{aid}')}"
        , urgent=True)
    return "HIGH_INTENT"


def _route_other(eng: Engine, c: dict) -> str:
    cls, r = c["cls"], c["reply"]
    aid = _create_approval(eng, c, cls.suggested_reply, kind_note=f"unclear (model said {cls.intent} @ {cls.confidence:.2f})")
    _set_status(eng, c["lead_id"], LeadStatus.REPLIED)
    eng.notify.send(f"Needs a human: reply from {c['name']} — {cls.summary}\n> {r['text'][:400]}\n"
                    f"Draft: {eng.link(f'/approvals/{aid}')}")
    return "OTHER"


# ------------------------------------------------------------------ action queue
def approve_action(eng: Engine, action_id: int, body: str | None = None) -> ScheduledAction:
    with eng.db.session() as s:
        a = s.get(ScheduledAction, action_id)
        if a is None or a.status != "awaiting_approval":
            raise ValueError(f"action {action_id} is not awaiting approval")
        payload = dict(a.payload)
        if body is not None and body.strip():
            payload["body"] = body.strip()
        if not payload.get("body"):
            raise ValueError("cannot approve an empty reply")
        payload["human_approved"] = True
        a.payload, a.status, a.run_at = payload, "pending", eng.now()
    eng.db.audit("approved", a.lead_id, action=action_id)
    return a


def reject_action(eng: Engine, action_id: int) -> None:
    with eng.db.session() as s:
        a = s.get(ScheduledAction, action_id)
        if a and a.status in ("awaiting_approval", "pending"):
            a.status = "rejected"
            eng.db.audit("rejected", a.lead_id, action=action_id)


def run_due_actions(eng: Engine, limit: int = 20) -> list[str]:
    results = []
    with eng.db.session() as s:
        ids = s.scalars(select(ScheduledAction.id).where(
            ScheduledAction.status == "pending", ScheduledAction.run_at <= eng.now()
        ).order_by(ScheduledAction.run_at).limit(limit)).all()
    for aid in ids:
        results.append(_run_action(eng, aid))
    return results


def _run_action(eng: Engine, aid: int) -> str:
    with eng.db.session() as s:
        a = s.get(ScheduledAction, aid)
        is_seq = a.kind == SEQ
        if not is_seq and a.status != "pending":  # claimed elsewhere
            return "skipped"
    if is_seq:
        return run_sequence_action(eng, aid)
    with eng.db.session() as s:
        a = s.get(ScheduledAction, aid)
        a.status, a.attempts = "running", a.attempts + 1
        lead = s.get(Lead, a.lead_id)
        payload, kind = dict(a.payload), a.kind
        human = payload.get("human_approved", False)
        blocked = lead.status == LeadStatus.DO_NOT_CONTACT or (lead.auto_reply_locked and not human)
        lead_ctx, email, lead_id = _lead_ctx(lead), lead.email, lead.id
    if blocked:
        _finish(eng, aid, "cancelled", "lead is do-not-contact or human-owned")
        return "cancelled"
    try:
        if kind == "reengage" and not payload.get("body"):
            thread = thread_for(eng, lead_id)
            payload["body"] = eng.brain.reengage(lead_ctx, thread, payload["reason"]).reply_body
            if not eng.s.auto_reply_enabled and not human:
                with eng.db.session() as s:
                    a = s.get(ScheduledAction, aid)
                    a.payload, a.status = payload, "awaiting_approval"
                eng.notify.send(f"Re-engagement draft ready for {email} ({payload['reason']}): "
                                f"{eng.link(f'/approvals/{aid}')}")
                return "awaiting_approval"
        text = compose(eng, payload["body"], email)
        pid = None
        if eng.s.dry_run:
            log.info("[DRY RUN] would reply to %s: %s", email, payload["body"][:200])
            payload["dry_run"] = True
        else:
            # one automatic reply / re-engagement per inbound message, ever
            key = (f"{kind}:{lead_id}:{payload['reply_to']}" if payload.get("reply_to") else f"action:{aid}")
            if not send_guard.claim(eng, key, lead_id=lead_id, action_id=aid):
                state = send_guard.claim_status(eng, key)
                with eng.db.session() as s:
                    a = s.get(ScheduledAction, aid)
                    a.payload = payload
                _finish(eng, aid, "cancelled", f"send guard: this reply is already {state}; not sent again")
                return "duplicate"
            try:
                pid = eng.mail.reply(reply_to=payload.get("reply_to"), to=email, subject=payload["subject"],
                                     text=text)["message_id"]
            except SendUncertain as e:
                send_guard.mark_review(eng, key, str(e))
                with eng.db.session() as s:
                    a = s.get(ScheduledAction, aid)
                    a.payload = payload
                _finish(eng, aid, "needs_review", f"unclear whether it was sent: {e}")
                eng.notify.send(f"Reply to {email} may or may not have gone out ({e}). Not resent automatically: "
                                f"check the Sent folder, then mark it on {eng.link('/system')}.", urgent=True)
                return "needs_review"
            except Exception as e:
                send_guard.mark_failed(eng, key, str(e))
                raise
            send_guard.mark_sent(eng, key, pid)
        record_message(eng, lead_id, "out", payload["subject"], text, pid, dry_run=eng.s.dry_run)
        with eng.db.session() as s:
            a = s.get(ScheduledAction, aid)
            a.payload = payload
            lead = s.get(Lead, a.lead_id)
            if kind == "send_reply" and lead.status == LeadStatus.INFO_REPLY_PENDING:
                lead.status = LeadStatus.INFO_REPLIED
            elif kind == "reengage":
                lead.status = LeadStatus.QUEUED
        _finish(eng, aid, "done")
        eng.db.audit("reply_sent", None, action=aid, email=email, dry_run=eng.s.dry_run)
        return "sent"
    except Exception as e:
        log.exception("action %s failed: %s", aid, e)
        with eng.db.session() as s:
            a = s.get(ScheduledAction, aid)
            a.payload = payload
            if a.attempts < 3:
                a.status, a.run_at, a.last_error = "pending", eng.now() + timedelta(minutes=10), str(e)[:1000]
                return "retry"
        _finish(eng, aid, "failed", str(e))
        eng.notify.send(f"Sending to {email} failed 3x: {e}. Action {aid}.", urgent=True)
        return "failed"


def _finish(eng: Engine, aid: int, status: str, err: str | None = None) -> None:
    with eng.db.session() as s:
        a = s.get(ScheduledAction, aid)
        a.status, a.done_at = status, eng.now()
        if err:
            a.last_error = err[:1000]


# ------------------------------------------------------------------ manual email (a person writes, no Claude)
def send_manual_email(eng: Engine, lead_id: int, subject: str, body: str, cc: str = "") -> dict[str, Any]:
    """A human writes an email to one lead (for example to share a meeting link) and it goes out in the same
    thread. The person now owns the conversation: the sequence stops and Claude stops auto-handling replies."""
    body = body.strip()
    if not body:
        raise ValueError("Write something first: the email is empty.")
    with eng.db.session() as s:
        lead = s.get(Lead, lead_id)
        if lead is None:
            raise ValueError("lead not found")
        cc_list = parse_cc(cc, exclude=(lead.email,))
        email, name, status = lead.email, lead.full_name or lead.email, lead.status
        if status in (LeadStatus.DO_NOT_CONTACT, LeadStatus.BOUNCED):
            raise ValueError(f"{name} opted out or the address bounced: this lead cannot be emailed.")
        if not is_allowed_test(eng, email) and s.scalar(select(Suppression.id).where(
                Suppression.value.in_([email, email.split("@", 1)[1]])).limit(1)):
            raise ValueError(f"{email} is on the suppression list.")
        reply_to = s.scalar(select(Message.provider_id).where(
            Message.lead_id == lead_id, Message.direction == "in", Message.provider_id.is_not(None))
            .order_by(Message.id.desc()).limit(1))
        subject = subject.strip() or _re((lead.copy or {}).get("subject_line"))
    text = compose(eng, body, email)
    pid = None
    if not eng.s.dry_run:
        # same text to the same lead twice (double click, browser resubmit) is refused
        key = "manual:%d:%s" % (lead_id, hashlib.sha1(f"{subject}\n{body}".encode()).hexdigest()[:16])
        if not send_guard.claim(eng, key, lead_id=lead_id):
            raise ValueError("This exact email was already sent to this lead (or is being sent). Not sent again.")
        try:
            pid = eng.mail.reply(reply_to=reply_to, to=email, subject=subject, text=text,
                                 cc=", ".join(cc_list) or None)["message_id"]
        except SendUncertain as e:
            send_guard.mark_review(eng, key, str(e))
            raise ValueError(f"Zoho did not answer clearly ({e}). The email may have gone out: check the Sent "
                             f"folder before trying again.") from e
        except Exception as e:
            send_guard.mark_failed(eng, key, str(e))
            raise
        send_guard.mark_sent(eng, key, pid)
    record_message(eng, lead_id, "out", subject, text, pid, dry_run=eng.s.dry_run, cc=", ".join(cc_list) or None)
    with eng.db.session() as s:
        lead = s.get(Lead, lead_id)
        cancelled = _cancel_open_actions(s, lead_id, "you took over this conversation")
        lead.auto_reply_locked = True
        lead.status = LeadStatus.HANDED_OFF
    eng.db.audit("manual_email_sent", lead_id, subject=subject, dry_run=eng.s.dry_run, cancelled=cancelled,
                 cc=", ".join(cc_list))
    eng.notify.send(f"{'[TEST MODE, nothing is really sent] ' if eng.s.dry_run else ''}:email: Manual email "
                    f"{'planned' if eng.s.dry_run else 'sent'} to {name} <{email}>{' (CC ' + ', '.join(cc_list) + ')' if cc_list else ''} (subject: {subject}). "
                    f"You own this thread now; their replies will show up in the app.\n> {body[:300]}")
    return {"subject": subject, "dry_run": eng.s.dry_run, "cancelled": cancelled}
