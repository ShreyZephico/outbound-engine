"""Command line: `outbound <command>` (or `python -m outbound <command>`)."""
from __future__ import annotations

import argparse
import csv
import json
import logging
import shutil
import sys
from pathlib import Path

from sqlalchemy import desc, select

from .config import ROOT, load_settings


def _engine(args=None, **kw):
    from .engine import build_engine
    return build_engine(**kw)


def _print_table(rows: list[list], headers: list[str]) -> None:
    rows = [[("" if c is None else str(c)) for c in r] for r in rows]
    widths = [max(len(h), *(len(r[i][:60]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    print("  ".join(h.ljust(w) for h, w in zip(headers, widths)))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        print("  ".join(c[:60].ljust(w) for c, w in zip(r, widths)))


# --------------------------------------------------------------------- commands
def cmd_init(a):
    env = ROOT / ".env"
    if not env.exists():
        shutil.copy(ROOT / ".env.example", env)
        print(f"created {env} — fill in your keys")
    eng = _engine()
    print(f"database ready: {eng.s.database_url}")
    print("next: edit config/icp.yaml + config/knowledge_base/, then run `outbound doctor`")


def cmd_doctor(a):
    s = load_settings()
    ok = True

    def line(status: str, msg: str):
        nonlocal ok
        ok &= status != "FAIL"
        print(f"[{status:>4}] {msg}")

    line("info", f"DRY_RUN={s.dry_run}  AUTO_REPLY_ENABLED={s.auto_reply_enabled}  MOCK_MODE={s.mock_mode}")
    line("ok" if s.icp else "FAIL", f"ICP file {s.icp_file} {'loaded' if s.icp else 'missing/empty'}")
    from .kb import KnowledgeBase
    kb = KnowledgeBase(s.kb_dir)
    line("ok" if kb.chunks else "warn", f"knowledge base: {len(kb.chunks)} chunks, {kb.total_chars} chars")
    line("ok" if s.webhook_secret and s.webhook_secret != "change-me-long-random-string" else "warn",
         "WEBHOOK_SECRET set" if s.webhook_secret else "WEBHOOK_SECRET missing (webhook endpoint will refuse)")
    line("ok" if s.admin_password and s.admin_password != "change-me" else "warn", "ADMIN_PASSWORD set")
    line("ok" if s.slack_webhook_url else "warn", "Slack webhook " + ("set" if s.slack_webhook_url else "missing (alerts only in logs)"))
    if s.mock_mode:
        line("info", "mock mode: skipping live API checks")
        return 0 if ok else 1

    # Claude
    if not s.anthropic_api_key:
        line("FAIL", "ANTHROPIC_API_KEY missing")
    else:
        from .brain.claude import ClaudeBrain
        b = ClaudeBrain(s)
        for m in {s.model_fast, s.model_writer}:
            try:
                b.s.model_fast = m
                line("ok", f"Claude {m}: {b.ping()!r}")
            except Exception as e:
                line("FAIL", f"Claude {m}: {e}")
    # Apollo
    if not s.apollo_api_key:
        line("FAIL", "APOLLO_API_KEY missing")
    else:
        from .clients.apollo import ApolloClient
        try:
            h = ApolloClient(s.apollo_api_key).health()
            line("ok" if h.get("is_logged_in", True) else "FAIL", f"Apollo auth: {h}")
        except Exception as e:
            line("FAIL", f"Apollo: {e}")
    # Instantly
    if not (s.instantly_api_key and s.instantly_campaign_id):
        line("FAIL", "INSTANTLY_API_KEY / INSTANTLY_CAMPAIGN_ID missing")
    else:
        from .clients.instantly import InstantlyClient
        try:
            c = InstantlyClient(s.instantly_api_key).get_campaign(s.instantly_campaign_id)
            line("ok", f"Instantly campaign: {c.get('name')} (status {c.get('status')})")
            for key, want, why in [("stop_on_reply", True, "sequence must stop when a human replies"),
                                   ("stop_on_auto_reply", True, "OOO handling relies on this"),
                                   ("open_tracking", False, "tracking pixels hurt cold deliverability"),
                                   ("link_tracking", False, "tracked links hurt cold deliverability")]:
                if key in c:
                    line("ok" if bool(c[key]) == want else "warn", f"  {key}={c[key]} (want {want}: {why})")
            blob = json.dumps(c.get("sequences") or [])
            for var in ("subject_line", "email_step_1", "email_step_2"):
                line("ok" if var in blob else "warn", f"  sequence uses {{{{{var}}}}}" if var in blob
                     else f"  sequence does not reference {{{{{var}}}}} — see README 'Instantly campaign setup'")
            if c.get("daily_limit"):
                line("info", f"  campaign daily_limit={c['daily_limit']}")
        except Exception as e:
            line("FAIL", f"Instantly: {e}")
    # LinkedIn
    if s.linkedin_provider == "apify":
        from .clients.linkedin import ApifySignals
        try:
            u = ApifySignals(s.apify_token, s.apify_profile_actor, s.apify_posts_actor, s.apify_input).health()
            line("ok", f"Apify user: {(u.get('data') or u).get('username', 'ok')}")
        except Exception as e:
            line("FAIL", f"Apify: {e}")
        if not s.apify_profile_actor and not s.apify_posts_actor:
            line("warn", "LINKEDIN_PROVIDER=apify but no actor configured")
    else:
        line("info", f"LinkedIn provider: {s.linkedin_provider} (Apollo headline still used)")
    if a.slack and s.slack_webhook_url:
        from .clients.slack import Notifier
        Notifier(s.slack_webhook_url).send("Outbound engine doctor: Slack works.")
        line("ok", "sent Slack test message")
    print("\nAll required checks passed." if ok else "\nFix the FAIL lines above before going live.")
    return 0 if ok else 1


def cmd_zoho_test(a):
    """Send one test email through Zoho Mail to ZOHO_TEST_TO (your own inbox) and show the latest inbox."""
    s = load_settings()
    missing = [k for k, v in {"ZOHO_CLIENT_ID": s.zoho_client_id, "ZOHO_CLIENT_SECRET": s.zoho_client_secret,
                              "ZOHO_REFRESH_TOKEN": s.zoho_refresh_token, "ZOHO_FROM_EMAIL": s.zoho_from_email,
                              "ZOHO_TEST_TO": s.zoho_test_to}.items() if not v]
    if missing:
        print("missing in .env:", ", ".join(missing))
        return 1
    from .clients.zoho import ZohoMailClient
    z = ZohoMailClient(client_id=s.zoho_client_id, client_secret=s.zoho_client_secret,
                       refresh_token=s.zoho_refresh_token, from_email=s.zoho_from_email, dc=s.zoho_dc)
    print(f"connected: Zoho account {z.account_id}, inbox folder {z.inbox_id}")
    if a.send:
        r = z.send(to=s.zoho_test_to, subject="Outbound Engine test email",
                   text="This is a test email sent through the Zoho Mail API.\n\nIf you can read this, sending works.")
        print("test email sent, message id:", r["message_id"] or "(none returned)")
    else:
        print("(dry check only - add --send to actually send the test email)")
    rows = [[m["from"], m["subject"][:50]] for m in z.list_inbox(limit=5)]
    print("\nlatest 5 inbox messages:")
    _print_table(rows, ["from", "subject"])
    return 0


def cmd_source(a):
    from .loops.sourcing import run_sourcing
    eng = _engine()
    print(json.dumps(run_sourcing(eng, limit=a.limit), indent=2))


def cmd_process(a):
    from .db import Lead, LeadStatus
    from .loops.sourcing import process_lead
    eng = _engine()
    with eng.db.session() as s:
        s.get(Lead, a.id).status = LeadStatus.NEW
    print(process_lead(eng, a.id))


def cmd_push(a):
    from .db import Lead, LeadStatus
    from .loops.sourcing import push_lead
    eng = _engine()
    with eng.db.session() as s:
        ids = [a.id] if a.id else s.scalars(select(Lead.id).where(Lead.status == LeadStatus.READY)).all()
    for i in ids:
        try:
            push_lead(eng, i)
            print(f"pushed {i}")
        except Exception as e:
            print(f"lead {i}: {e}")


def cmd_guardrails(a):
    from .loops.guardrails import run_guardrails
    print(json.dumps(run_guardrails(_engine()), indent=2, default=str))


def cmd_learn(a):
    from .loops.guardrails import maybe_learn
    print(json.dumps(maybe_learn(_engine(), force=a.force), indent=2, default=str))


def cmd_tick(a):
    from .loops.replies import process_pending_events, run_due_actions
    eng = _engine()
    print(f"events processed: {process_pending_events(eng)}; actions: {run_due_actions(eng)}")


def cmd_leads(a):
    from .db import Lead
    eng = _engine()
    with eng.db.session() as s:
        q = select(Lead).order_by(desc(Lead.created_at)).limit(a.limit)
        if a.status:
            q = q.where(Lead.status == a.status.upper())
        rows = [[l.id, l.status, l.icp_score, l.angle, l.email, l.company.name if l.company else "",
                 (l.copy or {}).get("subject_line")] for l in s.scalars(q).all()]
    _print_table(rows, ["id", "status", "icp", "angle", "email", "company", "subject"])
    print("\n", eng.db.status_counts())


def cmd_show(a):
    from .db import AuditLog, Lead, Reply
    eng = _engine()
    with eng.db.session() as s:
        lead = s.get(Lead, int(a.lead)) if a.lead.isdigit() else s.scalar(select(Lead).where(Lead.email == a.lead.lower()))
        if not lead:
            print("not found")
            return
        print(f"#{lead.id} {lead.full_name} <{lead.email}> — {lead.title} @ {lead.company.name if lead.company else ''}")
        print(f"status {lead.status} · ICP {lead.icp_score} · angle {lead.angle} · locked {lead.auto_reply_locked}")
        print(f"why: {lead.icp_reasoning}\n")
        for k in ("subject_line", "email_step_1", "email_step_2", "email_step_3"):
            print(f"--- {k}\n{(lead.copy or {}).get(k, '')}\n")
        if (lead.copy or {}).get("qa_errors"):
            print("QA errors:", lead.copy["qa_errors"])
        print(f"--- linkedin_note\n{lead.linkedin_note}\n")
        for r in s.scalars(select(Reply).where(Reply.lead_id == lead.id)).all():
            print(f"REPLY {r.created_at:%Y-%m-%d %H:%M} [{r.intent} {r.confidence}] {r.text[:200]}")
        for ev in s.scalars(select(AuditLog).where(AuditLog.lead_id == lead.id).order_by(AuditLog.at)).all():
            print(f"  {ev.at:%Y-%m-%d %H:%M} {ev.event} {ev.detail}")


def cmd_approvals(a):
    from .db import Lead, ScheduledAction
    eng = _engine()
    with eng.db.session() as s:
        rows = [[x.id, x.kind, s.get(Lead, x.lead_id).email, x.payload.get("note"), (x.payload.get("body") or "")[:60]]
                for x in s.scalars(select(ScheduledAction).where(ScheduledAction.status == "awaiting_approval")).all()]
    _print_table(rows, ["id", "kind", "lead", "note", "draft"])


def cmd_approve(a):
    from .loops.replies import approve_action, run_due_actions
    eng = _engine()
    body = Path(a.body_file).read_text(encoding="utf-8") if a.body_file else None
    approve_action(eng, a.id, body)
    print("approved; sending:", run_due_actions(eng))


def cmd_reject(a):
    from .loops.replies import reject_action
    reject_action(_engine(), a.id)
    print("rejected")


SIM_SENDER = "test-inbox@tryzephico.example"  # stand-in sending inbox for simulated replies


def cmd_simulate_reply(a):
    from .loops.replies import ingest_webhook, process_event
    from sqlalchemy import select as _select

    from .db import Lead
    eng = _engine()
    with eng.db.session() as s:
        lead = s.scalar(_select(Lead).where(Lead.email == a.email.strip().lower()))
        sender = lead.sender_account if lead else None
        first_subject = ((lead.copy or {}).get("subject_line") if lead else None) or "hello"
    # A real Instantly webhook always names the inbox that received the reply; the simulator must too,
    # or approved answers can't be threaded later ("missing eaccount").
    payload = {"event_type": "reply_received", "lead_email": a.email, "reply_text": a.text,
               "reply_subject": a.subject or f"Re: {first_subject}",
               "email_id": a.email_id or f"sim-{abs(hash(a.text))}",
               "email_account": a.eaccount or sender or SIM_SENDER}
    ev, new = ingest_webhook(eng, payload)
    print("duplicate" if not new else process_event(eng, ev))
    for n in eng.notify.sent:
        print("NOTIFY:", n)


def cmd_export_linkedin(a):
    from .db import Lead, LeadStatus
    eng = _engine()
    out = Path(a.out)
    with eng.db.session() as s, out.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["lead_id", "name", "title", "company", "linkedin_url", "connection_note"])
        n = 0
        for l in s.scalars(select(Lead).where(Lead.linkedin_note.is_not(None), Lead.linkedin_task_done.is_(False),
                                              Lead.status.in_([LeadStatus.QUEUED, LeadStatus.READY]))).all():
            w.writerow([l.id, l.full_name, l.title, l.company.name if l.company else "", l.linkedin_url, l.linkedin_note])
            if a.mark_done:
                l.linkedin_task_done = True
            n += 1
    print(f"wrote {n} LinkedIn tasks to {out}")


def cmd_circuit(a):
    eng = _engine()
    state = eng.db.kv_get("circuit_open")
    if a.action == "status":
        print(json.dumps(state or {"open": False}, indent=2, default=str))
        return
    eng.db.kv_set("circuit_open", None)
    print("circuit reset")
    if a.resume and eng.campaign_id and not eng.s.dry_run:
        eng.instantly.activate_campaign(eng.campaign_id)
        print("campaign re-activated")


def cmd_serve(a):
    import uvicorn
    from .app import create_app
    uvicorn.run(create_app(), host=a.host, port=a.port, workers=1)


def cmd_demo(a):
    from .demo import run_demo
    run_demo(real_claude=a.real_claude)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO if "-v" in (argv or sys.argv) else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="outbound", description="Autonomous outbound engine v2")
    p.add_argument("-v", action="store_true", help="verbose logs")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create .env + database").set_defaults(fn=cmd_init)
    d = sub.add_parser("doctor", help="check config, API keys, campaign settings")
    d.add_argument("--slack", action="store_true", help="also send a Slack test message")
    d.set_defaults(fn=cmd_doctor)
    x = sub.add_parser("zoho-test", help="check the Zoho Mail connection (add --send to email ZOHO_TEST_TO)")
    x.add_argument("--send", action="store_true")
    x.set_defaults(fn=cmd_zoho_test)

    x = sub.add_parser("source", help="run Loop A+B once (source, score, write, push)")
    x.add_argument("--limit", type=int, help="override how many new leads to create")
    x.set_defaults(fn=cmd_source)
    x = sub.add_parser("process-lead", help="re-run scoring + copy for one lead")
    x.add_argument("id", type=int)
    x.set_defaults(fn=cmd_process)
    x = sub.add_parser("push", help="push READY leads to Instantly")
    x.add_argument("--id", type=int)
    x.set_defaults(fn=cmd_push)
    sub.add_parser("guardrails", help="run Loop D once").set_defaults(fn=cmd_guardrails)
    x = sub.add_parser("learn", help="recompute copy learnings")
    x.add_argument("--force", action="store_true")
    x.set_defaults(fn=cmd_learn)
    sub.add_parser("tick", help="process pending webhooks + due actions").set_defaults(fn=cmd_tick)
    x = sub.add_parser("leads", help="list leads")
    x.add_argument("--status")
    x.add_argument("--limit", type=int, default=50)
    x.set_defaults(fn=cmd_leads)
    x = sub.add_parser("show", help="show one lead (id or email) with copy, replies and audit trail")
    x.add_argument("lead")
    x.set_defaults(fn=cmd_show)
    sub.add_parser("approvals", help="list drafts awaiting approval").set_defaults(fn=cmd_approvals)
    x = sub.add_parser("approve", help="approve a draft (optionally with an edited body)")
    x.add_argument("id", type=int)
    x.add_argument("--body-file")
    x.set_defaults(fn=cmd_approve)
    x = sub.add_parser("reject", help="reject a draft")
    x.add_argument("id", type=int)
    x.set_defaults(fn=cmd_reject)
    x = sub.add_parser("simulate-reply", help="feed a fake reply through Loop C")
    x.add_argument("--email", required=True)
    x.add_argument("--text", required=True)
    x.add_argument("--subject")
    x.add_argument("--email-id")
    x.add_argument("--eaccount")
    x.set_defaults(fn=cmd_simulate_reply)
    x = sub.add_parser("export-linkedin", help="CSV of LinkedIn connection notes for manual sending")
    x.add_argument("--out", default="linkedin-tasks.csv")
    x.add_argument("--mark-done", action="store_true")
    x.set_defaults(fn=cmd_export_linkedin)
    x = sub.add_parser("circuit", help="circuit breaker status / reset")
    x.add_argument("action", choices=["status", "reset"])
    x.add_argument("--resume", action="store_true", help="also re-activate the Instantly campaign")
    x.set_defaults(fn=cmd_circuit)
    x = sub.add_parser("serve", help="run webhook server + scheduler")
    x.add_argument("--host", default="0.0.0.0")
    x.add_argument("--port", type=int, default=8000)
    x.set_defaults(fn=cmd_serve)
    x = sub.add_parser("demo", help="offline end-to-end simulation (no keys needed)")
    x.add_argument("--real-claude", action="store_true", help="use the real Claude API for the brain")
    x.set_defaults(fn=cmd_demo)
    args = p.parse_args(argv)
    return args.fn(args) or 0


if __name__ == "__main__":
    sys.exit(main())
