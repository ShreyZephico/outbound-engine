"""FastAPI app: review dashboard, approval pages, public unsubscribe page, stats, LinkedIn task export."""
from __future__ import annotations

import base64
import contextvars
import csv
import hashlib
import hmac
import io
import logging
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy import desc, func, or_, select

from . import analytics, leads_io, ui
from .db import AuditLog, Company, Lead, LeadStatus, Message, Reply, ScheduledAction, Suppression
from .engine import Engine, build_engine
from .loops.replies import approve_action, ingest_event, process_event, reject_action, send_manual_email
from . import send_guard
from .loops.sending import SEQ, cap_status, confirm_sequence_sent, daily_cap, sent_today, unsub_email_from_token
from .loops.sourcing import MAX_MANUAL_FETCH, manual_fetch, push_lead
from .textutil import parse_cc

log = logging.getLogger("outbound.app")
security = HTTPBasic(auto_error=False)
E = ui.E

# True while serving a request made with the read-only "viewer" login (for people giving feedback).
VIEWER = contextvars.ContextVar("viewer", default=False)
VIEWER_USER = "viewer"


def viewer_password(e: Engine) -> str:
    """VIEWER_PASSWORD from the environment, else one generated once and kept in the DB."""
    pw = os.getenv("VIEWER_PASSWORD", "").strip()
    if pw:
        return pw
    pw = e.db.kv_get("viewer_password")
    if not pw:
        pw = secrets.token_urlsafe(9)
        e.db.kv_set("viewer_password", pw)
    return pw


SESSION_COOKIE = "ob_session"
SESSION_DAYS = 7


def _session_key(e: Engine) -> bytes:
    # changing either password signs everyone out
    return hashlib.sha256(f"{e.s.admin_password}|{viewer_password(e)}|session".encode()).digest()


def make_session(e: Engine, role: str) -> str:
    exp = int(time.time()) + SESSION_DAYS * 86400
    msg = f"{role}|{exp}"
    return msg + "|" + hmac.new(_session_key(e), msg.encode(), hashlib.sha256).hexdigest()


def session_role(e: Engine, cookie: str | None) -> str | None:
    """'admin' / 'viewer' for a valid, unexpired session cookie, else None."""
    try:
        role, exp, sig = (cookie or "").split("|")
        good = hmac.new(_session_key(e), f"{role}|{exp}".encode(), hashlib.sha256).hexdigest()
        if role in ("admin", "viewer") and hmac.compare_digest(sig, good) and int(exp) > time.time():
            return role
    except (ValueError, AttributeError):
        pass
    return None


def _basic(header: str) -> tuple[str, str]:
    if not header.lower().startswith("basic "):
        return "", ""
    try:
        user, _, pw = base64.b64decode(header[6:]).decode("utf-8").partition(":")
        return user, pw
    except Exception:
        return "", ""


_LOGIN_FAILS: dict[str, list[float]] = {}  # wrong-password times per client, to stop password guessing
_MAX_FAILS, _LOCK_SECONDS = 8, 600


def create_app(eng: Engine | None = None, start_scheduler: bool | None = None) -> FastAPI:
    state: dict[str, Any] = {"eng": eng, "sched": None}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if state["eng"] is None:
            state["eng"] = build_engine()
        sched = None
        # RUN_SCHEDULER=false: dashboard only (local testing next to a live server). The scheduler also refuses to
        # start if another process holds data/scheduler.lock, so two copies never both send.
        run = start_scheduler if start_scheduler is not None else os.getenv("RUN_SCHEDULER", "true").lower() != "false"
        if run:
            from .scheduler import Scheduler
            sched = Scheduler(state["eng"])
            sched.start()
            state["sched"] = sched
        yield
        if sched:
            sched.stop()

    # no public API docs: they would list every URL of a private dashboard
    app = FastAPI(title="Outbound Engine v2", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def viewer_guard(request: Request, call_next):
        e = state["eng"]
        user, pw = _basic(request.headers.get("authorization", ""))
        is_viewer = bool(e and ((user == VIEWER_USER and pw and secrets.compare_digest(pw, viewer_password(e)))
                                or (not user and session_role(e, request.cookies.get(SESSION_COOKIE)) == "viewer")))
        if is_viewer and request.method not in ("GET", "HEAD") and request.url.path not in ("/login", "/logout"):
            return HTMLResponse("<h3>View-only access</h3><p>This login can look around but cannot change anything. "
                                "<a href='javascript:history.back()'>Go back</a></p>", status_code=403)
        token = VIEWER.set(is_viewer)
        try:
            resp = await call_next(request)
        finally:
            VIEWER.reset(token)
        # private pages: never cache (so Back after Log out shows nothing), never index, never frame
        resp.headers["Cache-Control"] = "no-store, private"
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        return resp

    def engine() -> Engine:
        return state["eng"]

    def csrf_token(e: Engine) -> str:
        return hmac.new((e.s.admin_password or "dev").encode(), b"csrf", hashlib.sha256).hexdigest()[:32]

    def check_login(e: Engine, user: str, pw: str) -> str | None:
        if secrets.compare_digest(user, e.s.admin_user or "") and e.s.admin_password and \
                secrets.compare_digest(pw, e.s.admin_password):
            return "admin"
        if user == VIEWER_USER and pw and secrets.compare_digest(pw, viewer_password(e)):
            return "viewer"
        return None

    def admin(request: Request, creds: HTTPBasicCredentials | None = Depends(security),
              e: Engine = Depends(engine)) -> Engine:
        if not e.s.admin_password:
            if e.s.mock_mode:
                return e
            raise HTTPException(503, "Set ADMIN_PASSWORD to use the dashboard")
        if session_role(e, request.cookies.get(SESSION_COOKIE)):
            return e
        ok = creds and secrets.compare_digest(creds.username, e.s.admin_user) and \
            secrets.compare_digest(creds.password, e.s.admin_password)
        viewer = creds and creds.username == VIEWER_USER and secrets.compare_digest(creds.password, viewer_password(e))
        if not ok and not viewer:
            if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
                nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
                raise HTTPException(303, "sign in", headers={"Location": f"/login?next={quote(nxt)}"})
            raise HTTPException(401, "auth required")
        return e

    def check_csrf(e: Engine, token: str) -> None:
        if not hmac.compare_digest(token or "", csrf_token(e)):
            raise HTTPException(403, "bad csrf token")

    # ----------------------------------------------------------------- public
    @app.get("/health")
    def health(e: Engine = Depends(engine)):
        """Public uptime check: is the database reachable and is the scheduler doing its job. No settings,
        counts or secrets (those are on /system). 503 when something is broken, so a watchdog can restart it."""
        try:
            with e.db.engine.connect() as c:
                c.exec_driver_sql("SELECT 1")
            db_ok = True
        except Exception:
            db_ok = False
        sched = state["sched"]
        if sched is None:
            sched_state, sched_ok = "off", True          # RUN_SCHEDULER=false on purpose
        elif sched.state == "locked out":
            sched_state, sched_ok = "locked out (another copy runs it)", True
        else:
            sched_ok = sched.healthy()
            sched_state = "running" if sched_ok else f"not working ({sched.state})"
        ok = db_ok and sched_ok
        return JSONResponse({"ok": ok, "db": "ok" if db_ok else "unreachable", "scheduler": sched_state},
                            status_code=200 if ok else 503)

    def _unsub_page(e: Engine, title: str, msg: str, button: str = "") -> HTMLResponse:
        company = E((e.s.offer or {}).get("company_name", ""))
        return HTMLResponse(
            '<!doctype html><meta charset="utf-8"><meta name="robots" content="noindex">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{E(title)}</title><body style="font-family:system-ui,sans-serif;background:#f6f6fb;margin:0;'
            'display:grid;place-items:center;min-height:100vh"><div style="background:#fff;padding:36px 40px;'
            'border-radius:14px;box-shadow:0 8px 30px rgba(0,0,0,.08);max-width:420px;text-align:center">'
            f'<h2 style="margin:0 0 10px">{E(title)}</h2><p style="color:#555;line-height:1.5">{msg}</p>{button}'
            f'<p style="color:#999;font-size:12px;margin-top:22px">{company}</p></div></body>')

    @app.get("/u/{token}", response_class=HTMLResponse)
    def unsubscribe_page(token: str, e: Engine = Depends(engine)):
        email = unsub_email_from_token(e, token)
        if not email:
            return _unsub_page(e, "Link not valid", "This unsubscribe link is not valid. Reply to the email with the word "
                               "&ldquo;unsubscribe&rdquo; and we will remove you.")
        return _unsub_page(e, "Unsubscribe", f"Stop all emails to <b>{E(email)}</b>?",
                           '<form method="post"><button style="background:#5b3df5;color:#fff;border:0;border-radius:8px;'
                           'padding:12px 22px;font-size:15px;cursor:pointer">Yes, unsubscribe me</button></form>')

    @app.post("/u/{token}", response_class=HTMLResponse)
    def unsubscribe_do(token: str, e: Engine = Depends(engine)):
        email = unsub_email_from_token(e, token)
        if not email:
            return _unsub_page(e, "Link not valid", "This unsubscribe link is not valid.")
        ev, new = ingest_event(e, {"event_type": "lead_unsubscribed", "lead_email": email, "email_id": f"unsub:{email}"})
        if new:
            process_event(e, ev)
        return _unsub_page(e, "You are unsubscribed", "You will not receive any more emails from us. Sorry to bother you.")

    # ------------------------------------------------------------------ helpers
    def page(e: Engine, *, title: str, active: str, body: str, msg: str | None = None,
             tone: str = "green") -> HTMLResponse:
        counts = e.db.status_counts()
        with e.db.session() as s:
            waiting = s.scalar(select(func.count()).select_from(ScheduledAction)
                               .where(ScheduledAction.status == "awaiting_approval",
                                      ScheduledAction.kind != "reengage")) or 0
            fu_attention = s.scalar(select(func.count()).select_from(ScheduledAction).where(
                ScheduledAction.kind == "reengage",
                or_(ScheduledAction.status == "awaiting_approval",
                    (ScheduledAction.status == "pending") & (ScheduledAction.run_at <= e.now())))) or 0
        breaker = e.db.kv_get("circuit_open")
        mode = {"dry_run": e.s.dry_run, "auto_reply": e.s.auto_reply_enabled, "mock": e.s.mock_mode,
                "breaker": (breaker or {}).get("reason") if breaker else None}
        nav_counts = {"dashboard": counts.get(LeadStatus.READY, 0), "approvals": waiting, "followups": fu_attention}
        company = (e.s.offer or {}).get("company_name") or "Outbound"
        return HTMLResponse(ui.layout(title=title, active=active, body=body, company=company, mode=mode,
                                      counts=nav_counts, flash=msg, flash_tone=tone if tone in ("green", "red") else "green",
                                      viewer=VIEWER.get()))

    def back(path: str, msg: str, tone: str = "green") -> RedirectResponse:
        sep = "&" if "?" in path else "?"
        return RedirectResponse(f"{path}{sep}msg={quote(msg)}&tone={tone}", status_code=303)

    def safe_next(nxt: str | None, default: str = "/review") -> str:
        return nxt if nxt and nxt.startswith("/") and not nxt.startswith("//") else default

    # ------------------------------------------------------------------ login
    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str = "/review", error: str = "", e: Engine = Depends(engine)):
        if session_role(e, request.cookies.get(SESSION_COOKIE)):
            return RedirectResponse(safe_next(next), status_code=303)
        company = (e.s.offer or {}).get("company_name") or "Outbound"
        return HTMLResponse(ui.login_page(company=company, next=safe_next(next), error=error))

    @app.post("/login")
    def login_submit(request: Request, username: str = Form(""), password: str = Form(""), next: str = Form("/review"),
                     e: Engine = Depends(engine)):
        who = (request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
               or (request.client.host if request.client else "?"))
        now_t = time.time()
        recent = [t for t in _LOGIN_FAILS.get(who, []) if now_t - t < _LOCK_SECONDS]
        if len(recent) >= _MAX_FAILS or sum(1 for v in _LOGIN_FAILS.values() for t in v if now_t - t < _LOCK_SECONDS) >= 5 * _MAX_FAILS:
            return HTMLResponse("<h3>Too many wrong passwords</h3><p>Login is locked for 10 minutes. Try again later.</p>",
                                status_code=429)
        role = check_login(e, username.strip(), password)
        if not role:
            _LOGIN_FAILS[who] = recent + [now_t]
            time.sleep(1)  # slow down password guessing
            return RedirectResponse(f"/login?error=1&next={quote(safe_next(next))}", status_code=303)
        _LOGIN_FAILS.pop(who, None)
        e.db.audit("dashboard_login", None, role=role)
        r = RedirectResponse(safe_next(next), status_code=303)
        https = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
        r.set_cookie(SESSION_COOKIE, make_session(e, role), max_age=SESSION_DAYS * 86400, httponly=True,
                     samesite="lax", secure=https)
        return r

    @app.get("/logout")
    def logout():
        r = RedirectResponse("/login", status_code=303)
        r.delete_cookie(SESSION_COOKIE)
        return r

    # ------------------------------------------------------------------ admin
    @app.get("/")
    def root():
        return RedirectResponse("/review", status_code=307)

    @app.get("/stats")
    def stats(e: Engine = Depends(admin)):
        with e.db.session() as s:
            intents: dict[str, int] = {}
            for (i,) in s.execute(select(Reply.intent)).all():
                intents[i or "unclassified"] = intents.get(i or "unclassified", 0) + 1
            pending = s.scalars(select(ScheduledAction).where(
                ScheduledAction.status.in_(["awaiting_approval", "pending"]))).all()
        return {"leads_by_status": e.db.status_counts(), "replies_by_intent": intents,
                "actions": {"awaiting_approval": sum(a.status == "awaiting_approval" for a in pending),
                            "scheduled": sum(a.status == "pending" for a in pending)},
                "circuit_open": e.db.kv_get("circuit_open"), "last_guardrails": e.db.kv_get("last_guardrails"),
                "copy_learnings": e.db.kv_get("copy_learnings", []), "claude_usage_this_process": e.brain.usage}

    @app.get("/report", response_class=HTMLResponse)
    def report(e: Engine = Depends(admin)):
        """The /stats numbers in plain words, with colours and bars, for people rather than programs."""
        now = e.now()
        counts = e.db.status_counts()
        total = sum(counts.values()) or 0
        with e.db.session() as s:
            intents: dict[str, int] = {}
            for (i,) in s.execute(select(Reply.intent)).all():
                intents[i or "OTHER"] = intents.get(i or "OTHER", 0) + 1
            waiting = s.scalar(select(func.count()).select_from(ScheduledAction)
                               .where(ScheduledAction.status == "awaiting_approval")) or 0
            sched = s.scalar(select(func.count()).select_from(ScheduledAction)
                             .where(ScheduledAction.status == "pending")) or 0
        breaker = e.db.kv_get("circuit_open")
        g = e.db.kv_get("last_guardrails") or {}
        learnings = e.db.kv_get("copy_learnings", []) or []
        u = e.brain.usage or {}
        n_replies = sum(intents.values())

        def bar(n: int, of: int, tone: str) -> str:
            pct = (100 * n / of) if of else 0
            return (f'<div class="rbar"><div class="rbar-track"><div class="rbar-fill" style="width:{pct:.1f}%;'
                    f'background:var(--{_TONE_VAR_NAME.get(tone, "slate")})"></div></div><span>{pct:.0f}%</span></div>')

        # 1) leads
        lead_rows = [[ui.status_badge(st), f'<b class="rnum">{n}</b>', bar(n, total, ui.STATUS.get(st, ("", "slate"))[1]),
                      f'<span class="small muted">{E(ui.STATUS.get(st, ("", "", ""))[2])}</span>',
                      f'<a class="btn btn-ghost btn-sm" href="/leads?status={quote(st)}">View {ui.icon("arrow-right", 14)}</a>']
                     for st, n in sorted(counts.items(), key=lambda kv: -kv[1])]
        leads_html = (ui.table(["Status", "Leads", "Share", "What it means", ""], lead_rows) if lead_rows
                      else f'<div class="card">{ui.empty("No leads yet", "Run sourcing to fill the pipeline.", "users")}</div>')
        # 2) replies
        rep_rows = [[ui.intent_badge(k), f'<b class="rnum">{n}</b>', bar(n, n_replies, ui.INTENT.get(k, ("", "slate"))[1]),
                     f'<span class="small muted">{E(_INTENT_HELP.get(k, ""))}</span>',
                     f'<a class="btn btn-ghost btn-sm" href="/replies?intent={quote(k)}">View {ui.icon("arrow-right", 14)}</a>']
                    for k, n in sorted(intents.items(), key=lambda kv: -kv[1])]
        reps_html = (ui.table(["Type", "Replies", "Share", "What happens", ""], rep_rows) if rep_rows
                     else f'<div class="card">{ui.empty("No replies yet", "Replies from prospects will be counted here.", "message")}</div>')
        # 3) health
        sent = g.get("sent") or 0
        min_sends = e.s.circuit_min_sends

        def rate_row(label: str, val: float, limit: float | None, help_txt: str) -> str:
            v = (val or 0) * 100
            if limit is None:
                verdict = ui.chip("For info", "slate")
            elif sent < min_sends:
                verdict = ui.chip("Not judged yet", "slate")
            else:
                verdict = ui.chip("OK", "green") if (val or 0) <= limit else ui.chip("Too high", "red")
            lim = f'<span class="small muted"> · limit {limit * 100:.1f}%</span>' if limit is not None else ""
            return (f'<div class="hrow"><div><b>{E(label)}</b><span class="small muted">{E(help_txt)}</span></div>'
                    f'<div class="hval"><b class="rnum">{v:.1f}%</b>{lim}</div><div>{verdict}</div></div>')
        breaker_html = (
            f'<div class="banner t-red" style="margin:0">{ui.icon("alert")}<div><b>Sending is paused.</b> '
            f'{E((breaker or {}).get("reason", ""))} Fix the problem, then reset the circuit breaker.</div></div>'
            if breaker else
            f'<div class="banner t-green" style="margin:0">{ui.icon("shield")}<div><b>All clear.</b> The circuit breaker is closed, '
            f'so nothing is blocking sending. It trips on its own if bounces or unsubscribes get too high.</div></div>')
        checked_at = g.get("at")
        try:
            checked_dt = datetime.fromisoformat(checked_at) if checked_at else None
        except ValueError:
            checked_dt = None
        win = (g.get("window") or "").split("..")
        win_txt = f"{_ist_date(win[0])} to {_ist_date(win[1])}" if len(win) == 2 else (g.get("window") or "-")
        judge = (f"Only {sent} email{'s' if sent != 1 else ''} sent in this period. The safety check needs at least "
                 f"{min_sends} before it can judge, so the rates below are not judged yet."
                 if sent < min_sends else f"{sent} emails sent in this period, enough to judge.")
        health_html = (
            f'<div class="card card-pad">{breaker_html}'
            f'<dl class="kv" style="margin-top:16px"><dt>Last checked</dt><dd>'
            f'{E(ui.when(checked_dt, ui.VIEWER_TZ)) + " " + E(ui.tz_label(ui.VIEWER_TZ)) + " · " + ui.rel(checked_dt, now) if checked_dt else "Never"}</dd>'
            f'<dt>Period checked</dt><dd>{E(win_txt)}</dd><dt>Emails sent</dt><dd>{sent}</dd></dl>'
            f'<p class="small muted" style="margin:12px 0 4px">{E(judge)}</p>'
            + rate_row("Bounce rate", g.get("bounce_rate"), e.s.bounce_rate_max, "Emails that came back because the address is wrong")
            + rate_row("Unsubscribe rate", g.get("unsub_rate"), e.s.unsub_rate_max, "People who asked to be removed")
            + rate_row("Reply rate", g.get("reply_rate"), None, "People who wrote back")
            + '</div>')
        # 4) learning
        lr = g.get("learning") or {}
        have, nxt = lr.get("have", 0) or 0, lr.get("next_at", 500) or 500
        pct = min(100, 100 * have / nxt) if nxt else 0
        learn_html = (
            f'<div class="card card-pad"><p style="margin:0 0 10px">Every <b>{nxt}</b> emails, Claude looks at which emails got '
            f'the most replies and writes new rules for future emails.</p>'
            f'<div class="rbar big"><div class="rbar-track"><div class="rbar-fill" style="width:{pct:.1f}%;background:var(--indigo)"></div></div>'
            f'<span>{have} / {nxt}</span></div>'
            f'<p class="small muted" style="margin:8px 0 0">{nxt - have} more emails until the next review.</p>'
            + ('<div class="field" style="margin-top:14px">Rules learned so far</div><ul style="margin:0;padding-left:18px">'
               + "".join(f"<li>{E(x)}</li>" for x in learnings) + "</ul>" if learnings
               else '<p class="small muted" style="margin:10px 0 0">No rules learned yet.</p>')
            + '</div>')
        # 5) claude
        calls = u.get("calls", 0)
        claude_html = (
            f'<div class="card card-pad"><div class="mini-stats">'
            f'<div><small>Calls to Claude</small><b>{calls}</b></div>'
            f'<div><small>Text sent to Claude</small><b>{u.get("input_tokens", 0):,}</b><span>tokens</span></div>'
            f'<div><small>Text Claude wrote</small><b>{u.get("output_tokens", 0):,}</b><span>tokens</span></div>'
            f'<div><small>Re-used (90% cheaper)</small><b>{u.get("cache_read_tokens", 0):,}</b><span>tokens</span></div></div>'
            f'<p class="small muted" style="margin:12px 0 0">Counts only what this server did since it was last started '
            f'(a token is about ¾ of a word). Commands run in a terminal are not included. '
            f'For the real bill, open <b>console.anthropic.com → Usage</b>.</p></div>')
        top = ('<div class="stats">'
               + ui.stat("Leads", total, "users", "indigo", "/leads", "All leads in the system")
               + ui.stat("Replies", n_replies, "message", "violet", "/replies", "From prospects")
               + ui.stat("Waiting for you", waiting, "check-circle", "amber", "/approvals", "Drafts to approve")
               + ui.stat("Scheduled", sched, "calendar", "blue", "/followups", "Follow-ups and sends")
               + ui.stat("Emails sent", sent, "send", "green", None, "In the last safety check")
               + ui.stat("Sending", "Paused" if breaker else "OK", "shield", "red" if breaker else "green", None, "Circuit breaker")
               + '</div>')
        body = (
            f'<div class="list-bar"><p class="sec-sub">A plain-English summary of everything the engine has done. '
            f'Updated live each time you open this page.</p>'
            f'<div class="actions"><button class="btn btn-ghost btn-sm" onclick="window.print()">{ui.icon("download", 14)} Print / save as PDF</button>'
            f'<a class="btn btn-ghost btn-sm" href="/stats" target="_blank" title="Machine-readable, for developers">'
            f'{ui.icon("external", 14)} JSON (developers)</a></div></div>'
            + top
            + ui.section("1. Leads by status", leads_html, count=total, sub="Where every lead is right now.")
            + ui.section("2. Replies by type", reps_html, count=n_replies, sub="How Claude understood each reply.")
            + ui.section("3. Sending health", health_html, sub="The daily safety check that protects your email domains.")
            + '<div class="grid-2" style="margin-top:28px;align-items:stretch"><div>'
            + ui.section("4. Learning", learn_html, sub="How Claude improves the emails over time.")
            + '</div><div>'
            + ui.section("5. Claude usage", claude_html, sub="Since the server was last restarted.")
            + '</div></div>')
        return page(e, title="Stats report", active="system", body=body)

    # ----------------------------------------------------------- dashboard
    @app.get("/review", response_class=HTMLResponse)
    def review(msg: str | None = None, tone: str = "green", e: Engine = Depends(admin)):
        tok = csrf_token(e)
        now = e.now()
        counts = e.db.status_counts()
        with e.db.session() as s:
            ready = s.scalars(select(Lead).where(Lead.status == LeadStatus.READY)
                              .order_by(desc(Lead.icp_score)).limit(100)).all()
            approvals = s.scalars(select(ScheduledAction).where(ScheduledAction.status == "awaiting_approval")
                                  .order_by(ScheduledAction.created_at)).all()
            appr = [(a, s.get(Lead, a.lead_id)) for a in approvals]
            appr.sort(key=lambda x: 0 if (x[1] and x[1].status == LeadStatus.HANDED_OFF) else 1)
            replies = s.execute(select(Reply, Lead).join(Lead, Reply.lead_id == Lead.id, isouter=True)
                                .order_by(desc(Reply.created_at)).limit(6)).all()
            s.scalar(select(func.count()).select_from(Reply)) or 0

            upcoming = s.scalars(select(ScheduledAction).where(ScheduledAction.status == "pending")
                                 .order_by(ScheduledAction.run_at).limit(3)).all()
            up = [(a, s.get(Lead, a.lead_id)) for a in upcoming]
            replied_leads = s.scalar(select(func.count(func.distinct(Reply.lead_id)))) or 0

            todo = [_todo_for(a, l, now) for a, l in appr if l]
            if ready:
                n = len(ready)
                todo.append(_todo("mail", "blue", f"{n} new lead{'s' if n != 1 else ''} to check",
                                  "Read the email Claude wrote · Push to start emailing, or Reject",
                                  "#ready", "Start"))
            todo_html = ("".join(todo) if todo else
                         f'<div class="done-all"><span class="todo-ic t-green">{ui.icon("check-circle", 20)}</span>'
                         f'<span class="todo-txt"><b>All caught up</b><small>Nothing needs you right now. '
                         f'New work shows up here by itself.</small></span></div>')

            total = sum(counts.values())
            low = counts.get(LeadStatus.DISCARDED_LOW_ICP, 0)
            emailed = sum(counts.get(x, 0) for x in (
                LeadStatus.QUEUED, LeadStatus.REPLIED, LeadStatus.INFO_REPLY_PENDING, LeadStatus.INFO_REPLIED,
                LeadStatus.OOO, LeadStatus.NOT_NOW, LeadStatus.REFERRAL, LeadStatus.HANDED_OFF,
                LeadStatus.DO_NOT_CONTACT, LeadStatus.BOUNCED))
            steps = [("Found", total, "Companies found by Apollo", "/leads", "slate", "search"),
                     ("Good fit", total - low, "Claude scored 7+ out of 10", "/leads", "blue", "target"),
                     ("Emailed", emailed, "Email sequence started", "/leads?status=QUEUED", "indigo", "send"),
                     ("Replied", replied_leads, "Wrote back to us", "/replies", "violet", "message"),
                     ("Want to talk", counts.get(LeadStatus.HANDED_OFF, 0), "Hot leads, ready for a call",
                      "/leads?status=HANDED_OFF", "green", "flame")]
            arrow = f'<span class="j-arrow">{ui.icon("arrow-right", 16)}</span>'
            journey = ('<div class="card"><div class="journey">' + arrow.join(
                f'<a class="j-step" href="{h}"><span class="j-ic t-{tn}">{ui.icon(ic, 22)}</span>'
                f'<span class="j-num">{n}</span><b>{E(lb)}</b><small>{E(hint)}</small></a>'
                for lb, n, hint, h, tn, ic in steps) + '</div>'
                f'<div class="j-foot"><span><i class="t-amber">{ui.icon("x", 12)}</i>{low} skipped · not a good fit</span>'
                f'<span><i class="t-red">{ui.icon("ban", 12)}</i>{counts.get(LeadStatus.DO_NOT_CONTACT, 0) + counts.get(LeadStatus.BOUNCED, 0)} '
                f'opted out or bounced</span><a href="/report">{ui.icon("activity", 14)} Full report {ui.icon("arrow-right", 13)}</a></div></div>')

            rep_html = _reply_list(replies[:4], now) if replies else ui.empty(
                "No replies yet", "When a prospect writes back, it shows up here.", "message")

            up_rows = []
            z = ZoneInfo(ui.VIEWER_TZ)
            now_ist = now.replace(tzinfo=timezone.utc).astimezone(z)
            hh, mm = (int(x) for x in e.s.sourcing_time.split(":")[:2])
            nxt = now_ist.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if now_ist >= nxt or e.db.kv_get("last_run_sourcing") == now_ist.date().isoformat():
                nxt += timedelta(days=1)
            nxt_utc = nxt.astimezone(timezone.utc).replace(tzinfo=None)
            up_rows.append(f'<div class="up-row"><span class="todo-ic t-blue" style="width:34px;height:34px">{ui.icon("search", 16)}</span>'
                           f'<span style="flex:1"><b>Find new leads</b><small>Daily sourcing · {ui.ago(nxt_utc, now)} IST</small></span></div>')
            for a, l in up:
                if not l:
                    continue
                what = {"reengage": "Follow-up email", SEQ: f"Email {a.payload.get('step', 1)}"}.get(a.kind, "Send approved reply")
                up_rows.append(f'<a class="up-row" href="/approvals/{a.id}"><span class="todo-ic t-indigo" style="width:34px;height:34px">'
                               f'{ui.icon("calendar" if a.kind == "reengage" else "send", 16)}</span>'
                               f'<span style="flex:1;min-width:0"><b>{E(what)} · {E(l.full_name or l.email)}</b>'
                               f'<small>{ui.ago(a.run_at, now)} IST · {E(ui.countdown(a.run_at, now))}</small></span></a>')
            up_html = f'<div class="card list">{"".join(up_rows)}</div>'

            hour = now_ist.hour
            greet = "Good morning" if hour < 12 else "Good afternoon" if hour < 17 else "Good evening"
            tags = [("Test mode: nothing is really sent" if e.s.dry_run else "Live: emails are being sent"),
                    ("You approve every reply" if not e.s.auto_reply_enabled else "Replies send automatically"),
                    ("Practice data" if e.s.mock_mode else "Real Apollo data")]
            hello = (f'<div class="hello"><div><h2>{greet}</h2>'
                     f'<p>{now_ist:%A}, {now_ist.day} {now_ist:%B %Y} · {now_ist.strftime("%I:%M %p").lstrip("0")} IST</p></div>'
                     f'<div class="hello-tags">{"".join(f"<span>{E(x)}</span>" for x in tags)}</div></div>')

            ready_html = "".join(_lead_card(l, tok, now, e.s.tz) for l in ready)

        body = (hello
                + ui.section("Your to-do", f'<div class="card list">{todo_html}</div>', count=len(todo),
                             sub="Only the things that need you. Click one to open it.")
                + ui.section("How it's going", journey, sub="Every lead moves left to right. Click a number to see those leads.")
                + '<div class="dash-2">'
                + ui.section("Latest replies", f'<div class="card list">{rep_html}</div>', sub="What prospects wrote back, newest first.",
                             action='<a class="btn btn-ghost btn-sm" href="/replies">See all</a>')
                + ui.section("Coming up", up_html, sub="What the engine does next, on its own.")
                + '</div>'
                + ('<div id="ready"></div>' + ui.section("New leads to check", f'<div class="stack">{ready_html}</div>',
                   count=len(ready), sub="Read each email. Push starts the email sequence; Reject drops the lead.")
                   if ready else ""))
        return page(e, title="Dashboard", active="dashboard", body=body, msg=msg, tone=tone)

    # ----------------------------------------------------------- leads
    @app.get("/leads", response_class=HTMLResponse)
    def leads(request: Request, status: str | None = None, q: str | None = None, sort: str = "updated", dir: str = "desc",
              msg: str | None = None, tone: str = "green", e: Engine = Depends(admin)):
        now = e.now()
        sort = sort if sort in _LEAD_SORTS else "updated"
        dir = "asc" if dir == "asc" else "desc"
        counts = e.db.status_counts()
        total = sum(counts.values())
        tok_fetch = csrf_token(e)
        cur_url = "/leads" + (("?" + request.url.query) if request.url.query else "")
        with e.db.session() as s:
            stmt = select(Lead).outerjoin(Company, Lead.company_id == Company.id)
            if status:
                stmt = stmt.where(Lead.status == status)
            if q:
                like = f"%{q.strip()}%"
                stmt = stmt.where(or_(Lead.email.ilike(like), Lead.first_name.ilike(like), Lead.last_name.ilike(like),
                                      Lead.title.ilike(like), Company.name.ilike(like), Company.domain.ilike(like)))
            rows = s.scalars(stmt.order_by(desc(Lead.updated_at)).limit(500)).all()
            # the next open follow-up per lead (drafted or scheduled)
            fu: dict[int, ScheduledAction] = {}
            for a in s.scalars(select(ScheduledAction).where(
                    ScheduledAction.kind == "reengage",
                    ScheduledAction.status.in_(["pending", "running", "awaiting_approval"]))
                    .order_by(ScheduledAction.run_at)):
                fu.setdefault(a.lead_id, a)
            rows = _sort_leads(rows, sort, dir, fu)
            table_rows = [[
                f'<input type=checkbox class="pick" name=ids value="{l.id}" aria-label="Select {E(l.email)}">',
                f'<a class="cell-person" href="/leads/{l.id}">{ui.avatar(l.full_name, l.email)}'
                f'<div><b>{E(l.full_name or l.email)}</b><span>{E(l.email)}</span></div></a>',
                f'{E(l.title or "-")}<div class="small muted">{E(l.company.name if l.company else "")}</div>',
                ui.status_badge(l.status),
                ui.score_ring(l.icp_score),
                E(ui.ANGLE.get(l.angle or "", (l.angle or "-").replace("_", " "))),
                _followup_cell(fu.get(l.id), ui.VIEWER_TZ, now),
                ui.ago(l.updated_at, now),
            ] for l in rows]

        def href(st: str | None = status, srt: str = sort, d: str = dir) -> str:
            params = [f"status={quote(st)}" if st else "", f"q={quote(q)}" if q else "",
                      "" if (srt, d) == ("updated", "desc") else f"sort={srt}&dir={d}"]
            params = [p for p in params if p]
            return "/leads" + ("?" + "&".join(params) if params else "")

        filt = [("All", None, total)] + [(ui.STATUS.get(k, (k,))[0], k, v) for k, v in
                                          sorted(counts.items(), key=lambda kv: -kv[1])]
        filters = '<div class="filters">' + "".join(
            f'<a class="filter{" on" if st == status else ""}" href="{E(href(st))}">{E(label)} <b>{n}</b></a>'
            for label, st, n in filt) + "</div>"
        opts = "".join(f'<option value="{k}"{" selected" if k == f"{sort}:{dir}" else ""}>{E(lbl)}</option>'
                       for k, lbl in _SORT_MENU)
        hidden = (f'<input type=hidden name=status value="{E(status)}">' if status else "") + \
                 (f'<input type=hidden name=q value="{E(q)}">' if q else "")
        sort_form = (f'<form class="sort-form" method=get action="/leads" onsubmit="var v=this.o.value.split(\':\');'
                     f'this.sort.value=v[0];this.dir.value=v[1]">{hidden}'
                     f'<input type=hidden name=sort value="{sort}"><input type=hidden name=dir value="{dir}">'
                     f'{ui.icon("sort", 15)}<span>Sort by</span>'
                     f'<select name=o aria-label="Sort leads" '
                     f'onchange="var v=this.value.split(\':\');this.form.sort.value=v[0];this.form.dir.value=v[1];this.form.submit()">'
                     f'{opts}</select></form>')
        head = (_fetch_panel(e, tok_fetch, now) +
                f'<div class="list-bar"><p class="sec-sub">Showing {len(table_rows)} lead(s)'
                f'{" matching <b>" + E(q) + "</b>" if q else ""}{". <a href=/leads>Clear search</a>" if q else ""}</p>'
                f'{sort_form}</div>')
        cols = [("Lead", "name"), ("Role / company", "company"), ("Status", "status"), ("Fit", "fit"),
                ("Angle", "angle"), ("Follow-up", "followup"), ("Updated", "updated")]
        heads = ['<input type=checkbox class="pick pick-all" aria-label="Select all">'] + \
                [ui.sort_head(lbl, key, sort, dir, lambda k, d: href(status, k, d)) for lbl, key in cols]
        bulk = (f'<form method=post action="/leads/delete" id="bulk">{ui.csrf_input(tok_fetch)}'
                f'<input type=hidden name=next value="{E(cur_url)}">'
                f'<div class="bulk-bar"><b><span data-picked>0</span> selected</b>'
                f'<button type=button class="btn btn-danger" data-open="bulk-del">{ui.icon("x", 16)} Delete selected</button></div>'
                + (ui.table([""] + [c[0] for c in cols], table_rows, head_html=heads)
                   if table_rows else f'<div class="card">{ui.empty("No leads here", "Try another filter or search.", "users")}</div>')
                + _delete_dialog("bulk-del", "Delete the selected leads?",
                                 '<p class="muted small"><b><span data-picked>0</span> lead(s)</b> will be removed for good.</p>', True)
                + '</form>')
        body = filters + head + bulk
        return page(e, title="Leads", active="leads", body=body, msg=msg, tone=tone)

    # ----------------------------------------------------------- follow-ups
    @app.get("/followups", response_class=HTMLResponse)
    def followups(dir: str = "asc", msg: str | None = None, tone: str = "green", e: Engine = Depends(admin)):
        now = e.now()
        dir = "desc" if dir == "desc" else "asc"
        with e.db.session() as s:
            acts = s.scalars(select(ScheduledAction).where(ScheduledAction.kind == "reengage")).all()
            items = [(a, s.get(Lead, a.lead_id)) for a in acts]
            items = [(a, l) for a, l in items if l]
            drafts = sorted([x for x in items if x[0].status == "awaiting_approval"], key=lambda x: x[0].run_at)
            due = sorted([x for x in items if x[0].status in ("pending", "running") and x[0].run_at <= now],
                         key=lambda x: x[0].run_at)
            upcoming = sorted([x for x in items if x[0].status in ("pending", "running") and x[0].run_at > now],
                              key=lambda x: x[0].run_at, reverse=dir == "desc")
            history = sorted([x for x in items if x[0].status in ("done", "failed", "cancelled", "rejected")],
                             key=lambda x: x[0].done_at or x[0].run_at, reverse=True)[:50]
            n_sent = sum(1 for a, _ in history if a.status == "done")
            n_cancel = sum(1 for a, _ in history if a.status in ("cancelled", "rejected"))
            nums = ('<div class="card numrow">'
                    + _num("To approve", len(drafts), "amber", "#drafts")
                    + _num("Due now", len(due), "red", "#due")
                    + _num("Upcoming", len(upcoming), "indigo", "#upcoming")
                    + _num("Sent", n_sent, "green", "#history")
                    + _num("Cancelled", n_cancel, "slate", "#history") + '</div>')
            draft_html = "".join(_todo_for(a, l, now) for a, l in drafts)
            due_html = "".join(_sched_row(a, l, now, ui.chip("Being written now", "red")) for a, l in due)
            up_html = "".join(_sched_row(a, l, now) for a, l in upcoming)
            hist_html = "".join(_sched_row(a, l, now, ui.action_badge(a.status), done=True) for a, l in history)
        flip = (f'<a class="btn btn-ghost btn-sm" href="/followups?dir={"asc" if dir == "desc" else "desc"}#upcoming">'
                f'{ui.icon("sort", 14)} {"Soonest first" if dir == "desc" else "Latest first"}</a>')
        approve_step = "" if e.s.auto_reply_enabled else '<em>→</em><span><i>4</i>You approve it</span>'
        body = (
            '<div class="howto"><span><i>1</i>Prospect says "not now" or is away</span><em>→</em>'
            '<span><i>2</i>Engine saves the date</span><em>→</em>'
            '<span><i>3</i>On that day Claude writes the email</span>' + approve_step
            + f'<em>→</em><span><i>{4 if e.s.auto_reply_enabled else 5}</i>Sent in the same email thread</span></div>'
            + nums
            + '<div id="drafts"></div>' + ui.section("Ready for your approval",
                f'<div class="card list">{draft_html}</div>' if draft_html else _all_clear(
                    "Nothing to approve right now", "When a follow-up date arrives, Claude's draft appears here."),
                count=len(drafts), sub="Claude wrote these on the date the prospect asked for. Read, edit if needed, then send.")
            + ('<div id="due"></div>' + ui.section("Due now", f'<div class="card list">{due_html}</div>', count=len(due),
                sub="The date has arrived. Claude writes these within a minute while the server is running.") if due else "")
            + '<div id="upcoming"></div>' + ui.section("Upcoming",
                f'<div class="card list">{up_html}</div>' if up_html else _all_clear(
                    "No follow-ups scheduled", "They appear when a prospect asks you to come back later.", "calendar"),
                count=len(upcoming), action=flip if len(upcoming) > 1 else "",
                sub="Times in IST. Each email reaches the prospect inside their own office hours.")
            + '<div id="history"></div>' + ui.section("History",
                f'<div class="card list">{hist_html}</div>' if hist_html else _all_clear(
                    "No history yet", "Sent and cancelled follow-ups are listed here.", "clock"),
                count=len(history), sub="Sent, cancelled or failed follow-ups, newest first.")
        )
        return page(e, title="Follow-ups", active="followups", body=body, msg=msg, tone=tone)

    @app.get("/api/notifications")
    def notifications(after: int = -1, e: Engine = Depends(admin)):
        """New things worth a pop-up (replies, emails sent, problems). after=-1 just returns the newest id, so a fresh
        tab starts quietly. Only the page's own script calls this; it needs the login cookie like every other page."""
        with e.db.session() as s:
            latest = s.scalar(select(func.max(AuditLog.id))) or 0
            if after < 0:
                return {"latest": latest, "items": []}
            rows = s.execute(select(AuditLog, Lead).outerjoin(Lead, Lead.id == AuditLog.lead_id)
                             .where(AuditLog.id > after, AuditLog.event.in_(list(_TOASTS)))
                             .order_by(AuditLog.id).limit(10)).all()
            items = []
            for a, lead in rows:
                who = (lead.full_name or lead.email) if lead else "a lead"
                title, text, tone, kind = _TOASTS[a.event](who, a.detail or {})
                url = f"/leads/{a.lead_id}" if a.lead_id else ("/leads" if a.event in ("sourcing_run", "import_finished") else "/system")
                items.append({"id": a.id, "title": title, "text": text, "tone": tone, "kind": kind, "url": url})
        return {"latest": latest, "items": items}

    # ----------------------------------------------------------- analytics
    def _analytics_data(e: Engine, range: str, frm: str | None, to: str | None):
        tz = ZoneInfo(ui.VIEWER_TZ)
        period, err = analytics.resolve_period(range, frm, to, tz, e.now())
        return period, err, analytics.compute(e, period)

    @app.get("/analytics", response_class=HTMLResponse)
    def analytics_page(range: str = "7d", frm: str | None = Query(None, alias="from"), to: str | None = None,
                       e: Engine = Depends(admin)):
        period, err, data = _analytics_data(e, range, frm, to)
        return page(e, title="Analytics", active="analytics",
                    body=analytics.render(data, period, csrf_token(e), err, e.s.dry_run))

    @app.get("/analytics/export")
    def analytics_export(range: str = "7d", frm: str | None = Query(None, alias="from"), to: str | None = None,
                         format: str = "xlsx", e: Engine = Depends(admin)):
        if VIEWER.get():
            raise HTTPException(403, "export is only for the admin login")
        period, _err, data = _analytics_data(e, range, frm, to)
        stamp = f"{period.first.isoformat()}_{period.last.isoformat()}"
        if format == "csv":
            return _download(analytics.export_csv(data, period), "text/csv; charset=utf-8", f"analytics-{stamp}.csv")
        return _download(analytics.export_xlsx(data, period),
                         "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", f"analytics-{stamp}.xlsx")

    @app.post("/leads/{lead_id}/meeting")
    def toggle_meeting(lead_id: int, booked: str = Form("1"), csrf: str = Form(""), e: Engine = Depends(admin)):
        check_csrf(e, csrf)
        with e.db.session() as s:
            lead = s.get(Lead, lead_id)
            if not lead:
                raise HTTPException(404)
            lead.meeting_booked_at = e.now() if booked == "1" else None
        e.db.audit("meeting_booked" if booked == "1" else "meeting_cleared", lead_id)
        return back(f"/leads/{lead_id}", "Meeting marked as booked. It counts in Analytics." if booked == "1"
                    else "Meeting mark removed.")

    # ----------------------------------------------------------- import / export
    def _download(content: bytes, ctype: str, filename: str) -> Response:
        return Response(content, media_type=ctype, headers={"Content-Disposition": f'attachment; filename="{filename}"',
                                                            "Cache-Control": "no-store"})

    @app.get("/leads/import", response_class=HTMLResponse)
    def import_form(msg: str | None = None, tone: str = "green", e: Engine = Depends(admin)):
        return page(e, title="Import leads", active="leads", body=leads_io.import_page(csrf_token(e), e.db.kv_get("import_last")),
                    msg=msg, tone=tone)

    @app.get("/leads/import/template.xlsx")
    def import_template_xlsx(e: Engine = Depends(admin)):
        return _download(leads_io.build_template_xlsx(),
                         "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "leads-template.xlsx")

    @app.get("/leads/import/template.csv")
    def import_template_csv(e: Engine = Depends(admin)):
        return _download(leads_io.build_template_csv(), "text/csv; charset=utf-8", "leads-template.csv")

    @app.post("/leads/import/check", response_class=HTMLResponse)
    async def import_check(request: Request, e: Engine = Depends(admin)):
        form = await request.form()
        check_csrf(e, str(form.get("csrf", "")))
        up = form.get("file")
        if up is None or not hasattr(up, "read"):
            return back("/leads/import", "Choose a file first.", "red")
        data = await up.read(leads_io.MAX_BYTES + 1)
        fname = getattr(up, "filename", "") or "upload"
        try:
            rows, ignored = leads_io.parse_upload(fname, data)
        except leads_io.ImportFileError as ex:
            return back("/leads/import", str(ex), "red")
        except Exception:
            log.exception("import file could not be read")
            return back("/leads/import", "This file could not be read. Download the template and try again.", "red")
        results = leads_io.validate_rows(e, rows)
        token = leads_io.new_token()
        e.db.kv_set("import_pending", {"token": token, "file": fname, "ignored": ignored, "results": results})
        return page(e, title="Check your file", active="leads",
                    body=leads_io.report_page(csrf_token(e), token, fname, results, ignored, e.s.icp_min_score))

    @app.post("/leads/import/confirm", response_class=HTMLResponse)
    def import_confirm(token: str = Form(""), csrf: str = Form(""), e: Engine = Depends(admin)):
        check_csrf(e, csrf)
        pend = e.db.kv_get("import_pending") or {}
        if not pend or not secrets.compare_digest(str(pend.get("token", "")), token):
            return back("/leads/import", "This check has expired or was already imported. Upload the file again.", "red")
        e.db.kv_set("import_pending", {})  # a second click cannot import twice
        # the data may have changed since the check: validate again, then save
        rows = [(r["row"], r["data"]) for r in pend["results"]]
        results = leads_io.validate_rows(e, rows)
        out = leads_io.apply_import(e, results)
        failed = [r for r in results if r["problems"]] + out["skipped"]
        new_ids = out["created"]
        with e.db.session() as s:
            need_ai = [i for i in new_ids if s.get(Lead, i).status == LeadStatus.NEW]
        e.db.kv_set("import_failed", {"token": token, "results": failed})
        e.db.kv_set("import_last", {"created": len(new_ids), "failed": len(failed), "file": pend.get("file")})
        e.db.audit("leads_imported", None, file=pend.get("file"), created=len(new_ids), failed=len(failed), claude_pending=len(need_ai))
        ai_started = bool(need_ai)
        prog = leads_io.progress_init(e, token, new_ids)
        if ai_started:
            threading.Thread(target=leads_io.run_ai_for, args=(e, need_ai, token), daemon=True, name="import-ai").start()
        return page(e, title="Import finished", active="leads",
                    body=leads_io.done_page(len(new_ids), failed, ai_started, len(need_ai), token, prog))

    @app.get("/leads/import/progress.json")
    def import_progress(token: str = "", e: Engine = Depends(admin)):
        prog = e.db.kv_get("import_progress") or {}
        if not prog or prog.get("token") != token:
            raise HTTPException(404, "no such import")
        return leads_io.progress_view(prog)

    @app.get("/leads/import/failed/{token}.csv")
    def import_failed(token: str, e: Engine = Depends(admin)):
        pend = e.db.kv_get("import_pending") or {}
        done = e.db.kv_get("import_failed") or {}
        src = pend if pend.get("token") == token else done if done.get("token") == token else None
        if not src:
            raise HTTPException(404, "expired: upload the file again")
        return _download(leads_io.failed_csv(src["results"]), "text/csv; charset=utf-8", "failed-rows.csv")

    @app.get("/leads/export")
    def export_leads(format: str = "xlsx", status: str | None = None, q: str | None = None, e: Engine = Depends(admin)):
        if VIEWER.get():
            raise HTTPException(403, "export is only for the admin login")
        content, ctype, fname = leads_io.export_leads(e, "csv" if format == "csv" else "xlsx", status or None, q or None)
        e.db.audit("leads_exported", None, format=format, status=status or "all")
        return _download(content, ctype, fname)

    @app.post("/leads/delete")
    def delete_leads_route(ids: list[int] = Form(default=[]), csrf: str = Form(""), next: str = Form(""),
                           e: Engine = Depends(admin)):
        check_csrf(e, csrf)
        if not ids:
            return back(safe_next(next, "/leads"), "Select at least one lead to delete.", "red")
        out = leads_io.delete_leads(e, ids)
        n = out["deleted"]
        dest = safe_next(next, "/leads")
        if dest.startswith("/leads/") and dest.split("?")[0].rstrip("/").split("/")[-1].isdigit():
            dest = "/leads"  # the lead page no longer exists
        return back(dest, f"{n} lead(s) deleted permanently." if n else "Nothing was deleted: the lead was already gone.",
                    "green" if n else "red")

    @app.get("/leads/{lead_id}", response_class=HTMLResponse)
    def lead_detail(lead_id: int, msg: str | None = None, tone: str = "green", e: Engine = Depends(admin)):
        tok = csrf_token(e)
        now = e.now()
        with e.db.session() as s:
            l = s.get(Lead, lead_id)
            if not l:
                raise HTTPException(404)
            comp = l.company
            cd = (comp.data if comp else {}) or {}
            reps = s.scalars(select(Reply).where(Reply.lead_id == l.id).order_by(desc(Reply.created_at))).all()
            audit = s.scalars(select(AuditLog).where(AuditLog.lead_id == l.id).order_by(desc(AuditLog.at)).limit(40)).all()
            acts = s.scalars(select(ScheduledAction).where(ScheduledAction.lead_id == l.id)
                             .order_by(desc(ScheduledAction.created_at))).all()
            thread = s.scalars(select(Message).where(Message.lead_id == l.id).order_by(Message.at, Message.id)).all()

            header = (f'<div class="card card-pad" style="display:flex;gap:16px;align-items:center;flex-wrap:wrap">'
                      f'{ui.avatar(l.full_name, l.email)}'
                      f'<div style="flex:1;min-width:200px"><h2 style="font-size:19px">{E(l.full_name or l.email)}</h2>'
                      f'<div class="muted">{E(l.title or "")}{" · " + E(comp.name) if comp and comp.name else ""}</div></div>'
                      f'<div class="actions" style="align-items:center">{ui.status_badge(l.status)} {ui.score_ring(l.icp_score)}</div></div>')
            actions = ""
            if l.status == LeadStatus.READY:
                actions = _push_reject_forms(l.id, tok, f"/leads/{l.id}", e.s.tz, now)
            copy = l.copy or {}
            emails = (f'<div class="card lead">{_email_tabs(l, copy)}'
                      f'{"<div class=lead-foot><span class=muted>Review the copy, then decide.</span>" + actions + "</div>" if actions else ""}</div>'
                      if copy.get("email_step_1") else
                      f'<div class="card">{ui.empty("No emails yet", "Claude writes the sequence once the lead passes the ICP check.", "mail")}</div>')
            qa = copy.get("qa_errors")
            qa_html = (f'<div class="banner t-red" style="margin-top:12px">{ui.icon("alert")}<div><b>QA failed:</b> '
                       f'{E("; ".join(qa))}</div></div>' if qa else "")
            rep_html = "".join(
                f'<div class="card card-pad" style="margin-bottom:10px"><div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap">'
                f'{ui.intent_badge(r.intent, r.confidence)}<span class="small muted">{ui.ago(r.created_at, now)}</span></div>'
                f'<blockquote class="quote" style="margin-top:10px">{E(r.text)}</blockquote>'
                f'{"<p class=small style=margin:8px_0_0>" + E((r.classification or {}).get("summary", "")) + "</p>" if (r.classification or {}).get("summary") else ""}</div>'
                for r in reps) or f'<div class="card">{ui.empty("No replies", "This lead has not replied yet.", "message")}</div>'
            act_html = "".join(_action_row(a, l.timezone, now) for a in acts)
            linkedin = f'<a href="{E(l.linkedin_url)}" target="_blank" rel="noopener">Profile {ui.icon("external", 13)}</a>' if l.linkedin_url else "-"
            details = (f'<div class="card card-pad"><h3 style="font-size:14px;margin-bottom:12px">Details</h3><dl class="kv">'
                       f'<dt>Email</dt><dd>{E(l.email)}</dd><dt>LinkedIn</dt><dd>{linkedin}</dd>'
                       f'<dt>Timezone</dt><dd>{E(l.timezone or "-")}</dd>'
                       f'<dt>Company</dt><dd>{E(comp.name if comp else "-")}</dd>'
                       f'<dt>Domain</dt><dd>{E(comp.domain if comp else "-")}</dd>'
                       f'<dt>Industry</dt><dd>{E(str(cd.get("industry") or "-"))}</dd>'
                       f'<dt>Employees</dt><dd>{E(str(cd.get("employees") or "-"))}</dd>'
                       f'<dt>Country</dt><dd>{E(str(cd.get("country") or "-"))}</dd>'
                       f'<dt>Angle</dt><dd>{E(ui.ANGLE.get(l.angle or "", l.angle or "-"))}</dd>'
                       f'<dt>Added</dt><dd>{ui.ago(l.created_at, now)}</dd></dl></div>')
            why = (f'<div class="card card-pad" style="margin-top:16px"><h3 style="font-size:14px;margin-bottom:8px">'
                   f'{ui.icon("sparkles", 16)} Why Claude scored it {l.icp_score if l.icp_score is not None else "-"}/10</h3>'
                   f'<p class="small" style="margin:0;color:var(--text-2)">{E(l.icp_reasoning or "Not scored yet.")}</p></div>')
            tl_items = [f'<li><b>{E(a.event.replace("_", " "))}</b> <span class="muted">· {ui.ago(a.at, now)}</span>'
                        f'{_audit_detail(a.detail)}</li>' for a in audit]
            tl = "".join(tl_items[:6])
            if len(tl_items) > 6:
                tl += (f'</ul><details class="fold-in"><summary>Show {len(tl_items) - 6} older</summary>'
                       f'<ul class=timeline>{"".join(tl_items[6:])}</ul></details><ul class=timeline style="display:none">')
            timeline = (f'<div class="card card-pad" style="margin-top:16px"><h3 style="font-size:14px;margin-bottom:12px">'
                        f'Activity</h3>{"<ul class=timeline>" + tl + "</ul>" if tl else "<p class=muted>No activity yet.</p>"}</div>')
            convo = _conversation(l, thread, tok, now, reps)
        rows = [_action_row(a, l.timezone, now) for a in acts]
        more = (f'<details class="fold-in"><summary>Show {len(rows) - 2} more</summary>'
                f'<div class="card list">{"".join(rows[2:])}</div></details>') if len(rows) > 2 else ""
        acts_html = ui.section("Actions", f'<div class="card list">{"".join(rows[:2])}</div>{more}',
                               count=len(rows)) if rows else ""
        if l.status == LeadStatus.READY:  # still needs a decision: the drafts come first
            seq = ui.section("Review the emails", emails + qa_html)
        elif copy.get("email_step_1"):
            seq = ui.section("Email sequence", emails + qa_html, sub="The 3 emails and the LinkedIn note written for this lead.")
        else:
            seq = ""
        main = seq + acts_html + convo
        n_out = sum(1 for m in thread if m.direction == "out") if thread else 0
        danger = _meeting_card(l, tok, ui.VIEWER_TZ) + _delete_card(l, tok, n_out, len(reps))
        body = (f'<a class="back" href="/leads">{ui.icon("arrow-left", 15)} All leads</a>{header}'
                f'<div class="grid-2" style="margin-top:20px"><div>{main}</div>'
                f'<div>{details}{why}{timeline}{danger}</div></div>')
        return page(e, title=l.full_name or "Lead", active="leads", body=body, msg=msg, tone=tone)

    @app.post("/leads/{lead_id}/push")
    def push(lead_id: int, csrf: str = Form(""), next: str = Form(""), when: str = Form("asap"), send_at: str = Form(""),
             cc: str = Form(""), e: Engine = Depends(admin)):
        check_csrf(e, csrf)
        dest = safe_next(next)
        with e.db.session() as s:
            lead_email = (s.get(Lead, lead_id).email if s.get(Lead, lead_id) else "")
        try:
            cc_list = parse_cc(cc, exclude=(lead_email,))
        except ValueError as ex:
            return back(dest, str(ex), "red")
        chosen = None
        if when == "at":
            try:
                local = datetime.strptime(send_at, "%Y-%m-%dT%H:%M").replace(tzinfo=e.s.tz)
            except ValueError:
                return back(dest, "Pick a valid date and time for the first email.", "red")
            chosen = local.astimezone(timezone.utc).replace(tzinfo=None)
            if chosen < e.now() - timedelta(minutes=1):
                return back(dest, "That time has already passed. Pick a time in the future.", "red")
            if chosen > e.now() + timedelta(days=60):
                return back(dest, "Pick a date within the next 60 days.", "red")
        if not e.s.mock_mode and not (e.s.zoho_refresh_token and e.s.zoho_from_email):
            return back(dest, "Can't start emailing yet: connect Zoho Mail in .env first (see README).", "red")
        try:
            aid = push_lead(e, lead_id, chosen, cc_list)
        except Exception as ex:  # surface API/state errors to the user instead of a 500
            log.exception("push failed")
            return back(dest, f"Push failed: {ex}", "red")
        with e.db.session() as s:
            first_at = s.get(ScheduledAction, aid).run_at
        return back(dest, f"Email sequence scheduled. Email 1 will go out {ui.ago_text(first_at, e.now())} IST." + (" (test mode: nothing is really sent)" if e.s.dry_run else ""))

    @app.post("/leads/fetch")
    def fetch_leads(count: int = Form(5), csrf: str = Form(""), e: Engine = Depends(admin)):
        check_csrf(e, csrf)
        n = max(1, min(int(count), MAX_MANUAL_FETCH))
        if not e.s.mock_mode and not e.s.apollo_api_key:
            return back("/leads", "Apollo is not connected: add APOLLO_API_KEY to .env first.", "red")
        if (e.db.kv_get("manual_fetch") or {}).get("state") == "running":
            return back("/leads", "A fetch is already running. Wait for it to finish.", "red")
        if e.db.kv_get("circuit_open"):
            return back("/leads", "Sending is paused by the circuit breaker; fix deliverability before finding more leads.", "red")

        def work() -> None:
            try:
                manual_fetch(e, n)
            except Exception:  # already logged and stored by manual_fetch
                pass

        threading.Thread(target=work, daemon=True, name="manual-fetch").start()
        return back("/leads", f"Fetching up to {n} lead(s) from Apollo in the background. You will get a notification when it is done.")

    @app.post("/leads/{lead_id}/email")
    def manual_email(lead_id: int, csrf: str = Form(""), subject: str = Form(""), body: str = Form(""),
                     cc: str = Form(""), e: Engine = Depends(admin)):
        check_csrf(e, csrf)
        dest = f"/leads/{lead_id}"
        try:
            r = send_manual_email(e, lead_id, subject, body, cc)
        except ValueError as ex:
            return back(dest, str(ex), "red")
        except Exception as ex:  # Zoho problem etc.: say so instead of a 500, and nothing is recorded as sent
            log.exception("manual email failed")
            return back(dest, f"The email could not be sent: {ex}", "red")
        return back(dest, "Test mode: the email was NOT really sent." if r["dry_run"]
                    else "Email sent. You own this conversation now; their replies will appear below.")

    @app.post("/leads/{lead_id}/reject")
    def reject_lead(lead_id: int, csrf: str = Form(""), next: str = Form(""), e: Engine = Depends(admin)):
        check_csrf(e, csrf)
        with e.db.session() as s:
            lead = s.get(Lead, lead_id)
            if lead and lead.status == LeadStatus.READY:
                lead.status = LeadStatus.REJECTED
        e.db.audit("rejected_in_review", lead_id)
        return back(safe_next(next), "Lead rejected. It won't be contacted.")

    # ----------------------------------------------------------- approvals
    @app.get("/approvals", response_class=HTMLResponse)
    def approvals_list(msg: str | None = None, tone: str = "green", e: Engine = Depends(admin)):
        now = e.now()
        with e.db.session() as s:
            waiting = s.scalars(select(ScheduledAction).where(ScheduledAction.status == "awaiting_approval",
                                                              ScheduledAction.kind != "reengage")
                                .order_by(ScheduledAction.created_at)).all()
            appr = [(a, s.get(Lead, a.lead_id)) for a in waiting]
            fu_wait = s.scalar(select(func.count()).select_from(ScheduledAction).where(
                ScheduledAction.kind == "reengage", ScheduledAction.status == "awaiting_approval")) or 0
            fu_sched = s.scalar(select(func.count()).select_from(ScheduledAction).where(
                ScheduledAction.kind == "reengage", ScheduledAction.status.in_(["pending", "running"]))) or 0
            appr.sort(key=lambda x: 0 if (x[1] and x[1].status == LeadStatus.HANDED_OFF) else 1)
            sched = s.scalars(select(ScheduledAction).where(ScheduledAction.status.in_(["pending", "running"]),
                                                            ScheduledAction.kind == "send_reply")
                              .order_by(ScheduledAction.run_at).limit(50)).all()
            last_msg = {}
            for a, l in appr:
                if l and l.id not in last_msg:
                    r = s.scalars(select(Reply).where(Reply.lead_id == l.id).order_by(desc(Reply.created_at))).first()
                    last_msg[l.id] = r.text if r else ""
            appr_html = "".join(_todo_for(a, l, now, last_msg.get(l.id, "")) for a, l in appr if l)
            sched_html = ""
            for a in sched:
                sl = s.get(Lead, a.lead_id)
                if not sl:
                    continue
                if a.payload.get("human_approved"):
                    tag = ui.chip("Approved by you", "green")
                elif a.kind == "reengage" and not e.s.auto_reply_enabled:
                    tag = ui.chip("Draft comes to you first", "amber")
                else:
                    tag = ui.chip("Automatic", "slate")
                sched_html += _sched_row(a, sl, now, tag)
        n_sched = sched_html.count('class="srow"')
        fu_note = ""
        if fu_wait or fu_sched:
            bits = ([f"{fu_wait} draft{'s' if fu_wait != 1 else ''} to approve"] if fu_wait else []) + \
                   ([f"{fu_sched} scheduled"] if fu_sched else [])
            fu_note = (f'<a class="todo card" href="/followups" style="margin-bottom:24px">'
                       f'<span class="todo-ic t-indigo">{ui.icon("calendar", 20)}</span>'
                       f'<span class="todo-txt"><b>Follow-ups have their own page</b>'
                       f'<small>{E(" · ".join(bits))}</small></span>'
                       f'<span class="btn btn-ghost btn-sm">Open Follow-ups {ui.icon("arrow-right", 14)}</span></a>')
        body = ('<p class="sec-sub" style="margin:0 0 20px;font-size:13.5px">Replies to prospects\' messages. Claude writes, you decide. '
                '<b>Nothing is sent until you open it and press Send.</b> Hot leads are always on top.</p>' + fu_note
                + ui.section("Waiting for you", f'<div class="card list">{appr_html}</div>' if appr_html else _all_clear(
                    "All caught up", "No replies are waiting for you."),
                    count=len(appr), sub="Click one to read what they wrote and what Claude suggests.")
                + ui.section("Scheduled to send", f'<div class="card list">{sched_html}</div>' if sched_html else _all_clear(
                    "Nothing scheduled", "Approved replies wait here until it is office hours for the prospect.", "clock"),
                    count=n_sched, sub="Times in IST. Each email reaches the prospect inside their own office hours."))
        return page(e, title="Approvals", active="approvals", body=body, msg=msg, tone=tone)

    @app.get("/approvals/{action_id}", response_class=HTMLResponse)
    def approval_page(action_id: int, e: Engine = Depends(admin)):
        now = e.now()
        with e.db.session() as s:
            a = s.get(ScheduledAction, action_id)
            if not a:
                raise HTTPException(404)
            lead = s.get(Lead, a.lead_id)
            last = s.scalars(select(Reply).where(Reply.lead_id == lead.id).order_by(desc(Reply.created_at))).first()
            cls = (last.classification if last else {}) or {}
            comp = lead.company
            body_txt = a.payload.get("body", "")
            subject = a.payload.get("subject", "")
            status = a.status
            flags = a.payload.get("flags") or []
            hot = lead.status == LeadStatus.HANDED_OFF
            questions = cls.get("questions") or []
            kind, lead_tz = a.kind, lead.timezone
            run_at, created_at, done_at = a.run_at, a.created_at, a.done_at
            attempts, last_error = a.attempts, a.last_error
            reason = a.payload.get("reason") or a.payload.get("note") or ""
            human_ok = a.payload.get("human_approved", False)
            who = (f'<div class="card card-pad"><div style="display:flex;gap:12px;align-items:center">'
                   f'{ui.avatar(lead.full_name, lead.email)}<div style="min-width:0"><b>{E(lead.full_name or lead.email)}</b>'
                   f'<div class="small muted">{E(lead.title or "")}{" · " + E(comp.name) if comp and comp.name else ""}</div></div></div>'
                   f'<dl class="kv" style="margin-top:14px"><dt>Email</dt><dd>{E(lead.email)}</dd>'
                   f'<dt>Status</dt><dd>{ui.status_badge(lead.status)}</dd><dt>Fit</dt><dd>{ui.score_ring(lead.icp_score)}</dd></dl>'
                   f'<a class="btn btn-ghost btn-sm" style="margin-top:14px;width:100%" href="/leads/{lead.id}">Open lead</a></div>')
            claude = (f'<div class="card card-pad" style="margin-top:16px"><h3 style="font-size:14px;margin-bottom:10px">'
                      f'{ui.icon("sparkles", 16)} Claude\'s read</h3>'
                      f'<div>{ui.intent_badge(cls.get("intent"), cls.get("confidence"))}</div>'
                      f'<p class="small" style="margin:10px 0 0;color:var(--text-2)">{E(cls.get("summary", ""))}</p>'
                      + ('<div class="field" style="margin-top:12px">Questions asked</div><ul class="small" style="margin:0;padding-left:18px">'
                         + "".join(f"<li>{E(q)}</li>" for q in questions) + "</ul>" if questions else "")
                      + ('<div class="field" style="margin-top:12px">Flags</div><div class="flag-list">'
                         + "".join(ui.chip(f, "amber") for f in flags) + "</div>" if flags else "") + "</div>")
            msg_html = (f'<div class="card card-pad"><div class="field">Their message · {ui.ago(last.created_at, now) if last else ""}</div>'
                        f'<blockquote class="quote">{E(last.text if last else "")}</blockquote></div>')
        hot_banner = (f'<div class="banner t-green">{ui.icon("flame")}<div><b>Hot lead.</b> They want to talk. '
                      f'This thread is locked from automation, so reply personally and quickly.</div></div>' if hot else "")
        flag_banner = (f'<div class="banner t-amber">{ui.icon("alert")}<div><b>Check carefully:</b> '
                       f'{E(", ".join(flags))}. Claude only answers from the knowledge base; anything outside it needs you.</div></div>'
                       if flags else "")
        if status == "awaiting_approval":
            editor = (f'<form method=post class="card card-pad editor">{ui.csrf_input(csrf_token(e))}'
                      f'<div class="field">Subject</div><div style="margin-bottom:14px;font-weight:600">{E(subject) or "<span class=muted>(same thread)</span>"}</div>'
                      f'<div class="field">Reply draft · edit freely before sending</div>'
                      f'<textarea name=body id="draft" data-count="wc">{E(body_txt)}</textarea>'
                      f'<div class="editor-bar"><span class="small muted" id="wc"></span><div class="actions">'
                      f'<button class="btn btn-danger" name=action value=reject data-confirm="Reject this draft? Nothing will be sent.">'
                      f'{ui.icon("x", 16)} Reject</button>'
                      f'<button class="btn btn-success" name=action value=approve>{ui.icon("send", 16)} Approve &amp; send</button>'
                      f'</div></div><p class="small muted" style="margin:10px 0 0">Sends in the prospect\'s business hours, '
                      f'after a short delay, in the same email thread.</p></form>')
        else:
            editor = _action_detail(e, csrf_token(e), kind=kind, status=status, run_at=run_at, created_at=created_at,
                                    done_at=done_at, lead_tz=lead_tz, now=now, reason=reason, subject=subject,
                                    body_txt=body_txt, attempts=attempts, last_error=last_error, human_ok=human_ok)
        body = (f'<a class="back" href="/approvals">{ui.icon("arrow-left", 15)} Approvals</a>{hot_banner}{flag_banner}'
                f'<div class="grid-2"><div>{msg_html}<div style="height:16px"></div>{editor}</div><div>{who}{claude}</div></div>')
        title = f"Approval #{action_id}" if status == "awaiting_approval" else f"{ui.action_title(kind)} #{action_id}"
        return page(e, title=title, active="approvals", body=body)

    @app.post("/approvals/{action_id}")
    def approval_submit(action_id: int, action: str = Form(...), body: str = Form(""), csrf: str = Form(""),
                        e: Engine = Depends(admin)):
        check_csrf(e, csrf)
        with e.db.session() as s:
            a = s.get(ScheduledAction, action_id)
            was_scheduled = bool(a and a.status == "pending")
            lead_id = a.lead_id if a else None
        if action == "cancel" and was_scheduled:
            reject_action(e, action_id)
            return back(f"/leads/{lead_id}", "Follow-up cancelled. Nothing will be sent.")
        try:
            if action == "approve":
                approve_action(e, action_id, body)
            else:
                reject_action(e, action_id)
        except ValueError as ex:
            raise HTTPException(400, str(ex))
        return back("/review", "Reply approved. It will go out in their business hours." if action == "approve"
                    else "Draft rejected. Nothing was sent.")

    # ----------------------------------------------------------- replies
    @app.get("/replies", response_class=HTMLResponse)
    def replies_page(intent: str | None = None, step: str | None = None, q: str | None = None, e: Engine = Depends(admin)):
        now = e.now()
        with e.db.session() as s:
            all_counts = dict(s.execute(select(Reply.intent, func.count()).group_by(Reply.intent)).all())
            stmt = select(Reply, Lead).join(Lead, Reply.lead_id == Lead.id, isouter=True)
            if intent:
                stmt = stmt.where(Reply.intent == intent)
            if q:
                stmt = stmt.where(Reply.text.ilike(f"%{q.strip()}%"))
            rows = s.execute(stmt.order_by(desc(Reply.created_at)).limit(300)).all()
            # the action each reply produced (draft, follow-up, ...), matched on the reply's email id
            by_reply: dict[str, ScheduledAction] = {}
            for a in s.scalars(select(ScheduledAction).order_by(ScheduledAction.id)):
                if a.payload.get("reply_to"):
                    by_reply[a.payload["reply_to"]] = a
            items = []
            for r, l in rows:
                html_next, bucket = _reply_next(r, l, by_reply.get(r.email_id or ""), now, e.s.dry_run)
                items.append((r, l, html_next, bucket))
            buckets = {"you": 0, "scheduled": 0, "done": 0, "closed": 0}
            for *_, b in items:
                buckets[b] += 1
            if step in buckets:
                items = [x for x in items if x[3] == step]
            table_rows = [[
                (f'<a class="cell-person" href="/leads/{l.id}">{ui.avatar(l.full_name, l.email)}<div><b>{E(l.full_name or l.email)}</b>'
                 f'<span>{E(l.company.name if l.company else l.email)}</span></div></a>' if l else "?"),
                ui.intent_badge(r.intent, r.confidence),
                (f'<div class="reply-msg"><div class="clip">"{E(r.text)}"</div>'
                 + (f'<span class="small muted clip">{ui.icon("sparkles", 12)} {E((r.classification or {}).get("summary", ""))}</span>'
                    if (r.classification or {}).get("summary") else "") + '</div>'),
                nxt,
                ui.ago(r.created_at, now),
            ] for r, l, nxt, _ in items]
        total = sum(all_counts.values())

        def href(i: str | None = intent, st: str | None = step) -> str:
            qs = "&".join(p for p in (f"intent={quote(i)}" if i else "", f"step={st}" if st else "") if p)
            return "/replies" + ("?" + qs if qs else "")
        steps = [("you", "Needs you", "amber", "alert"), ("scheduled", "Scheduled", "blue", "calendar"),
                 ("done", "Done", "green", "check-circle"), ("closed", "Closed", "slate", "ban")]
        summary = '<div class="step-bar">' + "".join(
            f'<a class="step-pill t-{tone}{" on" if step == k else ""}" href="{E(href(intent, None if step == k else k))}">'
            f'{ui.icon(ic, 15)}<span>{E(lbl)}</span><b>{buckets[k]}</b></a>' for k, lbl, tone, ic in steps) + '</div>'
        filt = [("All", None, total)] + [(ui.INTENT.get(k or "", ((k or "Unclassified"),))[0], k, v)
                                          for k, v in sorted(all_counts.items(), key=lambda kv: -kv[1]) if k]
        filters = '<div class="filters">' + "".join(
            f'<a class="filter{" on" if k == intent else ""}" href="{E(href(k, step))}">{E(label)} <b>{n}</b></a>'
            for label, k, n in filt) + "</div>"
        intro = ('<p class="sec-sub" style="margin:0 0 14px">Every reply from a prospect, what Claude understood, '
                 'and what happens next. Click a card below to show only those.</p>')
        body = intro + summary + filters + (
            ui.table(["From", "Type", "Their message", "Next step", "When"], table_rows) if table_rows
            else f'<div class="card">{ui.empty("No replies here", "Try another filter. Replies appear here within a couple of minutes of reaching your Zoho inbox.", "message")}</div>')
        return page(e, title="Replies", active="replies", body=body)

    # ----------------------------------------------------------- system
    @app.get("/system", response_class=HTMLResponse)
    def system(msg: str | None = None, tone: str = "green", e: Engine = Depends(admin)):
        sset = e.s
        g = e.db.kv_get("last_guardrails") or {}
        learnings = e.db.kv_get("copy_learnings", []) or []
        breaker = e.db.kv_get("circuit_open")
        icp = e.s.icp or {}
        ap = icp.get("apollo", {})
        with e.db.session() as s:
            n_supp = s.scalar(select(func.count()).select_from(Suppression)) or 0
            n_comp = s.scalar(select(func.count()).select_from(Company)) or 0

        def onoff(v: bool, on: str, off: str, on_tone: str = "green", off_tone: str = "blue") -> str:
            return ui.chip(on if v else off, on_tone if v else off_tone)

        switches = (f'<div class="card card-pad"><h3 style="font-size:14px;margin-bottom:12px">{ui.icon("shield", 16)} Safety switches</h3>'
                    f'<dl class="kv"><dt>Sending</dt><dd>{onoff(not sset.dry_run, "Live: emails are sent", "Dry run", "green", "blue")}</dd>'
                    f'<dt>Auto-reply</dt><dd>{onoff(sset.auto_reply_enabled, "On", "Needs approval", "green", "blue")}</dd>'
                    f'<dt>Data sources</dt><dd>{onoff(not sset.mock_mode, "Live APIs", "Mock data", "green", "amber")}</dd>'
                    f'<dt>Circuit breaker</dt><dd>{ui.chip("OPEN: " + breaker.get("reason", ""), "red") if breaker else ui.chip("Closed (healthy)", "green")}</dd></dl>'
                    f'<p class="small muted" style="margin:12px 0 0">Change these in <code>.env</code>, then restart the server.</p></div>')
        schedule = (f'<div class="card card-pad"><h3 style="font-size:14px;margin-bottom:12px">{ui.icon("clock", 16)} Schedule</h3>'
                    f'<dl class="kv"><dt>Daily sourcing</dt><dd>{E(ui.clock12(sset.sourcing_time))} {E(ui.tz_label(sset.schedule_timezone))} daily <span class="muted small">({E(sset.schedule_timezone)})</span></dd>'
                    f'<dt>Guardrails</dt><dd>{E(ui.clock12(sset.guardrails_time))} {E(ui.tz_label(sset.schedule_timezone))} daily</dd>'
                    f'<dt>Emails go out</dt><dd>{E(ui.hours12(sset.business_hours))} in each prospect&#39;s own time <span class="muted small">(unknown: {E(sset.default_timezone)})</span></dd>'
                    f'<dt>Lead buffer</dt><dd>{sset.daily_new_leads} uncontacted leads</dd>'
                    f'<dt>Min ICP score</dt><dd>{sset.icp_min_score}/10</dd>'
                    f'<dt>Last sourcing</dt><dd>{E(_ist_date(e.db.kv_get("last_run_sourcing")))}</dd></dl></div>')
        poll = e.db.kv_get("last_inbox_poll")
        cs = cap_status(e)
        zoho_ok = e.s.mock_mode or bool(e.s.zoho_refresh_token and e.s.zoho_from_email)
        mailcard = (f'<div class="card card-pad"><h3 style="font-size:14px;margin-bottom:12px">{ui.icon("mail", 16)} Email sending (Zoho Mail)</h3>'
                    f'<dl class="kv"><dt>Connection</dt><dd>{ui.chip("Connected", "green") if zoho_ok else ui.chip("Not set up (see README)", "red")}</dd>'
                    f'<dt>Sends from</dt><dd>{E(e.s.zoho_from_email or "-")}</dd>'
                    f'<dt>Today&#39;s cap</dt><dd>{cs["sent"]} sent of {cs["cap"]}, {cs["remaining"]} left'
                    f'{" (" + str(cs["reserved_followups"]) + " kept for follow-ups due today)" if cs["reserved_followups"] else ""}'
                    f' <span class="muted small">tomorrow {cs["cap_tomorrow"]}; starts at {sset.warmup_start}, '
                    f'+{sset.warmup_increment} every {sset.warmup_increment_every_days} days, max {sset.daily_cap_max}'
                    f'{"; day 1 was " + E(cs["day_one"]) if cs["day_one"] else "; day 1 = first real send"}</span></dd>'
                    f'<dt>Sequence</dt><dd>3 emails, {sset.sequence_delays_days[0]} then {sset.sequence_delays_days[1]} business days apart; stops when they reply</dd>'
                    f'<dt>Inbox checked</dt><dd>{E(ui.ago(datetime.fromisoformat(poll), e.now()) + " IST") if poll else "not yet"} '
                    f'<span class="muted small">(every {sset.inbox_poll_seconds} seconds)</span></dd></dl></div>')
        gd = (f'<div class="card card-pad"><h3 style="font-size:14px;margin-bottom:12px">{ui.icon("activity", 16)} Deliverability (last check)</h3>'
              f'<dl class="kv"><dt>Window</dt><dd>{E(" to ".join(_ist_date(x) for x in str(g.get("window") or "-").split("..")))}</dd><dt>Sent</dt><dd>{E(str(g.get("sent", 0)))}</dd>'
              f'<dt>Bounce rate</dt><dd>{(g.get("bounce_rate") or 0) * 100:.1f}% <span class="muted small">(max {sset.bounce_rate_max * 100:.1f}%)</span></dd>'
              f'<dt>Unsubscribe rate</dt><dd>{(g.get("unsub_rate") or 0) * 100:.1f}% <span class="muted small">(max {sset.unsub_rate_max * 100:.1f}%)</span></dd>'
              f'<dt>Reply rate</dt><dd>{(g.get("reply_rate") or 0) * 100:.1f}%</dd></dl>'
              f'{"<p class=small muted style=margin:12px_0_0>" + E(g["note"]) + "</p>" if g.get("note") else ""}</div>')
        u = e.brain.usage or {}
        usage = (f'<div class="card card-pad"><h3 style="font-size:14px;margin-bottom:12px">{ui.icon("sparkles", 16)} Claude (since restart)</h3>'
                 f'<dl class="kv"><dt>Calls</dt><dd>{u.get("calls", 0)}</dd><dt>Input tokens</dt><dd>{u.get("input_tokens", 0):,}</dd>'
                 f'<dt>Output tokens</dt><dd>{u.get("output_tokens", 0):,}</dd><dt>Cache reads</dt><dd>{u.get("cache_read_tokens", 0):,}</dd>'
                 f'<dt>Models</dt><dd>{E(sset.model_fast)} · {E(sset.model_writer)}</dd></dl></div>')
        orgf = ap.get("organization_filters", {})
        titles = ap.get("person_filters", {}).get("person_titles", [])
        target = (f'<div class="card card-pad"><h3 style="font-size:14px;margin-bottom:12px">{ui.icon("target", 16)} Targeting</h3>'
                  f'<dl class="kv"><dt>Offer</dt><dd>{E((sset.offer or {}).get("one_liner", "-"))}</dd>'
                  f'<dt>Countries</dt><dd class="pill-list">{"".join(ui.chip(c, "indigo") for c in orgf.get("organization_locations", [])) or "-"}</dd>'
                  f'<dt>Company size</dt><dd class="pill-list">{"".join(ui.chip(r.replace(",", "–"), "slate") for r in orgf.get("organization_num_employees_ranges", [])) or "-"}</dd>'
                  f'<dt>Titles</dt><dd class="pill-list">{"".join(ui.chip(t, "violet") for t in titles) or "-"}</dd>'
                  f'<dt>Excluded</dt><dd class="pill-list">{"".join(ui.chip(c, "red") for c in ap.get("exclude_countries", [])) or "-"}</dd>'
                  f'<dt>Suppressed</dt><dd>{n_supp} emails/domains</dd><dt>Companies seen</dt><dd>{n_comp}</dd></dl>'
                  f'<p class="small muted" style="margin:12px 0 0">Edit in <code>config/icp.yaml</code>.</p></div>')
        learn = (f'<div class="card card-pad"><h3 style="font-size:14px;margin-bottom:12px">{ui.icon("sparkles", 16)} Copy learnings</h3>'
                 + ("<ul class=small style='margin:0;padding-left:18px'>" + "".join(f"<li>{E(x)}</li>" for x in learnings) + "</ul>"
                    if learnings else "<p class='small muted' style='margin:0'>Claude writes new copy rules after enough sends "
                                      f"(every {sset.learning_every_n_sends} sends).</p>") + "</div>")
        tools = ('<div class="actions"><a class="btn btn-ghost" href="/linkedin-tasks.csv">' + ui.icon("download", 16)
                 + ' LinkedIn tasks (CSV)</a><a class="btn btn-ghost" href="/report">' + ui.icon("activity", 16)
                 + ' Stats report</a></div>'
                 '<p class="small muted" style="margin:10px 0 0"><b>LinkedIn tasks</b>: a spreadsheet of people to connect with '
                 'on LinkedIn by hand, with the note Claude wrote for each. <b>Stats report</b>: every number in plain words '
                 '(developers can still get the <a href="/stats" target="_blank">raw JSON</a>).</p>')
        review_rows = send_guard.needs_review(e)
        review = ""
        if review_rows:
            tok = csrf_token(e)
            items = "".join(
                f'<li style="margin-bottom:10px"><b>{E(c.key)}</b> <span class="muted small">{E(str(c.created_at)[:16])} UTC: '
                f'{E((c.error or "")[:200])}</span><div class="actions" style="margin-top:6px">'
                f'<form method=post action="/system/sends/{c.id}">{ui.csrf_input(tok)}<input type=hidden name=sent value=1>'
                f'<button class="btn btn-ghost">It is in the Sent folder (keep as sent)</button></form>'
                f'<form method=post action="/system/sends/{c.id}">{ui.csrf_input(tok)}<input type=hidden name=sent value=0>'
                f'<button class="btn btn-ghost">It is NOT in the Sent folder (send again)</button></form></div></li>'
                for c in review_rows)
            review = ui.section("Emails to check", f'<ul style="margin:0;padding-left:18px">{items}</ul>',
                                sub="Zoho did not answer clearly, or the engine stopped while sending. These were not "
                                    "resent by themselves. Look in the Sent folder of the mailbox, then choose.")
        body = (review + f'<div class="grid-2"><div style="display:grid;gap:16px">{switches}{target}{learn}</div>'
                f'<div style="display:grid;gap:16px">{schedule}{mailcard}{gd}{usage}</div></div>'
                + ui.section("Exports", tools))
        return page(e, title="System", active="system", body=body, msg=msg, tone=tone)

    @app.post("/system/sends/{claim_id}")
    def resolve_send(claim_id: int, sent: str = Form("1"), csrf: str = Form(""), e: Engine = Depends(admin)):
        check_csrf(e, csrf)
        from .db import SendClaim
        with e.db.session() as s:
            c = s.get(SendClaim, claim_id)
            key, aid = (c.key, c.action_id) if c else ("", None)
        if not key:
            raise HTTPException(404)
        send_guard.resolve(e, claim_id, was_sent=sent == "1")
        if sent == "1" and key.startswith("seq:") and aid:
            confirm_sequence_sent(e, aid)  # record it and queue the next step, as if Zoho had answered
        return back("/system", "Marked as sent; nothing will be resent." if sent == "1"
                    else "Released: it will be sent at the next check (within a minute).")

    @app.get("/linkedin-tasks.csv")
    def linkedin_tasks(e: Engine = Depends(admin)):
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["name", "title", "company", "linkedin_url", "connection_note", "email_status"])
        with e.db.session() as s:
            for l in s.scalars(select(Lead).where(Lead.linkedin_note.is_not(None), Lead.status.in_(
                    [LeadStatus.QUEUED, LeadStatus.READY]), Lead.linkedin_task_done.is_(False))).all():
                w.writerow([l.full_name, l.title, l.company.name if l.company else "", l.linkedin_url,
                            l.linkedin_note, l.status])
        return Response(buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": "attachment; filename=linkedin-tasks.csv"})

    return app


# --------------------------------------------------------------------------- fragments
_LEAD_SORTS = {"name", "company", "status", "fit", "angle", "followup", "updated", "added"}
_SORT_MENU = [("updated:desc", "Recently updated"), ("updated:asc", "Least recently updated"),
              ("added:desc", "Newest added"), ("added:asc", "Oldest added"),
              ("fit:desc", "Fit score: high to low"), ("fit:asc", "Fit score: low to high"),
              ("name:asc", "Name: A to Z"), ("name:desc", "Name: Z to A"),
              ("company:asc", "Company: A to Z"), ("company:desc", "Company: Z to A"),
              ("followup:asc", "Follow-up: soonest first"), ("followup:desc", "Follow-up: latest first"),
              ("status:asc", "Status: A to Z"), ("status:desc", "Status: Z to A")]


def _sort_leads(rows: list, key: str, direction: str, fu: dict) -> list:
    """Sort in Python so blanks (no score, no follow-up) always sink to the bottom whichever way you sort."""
    def val(l):
        if key == "name":
            return (l.full_name or l.email or "").lower()
        if key == "company":
            return (l.company.name if l.company and l.company.name else "").lower()
        if key == "status":
            return ui.STATUS.get(l.status, (l.status or "",))[0].lower()
        if key == "fit":
            return l.icp_score
        if key == "angle":
            return (l.angle or "") or None
        if key == "followup":
            return fu[l.id].run_at if l.id in fu else None
        if key == "added":
            return l.created_at
        return l.updated_at
    have = [l for l in rows if val(l) not in (None, "")]
    blank = [l for l in rows if val(l) in (None, "")]
    return sorted(have, key=val, reverse=direction == "desc") + blank


def _followup_cell(a, lead_tz: str | None, now: datetime) -> str:
    if not a:
        return '<span class="muted">-</span>'
    if a.status == "awaiting_approval":
        return (f'<a class="fu-cell" href="/approvals/{a.id}">{ui.chip("Draft ready", "amber")}'
                f'<span class="small muted">was due {E(ui.when(a.run_at, lead_tz))}</span></a>')
    tone = "red" if a.run_at <= now else "blue"
    return (f'<a class="fu-cell" href="/approvals/{a.id}"><b>{E(ui.when(a.run_at, lead_tz))}</b>'
            f'{ui.chip(ui.countdown(a.run_at, now), tone)}</a>')


def _reason_parts(reason: str) -> tuple[str, str]:
    r = reason or ""
    low = r.lower()
    if low.startswith("out of office"):
        return ui.chip("Out of office", "slate"), r[:1].upper() + r[1:]
    if low.startswith("asked us to come back later"):
        return ui.chip("Not now", "amber"), r.split(":", 1)[1].strip() if ":" in r else ""
    return ui.chip("Follow-up", "blue"), r


def _ist_date(day: str | None) -> str:
    """Scheduler's 'last run' marker (a date in the schedule zone) -> 'Tue, 8 Dec 2026'."""
    if not day:
        return "never"
    try:
        d = datetime.fromisoformat(day)
    except ValueError:
        return day
    return f"{d:%a}, {d.day} {d:%b %Y}"


def _reply_next(r: Reply, l: Lead | None, a: ScheduledAction | None, now: datetime, dry_run: bool) -> tuple[str, str]:
    """What happened after this reply, and what happens next. Returns (html, bucket: you|scheduled|done|closed)."""
    def box(title: str, sub: str, tone: str, ic: str, href: str | None = None) -> str:
        inner = (f'<span class="next-ic t-{tone}">{ui.icon(ic, 14)}</span><span><b>{E(title)}</b>'
                 f'<small>{sub}</small></span>')
        return f'<a class="next" href="{href}">{inner}</a>' if href else f'<div class="next">{inner}</div>'
    tz = ui.VIEWER_TZ
    if a:
        link = f"/approvals/{a.id}"
        hot = l is not None and l.status == LeadStatus.HANDED_OFF
        if a.status == "awaiting_approval":
            if hot:
                return box("Your move: reply personally", "Claude suggested a reply · Review", "green", "flame", link), "you"
            if a.kind == "reengage":
                return box("Follow-up draft ready", "Written by Claude · approve to send", "amber", "check-circle", link), "you"
            n = len(a.payload.get("flags") or [])
            sub = f"Claude wrote it · {n} thing{'s' if n != 1 else ''} to check" if n else "Claude wrote it · approve to send"
            return box("Draft waiting for your approval", E(sub), "amber", "check-circle", link), "you"
        if a.status in ("pending", "running"):
            d = E(ui.when(a.run_at, tz))
            if a.kind == "reengage":
                return box(f"Follow-up on {ui.when(a.run_at, tz)} IST",
                           f"{E(ui.countdown(a.run_at, now))} · Claude writes it then", "blue", "calendar", link), "scheduled"
            return box("Approved, sending soon", f"{d} IST · inside their business hours", "indigo", "send", link), "scheduled"
        if a.status == "done":
            sent = "Sent" + (" (test mode, not really sent)" if a.payload.get("dry_run") else "")
            what = "Follow-up" if a.kind == "reengage" else "Reply"
            return box(f"{what} sent", E(f"{sent} · {ui.when(a.done_at or a.run_at, ui.VIEWER_TZ)}"),
                       "green", "check-circle", link), "done"
        if a.status == "failed":
            return box("Sending failed", "Open to see the error", "red", "alert", link), "you"
        return box("Cancelled", E(a.last_error or "Rejected by you"), "slate", "ban", link), "closed"
    if r.intent == "HARD_NO":
        return box("Blocked for good", "Asked to stop · never emailed again", "red", "ban"), "closed"
    if r.intent == "OTHER" or not r.intent:
        return box("Needs you: read and decide", "Claude wasn't sure what they meant", "amber", "alert",
                   f"/leads/{l.id}" if l else None), "you"
    return box("No reply needed", "Handled automatically", "slate", "check"), "closed"


_TONE_VAR_NAME = {"green": "green", "blue": "blue", "indigo": "indigo", "violet": "violet", "amber": "amber",
                  "red": "red", "teal": "teal", "slate": "slate"}
_INTENT_HELP = {
    "HIGH_INTENT": "Wants to talk. Slack alert; you reply personally.",
    "INFO_REQUEST": "Asked a question. Claude drafts an answer from your knowledge base.",
    "NOT_NOW": "Asked you to come back later. A follow-up is scheduled for that date.",
    "OUT_OF_OFFICE": "Auto-reply. A follow-up is scheduled for after they return.",
    "REFERRAL": "Pointed you to someone else. You reach out to them yourself.",
    "HARD_NO": "Asked to stop. Blocked and never emailed again.",
    "OTHER": "Claude wasn't sure. You read it and decide.",
}


def _action_row(a: ScheduledAction, lead_tz: str | None, now: datetime) -> str:
    """One scheduled action on the lead page: what, why, status and exact time."""
    title, ic, desc = ui.ACTION_KIND.get(a.kind, (ui.action_title(a.kind), "clock", ""))
    tone = ui.ACTION_STATUS.get(a.status, ("", "slate"))[1]
    reason = a.payload.get("reason") or a.payload.get("note") or ""
    if a.status in ("pending", "running"):
        timing = (f'<span>{ui.icon("clock", 14)} <b>{E(ui.when(a.run_at, ui.VIEWER_TZ))}</b> {E(ui.tz_label(ui.VIEWER_TZ))}</span>'
                  f'<span>Their time: {E(ui.when(a.run_at, lead_tz))} ({E(ui.tz_label(lead_tz))})</span>'
                  f'<span>{ui.chip(ui.countdown(a.run_at, now), "blue")}</span>')
    elif a.status == "awaiting_approval":
        if a.kind == "reengage":  # drafted when it fell due, not when it was scheduled
            timing = (f'<span>{ui.icon("clock", 14)} Was due <b>{E(ui.when(a.run_at, ui.VIEWER_TZ))}</b> {E(ui.tz_label(ui.VIEWER_TZ))}</span>'
                      f'<span>Draft ready · sends only after you approve</span>')
        else:
            timing = f'<span>{ui.icon("clock", 14)} Drafted {ui.ago(a.created_at, now)} · sends only after you approve</span>'
    else:
        timing = f'<span>{ui.icon("clock", 14)} {E(ui.when(a.done_at or a.run_at, ui.VIEWER_TZ))} {E(ui.tz_label(ui.VIEWER_TZ))}</span>'
    return (f'<a class="act" href="/approvals/{a.id}"><div class="act-ic t-{tone}">{ui.icon(ic, 18)}</div>'
            f'<div class="act-main"><div class="act-title">{E(title)} {ui.action_badge(a.status)}</div>'
            f'<div class="act-desc">{E(reason[:1].upper() + reason[1:] if reason else desc)}</div>'
            f'<div class="act-when">{timing}</div></div>'
            f'<span class="act-go">{ui.icon("arrow-right", 18)}</span></a>')


def _action_detail(e, tok: str, *, kind: str, status: str, run_at, created_at, done_at, lead_tz, now,
                   reason: str, subject: str, body_txt: str, attempts: int, last_error: str | None,
                   human_ok: bool) -> str:
    """Card for an action that is not waiting for approval: schedule, reason, what happens next."""
    title, ic, desc = ui.ACTION_KIND.get(kind, (ui.action_title(kind), "clock", ""))
    tone = ui.ACTION_STATUS.get(status, ("", "slate"))[1]
    head = (f'<div style="display:flex;gap:12px;align-items:center;margin-bottom:14px">'
            f'<div class="act-ic t-{tone}">{ui.icon(ic, 18)}</div><div style="flex:1;min-width:0">'
            f'<h3 style="font-size:16px">{E(title)}</h3><div class="small muted">{E(desc)}</div></div>'
            f'{ui.action_badge(status)}</div>')
    if status in ("pending", "running"):
        box = (f'<div class="field">When it runs</div><div class="when-box">'
               f'<div><small>India time (IST)</small><b>{E(ui.when(run_at, ui.VIEWER_TZ))}</b><span>{E(ui.VIEWER_TZ)}</span></div>'
               f'<div><small>Prospect&#39;s local time</small><b>{E(ui.when(run_at, lead_tz))}</b><span>{E(lead_tz or "UTC")}</span></div>'
               f'<div><small>Countdown</small><b>{E(ui.countdown(run_at, now))}</b><span>Random minute inside their business hours</span></div></div>')
    else:
        box = (f'<div class="field">Finished</div><div class="when-box">'
               f'<div><small>Planned for</small><b>{E(ui.when(run_at, ui.VIEWER_TZ))}</b><span>{E(ui.VIEWER_TZ)}</span></div>'
               f'<div><small>Finished</small><b>{E(ui.when(done_at, ui.VIEWER_TZ) if done_at else "-")}</b><span>{E(ui.VIEWER_TZ)}</span></div>'
               f'<div><small>Attempts</small><b>{attempts}</b><span>Retries up to 3 times</span></div></div>')
    facts = (f'<dl class="kv" style="margin-top:18px">'
             f'<dt>Why</dt><dd>{E(reason[:1].upper() + reason[1:]) if reason else "-"}</dd>'
             f'<dt>Subject</dt><dd>{E(subject) or "<span class=muted>Same email thread</span>"}</dd>'
             f'<dt>Created</dt><dd>{E(ui.when(created_at, ui.VIEWER_TZ))} {E(ui.tz_label(ui.VIEWER_TZ))} · {ui.rel(created_at, now)}</dd>'
             f'<dt>Approval</dt><dd>{"Approved by you" if human_ok else ("Not needed (auto-reply is on)" if e.s.auto_reply_enabled else "Needed before anything is sent")}</dd>'
             + (f'<dt>Last error</dt><dd style="color:var(--red)">{E(last_error)}</dd>' if last_error else "")
             + '</dl>')
    if body_txt:
        draft = (f'<div class="field" style="margin-top:18px">Email that will be sent</div>'
                 f'<div class="email"><div class="email-body">{ui.para(body_txt)}</div></div>')
    elif kind == "reengage" and status in ("pending", "running"):
        approve_step = ("It goes out on its own (auto-reply is on)." if e.s.auto_reply_enabled
                        else "You get a Slack message and it appears under <b>Approvals</b>. Nothing is sent until you approve.")
        draft = (f'<div class="field" style="margin-top:18px">What happens next</div><ol class="steps">'
                 f'<li>On <b>{E(ui.when(run_at, ui.VIEWER_TZ))}</b> ({E(ui.tz_label(ui.VIEWER_TZ))}), Claude reads the whole email thread.</li>'
                 f'<li>Claude writes a short, friendly follow-up that refers back to what they said.</li>'
                 f'<li>{approve_step}</li>'
                 f'<li>If they reply before then, or opt out, this follow-up is cancelled automatically.</li></ol>')
    else:
        draft = ""
    cancel = (f'<form method=post style="margin-top:18px">{ui.csrf_input(tok)}'
              f'<div class="editor-bar" style="margin-top:0"><span class="small muted">Changed your mind? Cancel it and nothing will be sent.</span>'
              f'<button class="btn btn-danger" name=action value=cancel data-confirm="Cancel this scheduled follow-up? Nothing will be sent.">'
              f'{ui.icon("x", 16)} Cancel follow-up</button></div></form>' if status == "pending" else "")
    return f'<div class="card card-pad">{head}{box}{facts}{draft}{cancel}</div>'


def _delete_dialog(dlg_id: str, title: str, who_html: str, bulk: bool, action_attrs: str = "") -> str:
    """The pop-up that asks before anything is deleted. The red button is the only thing that submits."""
    return (f'<dialog class="send-dlg del-dlg" id="{dlg_id}"><h3>{ui.icon("alert", 20)} {E(title)}</h3>{who_html}'
            f'<p class="small"><b>This cannot be undone.</b> Deleted for good:</p>'
            f'<ul><li>the lead, with its score and the 3 written emails</li>'
            f'<li>all emails sent and replies received</li><li>scheduled emails (the sequence stops)</li>'
            f'<li>its history</li></ul>'
            f'<p class="muted small">The company is kept. If Apollo finds the same person later, the lead can come back. '
            f'Opt-outs stay on the do-not-contact list.</p>'
            f'<div class="actions" style="justify-content:flex-end;margin-top:10px">'
            f'<button type=button class="btn btn-ghost" data-close>Cancel, keep it</button>'
            f'<button class="btn btn-danger-solid" {action_attrs}>{ui.icon("x", 16)} Yes, delete permanently</button></div></dialog>')


def _meeting_card(l: Lead, tok: str, tzname: str) -> str:
    if l.status in (LeadStatus.NEW, LeadStatus.DISCARDED_LOW_ICP, LeadStatus.COPY_FAILED, LeadStatus.READY, LeadStatus.REJECTED):
        return ""
    if l.meeting_booked_at:
        when = l.meeting_booked_at.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(tzname)).strftime("%d %b %Y")
        return (f'<div class="card card-pad" style="margin-top:16px"><h3 style="font-size:14px;margin-bottom:6px">'
                f'{ui.icon("calendar", 16)} Meeting booked</h3><p class="muted small">Marked on {E(when)}. It counts in Analytics.</p>'
                f'<form method=post action="/leads/{l.id}/meeting">{ui.csrf_input(tok)}<input type=hidden name=booked value="0">'
                f'<button class="btn btn-ghost btn-sm">Undo</button></form></div>')
    return (f'<div class="card card-pad" style="margin-top:16px"><h3 style="font-size:14px;margin-bottom:6px">'
            f'{ui.icon("calendar", 16)} Meeting</h3><p class="muted small">Did this lead agree to a meeting? Mark it so Analytics can count it.</p>'
            f'<form method=post action="/leads/{l.id}/meeting">{ui.csrf_input(tok)}<input type=hidden name=booked value="1">'
            f'<button class="btn btn-primary btn-sm">{ui.icon("check-circle", 14)} Meeting booked</button></form></div>')


def _delete_card(l: Lead, tok: str, sent: int, replies: int) -> str:
    who = (f'<div class="del-who"><b>{E(l.full_name or l.email)}</b><br>{E(l.email)}<br>'
           f'<span class="muted">{sent} email(s) sent · {replies} reply(ies)</span></div>')
    warn = ""
    if l.status == LeadStatus.QUEUED:
        warn = '<p class="small" style="color:var(--red-ink)"><b>This lead is in an active sequence. Deleting stops the emails.</b></p>'
    return (f'<div class="danger-zone"><b>Delete this lead</b><p>Removes the lead and everything about it from the app.</p>'
            f'<form method=post action="/leads/delete">{ui.csrf_input(tok)}<input type=hidden name=ids value="{l.id}">'
            f'<input type=hidden name=next value="/leads">'
            f'<button type=button class="btn btn-danger" data-open="del-{l.id}">{ui.icon("x", 16)} Delete lead</button>'
            + _delete_dialog(f"del-{l.id}", "Delete this lead?", who + warn, False) + '</form></div>')


def _fetch_panel(e: Engine, tok: str, now: datetime) -> str:
    """'Fetch leads now' button + its pop-up, and the progress / last result of the latest fetch."""
    state = e.db.kv_get("manual_fetch") or {}
    note = ""
    if state.get("state") == "running":
        note = (f'<div class="banner t-blue">{ui.icon("search")}<div><b>Fetching {int(state.get("requested", 0))} lead(s) from Apollo…</b> '
                f'It runs in the background (about a minute per few leads). Refresh this page, or wait for the notification.</div></div>')
    elif state.get("state") == "done":
        st = state.get("stats") or {}
        note = (f'<div class="banner t-green">{ui.icon("check-circle")}<div><b>Last fetch:</b> asked for {int(state.get("requested", 0))}, '
                f'found {st.get("leads_created", 0)} verified contact(s): {st.get("qualified", 0)} ready to review, '
                f'{st.get("discarded", 0)} below your fit score, {st.get("copy_failed", 0)} failed copy checks. '
                f'Apollo email reveals used: {st.get("people_enriched", 0)}.</div></div>')
    elif state.get("state") == "failed":
        note = f'<div class="banner t-red">{ui.icon("alert")}<div><b>Last fetch failed:</b> {E(state.get("error", ""))}</div></div>'
    opts = "".join(
        f'<label class="send-opt"><input type=radio name=preset value="{n}"{" checked" if n == 5 else ""}> '
        f'<span><b>{n} lead{"s" if n > 1 else ""}</b><small>{lbl}</small></span></label>'
        for n, lbl in ((1, "Just to test, uses the fewest credits"), (5, "A small batch"), (10, "A normal batch"),
                       (25, "A big batch"), (MAX_MANUAL_FETCH, "The most in one go")))
    dlg = (f'<dialog class="send-dlg" id="fetch-dlg"><form method=post action="/leads/fetch" '
           f'onsubmit="var c=this.custom.value;if(c){{this.count.value=c}}else{{this.count.value=this.querySelector(\'input[name=preset]:checked\').value}}">'
           f'{ui.csrf_input(tok)}<input type=hidden name=count value="5">'
           f'<h3>How many leads should I fetch?</h3>'
           f'<p class="muted small">Apollo finds people who match your fit settings. Each lead uses about 1 Apollo credit '
           f'(never more than 2 per lead) plus Claude to score it and write the emails. Nothing is emailed: the leads '
           f'wait for you to press <b>Start emailing</b>.</p>{opts}'
           f'<label class="compose-lbl" style="margin-top:14px">Or type your own number (1 to {MAX_MANUAL_FETCH})</label>'
           f'<input name=custom type=number min=1 max={MAX_MANUAL_FETCH} class="msg-subject" placeholder="for example 7">'
           f'<div class="actions" style="justify-content:flex-end;margin-top:6px">'
           f'<button type=button class="btn btn-ghost" data-close>Cancel</button>'
           f'<button class="btn btn-primary" data-confirm="Fetch leads from Apollo now? This uses Apollo credits.">'
           f'{ui.icon("search", 16)} Fetch leads</button></div></form></dialog>')
    return (f'<div class="fetch-bar"><div><b>Find new leads</b><span class="muted small"> Run Apollo yourself whenever you '
            f'want, for example when the server was off at the daily time.</span></div>'
            f'<div class="bar-btns"><a class="btn btn-ghost" href="/leads/import">{ui.icon("upload", 16)} Import leads</a>'
            f'<a class="btn btn-ghost" href="/leads/export?format=xlsx">{ui.icon("download", 16)} Export Excel</a>'
            f'<a class="btn btn-ghost" href="/leads/export?format=csv">CSV</a>'
            f'<button type=button class="btn btn-primary" data-open="fetch-dlg"{" disabled" if state.get("state") == "running" else ""}>'
            f'{ui.icon("search", 16)} Fetch leads now</button></div></div>{note}{dlg}')


def _send_dialog(lead_id: int, hidden: str, tz: ZoneInfo, now: datetime) -> str:
    """Pop-up that asks when email 1 should go out (India time). The follow-ups are then spaced from that day."""
    local_now = now.replace(tzinfo=timezone.utc).astimezone(tz)
    start = (local_now + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M")
    return (f'<dialog class="send-dlg" id="send-{lead_id}"><form method=post action="/leads/{lead_id}/push">{hidden}'
            f'<h3>When should the first email go out?</h3>'
            f'<p class="muted small">Emails 2 and 3 follow automatically (3 and then 4 business days later) and stop if they reply.</p>'
            f'<label class="send-opt"><input type=radio name=when value=asap checked> '
            f'<span><b>As soon as possible</b><small>Inside the prospect&#39;s working hours (9:00 AM - 5:00 PM their time)</small></span></label>'
            f'<label class="send-opt"><input type=radio name=when value=at> '
            f'<span><b>Pick a date and time</b><small>India time (IST). It is sent exactly then, even outside their working hours.</small></span></label>'
            f'<input type="datetime-local" name="send_at" class="send-when" value="{start}" min="{start}" disabled>'
            f'<label class="compose-lbl" style="margin-top:16px">CC <span class="muted">(optional, added to all 3 emails; '
            f'separate several addresses with commas)</span></label>'
            f'<input name=cc class="msg-subject" placeholder="name@company.com, other@company.com" autocomplete="off">'
            f'<div class="actions" style="justify-content:flex-end;margin-top:16px">'
            f'<button type=button class="btn btn-ghost" data-close>Cancel</button>'
            f'<button class="btn btn-primary">{ui.icon("send", 16)} Schedule</button></div></form></dialog>')


def _conversation(l: Lead, thread: list[Message], tok: str, now: datetime, reps: list | None = None) -> str:
    """The email thread with this lead as compact, collapsible messages, plus a closed box to write your own."""
    intents = {(r.text or "").strip()[:60]: r for r in (reps or [])}

    def _msg(m: Message, is_open: bool) -> str:
        body, sig, foot = (m.text or "").strip(), "", ""
        if m.direction == "out":
            head, _, last = body.rpartition("\n\n")
            if last.startswith("If you'd rather not hear from me") and head:
                body, foot = head, last
                head, _, last = body.rpartition("\n\n")
                if head and len(last.splitlines()) <= 4:
                    body, sig = head, last
        mine = m.direction == "out"
        who = "You" if mine else (l.first_name or "Lead")
        tags = ""
        if m.step:
            tags += f'<span class="chip">Email {m.step} of 3</span>'
        elif mine:
            tags += '<span class="chip">Written by you</span>'
        if m.dry_run:
            tags += '<span class="chip">Test, not sent</span>'
        rep = intents.get(body[:60])
        if rep is not None and not mine:
            tags += ui.intent_badge(rep.intent, rep.confidence)
        prev = " ".join(body.split())[:110]
        small = f'<div class="msg-cc">CC: {E(m.cc)}</div>' if getattr(m, "cc", None) else ""
        if sig or foot:
            small += f'<div class="msg-sig">{E(sig)}</div><div class="msg-foot">{E(foot)}</div>'
        return (f'<details class="msg {"msg-out" if mine else "msg-in"}"{" open" if is_open else ""}>'
                f'<summary><span class="msg-who">{E(who)}</span>{tags}'
                f'<span class="msg-prev">{E(prev)}</span><span class="msg-time">{ui.ago(m.at, now)}</span></summary>'
                f'<div class="msg-subj">{E(m.subject or "(no subject)")}</div>'
                f'<div class="msg-body">{E(body)}</div>{small}</details>')

    n = len(thread)
    items = "".join(_msg(m, i >= n - 2) for i, m in enumerate(thread))
    thread_html = items or '<p class="muted small" style="margin:0 0 4px">No emails yet.</p>'
    last = next((m.subject for m in reversed(thread) if m.subject), None) or (l.copy or {}).get("subject_line") or ""
    subject = last if last.lower().startswith("re:") or not last else "Re: " + last
    if l.status in (LeadStatus.DO_NOT_CONTACT, LeadStatus.BOUNCED):
        form = f'<div class="banner t-red">{ui.icon("alert")}<div>This lead opted out or bounced, so it cannot be emailed.</div></div>'
    else:
        form = (f'<details class="compose"><summary class="btn btn-primary">{ui.icon("send", 16)} Write an email</summary>'
                f'<form method=post action="/leads/{l.id}/email">{ui.csrf_input(tok)}'
                f'<div class="compose-to"><span>To:</span> <b>{E(l.full_name or l.email)}</b> <span>&lt;{E(l.email)}&gt;</span></div>'
                f'<label class="compose-lbl">CC <span class="muted">(optional, separate several addresses with commas)</span></label>'
                f'<input name=cc class="msg-subject" placeholder="name@company.com, other@company.com" autocomplete="off">'
                f'<label class="compose-lbl">Subject</label>'
                f'<input name=subject value="{E(subject)}" class="msg-subject" placeholder="Subject">'
                f'<label class="compose-lbl">Message</label>'
                f'<textarea name=body id="manual-{l.id}" data-count="wc-{l.id}" style="min-height:140px" '
                f'placeholder="Write your message, for example the meeting link..." required></textarea>'
                f'<div class="compose-help">Your signature and the opt-out line are added automatically. '
                f'Sending stops the automatic follow-ups. <span id="wc-{l.id}"></span></div>'
                f'<div class="compose-bar"><button class="btn btn-primary" data-confirm="Send this email to {E(l.email)} now?">'
                f'{ui.icon("send", 16)} Send email</button></div></form></details>')
    return ui.section("Conversation", f'<div class="card card-pad convo">{form}{thread_html}</div>', count=n)


def _push_reject_forms(lead_id: int, tok: str, nxt: str, tz: ZoneInfo, now: datetime) -> str:
    hidden = ui.csrf_input(tok) + f'<input type=hidden name=next value="{E(nxt)}">'
    return (f'<div class="actions">'
            f'<form method=post action="/leads/{lead_id}/reject">{hidden}<button class="btn btn-danger" '
            f'data-confirm="Reject this lead? It will never be contacted.">{ui.icon("x", 16)} Reject</button></form>'
            f'<button type=button class="btn btn-primary" data-open="send-{lead_id}">{ui.icon("send", 16)} Start emailing</button>'
            f'</div>' + _send_dialog(lead_id, hidden, tz, now))


def _email_tabs(l: Lead, c: dict) -> str:
    subj = E(c.get("subject_line", ""))

    def mail(step: str, label: str, subject: str, extra: str = "") -> str:
        text = c.get(step, "")
        n = len((text or "").split())
        return (f'<div class="email"><div class="email-meta"><div>To <b>{E(l.full_name or "")}</b> '
                f'<span>&lt;{E(l.email)}&gt;</span></div><div>Subject <b>{subject}</b></div></div>'
                f'<div class="email-body" id="m{l.id}{step}">{ui.para(text)}</div>'
                f'<div class="email-foot"><span>{E(label)} · {n} words{extra}</span>'
                f'<button type="button" class="btn btn-ghost btn-sm" data-copy="m{l.id}{step}">{ui.icon("copy", 14)} Copy</button></div></div>')

    note = l.linkedin_note or c.get("linkedin_note") or ""
    li = (f'<div class="email"><div class="email-meta"><div>LinkedIn connection note</div></div>'
          f'<div class="email-body" id="m{l.id}li">{ui.para(note)}</div><div class="email-foot"><span>{len(note)}/280 characters · '
          f'send by hand from LinkedIn</span><button type="button" class="btn btn-ghost btn-sm" data-copy="m{l.id}li">'
          f'{ui.icon("copy", 14)} Copy</button></div></div>')
    g = f"t{l.id}"
    return (f'<div class="tabs">'
            f'<input type="radio" name="{g}" id="{g}1" checked><input type="radio" name="{g}" id="{g}2">'
            f'<input type="radio" name="{g}" id="{g}3"><input type="radio" name="{g}" id="{g}4">'
            f'<div class="tab-bar"><label for="{g}1">Email 1</label><label for="{g}2">Follow-up · day 3</label>'
            f'<label for="{g}3">Breakup · day 7</label><label for="{g}4">LinkedIn note</label></div>'
            f'<article class="tab-panel">{mail("email_step_1", "First email", subj)}</article>'
            f'<article class="tab-panel">{mail("email_step_2", "Follow-up, same thread", "Re: " + subj)}</article>'
            f'<article class="tab-panel">{mail("email_step_3", "Breakup, same thread", "Re: " + subj)}</article>'
            f'<article class="tab-panel">{li}</article></div>')


def _lead_card(l: Lead, tok: str, now: datetime, tz: ZoneInfo) -> str:
    c = l.copy or {}
    posts = (l.signals or {}).get("recent_posts") or []
    comp = l.company
    angle = ui.ANGLE.get(c.get("angle", ""), (c.get("angle") or "").replace("_", " "))
    signal = (f'<div class="signal t-indigo">{ui.icon("linkedin", 16)}<div><b>Signal used:</b> {E(posts[0]["text"][:240])}</div></div>'
              if posts and c.get("angle") == "linkedin_post" else "")
    return (f'<div class="card lead">'
            f'<div class="lead-head">{ui.avatar(l.full_name, l.email)}<div class="lead-who">'
            f'<h3><a href="/leads/{l.id}" style="color:inherit">{E(l.full_name or l.email)}</a></h3>'
            f'<div class="sub">{"<span>" + E(l.title) + "</span>" if l.title else ""}'
            f'{"<span class=nowrap>" + ui.icon("building", 13) + " " + E(comp.name or comp.domain) + "</span>" if comp else ""}</div></div>'
            f'<div class="actions" style="align-items:center">{ui.chip(angle, "indigo") if angle else ""}{ui.score_ring(l.icp_score)}</div></div>'
            f'{"<div class=why><b>Why it fits:</b> " + E(l.icp_reasoning) + "</div>" if l.icp_reasoning else ""}'
            f'{signal}{_email_tabs(l, c)}'
            f'<div class="lead-foot"><span class="small muted">Added {ui.ago(l.created_at, now)}</span>'
            f'{_push_reject_forms(l.id, tok, "/review", tz, now)}</div></div>')


def _todo(ic: str, tone: str, title: str, sub: str, href: str, btn: str) -> str:
    return (f'<a class="todo" href="{href}"><span class="todo-ic t-{tone}">{ui.icon(ic, 20)}</span>'
            f'<span class="todo-txt"><b>{E(title)}</b><small>{E(sub)}</small></span>'
            f'<span class="btn btn-primary btn-sm">{E(btn)} {ui.icon("arrow-right", 14)}</span></a>')


def _todo_for(a: ScheduledAction, l: Lead, now: datetime, quote: str = "") -> str:
    """One thing waiting for a human, in plain words: who, what to do, and a peek at the message."""
    name = l.full_name or l.email
    co = l.company.name if l.company and l.company.name else ""
    flags = a.payload.get("flags") or []
    check = f" · {len(flags)} thing{'s' if len(flags) != 1 else ''} to check" if flags else ""
    href = f"/approvals/{a.id}"
    if l.status == LeadStatus.HANDED_OFF:
        ic, tone, title, sub, btn = ("flame", "green", f"{name} wants to talk",
                                     f"Hot lead{' from ' + co if co else ''} · reply to them personally, today", "Open")
    elif a.kind == "reengage":
        _, why = _reason_parts(a.payload.get("reason") or "")
        ic, tone, title, sub, btn = ("calendar", "indigo", f"Follow-up for {name} is ready",
                                     f"{co + ' · ' if co else ''}Claude wrote it on the date they asked{check}", "Review")
        quote = quote or (a.payload.get("body") or "")
    else:
        ic, tone, title, sub, btn = ("message", "amber", f"Answer {name}'s question",
                                     f"{co + ' · ' if co else ''}Claude drafted a reply{check}", "Review")
    q = f'<span class="todo-q">"{E(quote.strip()[:260])}"</span>' if quote.strip() else ""
    since = a.run_at if a.kind == "reengage" else a.created_at
    meta = f'<span class="todo-meta">{"Was due" if a.kind == "reengage" else "Waiting since"} {ui.ago(since, now)} IST</span>'
    return (f'<a class="todo" href="{href}"><span class="todo-ic t-{tone}">{ui.icon(ic, 20)}</span>'
            f'<span class="todo-txt"><b>{E(title)}</b><small>{E(sub)}</small>{q}{meta}</span>'
            f'<span class="btn btn-primary btn-sm">{E(btn)} {ui.icon("arrow-right", 14)}</span></a>')


def _date_tile(dt: datetime, tone: str = "indigo") -> str:
    local = dt.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(ui.VIEWER_TZ))
    return f'<div class="dtile t-{tone}"><small>{local:%b}</small><b>{local.day}</b><span>{local:%a}</span></div>'


def _sched_row(a: ScheduledAction, l: Lead, now: datetime, tag: str = "", done: bool = False) -> str:
    """A scheduled (or finished) email as a calendar row: date tile, what and why, exact IST time."""
    name = l.full_name or l.email
    co = l.company.name if l.company and l.company.name else ""
    if a.kind == "reengage":
        chip, why = _reason_parts(a.payload.get("reason") or "")
        title = "Follow-up email"
    else:
        chip, why = "", a.payload.get("note") or "Claude's answer to their message"
        title = "Approved reply"
    dt = (a.done_at or a.run_at) if done else a.run_at
    local = ui.when(dt, ui.VIEWER_TZ)
    day, clock = (local.split(" · ") + [""])[:2]
    tone = {"done": "green", "failed": "red"}.get(a.status, "slate") if done else "indigo"
    their = "" if done else f'<small>{E(ui.when(a.run_at, l.timezone).split(" · ")[-1])} their time ({E(ui.tz_label(l.timezone))})</small>'
    count = "" if done else ui.chip(ui.countdown(a.run_at, now), "blue")
    return (f'<a class="srow" href="/approvals/{a.id}">{_date_tile(dt, tone)}'
            f'<div class="srow-main"><div class="srow-title">{E(title)} <span class="muted">·</span> {E(name)} {chip}</div>'
            f'<div class="srow-sub">{E(co + " · " if co else "")}{E(why[:1].upper() + why[1:] if why else "")}</div></div>'
            f'<div class="srow-when"><b>{E(clock)} IST</b><small>{E(day)}</small>{their}'
            f'<span class="srow-tags">{count}{tag}</span></div></a>')


def _num(label: str, n: int, tone: str, href: str) -> str:
    return f'<a href="{href}"><b style="color:var(--{tone})">{n}</b><span>{E(label)}</span></a>'


def _all_clear(title: str, text: str, ic: str = "check-circle") -> str:
    return (f'<div class="card"><div class="done-all"><span class="todo-ic t-green">{ui.icon(ic, 20)}</span>'
            f'<span class="todo-txt"><b>{E(title)}</b><small>{E(text)}</small></span></div></div>')


def _reply_list(replies: list, now) -> str:
    return "".join(
        f'<a class="row-item" href="/leads/{l.id}">{ui.avatar(l.full_name, l.email)}'
        f'<div class="row-main"><div class="row-title">{E(l.full_name or l.email)} {ui.intent_badge(r.intent, r.confidence)}</div>'
        f'<div class="row-quote">{E(r.text)}</div></div><div class="row-meta">{ui.ago(r.created_at, now)}</div></a>'
        if l else "" for r, l in replies)


_PIPE_ORDER = ["READY", "QUEUED", "REPLIED", "HANDED_OFF", "INFO_REPLY_PENDING", "INFO_REPLIED", "NOT_NOW", "OOO",
               "REFERRAL", "DISCARDED_LOW_ICP", "REJECTED", "COPY_FAILED", "DO_NOT_CONTACT", "BOUNCED", "NEW"]
_TONE_VAR = {"green": "--green", "blue": "--blue", "indigo": "--indigo", "violet": "--violet", "amber": "--amber",
             "red": "--red", "teal": "--teal", "slate": "--slate"}


def _audit_detail(d: dict | None) -> str:
    if not d:
        return ""
    skip = {"lead_id", "action", "dry_run", "chosen_by_user", "provider_id"}
    parts = []
    for k, v in d.items():
        if k in skip or v in (None, "", [], {}, False):
            continue
        if isinstance(v, str) and len(v) >= 16 and v[4:5] == "-" and "T" in v:
            try:
                v = f"{ui.when(datetime.fromisoformat(v).replace(tzinfo=None), ui.VIEWER_TZ)} {ui.tz_label(ui.VIEWER_TZ)}"
            except ValueError:
                pass
        parts.append(f"{k.replace('_', ' ').capitalize()}: {v}")
    return f'<div class="muted small">{E(" · ".join(parts[:4])[:220])}</div>' if parts else ""


def _toast_reply(who: str, d: dict) -> tuple[str, str, str, str]:
    label = ui.INTENT.get(d.get("intent") or "", ((d.get("intent") or "Reply").replace("_", " ").title(), "slate"))[0]
    tone = "red" if d.get("intent") == "HARD_NO" else "green"
    return f"New reply from {who}", f"{label}. Click to read it.", tone, "reply"


_TOASTS = {
    "reply_classified": _toast_reply,
    "reply_received": lambda who, d: (f"New reply from {who}", "They replied in a conversation you own. Click to read it.", "green", "reply"),
    "email_sent": lambda who, d: (f"Email {d.get('step', '')} sent", f"Sent to {who}. Click to open the lead.", "blue", "sent"),
    "manual_email_sent": lambda who, d: ("Your email was sent", f"Sent to {who}.", "blue", "sent"),
    "reply_sent": lambda who, d: ("Reply sent", f"Reply sent to {who}.", "blue", "sent"),
    "process_error": lambda who, d: ("Something needs a look", f"A problem came up with {who}. Click for details.", "red", "error"),
    "sourcing_run": lambda who, d: ("Lead fetch finished", f"{d.get('leads_created', 0)} new contact(s), {d.get('qualified', 0)} ready to review. Click to open the leads.", "green", "fetch"),
    "import_finished": lambda who, d: ("Imported leads are ready", f"{d.get('ready', 0)} ready to review, {d.get('discarded', 0)} below the fit score, {d.get('copy_failed', 0)} failed copy checks, {d.get('errors', 0)} errors. Click to open the leads.", "green", "fetch"),
    "copy_failed": lambda who, d: ("Email writing failed", f"Could not write the emails for {who}.", "red", "error"),
}
