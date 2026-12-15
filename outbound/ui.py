"""Server-rendered UI kit for the dashboard: one stylesheet, the app shell, and small HTML components.

No build step and no JavaScript framework: plain HTML + CSS, so the dashboard works anywhere the
service runs. A few lines of inline JS only add niceties (confirm dialogs, copy buttons, word counts).
"""
from __future__ import annotations

import html
import os
from datetime import datetime, timezone
from typing import Iterable
from zoneinfo import ZoneInfo

E = html.escape

# --------------------------------------------------------------------------- icons (24x24, stroke)
_ICON_PATHS = {
    "dashboard": '<rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/>'
                 '<rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/>',
    "chart": '<path d="M3 3v18h18"/><path d="M7 15v3M12 9v9M17 5v13"/>',
    "users": '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/>'
             '<path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>',
    "inbox": '<path d="M22 12h-6l-2 3h-4l-2-3H2"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6'
             'l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/>',
    "check": '<path d="M20 6 9 17l-5-5"/>',
    "check-circle": '<path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><path d="m22 4-10 10.01-3-3"/>',
    "x": '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
    "send": '<path d="m22 2-7 20-4-9-9-4Z"/><path d="M22 2 11 13"/>',
    "message": '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>',
    "settings": '<path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0'
                '-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 '
                '2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 '
                '0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73'
                '-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0'
                '-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"/><circle cx="12" cy="12" r="3"/>',
    "flame": '<path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.07-2.14-.22-4.05 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 '
             '3.5 3 5.5a7 7 0 1 1-14 0c0-1.15.43-2.29 1-3a2.5 2.5 0 0 0 2.5 2.5z"/>',
    "shield": '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
    "alert": '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><path d="M12 9v4"/>'
             '<path d="M12 17h.01"/>',
    "search": '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
    "upload": '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m17 8-5-5-5 5"/><path d="M12 3v12"/>',
    "download": '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m7 10 5 5 5-5"/><path d="M12 15V3"/>',
    "linkedin": '<path d="M16 8a6 6 0 0 1 6 6v7h-4v-7a2 2 0 0 0-4 0v7h-4v-7a6 6 0 0 1 6-6z"/><rect x="2" y="9" '
                'width="4" height="12"/><circle cx="4" cy="4" r="2"/>',
    "sort": '<path d="m7 15 5 5 5-5"/><path d="m7 9 5-5 5 5"/>',
    "sort-up": '<path d="m7 14 5-5 5 5"/>',
    "sort-down": '<path d="m7 10 5 5 5-5"/>',
    "calendar": '<rect x="3" y="4" width="18" height="18" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/>',
    "menu": '<path d="M4 6h16"/><path d="M4 12h16"/><path d="M4 18h16"/>',
    "arrow-left": '<path d="m12 19-7-7 7-7"/><path d="M19 12H5"/>',
    "arrow-right": '<path d="M5 12h14"/><path d="m12 5 7 7-7 7"/>',
    "clock": '<circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/>',
    "copy": '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 '
            '2 2v1"/>',
    "building": '<rect x="4" y="2" width="16" height="20" rx="2"/><path d="M9 22v-4h6v4"/><path d="M8 6h.01M16 6h.01M12 '
                '6h.01M12 10h.01M12 14h.01M16 10h.01M16 14h.01M8 10h.01M8 14h.01"/>',
    "mail": '<rect x="2" y="4" width="20" height="16" rx="2"/><path d="m22 7-8.97 5.7a1.94 1.94 0 0 1-2.06 0L2 7"/>',
    "sparkles": '<path d="m12 3-1.9 5.8a2 2 0 0 1-1.3 1.3L3 12l5.8 1.9a2 2 0 0 1 1.3 1.3L12 21l1.9-5.8a2 2 0 0 1 1.3-1.3'
                'L21 12l-5.8-1.9a2 2 0 0 1-1.3-1.3Z"/>',
    "sun": '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2'
           'M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>',
    "moon": '<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/>',
    "monitor": '<rect x="2" y="3" width="20" height="14" rx="2"/><path d="M8 21h8M12 17v4"/>',
    "target": '<circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="6"/><circle cx="12" cy="12" r="2"/>',
    "activity": '<path d="M22 12h-4l-3 9L9 3l-3 9H2"/>',
    "ban": '<circle cx="12" cy="12" r="10"/><path d="m4.9 4.9 14.2 14.2"/>',
    "external": '<path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 '
                '2-2h6"/>',
}


def icon(name: str, size: int = 18, cls: str = "") -> str:
    return (f'<svg class="ic {cls}" width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" '
            f'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" '
            f'aria-hidden="true">{_ICON_PATHS.get(name, "")}</svg>')


# --------------------------------------------------------------------------- vocabulary
# status -> (label, tone, help text)
STATUS = {
    "NEW": ("New", "slate", "Just sourced, not scored yet"),
    "DISCARDED_LOW_ICP": ("Low fit", "slate", "Below the ICP score threshold, discarded"),
    "COPY_FAILED": ("Copy failed", "red", "Claude's copy failed QA twice"),
    "READY": ("Ready", "blue", "Copy written, waiting for your review"),
    "REJECTED": ("Rejected", "slate", "You rejected it in review"),
    "QUEUED": ("Emailing", "indigo", "In the 3-email sequence; stops by itself when they reply"),
    "REPLIED": ("Replied", "teal", "Replied; handled automatically"),
    "INFO_REPLY_PENDING": ("Answer pending", "amber", "Asked a question; draft answer waiting"),
    "INFO_REPLIED": ("Answered", "teal", "Their question was answered"),
    "OOO": ("Out of office", "slate", "Re-engage scheduled after their return"),
    "NOT_NOW": ("Not now", "amber", "Re-engage scheduled for later"),
    "REFERRAL": ("Referral", "violet", "Pointed us to someone else"),
    "HANDED_OFF": ("Hot lead", "green", "High intent; a human owns this thread"),
    "DO_NOT_CONTACT": ("Do not contact", "red", "Opted out; blocked everywhere"),
    "BOUNCED": ("Bounced", "red", "Address is invalid"),
}

INTENT = {
    "HIGH_INTENT": ("Hot lead", "green"),
    "INFO_REQUEST": ("Question", "blue"),
    "REFERRAL": ("Referral", "violet"),
    "NOT_NOW": ("Not now", "amber"),
    "OUT_OF_OFFICE": ("Out of office", "slate"),
    "HARD_NO": ("Opt-out", "red"),
    "OTHER": ("Needs a human", "slate"),
}

ANGLE = {
    "linkedin_post": "LinkedIn post", "funding": "Funding", "hiring": "Hiring", "tech_stack": "Tech stack",
    "role_pain": "Role pain", "industry_pain": "Industry pain", "company_news": "Company news",
}


# scheduled actions: kind -> (title, icon, one-line explanation)
ACTION_KIND = {
    "send_reply": ("Reply to their message", "send", "Claude's answer to their reply, sent in the same email thread."),
    "seq_email": ("Send sequence email", "send", "One of the 3 cold emails, sent in the prospect's business hours."),
    "reengage": ("Follow up again", "clock", "A fresh, short email in the same thread when the time they asked for comes."),
}
# action status -> (label, tone)
ACTION_STATUS = {
    "awaiting_approval": ("Waiting for your approval", "amber"),
    "pending": ("Scheduled", "blue"),
    "running": ("Running now", "indigo"),
    "done": ("Sent", "green"),
    "failed": ("Failed", "red"),
    "cancelled": ("Cancelled", "slate"),
    "rejected": ("Cancelled by you", "slate"),
}
# The person using the dashboard (Zephico, Ahmedabad) reads times in their own zone too.
VIEWER_TZ = os.getenv("UI_TIMEZONE") or os.getenv("SCHEDULE_TIMEZONE") or "Asia/Kolkata"


def action_title(kind: str) -> str:
    return ACTION_KIND.get(kind, (kind.replace("_", " ").capitalize(), "clock", ""))[0]


def action_badge(status: str) -> str:
    label, tone = ACTION_STATUS.get(status, (status.replace("_", " ").capitalize(), "slate"))
    return f'<span class="badge t-{tone}"><i></i>{E(label)}</span>'


def _zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def when(dt: datetime | None, tz: str | None = None) -> str:
    """Naive-UTC datetime -> 'Mon, 1 Mar 2027 · 10:42 AM' in the given zone."""
    if not dt:
        return "-"
    local = dt.replace(tzinfo=timezone.utc).astimezone(_zone(tz))
    return f"{local:%a}, {local.day} {local:%b %Y} · {local.strftime('%I:%M %p').lstrip('0')}"


def tz_label(tz: str | None) -> str:
    """'America/Chicago' -> 'Chicago time'; 'Asia/Kolkata' -> 'India time'."""
    if not tz:
        return "UTC"
    if tz in ("Asia/Kolkata", "Asia/Calcutta"):
        return "IST"
    return tz.split("/")[-1].replace("_", " ") + " time"


def countdown(dt: datetime | None, now: datetime) -> str:
    """'in 83 days', 'in 5 hours', 'tomorrow', 'overdue'."""
    if not dt:
        return "-"
    secs = (dt - now).total_seconds()
    if secs < 0:
        return "due now"
    days = int(secs // 86400)
    if days >= 2:
        return f"in {days} days"
    if days == 1:
        return "tomorrow"
    hours = int(secs // 3600)
    return f"in {hours} hour{'s' if hours != 1 else ''}" if hours else f"in {max(1, int(secs // 60))} min"


def status_badge(status: str | None) -> str:
    label, tone, tip = STATUS.get(status or "", (status or "-", "slate", ""))
    return f'<span class="badge t-{tone}" title="{E(tip)}"><i></i>{E(label)}</span>'


def intent_badge(intent: str | None, confidence: float | None = None) -> str:
    label, tone = INTENT.get(intent or "", ((intent or "Unclassified").replace("_", " ").title(), "slate"))
    conf = "" if confidence is None else f'<span class="conf">{round(confidence * 100)}%</span>'
    return f'<span class="badge t-{tone}"><i></i>{E(label)}{conf}</span>'


def chip(text: str, tone: str = "slate") -> str:
    return f'<span class="chip t-{tone}">{E(text)}</span>'


def score_ring(score: int | None) -> str:
    if score is None:
        return '<span class="score s-none">–</span>'
    tone = "hi" if score >= 8 else "mid" if score >= 7 else "lo"
    return f'<span class="score s-{tone}" title="ICP fit score from Claude (1-10)">{score}<small>/10</small></span>'


def avatar(name: str | None, email: str | None = None) -> str:
    base = (name or email or "?").strip()
    parts = [p for p in base.replace("@", " ").split() if p]
    initials = "".join(p[0] for p in parts[:2]).upper() or "?"
    hue = sum(ord(c) for c in base) % 360
    return f'<span class="avatar" style="--h:{hue}">{E(initials)}</span>'


def clock12(hhmm: str) -> str:
    """'06:00' -> '6:00 AM', '17:30' -> '5:30 PM'."""
    try:
        h, m = (int(x) for x in str(hhmm).split(":")[:2])
    except ValueError:
        return str(hhmm)
    return f"{(h % 12) or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


def hours12(rng: tuple[int, int]) -> str:
    """(9, 17) -> '9:00 AM - 5:00 PM'."""
    return f"{clock12(f'{rng[0]}:00')} - {clock12(f'{rng[1]}:00')}"


def ago_text(dt: datetime | None, now: datetime) -> str:
    """Plain text (safe for messages and escaped fields): 'today, 11:34 AM', 'Sat 5 Dec, 3:20 PM'."""
    if not dt:
        return "-"
    z = _zone(VIEWER_TZ)
    local = dt.replace(tzinfo=timezone.utc).astimezone(z)
    today = now.replace(tzinfo=timezone.utc).astimezone(z).date()
    t = local.strftime("%I:%M %p").lstrip("0")
    diff = (local.date() - today).days
    if diff == 0:
        day = "today"
    elif diff == -1:
        day = "yesterday"
    elif diff == 1:
        day = "tomorrow"
    elif local.year == today.year:
        day = f"{local:%a} {local.day} {local:%b}"
    else:
        day = f"{local.day} {local:%b %Y}"
    return f"{day}, {t}"


def ago(dt: datetime | None, now: datetime) -> str:
    """Same as ago_text, wrapped in a <time> tag whose hover shows how long ago / how far away (HTML)."""
    if not dt:
        return "-"
    rel_txt = rel(dt, now).split(">", 1)[1].rsplit("<", 1)[0]
    return f'<time title="{rel_txt} · {tz_label(VIEWER_TZ)}">{ago_text(dt, now)}</time>'


def rel(dt: datetime | None, now: datetime) -> str:
    """Relative only: '3d ago', 'in 2h'."""
    if not dt:
        return "-"
    secs = (now - dt).total_seconds()
    future = secs < 0
    secs = abs(secs)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= n:
            v = f"{int(secs // n)}{unit}"
            break
    else:
        v = "just now"
        return f'<time title="{when(dt, VIEWER_TZ)} {tz_label(VIEWER_TZ)}">{v}</time>'
    return f'<time title="{when(dt, VIEWER_TZ)} {tz_label(VIEWER_TZ)}">{"in " + v if future else v + " ago"}</time>'


def empty(title: str, text: str, ic: str = "inbox") -> str:
    return (f'<div class="empty">{icon(ic, 28)}<h4>{E(title)}</h4><p>{E(text)}</p></div>')


def para(text: str | None) -> str:
    """Email body -> escaped HTML paragraphs."""
    blocks = [b.strip() for b in (text or "").replace("\r", "").split("\n\n") if b.strip()]
    return "".join(f"<p>{E(b).replace(chr(10), '<br>')}</p>" for b in blocks) or '<p class="muted">-</p>'


def csrf_input(tok: str) -> str:
    # attribute format is relied on by tests: name=csrf value='<hex>'
    return f"<input type=hidden name=csrf value='{tok}'>"


def stat(label: str, value: int | str, ic: str, tone: str, href: str | None = None, hint: str = "") -> str:
    inner = (f'<div class="stat-ic t-{tone}">{icon(ic, 20)}</div><div class="stat-body">'
             f'<div class="stat-label">{E(label)}</div><div class="stat-value">{E(str(value))}</div>'
             f'{f"<div class=stat-hint>{E(hint)}</div>" if hint else ""}</div>')
    return f'<a class="stat" href="{href}">{inner}</a>' if href else f'<div class="stat">{inner}</div>'


# --------------------------------------------------------------------------- shell
def theme_switch() -> str:
    return ('<div class="theme-switch" role="group" aria-label="Colour theme">'
            + "".join(f'<button type="button" data-theme-set="{k}" aria-pressed="false" title="{t}">{icon(i, 15)}</button>'
                      for k, t, i in (("light", "Light", "sun"), ("auto", "Match system", "monitor"), ("dark", "Dark", "moon")))
            + '</div>')


NAV = [
    ("dashboard", "Dashboard", "/review", "dashboard"),
    ("leads", "Leads", "/leads", "users"),
    ("approvals", "Approvals", "/approvals", "check-circle"),
    ("followups", "Follow-ups", "/followups", "calendar"),
    ("replies", "Replies", "/replies", "message"),
    ("analytics", "Analytics", "/analytics", "chart"),
    ("system", "System", "/system", "settings"),
]


def login_page(*, company: str, next: str, error: str = "") -> str:
    err = (f'<div class="login-err">{icon("alert", 16)}<span>Wrong username or password. Please try again.</span></div>'
           if error else "")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="robots" content="noindex">
<script>try{{var t=localStorage.getItem('theme');if(t==='light'||t==='dark')document.documentElement.dataset.theme=t}}catch(e){{}}</script>
<title>Sign in · {E(company)} Outbound</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>{CSS}</style></head>
<body class="login-body">
<div class="login-wrap">
  <div class="login-side">
    <div class="brand"><span class="logo">Z</span><div><b>{E(company)}</b><span>Outbound Engine</span></div></div>
    <h1>Find the right companies,<br>write the first email,<br>and never miss a reply.</h1>
    <ul>
      <li>{icon("search", 18)}<span>Finds companies that fit, every morning</span></li>
      <li>{icon("sparkles", 18)}<span>Claude writes a personal email for each one</span></li>
      <li>{icon("message", 18)}<span>Reads every reply and tells you what to do next</span></li>
    </ul>
  </div>
  <form class="login-card" method="post" action="/login" autocomplete="on">
    <h2>Sign in</h2>
    <p class="muted">Use the username and password you were given.</p>
    {err}
    <input type="hidden" name="next" value="{E(next)}">
    <label>Username<input name="username" autocomplete="username" required autofocus></label>
    <label>Password<span class="pw"><input name="password" type="password" autocomplete="current-password" required id="pw">
      <button type="button" class="pw-eye" onclick="var p=document.getElementById('pw');p.type=p.type==='password'?'text':'password'" aria-label="Show password">Show</button></span></label>
    <button class="btn btn-primary login-btn" type="submit">Sign in {icon("arrow-right", 16)}</button>
    <p class="small muted login-foot">{icon("shield", 13)} Private dashboard. Your session stays signed in for 7 days on this device.</p>
  </form>
</div>
</body></html>"""


def layout(*, title: str, active: str, body: str, company: str, mode: dict, counts: dict | None = None,
           flash: str | None = None, flash_tone: str = "green", viewer: bool = False) -> str:
    counts = counts or {}
    nav = "".join(
        f'<a href="{href}" class="nav-item{" active" if key == active else ""}">{icon(ic)}<span>{label}</span>'
        f'{f"<b class=nav-count>{counts[key]}</b>" if counts.get(key) else ""}</a>'
        for key, label, href, ic in NAV)
    live = not mode.get("dry_run")
    mode_html = (
        f'<div class="mode {"live" if live else "safe"}">{icon("shield", 16)}<div>'
        f'<b>{"LIVE" if live else "Dry run"}</b><span>{"Emails are really sent" if live else "Nothing is sent automatically"}</span></div></div>'
        f'<div class="mode-row"><span>Auto-reply</span>{chip("On" if mode.get("auto_reply") else "Approval", "green" if mode.get("auto_reply") else "blue")}</div>'
        f'<div class="mode-row"><span>Data</span>{chip("Mock" if mode.get("mock") else "Live APIs", "amber" if mode.get("mock") else "green")}</div>')
    breaker = mode.get("breaker")
    banner = (f'<div class="banner t-red">{icon("alert")}<div><b>Circuit breaker is open.</b> {E(breaker)} '
              f'Sending is paused. Fix deliverability, then run <code>outbound circuit reset --resume</code>.</div></div>'
              if breaker else "")
    if viewer:
        banner = (f'<div class="banner t-blue">{icon("shield")}<div><b>View-only preview.</b> Look around freely and '
                  f'share your feedback. Buttons that send or change things are turned off for this login.</div></div>') + banner
    fl = f'<div class="banner t-{flash_tone}">{icon("check-circle" if flash_tone == "green" else "alert")}<div>{E(flash)}</div></div>' if flash else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark">
<script>try{{var t=localStorage.getItem('theme');if(t==='light'||t==='dark')document.documentElement.dataset.theme=t}}catch(e){{}}</script>
<title>{E(title)} · {E(company)} Outbound</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='8' fill='%234f46e5'/%3E%3Cpath d='M9 10h14L9 22h14' stroke='white' stroke-width='3' fill='none' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E">
<style>{CSS}</style></head>
<body{' class="viewer"' if viewer else ""}>
<input type="checkbox" id="nav-toggle" class="nav-toggle" aria-label="Toggle menu">
<aside class="sidebar">
  <div class="brand"><span class="logo">Z</span><div><b>{E(company)}</b><span>Outbound Engine</span></div></div>
  <nav>{nav}</nav>
  <div class="side-foot">{mode_html}<div class="side-theme"><span>Theme</span>{theme_switch()}</div><a class="logout" href="/logout">{icon("arrow-left", 15)}<span>Log out{" (viewer)" if viewer else ""}</span></a></div>
</aside>
<label for="nav-toggle" class="scrim"></label>
<div class="main">
  <header class="topbar">
    <label for="nav-toggle" class="icon-btn menu-btn" title="Menu">{icon("menu", 20)}</label>
    <h1>{E(title)}</h1>
    <form class="search" action="/leads" method="get">{icon("search", 16)}<input name="q" placeholder="Search leads, companies, emails" aria-label="Search leads"></form>
    {theme_switch()}
  </header>
  <main class="content">{banner}{fl}{body}</main>
</div>
<script>{JS}</script>
</body></html>"""


def sort_head(label: str, key: str, cur: str, direction: str, href) -> str:
    """Clickable column header: click once to sort, again to flip ascending/descending."""
    on = key == cur
    nxt = ("asc" if direction == "desc" else "desc") if on else SORT_DEFAULT_DIR.get(key, "asc")
    ic = icon("sort-up" if direction == "asc" else "sort-down", 14) if on else icon("sort", 13)
    tip = f"Sorted {'ascending' if direction == 'asc' else 'descending'}; click to flip" if on else f"Sort by {label.lower()}"
    return f'<a class="th-sort{" on" if on else ""}" href="{E(href(key, nxt))}" title="{E(tip)}">{E(label)}{ic}</a>'


SORT_DEFAULT_DIR = {"fit": "desc", "updated": "desc", "added": "desc", "followup": "asc"}


def section(title: str, body: str, *, count: int | None = None, action: str = "", sub: str = "") -> str:
    c = f'<span class="count">{count}</span>' if count is not None else ""
    s = f'<p class="sec-sub">{E(sub)}</p>' if sub else ""
    return f'<section class="sec"><div class="sec-head"><div><h2>{E(title)}{c}</h2>{s}</div>{action}</div>{body}</section>'


def table(headers: Iterable[str], rows: Iterable[Iterable[str]], cls: str = "",
          head_html: list[str] | None = None) -> str:
    hs = list(headers)
    th = "".join(f"<th>{head_html[i] if head_html else E(h)}</th>" for i, h in enumerate(hs))
    trs = "".join("<tr>" + "".join(f'<td data-label="{E(hs[i]) if i < len(hs) else ""}"><div class="cell">{c}</div></td>'
                                     for i, c in enumerate(r)) + "</tr>" for r in rows)
    return f'<div class="table-wrap {cls}"><table><thead><tr>{th}</tr></thead><tbody>{trs}</tbody></table></div>'


# --------------------------------------------------------------------------- styles
CSS_DARK = """
  color-scheme:dark;
  --bg:#0b0f19;--panel:#111827;--panel-2:#0f1522;--line:#1f2937;--line-2:#1a2230;
  --text:#e5e7eb;--text-2:#cbd5e1;--muted:#94a3b8;--faint:#64748b;
  --brand:#818cf8;--brand-2:#6366f1;--brand-soft:#1e1b4b;--brand-ink:#c7d2fe;
  --shadow:0 1px 2px rgba(0,0,0,.3);--shadow-lg:0 10px 40px rgba(0,0,0,.5);
  --green-bg:#052e1a;--green-ink:#86efac;--blue-bg:#0b1f45;--blue-ink:#93c5fd;--indigo-bg:#1e1b4b;--indigo-ink:#c7d2fe;
  --violet-bg:#2e1065;--violet-ink:#ddd6fe;--amber-bg:#3a2506;--amber-ink:#fcd34d;--red-bg:#3b0d0d;--red-ink:#fca5a5;
  --teal-bg:#042f2e;--teal-ink:#5eead4;--slate-bg:#1e293b;--slate-ink:#cbd5e1;
"""
DARK_AVATAR = "color:hsl(var(--h) 70% 85%);background:hsl(var(--h) 35% 22%)"

CSS = (":root[data-theme=dark]{" + CSS_DARK + "}"
       "@media (prefers-color-scheme:dark){:root:not([data-theme=light]){" + CSS_DARK + "}}"
       ":root[data-theme=dark] .avatar{" + DARK_AVATAR + "}"
       "@media (prefers-color-scheme:dark){:root:not([data-theme=light]) .avatar{" + DARK_AVATAR + "}}") + r"""
:root{
  color-scheme:light;
  --bg:#f6f7fb;--panel:#fff;--panel-2:#f9fafc;--line:#e7e9f0;--line-2:#eef0f5;
  --text:#0f172a;--text-2:#475569;--muted:#64748b;--faint:#94a3b8;
  --brand:#4f46e5;--brand-2:#6366f1;--brand-soft:#eef2ff;--brand-ink:#3730a3;
  --radius:14px;--radius-sm:10px;--shadow:0 1px 2px rgba(15,23,42,.04),0 4px 16px rgba(15,23,42,.05);
  --shadow-lg:0 10px 40px rgba(15,23,42,.12);--side:260px;
  --green:#16a34a;--green-bg:#ecfdf3;--green-ink:#166534;
  --blue:#2563eb;--blue-bg:#eff6ff;--blue-ink:#1e40af;
  --indigo:#4f46e5;--indigo-bg:#eef2ff;--indigo-ink:#3730a3;
  --violet:#7c3aed;--violet-bg:#f5f3ff;--violet-ink:#5b21b6;
  --amber:#d97706;--amber-bg:#fffbeb;--amber-ink:#92400e;
  --red:#dc2626;--red-bg:#fef2f2;--red-ink:#991b1b;
  --teal:#0d9488;--teal-bg:#f0fdfa;--teal-ink:#115e59;
  --slate:#64748b;--slate-bg:#f1f5f9;--slate-ink:#334155;
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--text);font:14.5px/1.55 Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;-webkit-font-smoothing:antialiased;transition:background .2s,color .2s}
a{color:var(--brand);text-decoration:none} a:hover{text-decoration:underline}
code{font:12.5px ui-monospace,SFMono-Regular,Consolas,monospace;background:var(--slate-bg);padding:1px 6px;border-radius:6px}
h1,h2,h3,h4{margin:0;letter-spacing:-.01em}
.muted{color:var(--muted)} .small{font-size:12.5px}
.ic{flex:none;display:inline-block;vertical-align:middle}
time{white-space:nowrap}

/* sidebar */
.sidebar{position:fixed;inset:0 auto 0 0;width:var(--side);background:var(--panel);border-right:1px solid var(--line);display:flex;flex-direction:column;z-index:40;transition:transform .2s ease}
.brand{display:flex;align-items:center;gap:12px;padding:20px 20px 18px}
.brand b{display:block;font-size:15px;line-height:1.2} .brand div span{font-size:12px;color:var(--muted)}
.brand .logo{font-size:17px;width:36px;height:36px;border-radius:10px;display:grid;place-items:center;color:#fff;font-weight:700;background:linear-gradient(135deg,#4f46e5,#7c3aed);box-shadow:0 4px 12px rgba(79,70,229,.35)}
nav{padding:6px 12px;display:flex;flex-direction:column;gap:2px;flex:1}
.nav-item{display:flex;align-items:center;gap:12px;padding:10px 12px;border-radius:10px;color:var(--text-2);font-weight:500}
.nav-item:hover{background:var(--panel-2);text-decoration:none;color:var(--text)}
.nav-item.active{background:var(--brand-soft);color:var(--brand-ink)}
.nav-item.active .ic{color:var(--brand)}
.nav-count{margin-left:auto;background:var(--brand);color:#fff;font-size:11px;min-width:20px;height:20px;padding:0 6px;border-radius:10px;display:grid;place-items:center}
.side-foot{padding:14px;border-top:1px solid var(--line);display:flex;flex-direction:column;gap:8px}
.mode{display:flex;gap:10px;align-items:center;padding:10px 12px;border-radius:10px}
.mode b{display:block;font-size:13px} .mode span{font-size:11.5px;opacity:.85}
.mode.safe{background:var(--blue-bg);color:var(--blue-ink)} .mode.live{background:var(--green-bg);color:var(--green-ink)}
.mode-row{display:flex;justify-content:space-between;align-items:center;font-size:12.5px;color:var(--muted);padding:0 4px}
.side-theme{display:none}

/* theme switch */
.theme-switch{display:inline-flex;padding:3px;gap:2px;border:1px solid var(--line);border-radius:10px;background:var(--panel)}
.theme-switch button{all:unset;cursor:pointer;width:30px;height:28px;display:grid;place-items:center;border-radius:7px;color:var(--muted)}
.theme-switch button:hover{color:var(--text);background:var(--panel-2)}
.theme-switch button[aria-pressed=true]{background:var(--brand-soft);color:var(--brand)}
.theme-switch button:focus-visible{outline:2px solid var(--brand)}

/* main */
.main{margin-left:var(--side);min-height:100vh}
.topbar{position:sticky;top:0;z-index:30;display:flex;align-items:center;gap:16px;padding:14px 32px;background:color-mix(in srgb,var(--bg) 85%,transparent);backdrop-filter:blur(10px);border-bottom:1px solid var(--line)}
.topbar h1{font-size:20px;font-weight:700}
.search{margin-left:auto;display:flex;align-items:center;gap:8px;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:0 12px;width:min(360px,40vw);color:var(--muted)}
.search input{border:0;outline:0;background:transparent;color:var(--text);font:inherit;padding:9px 0;width:100%}
.search:focus-within{border-color:var(--brand);box-shadow:0 0 0 3px var(--brand-soft)}
.content{padding:24px 32px 64px;max-width:1280px}
.icon-btn.menu-btn{display:none}
.nav-toggle,.scrim{display:none}

/* sections & cards */
.sec{margin-top:28px} .sec:first-child{margin-top:0}
.sec-head{display:flex;align-items:flex-end;justify-content:space-between;gap:12px;margin-bottom:12px}
.sec-head h2{font-size:16px;font-weight:650;display:flex;align-items:center;gap:8px}
.sec-sub{margin:2px 0 0;color:var(--muted);font-size:13px}
.count{font-size:12px;font-weight:600;background:var(--slate-bg);color:var(--slate-ink);border-radius:999px;padding:1px 9px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);box-shadow:var(--shadow)}
.card-pad{padding:18px 20px}
.stack{display:grid;gap:16px}

/* stats */
.stats{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:14px}
@media (max-width:1400px){.stats{grid-template-columns:repeat(3,minmax(0,1fr))}}
.stat{display:flex;gap:14px;align-items:center;padding:16px 18px;background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);box-shadow:var(--shadow);color:inherit;transition:transform .12s,box-shadow .12s}
a.stat:hover{text-decoration:none;transform:translateY(-1px);box-shadow:var(--shadow-lg)}
.stat-ic{width:42px;height:42px;border-radius:12px;display:grid;place-items:center;flex:none}
.stat-label{font-size:12.5px;color:var(--muted);font-weight:500}
.stat-value{font-size:24px;font-weight:700;line-height:1.2;letter-spacing:-.02em}
.stat-hint{font-size:11.5px;color:var(--faint)}

/* tones */
.t-green{background:var(--green-bg);color:var(--green-ink)} .t-blue{background:var(--blue-bg);color:var(--blue-ink)}
.t-indigo{background:var(--indigo-bg);color:var(--indigo-ink)} .t-violet{background:var(--violet-bg);color:var(--violet-ink)}
.t-amber{background:var(--amber-bg);color:var(--amber-ink)} .t-red{background:var(--red-bg);color:var(--red-ink)}
.t-teal{background:var(--teal-bg);color:var(--teal-ink)} .t-slate{background:var(--slate-bg);color:var(--slate-ink)}

/* badges & chips */
.badge{display:inline-flex;align-items:center;gap:6px;font-size:12px;font-weight:600;padding:3px 10px;border-radius:999px;white-space:nowrap}
.badge i{width:6px;height:6px;border-radius:50%;background:currentColor;opacity:.8}
.badge .conf{font-weight:500;opacity:.75;margin-left:2px}
.chip{display:inline-block;font-size:11.5px;font-weight:600;padding:2px 9px;border-radius:999px;white-space:nowrap}
.score{display:inline-flex;align-items:baseline;gap:1px;font-weight:700;font-size:15px;padding:4px 10px;border-radius:10px}
.score small{font-size:10.5px;font-weight:600;opacity:.7}
.s-hi{background:var(--green-bg);color:var(--green-ink)} .s-mid{background:var(--blue-bg);color:var(--blue-ink)}
.s-lo{background:var(--amber-bg);color:var(--amber-ink)} .s-none{color:var(--faint)}
.avatar{--h:230;width:38px;height:38px;border-radius:50%;flex:none;display:grid;place-items:center;font-weight:650;font-size:13px;color:hsl(var(--h) 55% 30%);background:hsl(var(--h) 70% 92%)}

/* buttons */
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;font:600 13.5px Inter,system-ui,sans-serif;padding:9px 16px;border-radius:10px;border:1px solid transparent;cursor:pointer;white-space:nowrap;text-decoration:none!important;transition:background .12s,box-shadow .12s,transform .05s}
.btn:active{transform:translateY(1px)}
.btn-primary{background:var(--brand-2);color:#fff;box-shadow:0 1px 2px rgba(79,70,229,.3)} .btn-primary:hover{background:#4338ca}
.btn-success{background:#16a34a;color:#fff} .btn-success:hover{background:#15803d}
.btn-ghost{background:var(--panel);color:var(--text);border-color:var(--line)} .btn-ghost:hover{background:var(--panel-2)}
.btn-danger{background:var(--panel);color:var(--red);border-color:var(--line)} .btn-danger:hover{background:var(--red-bg)}
.btn-sm{padding:6px 12px;font-size:12.5px;border-radius:8px}
.icon-btn{display:inline-grid;place-items:center;width:36px;height:36px;border-radius:10px;border:1px solid var(--line);background:var(--panel);color:var(--text-2);cursor:pointer}
.actions{display:flex;gap:8px;flex-wrap:wrap} .actions form{margin:0}

/* banners */
.banner{display:flex;gap:12px;align-items:flex-start;padding:12px 16px;border-radius:12px;margin-bottom:18px;font-size:13.5px}
.banner .ic{margin-top:2px}

/* lists */
.list{display:flex;flex-direction:column}
.row-item{display:flex;align-items:center;gap:14px;padding:14px 18px;border-top:1px solid var(--line-2);color:inherit}
.row-item:first-child{border-top:0}
a.row-item:hover{background:var(--panel-2);text-decoration:none}
.row-main{flex:1;min-width:0}
.row-title{font-weight:600;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.row-sub{color:var(--muted);font-size:12.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.row-quote{color:var(--text-2);font-size:13px;margin-top:4px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.row-meta{display:flex;align-items:center;gap:10px;color:var(--muted);font-size:12.5px;flex:none}
.urgent{box-shadow:inset 3px 0 0 var(--green)}

/* lead review card */
.lead{padding:0;overflow:hidden}
.lead-head{display:flex;gap:14px;align-items:flex-start;padding:18px 20px}
.lead-who{flex:1;min-width:0}
.lead-who h3{font-size:15.5px;font-weight:650}
.lead-who .sub{color:var(--muted);font-size:13px;display:flex;gap:4px 14px;flex-wrap:wrap;align-items:center}
.nowrap{white-space:nowrap;display:inline-flex;align-items:center;gap:5px}
.why{margin:0 20px 14px;padding:10px 14px;background:var(--panel-2);border:1px solid var(--line-2);border-radius:10px;font-size:13px;color:var(--text-2)}
.why b{color:var(--text)}
.signal{margin:0 20px 14px;padding:10px 14px;border-radius:10px;font-size:13px;display:flex;gap:10px}
.tabs{border-top:1px solid var(--line)}
.tabs>input{position:absolute;opacity:0;pointer-events:none}
.tab-bar{display:flex;gap:4px;padding:10px 16px 0;overflow-x:auto;overflow-y:hidden;scrollbar-width:none;border-bottom:1px solid var(--line)}
.tab-bar::-webkit-scrollbar{display:none}
.tab-bar label{padding:8px 12px;font-size:13px;font-weight:600;color:var(--muted);cursor:pointer;border-bottom:2px solid transparent;margin-bottom:-1px;white-space:nowrap}
.tab-bar label:hover{color:var(--text)}
article.tab-panel{display:none;padding:16px 20px}
.tabs>input:nth-of-type(1):checked~.tab-bar label:nth-child(1),.tabs>input:nth-of-type(2):checked~.tab-bar label:nth-child(2),
.tabs>input:nth-of-type(3):checked~.tab-bar label:nth-child(3),.tabs>input:nth-of-type(4):checked~.tab-bar label:nth-child(4){color:var(--brand);border-color:var(--brand)}
.tabs>input:nth-of-type(1):checked~article.tab-panel:nth-of-type(1),.tabs>input:nth-of-type(2):checked~article.tab-panel:nth-of-type(2),
.tabs>input:nth-of-type(3):checked~article.tab-panel:nth-of-type(3),.tabs>input:nth-of-type(4):checked~article.tab-panel:nth-of-type(4){display:block}
.tabs>input:focus-visible~.tab-bar{outline:2px solid var(--brand);outline-offset:-2px}
.email{border:1px solid var(--line);border-radius:12px;overflow:hidden;background:var(--panel)}
.email-meta{padding:10px 14px;background:var(--panel-2);border-bottom:1px solid var(--line);font-size:12.5px;color:var(--muted);display:grid;gap:2px}
.email-meta b{color:var(--text);font-weight:600}
.email-body{padding:14px 16px;font-size:14px;color:var(--text)}
.email-body p{margin:0 0 10px} .email-body p:last-child{margin:0}
.email-foot{display:flex;justify-content:space-between;align-items:center;padding:8px 14px;border-top:1px solid var(--line-2);font-size:12px;color:var(--faint)}
.lead-foot{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:14px 20px;border-top:1px solid var(--line);background:var(--panel-2);flex-wrap:wrap}

/* tables */
.table-wrap{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);box-shadow:var(--shadow);overflow:auto}
table{border-collapse:collapse;width:100%;font-size:13.5px}
th{text-align:left;font-size:12px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.04em;padding:11px 16px;background:var(--panel-2);border-bottom:1px solid var(--line);white-space:nowrap}
td{padding:12px 16px;border-top:1px solid var(--line-2);vertical-align:middle}
tbody tr:first-child td{border-top:0}
tbody tr:hover{background:var(--panel-2)}
.cell-person{display:flex;gap:10px;align-items:center;min-width:220px}
.cell-person b{display:block;font-weight:600} .cell-person span{color:var(--muted);font-size:12.5px}
.clip{max-width:420px;overflow:hidden;text-overflow:ellipsis;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}

/* filters */
.filters{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px}
.filter{display:inline-flex;align-items:center;gap:6px;padding:6px 12px;border-radius:999px;border:1px solid var(--line);background:var(--panel);color:var(--text-2);font-size:12.5px;font-weight:600}
.filter:hover{text-decoration:none;border-color:var(--brand)}
.filter.on{background:var(--brand);border-color:var(--brand);color:#fff}
.filter b{font-weight:600;opacity:.7}

/* detail layout */
.grid-2{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(0,1fr);gap:20px;align-items:start}
.kv{display:grid;grid-template-columns:auto 1fr;gap:8px 16px;font-size:13.5px;margin:0}
.kv dt{color:var(--muted)} .kv dd{margin:0;min-width:0;overflow-wrap:anywhere}
.quote{border-left:3px solid var(--brand);background:var(--panel-2);padding:12px 16px;border-radius:0 10px 10px 0;font-size:14px;white-space:pre-wrap;margin:0}
.timeline{list-style:none;margin:0;padding:0}
.timeline li{position:relative;padding:0 0 16px 22px;font-size:13px}
.timeline li:before{content:"";position:absolute;left:5px;top:6px;width:8px;height:8px;border-radius:50%;background:var(--brand)}
.timeline li:after{content:"";position:absolute;left:8.5px;top:16px;bottom:0;width:1px;background:var(--line)}
.timeline li:last-child:after{display:none}
.timeline b{font-weight:600} .timeline .muted{font-size:12px}
.editor textarea{width:100%;min-height:260px;resize:vertical;border:1px solid var(--line);border-radius:12px;padding:14px 16px;font:14px/1.6 Inter,system-ui,sans-serif;background:var(--panel);color:var(--text)}
.editor textarea:focus{outline:0;border-color:var(--brand);box-shadow:0 0 0 3px var(--brand-soft)}
.editor-bar{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-top:12px;flex-wrap:wrap}
.field{font-size:12.5px;color:var(--muted);margin-bottom:6px;font-weight:500}
.back{display:inline-flex;align-items:center;gap:6px;color:var(--muted);font-weight:500;font-size:13px;margin-bottom:14px}
.flag-list{display:flex;flex-direction:column;align-items:flex-start;gap:6px}
.flag-list .chip{white-space:normal;line-height:1.45;padding:4px 10px;border-radius:8px}
.pill-list{display:flex;gap:6px;flex-wrap:wrap}

/* scheduled actions */
.act{display:flex;gap:14px;align-items:flex-start;padding:16px 18px;border-top:1px solid var(--line-2);color:inherit}
.act:first-child{border-top:0}
a.act:hover{background:var(--panel-2);text-decoration:none}
.act-ic{width:40px;height:40px;border-radius:12px;display:grid;place-items:center;flex:none}
.act-main{flex:1;min-width:0}
.act-title{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-weight:650;font-size:14.5px}
.act-desc{color:var(--text-2);font-size:13px;margin-top:3px}
.act-when{display:flex;flex-wrap:wrap;gap:6px 16px;margin-top:10px;font-size:12.5px;color:var(--muted)}
.act-when span{display:inline-flex;align-items:center;gap:6px}
.act-when b{color:var(--text);font-weight:600}
.act-go{align-self:center;color:var(--faint)}
.when-box{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:1px;background:var(--line);border:1px solid var(--line);border-radius:12px;overflow:hidden;margin-top:6px}
.when-box>div{background:var(--panel-2);padding:12px 14px}
.when-box small{display:block;font-size:11.5px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}
.when-box b{display:block;font-size:14px;margin-top:3px}
.when-box span{font-size:12px;color:var(--muted)}
.steps{list-style:none;margin:6px 0 0;padding:0;counter-reset:s}
.steps li{position:relative;padding:0 0 12px 34px;font-size:13.5px;color:var(--text-2);counter-increment:s}
.steps li:before{content:counter(s);position:absolute;left:0;top:-1px;width:22px;height:22px;border-radius:50%;display:grid;place-items:center;font-size:11.5px;font-weight:700;background:var(--brand-soft);color:var(--brand-ink)}
.steps li:last-child{padding-bottom:0}
.steps b{color:var(--text)}
@media (max-width:640px){.when-box{grid-template-columns:1fr}.act{flex-wrap:wrap}.act-go{display:none}}

/* sortable headers + sort bar */
.th-sort{display:inline-flex;align-items:center;gap:4px;color:inherit;text-decoration:none!important;white-space:nowrap}
.th-sort .ic{opacity:.45} .th-sort:hover{color:var(--text)} .th-sort:hover .ic{opacity:.8}
.th-sort.on{color:var(--brand)} .th-sort.on .ic{opacity:1}
.list-bar{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:12px}
.list-bar .sec-sub{margin:0}
.sort-form{display:flex;align-items:center;gap:8px;font-size:12.5px;color:var(--muted);margin:0}
.sort-form select{font:500 13px Inter,system-ui,sans-serif;color:var(--text);background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:7px 30px 7px 10px;cursor:pointer;appearance:none;
  background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%2364748b' stroke-width='2.5'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E");background-repeat:no-repeat;background-position:right 10px center}
.sort-form select:focus{outline:0;border-color:var(--brand);box-shadow:0 0 0 3px var(--brand-soft)}
.fu-cell{display:flex;flex-direction:column;gap:3px;align-items:flex-start}
.fu-cell b{font-weight:600;font-size:13px}
@media (max-width:640px){.list-bar{flex-direction:column;align-items:stretch}.sort-form select{flex:1}}

/* replies: next step */
.next{display:flex;gap:10px;align-items:flex-start;color:inherit;min-width:200px;text-decoration:none!important}
a.next:hover b{color:var(--brand)}
.next-ic{width:28px;height:28px;border-radius:8px;display:grid;place-items:center;flex:none}
.next b{display:block;font-size:13px;font-weight:600;line-height:1.3}
.next small{display:block;font-size:12px;color:var(--muted);margin-top:2px}
.reply-msg{display:flex;flex-direction:column;gap:4px;max-width:420px}
.reply-msg .clip{max-width:420px}
.step-bar{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin-bottom:16px}
.step-pill{display:flex;align-items:center;gap:10px;padding:12px 14px;border-radius:12px;border:1px solid transparent;font-weight:600;font-size:13.5px;text-decoration:none!important;transition:box-shadow .12s,transform .12s}
.step-pill b{margin-left:auto;font-size:20px;font-weight:700}
.step-pill:hover{box-shadow:var(--shadow-lg);transform:translateY(-1px)}
.step-pill.on{border-color:currentColor;box-shadow:0 0 0 3px color-mix(in srgb,currentColor 15%,transparent)}
@media (max-width:900px){.step-bar{grid-template-columns:1fr 1fr}}
@media (max-width:640px){.next{min-width:0;text-align:left}.reply-msg{max-width:none;text-align:left}}

/* report */
.rbar{display:flex;align-items:center;gap:10px;min-width:160px}
.rbar-track{flex:1;height:8px;border-radius:99px;background:var(--line-2);overflow:hidden}
.rbar-fill{height:100%;border-radius:99px}
.rbar span{font-size:12px;color:var(--muted);min-width:34px;text-align:right;font-weight:600}
.rbar.big .rbar-track{height:12px}
.rnum{font-size:18px;font-weight:700}
.hrow{display:grid;grid-template-columns:minmax(0,1fr) auto 110px;gap:12px;align-items:center;padding:12px 0;border-top:1px solid var(--line-2)}
.hrow b{display:block;font-weight:600} .hrow .small{display:block}
.hval{text-align:right;white-space:nowrap} .hrow>div:last-child{text-align:right}
.mini-stats{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
.mini-stats>div{background:var(--panel-2);border:1px solid var(--line-2);border-radius:10px;padding:12px 14px}
.mini-stats small{display:block;font-size:12px;color:var(--muted);font-weight:500}
.mini-stats b{font-size:22px;font-weight:700} .mini-stats span{font-size:12px;color:var(--muted);margin-left:4px}
@media (max-width:640px){.hrow{grid-template-columns:1fr auto}.hrow>div:last-child{grid-column:1/-1;text-align:left}.rbar{min-width:0;flex:1}}
@media print{.sidebar,.topbar,.list-bar .actions,.btn{display:none!important}.main{margin:0}.content{padding:0}}

/* empty */
.empty{text-align:center;padding:36px 20px;color:var(--muted)}
.empty .ic{color:var(--faint)} .empty h4{margin:10px 0 4px;color:var(--text);font-size:14.5px} .empty p{margin:0;font-size:13px}

/* responsive */
@media (max-width:1100px){.grid-2{grid-template-columns:1fr}}
@media (max-width:900px){
  .sidebar{transform:translateX(-100%);box-shadow:var(--shadow-lg)}
  .nav-toggle:checked~.sidebar{transform:none}
  .nav-toggle:checked~.scrim{display:block;position:fixed;inset:0;background:rgba(15,23,42,.4);z-index:35}
  .main{margin-left:0}
  .icon-btn.menu-btn{display:inline-grid}
  .topbar{padding:12px 16px;gap:12px}
  .content{padding:18px 16px 48px}
}
@media (max-width:640px){
  .topbar h1{font-size:17px}
  .topbar .theme-switch{display:none}
  .side-theme{display:flex;justify-content:space-between;align-items:center;font-size:12.5px;color:var(--muted);padding:0 4px}
  .search{width:auto;flex:1}
  .stats{grid-template-columns:1fr 1fr;gap:10px}
  .stat{padding:12px;gap:10px} .stat-ic{width:34px;height:34px} .stat-value{font-size:20px}
  .lead-head{flex-wrap:wrap}
  .lead-foot .actions{width:100%} .lead-foot .actions form,.lead-foot .actions .btn{flex:1}
  .lead-foot .actions form .btn{width:100%}
  .row-item{flex-wrap:wrap} .row-meta{width:100%;justify-content:space-between}
  .table-wrap{background:transparent;border:0;box-shadow:none;overflow:visible}
  .table-wrap table,.table-wrap tbody,.table-wrap tr,.table-wrap td{display:block;width:100%}
  .table-wrap thead{display:none}
  .table-wrap tr{background:var(--panel);border:1px solid var(--line);border-radius:12px;margin-bottom:10px;padding:6px 0;box-shadow:var(--shadow)}
  .table-wrap td{border:0;padding:6px 14px;display:flex;justify-content:space-between;gap:12px;align-items:center;text-align:right}
  .table-wrap td:before{content:attr(data-label);font-size:11.5px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.04em;text-align:left}
  .table-wrap td[data-label=""]:before{display:none}
  .cell-person{min-width:0;text-align:left}
  .clip{max-width:60vw}
}
.hello{display:flex;justify-content:space-between;align-items:center;gap:16px;flex-wrap:wrap;padding:22px 26px;margin-bottom:28px;background:linear-gradient(135deg,#4f46e5,#7c3aed);color:#fff;border-radius:var(--radius);box-shadow:var(--shadow)}
.hello h2{font-size:22px;font-weight:700} .hello p{margin:4px 0 0;opacity:.88;font-size:13.5px}
.hello-tags{display:flex;gap:8px;flex-wrap:wrap} .hello-tags span{background:rgba(255,255,255,.15);border:1px solid rgba(255,255,255,.28);padding:5px 11px;border-radius:99px;font-size:12.5px;font-weight:500}
.todo{display:flex;align-items:center;gap:14px;padding:16px 20px;border-top:1px solid var(--line-2);color:inherit}
.todo:first-child{border-top:0} .todo:hover{background:var(--panel-2);text-decoration:none}
.todo-ic{width:42px;height:42px;border-radius:12px;display:grid;place-items:center;flex:none}
.todo-txt{flex:1;min-width:0;display:flex;flex-direction:column;gap:2px} .todo-txt b{font-size:15px;font-weight:600} .todo-txt small{color:var(--muted);font-size:13px}
.done-all{display:flex;align-items:center;gap:14px;padding:20px}
.journey{display:flex;align-items:stretch;padding:14px 10px 10px}
.j-step{flex:1;min-width:0;display:flex;flex-direction:column;align-items:center;text-align:center;padding:12px 8px;color:inherit;border-radius:12px}
.j-step:hover{background:var(--panel-2);text-decoration:none}
.j-ic{width:46px;height:46px;border-radius:14px;display:grid;place-items:center;margin-bottom:10px}
.j-num{font-size:28px;font-weight:700;line-height:1.1;letter-spacing:-.02em}
.j-step b{font-size:14px;margin-top:4px} .j-step small{color:var(--muted);font-size:12px;margin-top:2px}
.j-arrow{flex:none;align-self:center;margin-top:-34px;width:28px;height:28px;border-radius:50%;display:grid;place-items:center;background:var(--panel-2);border:1px solid var(--line);color:var(--faint)}
.j-foot i{width:20px;height:20px;border-radius:6px;display:inline-grid;place-items:center;font-style:normal}
.j-foot{display:flex;gap:18px;flex-wrap:wrap;align-items:center;padding:12px 20px;border-top:1px solid var(--line-2);font-size:12.5px;color:var(--muted)}
.j-foot span{display:inline-flex;align-items:center;gap:5px} .j-foot a{margin-left:auto;display:inline-flex;align-items:center;gap:4px;font-weight:500}
.dash-2>.sec{margin-top:0}
.dash-2{margin-top:28px;display:grid;grid-template-columns:minmax(0,1.5fr) minmax(0,1fr);gap:24px;align-items:start}
.up-row{display:flex;gap:12px;align-items:center;padding:13px 18px;border-top:1px solid var(--line-2);color:inherit}
.up-row:first-child{border-top:0} a.up-row:hover{background:var(--panel-2);text-decoration:none}
.up-row b{font-size:13.5px;display:block;font-weight:600} .up-row small{font-size:12.5px;color:var(--muted)}
.todo-q{margin-top:8px;padding:8px 12px;border-left:3px solid var(--line);background:var(--panel-2);border-radius:0 8px 8px 0;color:var(--text-2);font-size:13px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.todo-meta{font-size:12px;color:var(--faint);margin-top:6px}
.srow{display:flex;gap:16px;align-items:center;padding:14px 20px;border-top:1px solid var(--line-2);color:inherit}
.srow:first-child{border-top:0} .srow:hover{background:var(--panel-2);text-decoration:none}
.dtile{width:56px;flex:none;text-align:center;border-radius:12px;padding:7px 0;line-height:1.15}
.dtile small{display:block;font-size:10.5px;font-weight:700;text-transform:uppercase;letter-spacing:.08em}
.dtile b{display:block;font-size:22px;font-weight:700} .dtile span{display:block;font-size:11px;opacity:.85}
.srow-main{flex:1;min-width:0} .srow-title{font-weight:600;font-size:14.5px;display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.srow-sub{color:var(--muted);font-size:13px;margin-top:3px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.srow-when{text-align:right;flex:none;display:flex;flex-direction:column;align-items:flex-end;gap:2px;min-width:170px}
.srow-when b{font-size:14.5px} .srow-when small{font-size:12px;color:var(--muted)}
.srow-tags{display:flex;gap:6px;margin-top:4px;flex-wrap:wrap;justify-content:flex-end}
.numrow{display:grid;grid-template-columns:repeat(5,1fr);margin-bottom:4px}
.numrow a{padding:16px 10px;text-align:center;color:inherit;border-left:1px solid var(--line-2)} .numrow a:first-child{border-left:0}
.numrow a:hover{background:var(--panel-2);text-decoration:none}
.numrow b{display:block;font-size:26px;font-weight:700;line-height:1.2} .numrow span{font-size:12.5px;color:var(--muted)}
.howto{display:flex;gap:8px 10px;flex-wrap:wrap;align-items:center;margin:0 0 18px;font-size:13px;color:var(--text-2)}
.howto span{display:inline-flex;gap:7px;align-items:center}
.howto i{font-style:normal;width:20px;height:20px;border-radius:50%;display:grid;place-items:center;background:var(--brand-soft);color:var(--brand-ink);font-size:11px;font-weight:700}
.howto em{color:var(--faint);font-style:normal}
@media (max-width:640px){.numrow{grid-template-columns:repeat(3,1fr)}.srow{flex-wrap:wrap;padding:14px 16px}
  .srow-when{align-items:flex-start;text-align:left;width:100%;min-width:0;padding-left:72px}.srow-tags{justify-content:flex-start}}
@media (max-width:640px){.hello{padding:18px}.hello>div{min-width:0}.todo{padding:14px 16px}.todo .btn{display:none}.j-foot a{margin-left:0}}
@media (max-width:900px){.dash-2{grid-template-columns:1fr}.journey{flex-wrap:wrap}.j-step{flex:1 1 40%}.j-arrow{display:none}}
.viewer form[method=post] button,.viewer form[method=post] input[type=submit]{opacity:.45;pointer-events:none;cursor:not-allowed}
.viewer form[method=post] textarea{pointer-events:none}
.logout{display:flex;align-items:center;gap:8px;padding:8px 10px;border-radius:10px;color:var(--muted);font-size:13px;font-weight:500}
.logout:hover{background:var(--panel-2);color:var(--text);text-decoration:none}
.login-body{min-height:100vh;display:grid;place-items:center;padding:24px;background:radial-gradient(1200px 600px at 10% -10%,rgba(99,102,241,.18),transparent 60%),radial-gradient(900px 500px at 110% 110%,rgba(124,58,237,.16),transparent 60%),var(--bg)}
.login-wrap{width:100%;max-width:960px;display:grid;grid-template-columns:1.1fr 1fr;background:var(--panel);border:1px solid var(--line);border-radius:22px;box-shadow:var(--shadow-lg);overflow:hidden}
.login-side{padding:40px;background:linear-gradient(150deg,#4f46e5,#7c3aed);color:#fff;display:flex;flex-direction:column;gap:28px}
.login-side .brand{display:flex;gap:12px;align-items:center;padding:0;margin:0}
.login-side .brand>div>span{color:rgba(255,255,255,.82)!important} .login-side .brand>div>b{color:#fff} .login-side .brand b{display:block;font-size:16px} .login-side .brand span{font-size:12.5px;opacity:.85}
.login-side .logo{width:40px;height:40px;border-radius:12px;background:rgba(255,255,255,.18)!important;color:#fff;box-shadow:none;display:grid;place-items:center;font-weight:700;font-size:18px}
.login-side h1{font-size:26px;line-height:1.3;font-weight:700;letter-spacing:-.02em}
.login-side ul{list-style:none;margin:auto 0 0;padding:0;display:grid;gap:14px}
.login-side li{display:flex;gap:12px;align-items:center;font-size:14px;opacity:.95}
.login-side li svg{flex:none;padding:7px;width:34px;height:34px;border-radius:10px;background:rgba(255,255,255,.16)}
.login-card{padding:44px 40px;display:flex;flex-direction:column;gap:14px;justify-content:center}
.login-card h2{font-size:24px;font-weight:700} .login-card>p{margin:0 0 6px}
.login-card label{display:flex;flex-direction:column;gap:6px;font-size:13px;font-weight:600;color:var(--text-2)}
.login-card input{font:inherit;font-size:15px;padding:11px 14px;border:1px solid var(--line);border-radius:10px;background:var(--panel-2);color:var(--text);outline:none;width:100%}
.login-card input:focus{border-color:var(--brand);box-shadow:0 0 0 3px var(--brand-soft)}
.pw{position:relative;display:block} .pw input{padding-right:64px}
.pw-eye{position:absolute;right:8px;top:50%;transform:translateY(-50%);border:0;background:none;color:var(--brand);font:600 12.5px Inter,system-ui,sans-serif;cursor:pointer;padding:6px}
.login-btn{justify-content:center;padding:12px;font-size:15px;margin-top:6px}
.login-err{display:flex;gap:8px;align-items:center;padding:10px 12px;border-radius:10px;background:var(--red-bg);color:var(--red-ink);font-size:13px;font-weight:500}
.login-foot{display:flex;gap:6px;align-items:center;margin-top:4px}
@media (max-width:760px){.login-wrap{grid-template-columns:1fr}.login-side{padding:28px}.login-side ul{display:none}.login-side h1{font-size:20px}.login-card{padding:28px}}

.send-dlg{border:1px solid var(--line);border-radius:16px;padding:26px 28px;background:var(--panel);color:var(--text);width:min(460px,92vw);box-shadow:0 24px 70px rgba(0,0,0,.35)}
.send-dlg::backdrop{background:rgba(15,23,42,.55)}
.send-dlg h3{margin:0 0 4px;font-size:18px}
.send-opt{display:flex;gap:12px;align-items:flex-start;border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin-top:12px;cursor:pointer}
.send-opt:has(input:checked){border-color:var(--brand,#5b3df5);background:var(--panel-2)}
.send-opt input{margin-top:4px}
.send-opt b{display:block} .send-opt small{display:block;color:var(--muted);font-size:12.5px;margin-top:2px}
.send-when{margin-top:12px;width:100%;box-sizing:border-box;border:1px solid var(--line);border-radius:10px;padding:10px 12px;font:inherit;background:var(--panel);color:var(--text)}
.send-when:disabled{opacity:.45}
.toasts{position:fixed;right:18px;bottom:18px;z-index:200;display:flex;flex-direction:column;gap:10px;max-width:min(380px,calc(100vw - 36px))}
.toast{display:flex;gap:12px;align-items:flex-start;padding:12px 14px;border-radius:14px;background:var(--panel);color:var(--text);border:1px solid var(--line);border-left:5px solid #4f46e5;box-shadow:0 10px 30px rgba(0,0,0,.18);text-decoration:none;cursor:pointer;animation:toast-in .25s ease-out}
.toast:hover{transform:translateY(-1px)}
.toast.t-green{border-left-color:#16a34a}.toast.t-red{border-left-color:#dc2626}.toast.t-blue{border-left-color:#4f46e5}
.toast b{display:block;font-size:13.5px}.toast span{display:block;font-size:12.5px;color:var(--muted);margin-top:2px}
.toast-x{margin-left:auto;border:0;background:none;color:var(--muted);font-size:18px;line-height:1;cursor:pointer;padding:0 2px}
@keyframes toast-in{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
.convo{padding:14px}
.msg{border:1px solid var(--line);border-radius:12px;margin-bottom:8px;background:var(--panel);overflow:hidden}
.msg-out{border-left:4px solid var(--brand,#5b3df5)} .msg-in{border-left:4px solid #16a34a;background:var(--panel-2)}
.msg summary{display:flex;align-items:center;gap:8px;padding:10px 14px;cursor:pointer;list-style:none;min-width:0}
.msg summary::-webkit-details-marker{display:none}
.msg summary::after{content:"\25BE";color:var(--muted);font-size:12px;order:5;transition:transform .15s}
.msg:not([open]) summary::after{transform:rotate(-90deg)}
.msg-who{font-weight:700;font-size:13.5px;white-space:nowrap}
.msg-prev{flex:1;min-width:0;color:var(--muted);font-size:12.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.msg[open] .msg-prev{visibility:hidden}
.msg-time{font-size:12px;color:var(--muted);white-space:nowrap}
.msg-subj{font-weight:600;font-size:13.5px;padding:0 14px 6px;color:var(--text)}
.msg-body{white-space:pre-wrap;font-size:13.5px;color:var(--text-2);line-height:1.6;padding:0 14px 12px}
.fetch-bar{display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap;padding:14px 18px;margin-bottom:14px;border:1px solid var(--line);border-radius:14px;background:var(--panel)}
.fetch-bar .btn[disabled]{opacity:.5;cursor:not-allowed}
.imp .card{padding:18px 22px;margin-bottom:16px}
.imp .card h3{margin:0 0 10px;font-size:16px}
.imp .card .actions{margin-top:14px}
.imp .card form .send-opt{margin-bottom:12px}
.danger-zone{border:1px solid var(--red-ink);border-radius:14px;padding:16px 18px;margin-top:16px;background:var(--red-bg)}
.danger-zone b{display:block;margin-bottom:4px}.danger-zone p{margin:0 0 12px;font-size:12.5px;color:var(--text-2)}
.del-dlg h3{color:var(--red-ink);display:flex;gap:10px;align-items:center}
.del-dlg ul{margin:10px 0 14px;padding-left:18px;font-size:13px;color:var(--text-2)}
.del-dlg .del-who{margin:12px 0;padding:10px 12px;border-radius:10px;background:var(--panel-2);border:1px solid var(--line);font-size:13px;max-height:140px;overflow:auto}
.btn-danger-solid{background:#dc2626;color:#fff;border-color:#dc2626}.btn-danger-solid:hover{background:#b91c1c}
.bulk-bar{display:none;align-items:center;gap:12px;flex-wrap:wrap;padding:10px 16px;margin-bottom:12px;border:1px solid var(--line);border-radius:12px;background:var(--panel)}
.bulk-bar.on{display:flex}
td .pick,th .pick{width:16px;height:16px;cursor:pointer}
.imp-prog .prog-head{display:flex;justify-content:space-between;align-items:center;margin-bottom:10px}
.imp-prog .prog-head h3{margin:0}.imp-prog .prog-head b{font-size:22px}
.pbar{height:12px;border-radius:99px;background:var(--line);overflow:hidden}
.pbar>i{display:block;height:100%;border-radius:99px;background:linear-gradient(90deg,var(--brand-2),#22c55e);transition:width .5s ease}
.plist{list-style:none;margin:14px 0 0;padding:0}
.pl{display:flex;align-items:center;gap:12px;padding:10px 4px;border-top:1px solid var(--line-2)}
.pl a{flex:1;min-width:0;text-decoration:none;color:inherit}.pl a b{display:block;font-size:13.5px}.pl a small{color:var(--muted);font-size:12px}
.pl .pdot{width:10px;height:10px;border-radius:50%;background:var(--faint);flex:none}
.pl .pst{font-size:12.5px;font-weight:600;white-space:nowrap}
.pl.st-working .pdot{background:var(--brand-2);animation:pulse 1s infinite}.pl.st-working .pst{color:var(--brand-ink)}
.pl.st-ready .pdot{background:#22c55e}.pl.st-ready .pst{color:var(--green-ink)}
.pl.st-low .pdot{background:#f59e0b}.pl.st-low .pst{color:var(--amber-ink)}
.pl.st-copy_failed .pdot,.pl.st-error .pdot{background:#ef4444}.pl.st-copy_failed .pst,.pl.st-error .pst{color:var(--red-ink)}
@keyframes pulse{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.4;transform:scale(1.4)}}
.analytics .an-top{display:flex;justify-content:space-between;gap:14px;flex-wrap:wrap;align-items:flex-start;margin-bottom:14px}
.segs{display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:8px}
.seg{padding:7px 14px;border:1px solid var(--line);border-radius:99px;font-size:13px;font-weight:600;color:var(--text-2);text-decoration:none;background:var(--panel)}
.seg.on{background:var(--brand-2);border-color:var(--brand-2);color:#fff}
.seg-sep{width:1px;height:22px;background:var(--line);margin:0 6px}
.range-form{display:flex;gap:8px;align-items:center;flex-wrap:wrap;font-size:13px;color:var(--text-2)}
.range-form input[type=date]{border:1px solid var(--line);border-radius:10px;padding:6px 9px;background:var(--panel);color:var(--text);font:inherit}
.an-kpis{margin-bottom:16px}
.an-kpi{min-width:170px}.an-kpi small{display:block;color:var(--muted);font-size:11.5px;margin-top:3px}
.delta{display:inline-block;font-size:12px;font-weight:700;margin-top:2px}
.delta.up{color:var(--green-ink)}.delta.down{color:var(--red-ink)}.delta.flat{color:var(--muted);font-weight:500}
.an-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(380px,1fr));gap:16px;margin-bottom:16px;align-items:start}
.an-card h3,.an-head h3{margin:0 0 12px;font-size:15px}.an-card h3.an-h{padding:16px 18px 0;margin-bottom:6px}
.an-head{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
.legend{font-size:12px;color:var(--text-2)}.legend i,.b-sent,.b-rep{display:inline-block}
.legend i{width:10px;height:10px;border-radius:3px;margin:0 4px 0 10px}
.b-sent{background:var(--brand-2)}.b-rep{background:#22c55e}
.chart{display:grid;grid-template-columns:repeat(var(--cols),minmax(0,1fr));gap:4px;align-items:end;height:190px;margin-top:6px}
.bc{display:flex;flex-direction:column;height:100%;justify-content:flex-end;min-width:0}
.bars{flex:1;display:flex;align-items:flex-end;gap:2px;border-bottom:1px solid var(--line)}
.bars i{flex:1;border-radius:3px 3px 0 0;min-height:0}
.bc span{font-size:10.5px;color:var(--muted);text-align:center;height:16px;white-space:nowrap;overflow:hidden}
.rbar{display:inline-block;width:90px;height:8px;border-radius:99px;background:var(--line);vertical-align:middle;margin-right:8px;overflow:hidden}
.rbar i{display:block;height:100%;background:var(--brand-2)}
.fn{display:grid;grid-template-columns:minmax(150px,1.2fr) 2fr 44px;gap:12px;align-items:center;padding:8px 0;border-top:1px solid var(--line-2)}
.fn-l small{display:block;color:var(--muted);font-size:11.5px}.fn-n{text-align:right}
.fn-bar{height:14px;border-radius:99px;background:var(--line);overflow:hidden}
.fn-bar i{display:block;height:100%;background:linear-gradient(90deg,var(--brand-2),#22c55e)}
.kws{display:flex;flex-wrap:wrap;gap:8px}
.kw{display:inline-flex;gap:6px;align-items:center;padding:5px 11px;border-radius:99px;border:1px solid var(--line);font-size:12.5px;color:var(--text);text-decoration:none;background:var(--panel-2)}
.kw b{color:var(--brand-ink);font-size:11.5px}.kw.good{border-color:#22c55e}.kw.bad{border-color:#ef4444}
a.kw:hover{border-color:var(--brand-2)}
.kpis{display:flex;gap:14px;flex-wrap:wrap;margin-bottom:16px}
.kpi{flex:1;min-width:140px;padding:14px 18px;border:1px solid var(--line);border-radius:14px;background:var(--panel)}
.kpi b{display:block;font-size:26px;line-height:1.1}
.kpi span{font-size:12.5px;color:var(--text-2)}
ul.why{margin:0;padding-left:18px;font-size:13px}
ul.why li{margin:2px 0}
.red{color:var(--red)}
.fetch-bar .bar-btns{display:flex;gap:8px;flex-wrap:wrap}
.import-form input[type=file]{padding:10px}
.msg-cc{font-size:12px;color:var(--muted);padding:0 14px 6px}
.msg-sig{white-space:pre-wrap;font-size:12px;color:var(--muted);padding:0 14px 6px}
.msg-foot{font-size:11.5px;color:var(--muted);padding:6px 14px 10px;margin:0 14px;border-top:1px dashed var(--line);padding-left:0}
.chip{display:inline-block;font-size:11px;padding:2px 8px;border-radius:999px;background:var(--panel-2);border:1px solid var(--line);color:var(--muted);white-space:nowrap}
.compose{margin-bottom:12px}
.compose>summary{display:inline-flex;align-items:center;gap:8px;cursor:pointer;list-style:none}
.compose>summary::-webkit-details-marker{display:none}
.compose[open]>summary{margin-bottom:12px}
.compose form{padding:14px;border:1px solid var(--line);border-radius:12px;background:var(--panel-2)}
.compose-to{font-size:13px;margin-bottom:12px;color:var(--text-2)} .compose-to span{color:var(--muted)}
.compose-lbl{display:block;font-size:12px;font-weight:600;color:var(--muted);margin:0 0 4px}
.compose textarea{width:100%;box-sizing:border-box;border:1px solid var(--line);border-radius:10px;padding:10px 12px;font:inherit;background:var(--panel);color:var(--text);resize:vertical}
.compose-help{font-size:12px;color:var(--muted);margin:8px 0 12px;line-height:1.5}
.compose-bar{display:flex;justify-content:flex-end}
.fold{margin-top:16px}
.fold>summary,.fold-in>summary{cursor:pointer;font-weight:600;font-size:14px;padding:10px 14px;border:1px solid var(--line);border-radius:12px;background:var(--panel);list-style:none}
.fold>summary::-webkit-details-marker,.fold-in>summary::-webkit-details-marker{display:none}
.fold[open]>summary{margin-bottom:10px}
.fold-in>summary{font-size:12.5px;font-weight:500;color:var(--muted);padding:6px 10px;margin:6px 0}
.msg-subject{width:100%;box-sizing:border-box;border:1px solid var(--line);border-radius:10px;padding:10px 12px;margin-bottom:10px;font:inherit;background:var(--panel);color:var(--text)}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
"""

JS = r"""
document.addEventListener('click',function(e){var o=e.target.closest('[data-open]');if(o){var d=document.getElementById(o.dataset.open);if(d&&d.showModal)d.showModal();return}
  if(e.target.closest('[data-close]')){var dl=e.target.closest('dialog');if(dl)dl.close()}
  else if(e.target.tagName==='DIALOG'){e.target.close()}});
document.addEventListener('change',function(e){if(e.target.name==='when'){var f=e.target.form,t=f.querySelector('.send-when');t.disabled=e.target.value!=='at';if(!t.disabled)t.focus()}});
function bulkSync(f){var ps=f.querySelectorAll('input.pick[name=ids]'),n=0,all=f.querySelector('input.pick-all');
  ps.forEach(function(p){if(p.checked)n++});var b=f.querySelector('.bulk-bar');if(b)b.classList.toggle('on',n>0);
  f.querySelectorAll('[data-picked]').forEach(function(x){x.textContent=n});if(all)all.checked=n>0&&n===ps.length}
document.addEventListener('change',function(e){var t=e.target;if(!t.classList||!t.classList.contains('pick'))return;var f=t.form;if(!f)return;
  if(t.classList.contains('pick-all'))f.querySelectorAll('input.pick[name=ids]').forEach(function(p){p.checked=t.checked});bulkSync(f)});
document.addEventListener('submit',function(e){var m=e.submitter&&e.submitter.dataset.confirm;if(m&&!confirm(m)){e.preventDefault()}});
document.addEventListener('click',function(e){var b=e.target.closest('[data-copy]');if(!b)return;
  var el=document.getElementById(b.dataset.copy);if(!el)return;navigator.clipboard.writeText(el.innerText||el.value).then(function(){
  var t=b.innerHTML;b.textContent='Copied';setTimeout(function(){b.innerHTML=t},1200)})});
document.querySelectorAll('select[data-autosubmit]').forEach(function(s){s.addEventListener('change',function(){s.form.submit()})});
document.querySelectorAll('textarea[data-count]').forEach(function(t){var o=document.getElementById(t.dataset.count);
  function u(){var w=(t.value.trim().match(/\S+/g)||[]).length;o.textContent=w+' words'}t.addEventListener('input',u);u()});
(function(){var root=document.documentElement;
  function cur(){try{return localStorage.getItem('theme')||'auto'}catch(e){return 'auto'}}
  function paint(){var c=cur();document.querySelectorAll('[data-theme-set]').forEach(function(b){b.setAttribute('aria-pressed',b.dataset.themeSet===c)})}
  document.addEventListener('click',function(e){var b=e.target.closest('[data-theme-set]');if(!b)return;var t=b.dataset.themeSet;
    try{localStorage.setItem('theme',t)}catch(x){}
    if(t==='auto'){delete root.dataset.theme}else{root.dataset.theme=t}paint()});
  paint()})();

(function(){
  var K='ntf_last',box=document.createElement('div');box.className='toasts';box.setAttribute('aria-live','polite');
  document.body.appendChild(box);
  function show(n){
    var a=document.createElement('a');a.className='toast t-'+n.tone;a.href=n.url;
    var d=document.createElement('div');var b=document.createElement('b');b.textContent=n.title;
    var s=document.createElement('span');s.textContent=n.text;d.appendChild(b);d.appendChild(s);
    var x=document.createElement('button');x.className='toast-x';x.type='button';x.textContent='×';x.setAttribute('aria-label','Dismiss');
    x.onclick=function(ev){ev.preventDefault();ev.stopPropagation();a.remove()};
    a.appendChild(d);a.appendChild(x);box.appendChild(a);
    setTimeout(function(){a.remove()},n.tone==='red'?30000:15000);
    while(box.children.length>4)box.firstChild.remove();
  }
  function poll(){
    if(document.hidden)return;
    var last=sessionStorage.getItem(K);
    fetch('/api/notifications?after='+(last===null?-1:last),{credentials:'same-origin',cache:'no-store'})
      .then(function(r){return r.ok?r.json():null}).then(function(j){
        if(!j)return;sessionStorage.setItem(K,j.latest);
        j.items.forEach(function(n){if(location.pathname!==n.url||n.kind!=='sent')show(n)});
      }).catch(function(){});
  }
  poll();setInterval(poll,10000);document.addEventListener('visibilitychange',poll);
})();
"""
