"""Slack reminders so nobody has to watch the dashboard: a heads-up before each scheduled email or follow-up,
a nudge when a draft has waited too long for approval, and one morning digest of the day ahead."""
from __future__ import annotations

import logging
from datetime import timedelta, timezone

from sqlalchemy import func, select

from ..db import InboundEvent, Lead, Message, ScheduledAction, SendClaim
from ..engine import Engine
from .sending import SEQ, cap_status, when_text

log = logging.getLogger("outbound.reminders")


def _what(a: ScheduledAction) -> str:
    if a.kind == SEQ:
        return f"Email {a.payload.get('step', 1)}"
    return "Follow-up" if a.kind == "reengage" else "Reply"


def run_reminders(eng: Engine) -> dict[str, int]:
    now = eng.now()
    soon = now + timedelta(minutes=eng.s.reminder_minutes)
    out = {"heads_up": 0, "approval_nudges": 0, "digest": 0}
    with eng.db.session() as s:
        rows = s.execute(select(ScheduledAction, Lead).join(Lead, Lead.id == ScheduledAction.lead_id).where(
            ScheduledAction.status.in_(["pending", "awaiting_approval"]),
            ScheduledAction.kind.in_([SEQ, "reengage", "send_reply"]))).all()
        notes: list[str] = []
        for a, l in rows:
            if a.payload.get("reminded"):
                continue
            who = l.full_name or l.email
            if a.status == "pending" and now < a.run_at <= soon and a.run_at - a.created_at > timedelta(minutes=eng.s.reminder_minutes):
                notes.append(f":alarm_clock: Reminder: {_what(a)} to {who} <{l.email}> goes out at "
                             f"{when_text(eng, a.run_at)}.")
                a.payload = {**a.payload, "reminded": True}
                out["heads_up"] += 1
            elif a.status == "awaiting_approval" and now - a.created_at > timedelta(hours=eng.s.approval_nag_hours):
                notes.append(f":hourglass_flowing_sand: Still waiting for your approval: {_what(a).lower()} for {who} "
                             f"(waiting since {when_text(eng, a.created_at)}). {eng.link(f'/approvals/{a.id}')}")
                a.payload = {**a.payload, "reminded": True}
                out["approval_nudges"] += 1
    for n in notes:
        eng.notify.send(n)
    out["digest"] = _digest(eng)
    return out


def _digest(eng: Engine) -> int:
    local_now = eng.now().replace(tzinfo=timezone.utc).astimezone(eng.s.tz)
    today = local_now.date().isoformat()
    if local_now.strftime("%H:%M") < eng.s.digest_time or eng.db.kv_get("last_digest") == today:
        return 0
    eng.db.kv_set("last_digest", today)
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    lo = day_start.astimezone(timezone.utc).replace(tzinfo=None)
    hi = (day_start + timedelta(days=1)).astimezone(timezone.utc).replace(tzinfo=None)
    with eng.db.session() as s:
        due = s.execute(select(ScheduledAction, Lead).join(Lead, Lead.id == ScheduledAction.lead_id).where(
            ScheduledAction.status == "pending", ScheduledAction.run_at >= lo, ScheduledAction.run_at < hi,
            ScheduledAction.kind.in_([SEQ, "reengage", "send_reply"])).order_by(ScheduledAction.run_at)).all()
        waiting = s.scalars(select(ScheduledAction.id).where(ScheduledAction.status == "awaiting_approval")).all()
        lines = [f"  • {when_text(eng, a.run_at)}: {_what(a)} to {l.full_name or l.email}" for a, l in due[:10]]
        # yesterday in numbers (schedule timezone)
        ylo = (day_start - timedelta(days=1)).astimezone(timezone.utc).replace(tzinfo=None)
        sent_y = s.scalar(select(func.count()).select_from(Message).where(
            Message.direction == "out", Message.step.is_not(None), Message.dry_run.is_(False),
            Message.at >= ylo, Message.at < lo)) or 0
        ev = dict(s.execute(select(InboundEvent.event_type, func.count()).where(
            InboundEvent.received_at >= ylo, InboundEvent.received_at < lo).group_by(InboundEvent.event_type)).all())
        review = s.scalar(select(func.count()).select_from(SendClaim).where(SendClaim.status == "needs_review")) or 0
    cs = cap_status(eng)
    msg = (f":sunrise: Good morning! Yesterday: {sent_y} sent, {ev.get('reply_received', 0)} replies, "
           f"{ev.get('email_bounced', 0)} bounces, {ev.get('lead_unsubscribed', 0)} unsubscribes.\n"
           f"Today: cap {cs['cap']} (tomorrow {cs['cap_tomorrow']}), {len(due)} email(s) scheduled, "
           f"{len(waiting)} draft(s) waiting for your approval.")
    if review:
        msg += f"\n:warning: {review} email(s) need a check (may or may not have gone out): {eng.link('/system')}"
    if lines:
        msg += "\n" + "\n".join(lines)
    if waiting:
        msg += f"\nApprovals: {eng.link('/approvals')}"
    eng.notify.send(msg)
    return 1
