"""Loop D: deliverability circuit breaker + self-optimisation from reply data."""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, time, timedelta
from typing import Any

from sqlalchemy import func, select

from ..db import AuditLog, Lead, Message, Reply
from ..engine import Engine

log = logging.getLogger("outbound.guardrails")


def window_stats(eng: Engine, start, end) -> dict[str, int]:
    """Sends, bounces, unsubscribes and replies in the window, counted from our own records."""
    lo, hi = datetime.combine(start, time.min), datetime.combine(end + timedelta(days=1), time.min)
    with eng.db.session() as s:
        sent = s.scalar(select(func.count()).select_from(Message).where(
            Message.direction == "out", Message.step.is_not(None), Message.dry_run.is_(False),
            Message.at >= lo, Message.at < hi)) or 0
        events = dict(s.execute(select(AuditLog.event, func.count()).where(
            AuditLog.event.in_(["bounced", "unsubscribed"]), AuditLog.at >= lo, AuditLog.at < hi)
            .group_by(AuditLog.event)).all())
        replies = s.scalar(select(func.count()).select_from(Reply).where(
            Reply.created_at >= lo, Reply.created_at < hi, Reply.intent.is_not(None),
            Reply.intent != "OUT_OF_OFFICE")) or 0
    return {"sent": sent, "bounced": events.get("bounced", 0), "unsubscribed": events.get("unsubscribed", 0),
            "replies": replies}


def run_guardrails(eng: Engine) -> dict[str, Any]:
    end = eng.now().date()
    start = end - timedelta(days=eng.s.guardrail_window_days)
    a = window_stats(eng, start, end)
    sent = a["sent"]
    bounce = a["bounced"] / sent if sent else 0.0
    unsub = a["unsubscribed"] / sent if sent else 0.0
    reply = a["replies"] / sent if sent else 0.0
    out = {"checked": True, "window": f"{start}..{end}", "sent": sent, "bounce_rate": round(bounce, 4),
           "unsub_rate": round(unsub, 4), "reply_rate": round(reply, 4), "tripped": []}

    if sent >= eng.s.circuit_min_sends:
        if bounce > eng.s.bounce_rate_max:
            out["tripped"].append(f"bounce rate {bounce:.1%} > {eng.s.bounce_rate_max:.1%}")
        if unsub > eng.s.unsub_rate_max:
            out["tripped"].append(f"unsubscribe rate {unsub:.1%} > {eng.s.unsub_rate_max:.1%}")
    else:
        out["note"] = f"only {sent} sends in window; breaker needs {eng.s.circuit_min_sends} to judge"

    if out["tripped"]:
        reason = "; ".join(out["tripped"])
        eng.db.kv_set("circuit_open", {"reason": reason, "at": eng.now().isoformat(), "metrics": out})
        eng.notify.send(
            f"CIRCUIT BREAKER: {reason} over {out['window']} ({sent} sends). All sending and sourcing is "
            "stopped. Check bounces / list quality / inbox health, then run `outbound circuit reset`.", urgent=True)
    elif sent >= 300 and reply < 0.005:
        eng.notify.send(f"Warning: reply rate {reply:.2%} over {sent} sends. Likely inboxing or copy problem — "
                        "check placement tests and Google Postmaster before scaling.")

    out["learning"] = maybe_learn(eng)
    eng.db.kv_set("last_guardrails", {**out, "at": eng.now().isoformat()})
    eng.db.audit("guardrails", None, **out)
    return out


def angle_stats(eng: Engine, min_age_days: int = 4) -> dict[str, Any]:
    """Reply + positive-reply rate per copy angle, for leads that have had time to answer."""
    cutoff = eng.now() - timedelta(days=min_age_days)
    with eng.db.session() as s:
        leads = s.scalars(select(Lead).where(Lead.pushed_at.is_not(None), Lead.pushed_at <= cutoff)).all()
        human_replied = set(s.scalars(select(Reply.lead_id).where(
            Reply.intent.is_not(None), Reply.intent != "OUT_OF_OFFICE")).all())
        rows = [(l.id, l.angle or "unknown", l.positive_reply, l.copy or {}) for l in leads]
    agg: dict[str, dict] = defaultdict(lambda: {"sent": 0, "replied": 0, "positive": 0, "win_examples": [],
                                                "loss_examples": []})
    for lid, angle, pos, copy in rows:
        g = agg[angle]
        g["sent"] += 1
        g["replied"] += lid in human_replied
        g["positive"] += bool(pos)
        ex = {"subject": copy.get("subject_line"), "email": copy.get("email_step_1")}
        if pos and len(g["win_examples"]) < 3:
            g["win_examples"].append(ex)
        elif lid not in human_replied and len(g["loss_examples"]) < 2:
            g["loss_examples"].append(ex)
    for g in agg.values():
        g["reply_rate"] = round(g["replied"] / g["sent"], 4) if g["sent"] else 0
        g["positive_rate"] = round(g["positive"] / g["sent"], 4) if g["sent"] else 0
    return {"total_sent": len(rows), "angles": dict(agg)}


def maybe_learn(eng: Engine, force: bool = False) -> dict[str, Any]:
    stats = angle_stats(eng)
    last = int(eng.db.kv_get("learning_last_total", 0))
    if not force and stats["total_sent"] - last < eng.s.learning_every_n_sends:
        return {"ran": False, "next_at": last + eng.s.learning_every_n_sends, "have": stats["total_sent"]}
    eligible = {k: v for k, v in stats["angles"].items() if v["sent"] >= eng.s.learning_min_sample}
    if len(eligible) < 2 and not force:
        return {"ran": False, "reason": f"need >=2 angles with >= {eng.s.learning_min_sample} sends each"}
    payload = {"total_sent": stats["total_sent"], "angles": eligible or stats["angles"],
               "previous_guidelines": eng.db.kv_get("copy_learnings", [])}
    res = eng.brain.learnings(payload)
    eng.db.kv_set("copy_learnings", res.guidelines[:6])
    eng.db.kv_set("learning_last_total", stats["total_sent"])
    summary = ", ".join(f"{k}: {v['reply_rate']:.1%} reply / {v['positive_rate']:.1%} positive (n={v['sent']})"
                        for k, v in sorted((eligible or stats["angles"]).items(), key=lambda kv: -kv[1]["reply_rate"]))
    eng.notify.send("Copy learnings updated.\n" + summary + "\nNew guidelines:\n" +
                    "\n".join(f"• {g}" for g in res.guidelines[:6]))
    return {"ran": True, "guidelines": res.guidelines[:6], "angles": summary}
