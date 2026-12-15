"""Sends the 3-email cold sequence through the mail provider (Zoho). Zoho has no campaigns, so this module
owns what a campaign tool used to do: schedule each email inside the prospect's business hours, space the
follow-ups, respect a daily cap with warm-up, and stop as soon as the prospect replies."""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from datetime import date, timedelta, timezone

from sqlalchemy import func, select

from ..db import Lead, LeadStatus, Message, ScheduledAction, Suppression
from ..engine import Engine
from ..textutil import base_email
from ..timing import add_business_days, lead_tz, schedule_on_date, schedule_reply

log = logging.getLogger("outbound.sending")

SEQ = "seq_email"
_RESERVED_TLDS = {"example", "test", "invalid", "localhost"}  # demo data from mock mode; can only bounce
STEPS = 3


# ------------------------------------------------------------------ helpers
def _is_public(url: str) -> bool:
    return not any(h in url for h in ("localhost", "127.0.0.1", "0.0.0.0"))


def unsub_token(eng: Engine, email: str) -> str:
    key = hashlib.sha256(f"unsub|{eng.s.admin_password}|{eng.s.zoho_client_secret}".encode()).digest()
    sig = hmac.new(key, email.lower().encode(), hashlib.sha256).hexdigest()[:24]
    return base64.urlsafe_b64encode(email.lower().encode()).decode().rstrip("=") + "." + sig


def unsub_email_from_token(eng: Engine, token: str) -> str | None:
    try:
        raw, sig = token.rsplit(".", 1)
        email = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
    except Exception:
        return None
    return email if hmac.compare_digest(unsub_token(eng, email).rsplit(".", 1)[1], sig) else None


def when_text(eng: Engine, dt) -> str:
    """Plain-text 'Fri 11 Dec, 12:40 PM IST' for Slack and messages (naive UTC in, schedule timezone out)."""
    from ..ui import tz_label
    local = dt.replace(tzinfo=timezone.utc).astimezone(eng.s.tz)
    return f"{local:%a} {local.day} {local:%b}, {local.strftime('%I:%M %p').lstrip('0')} {tz_label(eng.s.schedule_timezone)}"


def signature(eng: Engine) -> str:
    o = eng.s.offer
    role = ", ".join(x for x in [o.get("sender_role"), o.get("company_name")] if x)
    return "\n".join(x for x in [eng.s.sender_name, role, o.get("website")] if x)


def footer(eng: Engine, email: str) -> str:
    if _is_public(eng.s.public_base_url):
        return f"If you'd rather not hear from me, just reply \"unsubscribe\" or click {eng.link('/u/' + unsub_token(eng, email))}"
    return 'If you\'d rather not hear from me, just reply "unsubscribe".'


def compose(eng: Engine, body: str, email: str, own_signature: bool = False) -> str:
    """Body + our signature + opt-out line. A hand-written email that already ends with its own signature
    (own_signature) gets only the opt-out line, so the signature is not doubled."""
    sig = "" if own_signature else f"{signature(eng)}\n\n"
    return f"{body.strip()}\n\n{sig}{footer(eng, email)}".replace("\n\n\n", "\n\n")


def is_allowed_test(eng: Engine, email: str) -> bool:
    """Exact addresses listed in ALLOW_TEST_EMAILS may be emailed even on a suppressed domain (plus-variants too)."""
    return base_email(email) in {base_email(x) for x in eng.s.allow_test_emails.split(",") if x.strip()}


def day_start_utc(eng: Engine):
    """Start of today in the schedule timezone, as naive UTC (the engine's clock convention)."""
    local = eng.now().replace(tzinfo=timezone.utc).astimezone(eng.s.tz)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).replace(tzinfo=None)


def sent_today(eng: Engine) -> int:
    with eng.db.session() as s:
        return s.scalar(select(func.count()).select_from(Message).where(
            Message.direction == "out", Message.step.is_not(None), Message.dry_run.is_(False),
            Message.at >= day_start_utc(eng))) or 0


def daily_cap(eng: Engine) -> int:
    """Warm-up: start small and add a few more each day until the daily limit."""
    first = eng.db.kv_get("first_send_date")
    if not first:
        return eng.s.send_start_limit
    days = max(0, (eng.now().date() - date.fromisoformat(first)).days)
    return min(eng.s.daily_send_limit, eng.s.send_start_limit + eng.s.send_ramp_per_day * days)


def thread_for(eng: Engine, lead_id: int, exclude_provider_id: str | None = None, limit: int = 25) -> list[dict]:
    """The conversation with one lead, oldest first, in the shape Claude's prompts expect."""
    with eng.db.session() as s:
        rows = s.scalars(select(Message).where(Message.lead_id == lead_id).order_by(Message.at, Message.id)).all()
        lead = s.get(Lead, lead_id)
        mine = eng.s.zoho_from_email or "us"
        return [{"id": m.provider_id, "at": m.at.isoformat(), "subject": m.subject, "text": m.text,
                 "direction": "inbound" if m.direction == "in" else "outbound",
                 "from": lead.email if m.direction == "in" else mine}
                for m in rows if not (exclude_provider_id and m.provider_id == exclude_provider_id)][-limit:]


def record_message(eng: Engine, lead_id: int, direction: str, subject: str | None, text: str,
                   provider_id: str | None, step: int | None = None, dry_run: bool = False,
                   cc: str | None = None) -> None:
    with eng.db.session() as s:
        s.add(Message(lead_id=lead_id, direction=direction, step=step, subject=subject, text=text,
                      provider_id=provider_id, dry_run=dry_run, cc=cc, at=eng.now()))


# ------------------------------------------------------------------ queueing
def queue_lead(eng: Engine, lead_id: int, send_at=None, cc: list[str] | None = None) -> int:
    """Put a READY lead into the sequence. Email 1 goes out at `send_at` (naive UTC, chosen by a person) or,
    when none is given, right now if it is inside the prospect's working hours, else when their day starts."""
    with eng.db.session() as s:
        lead = s.get(Lead, lead_id)
        if lead.status != LeadStatus.READY:
            raise RuntimeError(f"lead {lead_id} is {lead.status}, not READY")
        tz = lead_tz(lead.timezone, eng.s.default_timezone)
        run_at = send_at or schedule_reply(eng.now(), tz, (0, 0), eng.s.business_hours, eng.rng)  # now, or when their day starts
        a = ScheduledAction(created_at=eng.now(), kind=SEQ, lead_id=lead.id, run_at=run_at, status="pending",
                            payload={"step": 1, **({"exact": True} if send_at else {}), **({"cc": cc} if cc else {})})
        s.add(a)
        lead.status = LeadStatus.QUEUED
        lead.pushed_at = eng.now()
        s.flush()
        aid, who = a.id, f"{lead.full_name or lead.email} <{lead.email}>"
    eng.db.audit("queued", lead_id, first_email_at=run_at.isoformat(), chosen_by_user=bool(send_at))
    _say(eng, f"{_mode(eng)}:calendar: Sequence started for {who}. Email 1 goes out {when_text(eng, run_at)}."
              f"{' CC on every email: ' + ', '.join(cc) + '.' if cc else ''}")
    return aid


def _mode(eng: Engine) -> str:
    return "[TEST MODE, nothing is really sent] " if eng.s.dry_run else ""


def _say(eng: Engine, text: str) -> None:
    try:
        eng.notify.send(text)
    except Exception as e:  # a Slack problem must never block or repeat an email
        log.warning("notification failed: %s", e)


def _reschedule(eng: Engine, aid: int, run_at, why: str) -> None:
    with eng.db.session() as s:
        a = s.get(ScheduledAction, aid)
        a.status, a.run_at, a.last_error = "pending", run_at, why
        a.attempts = max(0, a.attempts - 1)  # waiting is not a failure


def _end(eng: Engine, aid: int, status: str, why: str | None = None, payload: dict | None = None) -> None:
    with eng.db.session() as s:
        a = s.get(ScheduledAction, aid)
        a.status, a.done_at = status, eng.now()
        if why:
            a.last_error = why[:1000]
        if payload is not None:
            a.payload = payload


def run_sequence_action(eng: Engine, aid: int) -> str:
    with eng.db.session() as s:
        a = s.get(ScheduledAction, aid)
        if a.status != "pending":
            return "skipped"
        a.status, a.attempts = "running", a.attempts + 1
        lead = s.get(Lead, a.lead_id)
        payload = dict(a.payload)
        step = int(payload.get("step", 1))
        cc = list(payload.get("cc") or [])
        email, lead_id, tzname, status = lead.email, lead.id, lead.timezone, lead.status
        copy = dict(lead.copy or {})
        suppressed = s.scalar(select(func.count()).select_from(Suppression).where(
            Suppression.value.in_([email, email.split("@", 1)[1]]))) > 0
        suppressed = suppressed and not is_allowed_test(eng, email)
    tz = lead_tz(tzname, eng.s.default_timezone)

    if not eng.s.mock_mode and email.rsplit(".", 1)[-1] in _RESERVED_TLDS:
        _end(eng, aid, "cancelled", "demo address (.example/.test/.invalid): never emailed in live mode")
        return "cancelled"
    if status != LeadStatus.QUEUED or suppressed:
        _end(eng, aid, "cancelled", "lead replied, opted out or is no longer in the sequence")
        return "cancelled"
    if eng.db.kv_get("circuit_open"):
        _reschedule(eng, aid, eng.now() + timedelta(hours=1), "circuit breaker is open")
        return "paused"
    slot = schedule_reply(eng.now(), tz, (0, 0), eng.s.business_hours, eng.rng)
    if not payload.get("exact") and slot > eng.now() + timedelta(minutes=1):  # outside the prospect's business hours
        _reschedule(eng, aid, slot, "waiting for the prospect's business hours")
        return "deferred"
    if not eng.s.dry_run and sent_today(eng) >= daily_cap(eng):
        _reschedule(eng, aid, schedule_on_date(eng.now().date() + timedelta(days=1), tz, eng.s.business_hours, eng.rng),
                    "daily send limit reached")
        return "capped"

    try:
        subject = copy["subject_line"] if step == 1 else "Re: " + copy["subject_line"]
        body = compose(eng, copy[f"email_step_{step}"], email, own_signature=bool(copy.get("own_signature")))
        last_out = None
        if step > 1:
            with eng.db.session() as s:
                last_out = s.scalar(select(Message.provider_id).where(
                    Message.lead_id == lead_id, Message.direction == "out", Message.dry_run.is_(False))
                    .order_by(Message.id.desc()).limit(1))
        if eng.s.dry_run:
            log.info("[DRY RUN] would send email %d to %s: %s", step, email, subject)
            pid = None
        elif step == 1:
            pid = eng.mail.send(to=email, subject=subject, text=body, cc=", ".join(cc) or None)["message_id"]
        else:
            pid = eng.mail.reply(reply_to=last_out, to=email, subject=subject, text=body,
                                 cc=", ".join(cc) or None)["message_id"]
        record_message(eng, lead_id, "out", subject, body, pid, step=step, dry_run=eng.s.dry_run,
                       cc=", ".join(cc) or None)
        if not eng.s.dry_run and not eng.db.kv_get("first_send_date"):
            eng.db.kv_set("first_send_date", eng.now().date().isoformat())
        with eng.db.session() as s:
            lead = s.get(Lead, lead_id)
            who = f"{lead.full_name or lead.email} <{lead.email}>"
            due = None
            if lead.company:
                lead.company.last_contacted_at = eng.now()
            if step < STEPS:
                gap = eng.s.sequence_delays_days[step - 1]
                due = schedule_on_date(add_business_days(eng.now().date(), gap), tz, eng.s.business_hours, eng.rng)
                s.add(ScheduledAction(created_at=eng.now(), kind=SEQ, lead_id=lead_id, run_at=due, status="pending",
                                      payload={"step": step + 1, **({"cc": cc} if cc else {})}))
        _end(eng, aid, "done", payload={**payload, "dry_run": eng.s.dry_run, "provider_id": pid})
        eng.db.audit("email_sent", lead_id, step=step, dry_run=eng.s.dry_run)
        nxt = (f"Email {step + 1} is scheduled for {when_text(eng, due)}." if due
               else "That was the last email of the sequence.")
        _say(eng, f"{_mode(eng)}:outbox_tray: Email {step} of {STEPS} {'planned' if eng.s.dry_run else 'sent'} to {who}"
                  f" (subject: {subject}). {nxt}")
        return "sent"
    except Exception as e:
        log.exception("sequence email %s failed: %s", aid, e)
        with eng.db.session() as s:
            a = s.get(ScheduledAction, aid)
            if a.attempts < 3:
                a.status, a.run_at, a.last_error = "pending", eng.now() + timedelta(minutes=10), str(e)[:1000]
                return "retry"
        _end(eng, aid, "failed", str(e))
        eng.notify.send(f"Email {step} to {email} failed 3 times: {e}", urgent=True)
        return "failed"
