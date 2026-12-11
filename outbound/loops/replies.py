"""Loop C: webhook ingestion -> Claude triage -> routing; plus the scheduled-action / approval queue."""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..clients.instantly import html_to_text, strip_quoted
from ..db import InboundEvent, Lead, LeadStatus, Reply, ScheduledAction, Suppression
from ..engine import Engine
from ..timing import add_business_days, lead_tz, parse_date, schedule_on_date, schedule_reply

log = logging.getLogger("outbound.replies")

POSITIVE = {"INFO_REQUEST", "HIGH_INTENT", "REFERRAL"}
INTEREST = {"HARD_NO": -1, "OUT_OF_OFFICE": 0, "HIGH_INTENT": 1, "REFERRAL": -2}


# ------------------------------------------------------------------ ingestion
def ingest_webhook(eng: Engine, payload: dict) -> tuple[int | None, bool]:
    """Persist first, process second. Returns (event_id, is_new). Duplicate deliveries are ignored."""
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
        if et in ("reply_received", "email_replied", "reply"):
            result = handle_reply(eng, parse_reply_payload(payload))
        elif et in ("email_bounced", "bounce", "lead_bounced"):
            result = _mark_bad_address(eng, payload, LeadStatus.BOUNCED, "bounced")
        elif et in ("lead_unsubscribed", "unsubscribed", "lead_unsubscribe"):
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
            eng.notify.send(f"Webhook event {event_id} failed 5 times: {err}", urgent=True)
    return status


def parse_reply_payload(p: dict) -> dict[str, Any]:
    lead = p.get("lead") if isinstance(p.get("lead"), dict) else {}
    text = p.get("reply_text") or p.get("text_body") or p.get("body") or ""
    if not text and p.get("reply_html"):
        text = html_to_text(p["reply_html"])
    if not text:
        text = p.get("reply_text_snippet") or ""
    if isinstance(text, dict):
        text = text.get("text") or html_to_text(text.get("html") or "")
    return {
        "lead_email": (p.get("lead_email") or p.get("email") or lead.get("email") or "").lower(),
        "text": strip_quoted(str(text)),
        "subject": p.get("reply_subject") or p.get("subject") or "",
        "email_id": p.get("email_id") or p.get("reply_email_id") or p.get("id"),
        "eaccount": p.get("email_account") or p.get("eaccount"),
        "campaign_id": p.get("campaign_id") or p.get("campaign"),
        "unibox_url": p.get("unibox_url"),
    }


def _mark_bad_address(eng: Engine, p: dict, status: str, reason: str) -> str:
    email = (p.get("lead_email") or p.get("email") or "").lower()
    if not email:
        return "ignored"
    with eng.db.session() as s:
        lead = s.scalar(select(Lead).where(Lead.email == email))
        if lead:
            lead.status = status
        if not s.scalar(select(Suppression).where(Suppression.value == email)):
            s.add(Suppression(value=email, kind="email", reason=reason))
    eng.db.audit(reason, lead.id if lead else None, email=email)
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
        lead.sender_account = r["eaccount"] or lead.sender_account
        cancelled = _cancel_open_actions(s, lead.id, "superseded by a newer reply")
        locked = lead.auto_reply_locked or lead.status in (LeadStatus.HANDED_OFF, LeadStatus.DO_NOT_CONTACT)
        lead_ctx, email, name = _lead_ctx(lead), lead.email, lead.full_name or lead.email
        campaign = lead.campaign_id or r["campaign_id"]
    if cancelled:
        eng.db.audit("actions_cancelled", lead_id, count=cancelled)
    if locked:
        eng.notify.send(f"New message from {name} <{email}> in a human-owned thread:\n> {r['text'][:500]}"
                        + (f"\n{r['unibox_url']}" if r.get("unibox_url") else ""))
        return "locked"

    try:
        thread = [m for m in eng.instantly.list_emails(email, campaign) if m.get("id") != r["email_id"]]
    except Exception as e:
        log.warning("thread hydration failed (%s); classifying without history", e)
        thread = []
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
    if intent in INTEREST:
        eng.instantly.update_interest(email, INTEREST[intent], campaign)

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
    try:
        eng.instantly.block(c["email"])  # protective: allowed even in DRY_RUN
    except Exception as e:
        log.error("blocklist call failed for %s: %s", c["email"], e)
        eng.notify.send(f"Could not add {c['email']} to Instantly block list — do it manually. ({e})", urgent=True)
    with eng.db.session() as s:
        if not s.scalar(select(Suppression).where(Suppression.value == c["email"])):
            s.add(Suppression(value=c["email"], kind="email", reason="hard no"))
    _set_status(eng, c["lead_id"], LeadStatus.DO_NOT_CONTACT, lock=True)
    return "HARD_NO"


def _schedule_reengage(eng: Engine, c: dict, on: date, reason: str) -> int:
    with eng.db.session() as s:
        lead = s.get(Lead, c["lead_id"])
        tz = lead_tz(lead.timezone, eng.s.default_timezone)
        a = ScheduledAction(kind="reengage", lead_id=lead.id, run_at=schedule_on_date(on, tz, eng.s.business_hours, eng.rng),
                            status="pending", payload={
                                "reason": reason, "reply_to_uuid": c["reply"]["email_id"],
                                "eaccount": c["reply"]["eaccount"] or lead.sender_account,
                                "subject": _re(c["reply"]["subject"] or (lead.copy or {}).get("subject_line"))})
        s.add(a)
        s.flush()
        return a.id


def _route_ooo(eng: Engine, c: dict) -> str:
    back = parse_date(c["cls"].return_date) or (eng.now().date() + timedelta(days=7))
    resume = add_business_days(max(back, eng.now().date()), 1)
    _schedule_reengage(eng, c, resume, f"out of office until {back.isoformat()}")
    _set_status(eng, c["lead_id"], LeadStatus.OOO)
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
        a = ScheduledAction(kind="send_reply", lead_id=lead.id, run_at=eng.now(), status="awaiting_approval",
                            payload={"body": body, "note": kind_note, "flags": flags or [],
                                     "reply_to_uuid": c["reply"]["email_id"],
                                     "eaccount": c["reply"]["eaccount"] or lead.sender_account,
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
            s.add(ScheduledAction(kind="send_reply", lead_id=lead.id, run_at=run_at, status="pending",
                                  payload={"body": draft.reply_body, "note": "auto info reply",
                                           "kb_facts": draft.kb_facts_used, "reply_to_uuid": r["email_id"],
                                           "eaccount": r["eaccount"] or lead.sender_account,
                                           "subject": _re(r["subject"])}))
            lead.status = LeadStatus.INFO_REPLY_PENDING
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
        + (f"\nUnibox: {r['unibox_url']}" if r.get("unibox_url") else ""), urgent=True)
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
        if a.status != "pending":  # claimed elsewhere
            return "skipped"
        a.status, a.attempts = "running", a.attempts + 1
        lead = s.get(Lead, a.lead_id)
        payload, kind = dict(a.payload), a.kind
        human = payload.get("human_approved", False)
        blocked = lead.status == LeadStatus.DO_NOT_CONTACT or (lead.auto_reply_locked and not human)
        lead_ctx, email, campaign = _lead_ctx(lead), lead.email, lead.campaign_id
    if blocked:
        _finish(eng, aid, "cancelled", "lead is do-not-contact or human-owned")
        return "cancelled"
    try:
        if kind == "reengage" and not payload.get("body"):
            thread = eng.instantly.list_emails(email, campaign)
            payload["body"] = eng.brain.reengage(lead_ctx, thread, payload["reason"]).reply_body
            if not payload.get("eaccount"):
                payload["eaccount"] = next((m.get("eaccount") for m in reversed(thread) if m.get("eaccount")), None)
            if not eng.s.auto_reply_enabled and not human:
                with eng.db.session() as s:
                    a = s.get(ScheduledAction, aid)
                    a.payload, a.status = payload, "awaiting_approval"
                eng.notify.send(f"Re-engagement draft ready for {email} ({payload['reason']}): "
                                f"{eng.link(f'/approvals/{aid}')}")
                return "awaiting_approval"
        if not payload.get("eaccount") or not payload.get("reply_to_uuid"):
            raise RuntimeError("missing eaccount or reply_to_uuid — cannot thread the reply")
        if eng.s.dry_run:
            log.info("[DRY RUN] would reply to %s: %s", email, payload["body"][:200])
            payload["dry_run"] = True
        else:
            eng.instantly.reply(reply_to_uuid=payload["reply_to_uuid"], eaccount=payload["eaccount"],
                                subject=payload["subject"], text=payload["body"],
                                body_format=eng.s.instantly_body_format)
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
