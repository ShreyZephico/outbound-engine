"""Never send the same email twice.

Before any real email goes to the mail API, a SendClaim row with a unique key is written and committed:
  seq:<lead id>:<step>             a cold-sequence email
  <kind>:<lead id>:<inbound id>    an automatic reply / re-engagement to one inbound message
  action:<action id>               anything else sent by a scheduled action

If the key already exists the email is not sent. The claim then moves to `sent` (with Zoho's message id),
`failed` (Zoho clearly refused: the same key may be claimed again for a retry) or `needs_review` (we can't tell
whether it went out: Zoho timed out, or the process died mid-send). needs_review is never retried by itself.
"""
from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from .db import ScheduledAction, SendClaim, utcnow

log = logging.getLogger("outbound.send_guard")


def claim(eng: Any, key: str, *, lead_id: int | None = None, action_id: int | None = None,
          step: int | None = None) -> bool:
    """True = this caller may send now. False = the email was already sent, is being sent, or needs review."""
    try:
        with eng.db.session() as s:
            s.add(SendClaim(key=key[:255], lead_id=lead_id, action_id=action_id, step=step,
                            mailbox=eng.s.zoho_from_email or None, status="sending", created_at=eng.now()))
        return True
    except IntegrityError:
        pass
    # an earlier attempt that Zoho clearly refused may be tried again; anything else may not
    with eng.db.session() as s:
        res = s.execute(update(SendClaim).where(SendClaim.key == key[:255], SendClaim.status == "failed")
                        .values(status="sending", action_id=action_id, error=None))
        return res.rowcount == 1


def _set(eng: Any, key: str, **values: Any) -> None:
    with eng.db.session() as s:
        s.execute(update(SendClaim).where(SendClaim.key == key[:255]).values(**values))


def mark_sent(eng: Any, key: str, provider_id: str | None) -> None:
    _set(eng, key, status="sent", provider_id=provider_id, sent_at=eng.now(), error=None)


def mark_failed(eng: Any, key: str, error: str) -> None:
    _set(eng, key, status="failed", error=error[:2000])


def mark_review(eng: Any, key: str, error: str) -> None:
    _set(eng, key, status="needs_review", error=error[:2000])


def claim_status(eng: Any, key: str) -> str | None:
    with eng.db.session() as s:
        return s.scalar(select(SendClaim.status).where(SendClaim.key == key[:255]))


def recover_interrupted(eng: Any) -> dict[str, int]:
    """Run once at scheduler start (while holding the single-instance lock).
    - claims still `sending`: the process died between 'about to send' and 'sent'. The email may be out, so it
      is NOT resent: claim + action become needs_review and one Slack alert lists them.
    - sequence/reply actions still `running` with no claim in `sending`: they died before reaching the mail API,
      so nothing went out and they go back to `pending`.
    - inbox events still `running`: marked needs_review (re-processing could classify one reply twice)."""
    from .db import InboundEvent
    out = {"needs_review": 0, "requeued": 0, "events": 0}
    with eng.db.session() as s:
        stuck = s.scalars(select(SendClaim).where(SendClaim.status == "sending")).all()
        stuck_actions = {c.action_id for c in stuck if c.action_id}
        for c in stuck:
            c.status, c.error = "needs_review", "engine stopped while this email was being sent; check the Sent folder"
        for a in s.scalars(select(ScheduledAction).where(ScheduledAction.status == "running")).all():
            if a.id in stuck_actions:
                a.status, a.last_error = "needs_review", "engine stopped mid-send; not resent automatically"
            else:
                a.status, a.attempts = "pending", max(0, a.attempts - 1)
                out["requeued"] += 1
        for a in s.scalars(select(ScheduledAction).where(ScheduledAction.id.in_(stuck_actions),
                                                         ScheduledAction.status != "needs_review")).all():
            a.status, a.last_error = "needs_review", "engine stopped mid-send; not resent automatically"
        for ev in s.scalars(select(InboundEvent).where(InboundEvent.status == "running")).all():
            ev.status, ev.error = "needs_review", "engine stopped while processing this event"
            out["events"] += 1
        out["needs_review"] = len(stuck)
        keys = [c.key for c in stuck]
    if out["needs_review"] or out["events"]:
        msg = (f"Engine restarted after stopping mid-work. {out['needs_review']} email(s) may or may not have gone out "
               f"and were NOT resent: check the Sent folder, then handle them on {eng.link('/system')}."
               + (f" Keys: {', '.join(keys[:10])}." if keys else "")
               + (f" {out['events']} inbox event(s) need a look too." if out["events"] else ""))
        log.error(msg)
        try:
            eng.notify.send(msg, urgent=True)
        except Exception as e:  # Slack down must not stop the engine from starting
            log.warning("could not send the restart alert: %s", e)
    return out


def needs_review(eng: Any, limit: int = 50) -> list[SendClaim]:
    with eng.db.session() as s:
        return list(s.scalars(select(SendClaim).where(SendClaim.status == "needs_review")
                              .order_by(SendClaim.id.desc()).limit(limit)).all())


def resolve(eng: Any, claim_id: int, *, was_sent: bool) -> None:
    """A person checked the Sent folder. was_sent=True: keep it as sent (the action is done, no resend).
    was_sent=False: release the claim so the scheduled action can send it again."""
    with eng.db.session() as s:
        c = s.get(SendClaim, claim_id)
        if c is None or c.status != "needs_review":
            return
        a = s.get(ScheduledAction, c.action_id) if c.action_id else None
        if was_sent:
            c.status, c.sent_at, c.error = "sent", c.sent_at or utcnow(), "confirmed sent by a person"
            if a and a.status == "needs_review":
                a.status, a.done_at = "done", eng.now()
        else:
            c.status, c.error = "failed", "confirmed NOT sent by a person; may be sent again"
            if a and a.status == "needs_review":
                a.status, a.run_at, a.attempts = "pending", eng.now(), 0
    eng.db.audit("send_review_resolved", None, claim=claim_id, was_sent=was_sent)
