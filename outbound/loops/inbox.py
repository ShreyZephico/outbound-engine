"""Polls the Zoho inbox. Zoho cannot push, so every couple of minutes we look for (1) replies from people we
emailed and (2) bounce notices. Mail from anyone else is never read or stored."""
from __future__ import annotations

import logging
import re
import time
from typing import Any

from sqlalchemy import select

from ..db import Lead
from ..engine import Engine
from .replies import ingest_event

log = logging.getLogger("outbound.inbox")

_BOUNCE_SENDER = re.compile(r"mailer-daemon|postmaster|mail delivery", re.I)
_BOUNCE_SUBJECT = re.compile(r"undeliver|delivery (status|failure|has failed)|returned mail|failure notice|"
                             r"could not be delivered|not delivered", re.I)
_EMAIL = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")


def is_bounce(m: dict) -> bool:
    return bool(_BOUNCE_SENDER.search(m["from"]) or _BOUNCE_SUBJECT.search(m.get("subject") or ""))


def poll_inbox(eng: Engine, limit: int = 50) -> dict[str, Any]:
    out = {"new": 0, "replies": 0, "bounces": 0}
    eng.db.kv_set("last_inbox_poll", eng.now().isoformat())
    cursor = eng.db.kv_get("inbox_cursor_ms")
    if cursor is None:
        # first run: start from now, never ingest the mailbox's history
        eng.db.kv_set("inbox_cursor_ms", int(time.time() * 1000))
        return {**out, "started": True}
    msgs = [m for m in eng.mail.list_inbox(limit=limit) if m["received_ms"] > int(cursor)]
    if not msgs:
        return out
    out["new"] = len(msgs)
    senders = {m["from"] for m in msgs}
    with eng.db.session() as s:
        leads = {l.email: l.id for l in s.scalars(select(Lead).where(Lead.email.in_(senders)))}
        all_leads = None
    for m in sorted(msgs, key=lambda x: x["received_ms"]):
        if m["from"] in leads:
            text = eng.mail.get_text(m["folder_id"], m["id"])
            ingest_event(eng, {"event_type": "reply_received", "lead_email": m["from"], "text": text,
                               "subject": m["subject"], "email_id": m["id"]})
            out["replies"] += 1
        elif is_bounce(m):
            raw = eng.mail.get_raw(m["folder_id"], m["id"])
            if all_leads is None:
                with eng.db.session() as s:
                    all_leads = set(s.scalars(select(Lead.email)).all())
            for addr in {a.lower() for a in _EMAIL.findall(raw)} & all_leads:
                ingest_event(eng, {"event_type": "email_bounced", "lead_email": addr, "email_id": f"{m['id']}:{addr}"})
                out["bounces"] += 1
    eng.db.kv_set("inbox_cursor_ms", max(m["received_ms"] for m in msgs))
    return out
