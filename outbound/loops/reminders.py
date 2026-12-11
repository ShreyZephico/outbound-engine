"""Slack reminders so nobody has to watch the dashboard: a heads-up before each scheduled email or follow-up,
a nudge when a draft has waited too long for approval, and one morning digest of the day ahead."""
from __future__ import annotations

import logging
from datetime import timedelta, timezone

from sqlalchemy import select

from ..db import Lead, ScheduledAction
from ..engine import Engine
from .sending import SEQ, when_text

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
    msg = f":sunrise: Good morning! Today: {len(due)} email(s) scheduled, {len(waiting)} draft(s) waiting for your approval."
    if lines:
        msg += "\n" + "\n".join(lines)
    if waiting:
        msg += f"\nApprovals: {eng.link('/approvals')}"
    eng.notify.send(msg)
    return 1
