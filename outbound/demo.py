"""`outbound demo` — runs every loop end-to-end against in-memory Apollo/Zoho Mail/LinkedIn.
No API keys needed (pass --real-claude with ANTHROPIC_API_KEY set to use the real model)."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select

from .config import ROOT, load_settings
from .db import AuditLog, Lead, LeadStatus, Message, ScheduledAction
from .engine import build_engine
from .loops.guardrails import maybe_learn, run_guardrails
from .loops.inbox import poll_inbox
from .loops.replies import process_pending_events, run_due_actions
from .loops.sourcing import run_sourcing


def _h(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


SCENARIOS = [
    ("HARD_NO", "Please remove me from your list."),
    ("OUT_OF_OFFICE", "Automatic reply: I am out of office until 2026-12-14 with limited access to email."),
    ("NOT_NOW", "Not right now - we're locked in until next quarter. Check back around 2027-03-02."),
    ("REFERRAL", "Not my area. Talk to our RevOps lead, sam@{domain} - she owns tooling."),
    ("INFO_REQUEST", "Interesting. Does it integrate with HubSpot? And how long does setup take?"),
    ("HIGH_INTENT", "This is timely. Can we book a call Thursday? I'm available after 2pm ET."),
    ("OTHER", "lol"),
]


def run_demo(real_claude: bool = False) -> None:
    db_path = ROOT / "data" / "demo.db"
    db_path.parent.mkdir(exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    s = load_settings(database_url=f"sqlite:///{db_path}", mock_mode=True, dry_run=False,
                      auto_reply_enabled=True, slack_webhook_url="", daily_new_leads=14,
                      public_base_url="http://localhost:8000")
    eng = build_engine(s, mock=True, fake_brain=not real_claude)
    clock = [datetime(2026, 12, 2, 15, 0)]  # Wed 10:00 New York, naive UTC
    eng.now = lambda: clock[0]
    eng.rng.seed(7)
    brain = type(eng.brain).__name__
    print(f"Brain: {brain}  ·  DB: {db_path}  ·  Apollo/Zoho Mail/LinkedIn: in-memory mocks")

    _h("LOOP A+B  daily sourcing -> LinkedIn signals -> ICP gate -> copy -> QA -> email sequence")
    st = run_sourcing(eng)
    print({k: v for k, v in st.items() if v})
    with eng.db.session() as ses:
        leads = ses.scalars(select(Lead).order_by(Lead.id)).all()
        for l in leads:
            subj = (l.copy or {}).get("subject_line", "")
            print(f"  #{l.id:<2} {l.status:<18} ICP {l.icp_score!s:<3} {l.angle or '':<14} {l.email:<34} {subj}")
        queued = [l for l in leads if l.status == LeadStatus.QUEUED]
        sample = queued[0] if queued else None
        if sample:
            print(f"\nSample copy for {sample.full_name} ({sample.company.name}):")
            print(f"  subject: {sample.copy['subject_line']}\n  " + sample.copy["email_step_1"].replace("\n", "\n  "))
            print(f"  linkedin note: {sample.linkedin_note}")
        targets = [(l.email, l.company.domain) for l in queued]

    _h("SEQUENCE  email 1 goes out inside each prospect's business hours (warm-up cap applies)")
    clock[0] += timedelta(hours=26)
    print("  results:", run_due_actions(eng))
    print(f"  Zoho mock has sent {len(eng.mail.sent)} cold emails; follow-ups 2 and 3 are now scheduled")

    _h("LOOP C  replies land in the Zoho inbox -> poller -> Claude triage -> routing")
    eng.db.kv_set("inbox_cursor_ms", 0)  # a real server starts from "now"; the demo wants the fake inbox read
    if len(targets) < len(SCENARIOS):
        print(f"(only {len(targets)} queued leads; running the first {len(targets)} scenarios)")
    for (label, text), (email, domain) in zip(SCENARIOS, targets):
        eng.mail.simulate_inbound(email, text.format(domain=domain))
    print("  poll:", poll_inbox(eng), "-> processed", process_pending_events(eng), "events")
    print("  poll again (same mail must be a no-op):", poll_inbox(eng))
    for (label, text), (email, domain) in zip(SCENARIOS, targets):
        with eng.db.session() as ses:
            lead = ses.scalar(select(Lead).where(Lead.email == email))
            print(f"  expected {label:<13} -> lead now {lead.status:<18} locked={lead.auto_reply_locked!s:<5} "
                  f"“{text.format(domain=domain)[:48]}”")

    with eng.db.session() as ses:
        acts = ses.scalars(select(ScheduledAction).order_by(ScheduledAction.id)).all()
        print("\nAction queue:")
        for a in acts:
            print(f"  #{a.id} {a.kind:<10} {a.status:<17} run_at {a.run_at:%a %Y-%m-%d %H:%M} UTC  ({a.payload.get('note') or a.payload.get('reason')})")

    _h("Time passes: +3h -> due auto-replies go out in-thread (human-like delay, business hours)")
    clock[0] += timedelta(hours=3)
    print("  results:", run_due_actions(eng))
    for r in eng.mail.sent:
        if r["reply_to"]:
            print(f"  SENT to {r['to']}  [{r['subject']}]\n    " + r["text"].replace("\n", "\n    "))

    _h("Human approves the HIGH_INTENT draft from the dashboard")
    from .loops.replies import approve_action
    with eng.db.session() as ses:
        hi = ses.scalar(select(ScheduledAction).where(ScheduledAction.status == "awaiting_approval",
                                                      ScheduledAction.payload["note"].as_string().like("HIGH%")))
        hid = hi.id if hi else None
    if hid:
        approve_action(eng, hid, "Hi there,\n\nThursday 2:30pm ET works — invite on its way.")
        print("  results:", run_due_actions(eng), "-> sent despite thread lock because a human approved it")

    _h("Time passes to 2026-12-16 -> OOO lead is re-engaged after their return date")
    clock[0] = datetime(2026, 12, 16, 20, 0)
    print("  results:", run_due_actions(eng))
    print(f"  total in-thread replies sent: {sum(1 for r in eng.mail.sent if r['reply_to'])}")

    _h("LOOP D  guardrails: simulate a bad list (4.5% bounces over 400 sends)")
    with eng.db.session() as ses:
        lid = ses.scalar(select(Lead.id).limit(1))
        ses.add_all([Message(lead_id=lid, direction="out", step=1, text="x", at=eng.now()) for _ in range(400)])
        ses.add_all([AuditLog(event="bounced", at=eng.now()) for _ in range(18)])
    g = run_guardrails(eng)
    print(f"  tripped: {g['tripped']}")
    st2 = run_sourcing(eng)
    print(f"  next sourcing run -> {st2.get('skipped')}")
    eng.db.kv_set("circuit_open", None)

    _h("LOOP D  self-optimisation: reply data per angle -> new copy guidelines")
    s.learning_min_sample = 1
    clock[0] += timedelta(days=10)
    res = maybe_learn(eng, force=True)
    print(f"  {res.get('angles')}\n  guidelines -> {res.get('guidelines')}")

    _h("Notifications that would have gone to Slack")
    for n in eng.notify.sent:
        print("  •", n.replace("\n", "\n    ")[:600])
    print(f"\nFinal lead states: {eng.db.status_counts()}")
    print(f"Brain calls: {eng.brain.usage}")
    print("\nDemo complete. Inspect with: outbound leads  ·  outbound show <id>  (DATABASE_URL=sqlite:///data/demo.db)")
