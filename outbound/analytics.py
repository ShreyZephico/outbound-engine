"""Analytics dashboard: numbers for a chosen period (today, yesterday, 7/30 days or any dates), computed from what the
app already stores (emails sent, replies and their meaning, leads). No open tracking: replies and meetings are the signal."""
from __future__ import annotations

import io
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from . import ui
from .db import AuditLog, Lead, LeadStatus, Message, Reply
from .engine import Engine

E = ui.E
UTC = timezone.utc
POSITIVE = ("HIGH_INTENT", "INFO_REQUEST", "REFERRAL")
MAX_DAYS = 366
MIN_SAMPLE = 20  # fewer replies than this: show a "small sample" note

PRESETS = [("today", "Today"), ("yesterday", "Yesterday"), ("7d", "Last 7 days"), ("30d", "Last 30 days"), ("custom", "Pick dates")]


# ------------------------------------------------------------------ period
@dataclass
class Period:
    key: str
    label: str
    first: date          # first local day (inclusive)
    last: date           # last local day (inclusive)
    tz: ZoneInfo

    @property
    def days(self) -> int:
        return (self.last - self.first).days + 1

    def _utc(self, d: date) -> datetime:
        return datetime(d.year, d.month, d.day, tzinfo=self.tz).astimezone(UTC).replace(tzinfo=None)

    @property
    def start(self) -> datetime:
        return self._utc(self.first)

    @property
    def end(self) -> datetime:  # exclusive
        return self._utc(self.last + timedelta(days=1))

    @property
    def prev(self) -> "Period":
        n = self.days
        return Period("prev", "previous period", self.first - timedelta(days=n), self.first - timedelta(days=1), self.tz)

    def local(self, dt: datetime) -> datetime:
        return dt.replace(tzinfo=UTC).astimezone(self.tz)


def resolve_period(key: str, frm: str | None, to: str | None, tz: ZoneInfo, now: datetime) -> tuple[Period, str | None]:
    """Turn the query into a Period. A bad custom range falls back to the last 7 days with an explanation."""
    today = now.replace(tzinfo=UTC).astimezone(tz).date()
    key = key if key in dict(PRESETS) else "7d"
    if key == "today":
        return Period(key, "Today", today, today, tz), None
    if key == "yesterday":
        d = today - timedelta(days=1)
        return Period(key, "Yesterday", d, d, tz), None
    if key == "30d":
        return Period(key, "Last 30 days", today - timedelta(days=29), today, tz), None
    if key == "custom":
        try:
            a, b = date.fromisoformat(frm or ""), date.fromisoformat(to or frm or "")
        except ValueError:
            return Period("7d", "Last 7 days", today - timedelta(days=6), today, tz), "Pick a valid start and end date."
        if a > b:
            a, b = b, a
        if b > today:
            b = today
        if a > b:
            return Period("7d", "Last 7 days", today - timedelta(days=6), today, tz), "That date is in the future."
        if (b - a).days + 1 > MAX_DAYS:
            return Period("7d", "Last 7 days", today - timedelta(days=6), today, tz), f"Choose at most {MAX_DAYS} days."
        label = a.strftime("%d %b %Y") if a == b else f"{a.strftime('%d %b %Y')} to {b.strftime('%d %b %Y')}"
        return Period("custom", label, a, b, tz), None
    return Period("7d", "Last 7 days", today - timedelta(days=6), today, tz), None


# ------------------------------------------------------------------ keywords
_STOP = set("""a about above after again all also am an and any are aren as at be because been before being below between both but by
can cannot could did do does doing don down during each few for from further had has have having he her here hers him his how i if in into
is isn it its just me more most my no nor not now of off on once only or other our ours out over own same she should so some such than that
the their theirs them then there these they this those through to too under until up us very was we were what when where which while who whom
why will with would you your yours yes thanks thank regards best hi hello dear hey sent get got let like one two will can may might also
ram saurabh zephico com www http https mailto email mail wrote""".split())

GROUPS: dict[str, set[str]] = {
    "Pricing and budget": {"price", "pricing", "cost", "costs", "rate", "rates", "budget", "quote", "fee", "fees", "charges", "pay", "expensive", "cheap", "invoice"},
    "Meeting or call": {"call", "meeting", "meet", "schedule", "calendar", "slot", "demo", "discuss", "chat", "available", "zoom", "teams", "coffee", "tomorrow", "week"},
    "Send details": {"details", "information", "info", "deck", "portfolio", "case", "studies", "profile", "brochure", "share", "send", "more"},
    "Not now / timing": {"later", "quarter", "busy", "next", "month", "months", "timing", "future", "revisit", "touch", "currently", "right"},
    "Not interested / stop": {"unsubscribe", "remove", "stop", "spam", "stopping", "interested", "irrelevant", "wrong", "delete"},
    "Already covered": {"vendor", "vendors", "partner", "partners", "already", "inhouse", "internal", "covered", "existing", "team", "have"},
    "Pass to someone else": {"colleague", "forward", "forwarded", "contact", "reach", "someone", "speak", "person", "right"},
}
PHRASES = {"Not interested / stop": ("not interested", "no thanks", "no thank you"),
           "Not now / timing": ("not now", "not at this time", "not a priority")}
_QUOTE_CUT = re.compile(r"(^on .{5,120} wrote:|^from:|^-{3,}\s*original|^_{5,})", re.I | re.M)
_WORD = re.compile(r"[a-z][a-z'-]{2,}")


def clean_reply(text: str) -> str:
    """Only what the person wrote: quoted earlier mail and signatures-from-the-thread are cut off."""
    cut = _QUOTE_CUT.search(text or "")
    body = (text or "")[: cut.start()] if cut else (text or "")
    return "\n".join(l for l in body.splitlines() if not l.lstrip().startswith(">"))


def words_of(text: str) -> list[str]:
    return [w.strip("'-") for w in _WORD.findall((text or "").lower()) if w.strip("'-") not in _STOP and len(w.strip("'-")) > 2]


def keyword_stats(replies: list[tuple[str, str]]) -> dict[str, Any]:
    """replies: [(intent, text)]. Counts in how many replies a word/phrase appears (so one long reply cannot dominate)."""
    docs = [(i, words_of(clean_reply(t)), clean_reply(t).lower()) for i, t in replies]
    single, phrase, group = Counter(), Counter(), Counter()
    by_side: dict[str, Counter] = {"positive": Counter(), "optout": Counter()}
    for intent, ws, raw in docs:
        uniq = set(ws)
        single.update(uniq)
        toks = [w for w in _WORD.findall(raw)]
        bigr = {f"{a} {b}" for a, b in zip(toks, toks[1:]) if a not in _STOP or b not in _STOP}
        bigr = {p for p in bigr if not all(w in _STOP for w in p.split())}
        phrase.update(bigr)
        for g, vocab in GROUPS.items():
            if uniq & vocab or any(ph in raw for ph in PHRASES.get(g, ())):
                group[g] += 1
        if intent in POSITIVE:
            by_side["positive"].update(uniq)
        elif intent == "HARD_NO":
            by_side["optout"].update(uniq)
    return {
        "n": len(docs),
        "words": single.most_common(20),
        "phrases": [(p, c) for p, c in phrase.most_common(40) if c >= 2][:12],
        "groups": group.most_common(),
        "positive": by_side["positive"].most_common(10),
        "optout": by_side["optout"].most_common(10),
    }


# ------------------------------------------------------------------ numbers
def _pct(a: int, b: int) -> float | None:
    return round(100 * a / b, 1) if b else None


def _rate_rows(cohort: dict[int, Any], replied: set[int], keyfn, order=None, min_n: int = 1) -> list[dict[str, Any]]:
    groups: dict[str, list[int]] = defaultdict(list)
    for lid, obj in cohort.items():
        k = keyfn(obj)
        if k is not None and k != "":
            groups[str(k)].append(lid)
    rows = [{"label": k, "n": len(v), "replied": sum(1 for i in v if i in replied), "rate": _pct(sum(1 for i in v if i in replied), len(v))}
            for k, v in groups.items() if len(v) >= min_n]
    rows.sort(key=order or (lambda r: (-r["n"], r["label"])))
    return rows


def _kpis(s, start: datetime, end: datetime) -> dict[str, int]:
    out = s.execute(select(Message.lead_id, Message.step).where(
        Message.direction == "out", Message.dry_run.is_(False), Message.at >= start, Message.at < end)).all()
    reps = s.execute(select(Reply.intent).where(Reply.created_at >= start, Reply.created_at < end)).all()
    return {
        "sent": len(out),
        "leads_emailed": len({r[0] for r in out}),
        "replies": len(reps),
        "positive": sum(1 for (i,) in reps if i in POSITIVE),
        "hot": sum(1 for (i,) in reps if i == "HIGH_INTENT"),
        "optouts": sum(1 for (i,) in reps if i == "HARD_NO"),
        "new_leads": s.query(Lead).filter(Lead.created_at >= start, Lead.created_at < end).count(),
        "meetings": s.query(Lead).filter(Lead.meeting_booked_at >= start, Lead.meeting_booked_at < end).count(),
        "bounced": s.query(Lead).filter(Lead.status == LeadStatus.BOUNCED, Lead.updated_at >= start, Lead.updated_at < end).count(),
    }


def compute(eng: Engine, p: Period) -> dict[str, Any]:
    start, end = p.start, p.end
    with eng.db.session() as s:
        cur = _kpis(s, start, end)
        prev = _kpis(s, p.prev.start, p.prev.end)

        # ---- time series (hours for one day, days, or weeks for long ranges)
        out = s.execute(select(Message.at, Message.step, Message.subject, Message.lead_id).where(
            Message.direction == "out", Message.dry_run.is_(False), Message.at >= start, Message.at < end)).all()
        reps = s.execute(select(Reply.created_at, Reply.intent, Reply.text, Reply.lead_id).where(
            Reply.created_at >= start, Reply.created_at < end)).all()
        mode = "hour" if p.days == 1 else ("week" if p.days > 62 else "day")

        def bucket(dt: datetime):
            l = p.local(dt)
            if mode == "hour":
                return l.hour
            d = l.date()
            return d - timedelta(days=d.weekday()) if mode == "week" else d
        keys: list[Any] = []
        if mode == "hour":
            keys = list(range(24))
        else:
            d = p.first - timedelta(days=p.first.weekday()) if mode == "week" else p.first
            step = timedelta(days=7 if mode == "week" else 1)
            while d <= p.last:
                keys.append(d)
                d += step
        sent_b, rep_b = Counter(bucket(r[0]) for r in out), Counter(bucket(r[0]) for r in reps)
        series = [{"key": k, "label": (f"{k:02d}:00" if mode == "hour" else k.strftime("%d %b")), "sent": sent_b.get(k, 0),
                   "replies": rep_b.get(k, 0)} for k in keys]

        # ---- reply types
        types = Counter(r[1] or "OTHER" for r in reps)

        # ---- cohort: leads whose FIRST email went out in this period -> did they reply (ever)?
        first_ids = {r[3] for r in out if r[1] == 1}
        cohort_leads = {l.id: l for l in s.scalars(select(Lead).where(Lead.id.in_(first_ids)))} if first_ids else {}
        replied = {i for (i,) in s.execute(select(Reply.lead_id).where(Reply.lead_id.in_(first_ids)).distinct())} if first_ids else set()
        first_times = {}
        for at, step, _subj, lid in out:
            if step == 1:
                first_times[lid] = min(first_times.get(lid, at), at)
        subj1 = {}
        for at, step, subj, lid in out:
            if step == 1:
                subj1[lid] = subj

        def wd(lid):
            return p.local(first_times[lid]).strftime("%a")

        def hr(lid):
            return f"{p.local(first_times[lid]).hour:02d}:00"
        by_angle = _rate_rows(cohort_leads, replied, lambda l: ui.ANGLE.get(l.angle or "", (l.angle or "").replace("_", " ")) or None)
        by_score = _rate_rows(cohort_leads, replied, lambda l: l.icp_score, order=lambda r: -int(r["label"]))
        wd_order = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        by_day = _rate_rows({i: i for i in cohort_leads}, replied, wd, order=lambda r: wd_order.index(r["label"]))
        by_hour = _rate_rows({i: i for i in cohort_leads}, replied, hr, order=lambda r: r["label"])
        by_subject = _rate_rows({i: subj1.get(i) for i in cohort_leads}, replied, lambda x: x, min_n=1)[:10]
        by_industry = _rate_rows(cohort_leads, replied, lambda l: (l.company.data or {}).get("industry") if l.company else None)[:10]
        by_country = _rate_rows(cohort_leads, replied, lambda l: ((l.person_data or {}).get("country") or
                                                                   ((l.company.data or {}).get("country") if l.company else None)))[:10]

        # ---- which email of the sequence got the reply
        step_sent = Counter(r[1] for r in out if r[1])
        by_step = {1: 0, 2: 0, 3: 0}
        lids = {r[3] for r in reps if r[3]}
        outs: dict[int, list[tuple[datetime, int]]] = defaultdict(list)
        if lids:
            for lid, at, st in s.execute(select(Message.lead_id, Message.at, Message.step).where(
                    Message.lead_id.in_(lids), Message.direction == "out", Message.step.is_not(None))):
                outs[lid].append((at, st))
        for at, _i, _t, lid in reps:
            before = [st for t, st in sorted(outs.get(lid, [])) if t <= at]
            if before and before[-1] in by_step:
                by_step[before[-1]] += 1
        steps = [{"label": {1: "Email 1", 2: "Follow-up (day 3)", 3: "Breakup (day 7)"}[k], "n": step_sent.get(k, 0),
                  "replied": by_step[k], "rate": _pct(by_step[k], step_sent.get(k, 0))} for k in (1, 2, 3)]

        # ---- keywords
        kw = keyword_stats([(r[1] or "", r[2] or "") for r in reps])
        titles = {i: l.title for i, l in cohort_leads.items()}
        kw["title_rates"] = _word_rates({i: words_of(t or "") for i, t in titles.items()}, replied)
        kw["subject_rates"] = _word_rates({i: words_of(subj1.get(i) or "") for i in cohort_leads}, replied)

        # ---- funnel: leads ADDED in this period
        added = list(s.scalars(select(Lead).where(Lead.created_at >= start, Lead.created_at < end)))
        aid = {l.id for l in added}
        emailed = {i for (i,) in s.execute(select(Message.lead_id).where(
            Message.lead_id.in_(aid), Message.direction == "out", Message.dry_run.is_(False)).distinct())} if aid else set()
        rep_any = {i for (i,) in s.execute(select(Reply.lead_id).where(Reply.lead_id.in_(aid)).distinct())} if aid else set()
        funnel = [
            ("Leads added", len(added)),
            ("Passed the fit score and got emails", sum(1 for l in added if (l.copy or {}).get("email_step_1"))),
            ("First email sent", len(emailed)),
            ("Replied", len(rep_any)),
            ("Positive reply", sum(1 for l in added if l.positive_reply)),
            ("Meeting booked", sum(1 for l in added if l.meeting_booked_at)),
        ]

        # ---- sourcing, cost and quality (Apollo credits come from the logged runs)
        runs = s.scalars(select(AuditLog).where(AuditLog.event == "sourcing_run", AuditLog.at >= start, AuditLog.at < end)).all()
        ops = {
            "apollo_reveals": sum(int((r.detail or {}).get("people_enriched", 0)) for r in runs),
            "runs": len(runs),
            "added": len(added),
            "low_fit": sum(1 for l in added if l.status == LeadStatus.DISCARDED_LOW_ICP),
            "copy_failed": sum(1 for l in added if l.status == LeadStatus.COPY_FAILED),
        }
        meetings = [{"id": l.id, "name": l.full_name or l.email, "company": l.company.name if l.company else "",
                     "at": p.local(l.meeting_booked_at).strftime("%d %b %Y")}
                    for l in s.scalars(select(Lead).where(Lead.meeting_booked_at >= start, Lead.meeting_booked_at < end)
                                       .order_by(Lead.meeting_booked_at.desc()))]
    cohort_n = len(first_ids)
    return {
        "cur": cur, "prev": prev, "series": series, "mode": mode, "types": dict(types),
        "cohort": {"n": cohort_n, "replied": len(replied & first_ids), "rate": _pct(len(replied & first_ids), cohort_n)},
        "by_angle": by_angle, "by_score": by_score, "by_day": by_day, "by_hour": by_hour, "by_subject": by_subject,
        "by_industry": by_industry, "by_country": by_country, "steps": steps, "keywords": kw, "funnel": funnel,
        "ops": ops, "meetings": meetings,
    }


def _word_rates(token_map: dict[int, list[str]], replied: set[int], top: int = 10) -> list[dict[str, Any]]:
    seen: dict[str, list[int]] = defaultdict(list)
    for lid, ws in token_map.items():
        for w in set(ws):
            seen[w].append(lid)
    rows = [{"label": w, "n": len(v), "replied": sum(1 for i in v if i in replied), "rate": _pct(sum(1 for i in v if i in replied), len(v))}
            for w, v in seen.items() if len(v) >= 2]
    rows.sort(key=lambda r: (-r["n"], -(r["rate"] or 0), r["label"]))
    return rows[:top]


# ------------------------------------------------------------------ page
def _delta(cur: int, prev: int, bad_up: bool = False) -> str:
    if cur == prev:
        return '<span class="delta flat">same as before</span>'
    if prev == 0:
        return '<span class="delta up">new</span>'
    ch = round(100 * (cur - prev) / prev)
    cls = ("down" if bad_up else "up") if ch > 0 else ("up" if bad_up else "down")  # for opt-outs/bounces, fewer is good
    return f'<span class="delta {cls}">{"▲" if ch > 0 else "▼"} {abs(ch)}%</span>'


def _kpi(label: str, value: Any, cur: int | None = None, prev: int | None = None, sub: str = "", tone: str = "",
         bad_up: bool = False) -> str:
    d = _delta(cur, prev, bad_up) if cur is not None and prev is not None else ""
    return (f'<div class="kpi an-kpi"><span>{E(label)}</span><b{f" style=color:var(--{tone})" if tone else ""}>{E(str(value))}</b>'
            f'{d}{f"<small>{E(sub)}</small>" if sub else ""}</div>')


def _fmt_rate(r: float | None) -> str:
    return "-" if r is None else f"{r:g}%"


def _rate_table(title: str, rows: list[dict[str, Any]], first_col: str, empty: str = "Not enough data yet.") -> str:
    if not rows:
        return f'<div class="card card-pad an-card"><h3>{E(title)}</h3><p class="muted small">{E(empty)}</p></div>'
    body = [[E(r["label"]), str(r["n"]), str(r["replied"]),
             f'<div class="rbar"><i style="width:{min(100, r["rate"] or 0)}%"></i></div><b>{_fmt_rate(r["rate"])}</b>'] for r in rows]
    return (f'<div class="card an-card"><h3 class="an-h">{E(title)}</h3>'
            + ui.table([first_col, "Leads", "Replied", "Reply rate"], body) + "</div>")


def _chart(series: list[dict[str, Any]], mode: str) -> str:
    top = max([b["sent"] for b in series] + [b["replies"] for b in series] + [1])
    cols = "".join(
        f'<div class="bc" title="{E(b["label"])}: {b["sent"]} sent, {b["replies"]} replies"><div class="bars">'
        f'<i class="b-sent" style="height:{100 * b["sent"] / top:.1f}%"></i><i class="b-rep" style="height:{100 * b["replies"] / top:.1f}%"></i></div>'
        f'<span>{E(b["label"]) if (len(series) <= 16 or series.index(b) % max(1, len(series) // 12) == 0) else ""}</span></div>'
        for b in series)
    unit = {"hour": "by hour", "day": "by day", "week": "by week"}[mode]
    return (f'<div class="card card-pad an-card"><div class="an-head"><h3>Emails sent and replies, {unit}</h3>'
            f'<span class="legend"><i class="b-sent"></i> Sent <i class="b-rep"></i> Replies</span></div>'
            f'<div class="chart" style="--cols:{len(series)}" role="img" aria-label="Emails sent and replies {unit}">{cols}</div></div>')


def _funnel(f: list[tuple[str, int]]) -> str:
    top = max(f[0][1], 1)
    rows = ""
    prev = None
    for label, n in f:
        lose = ""
        if prev:
            lose = f'<small>{_fmt_rate(_pct(n, prev))} of the step before</small>' if prev else ""
        rows += (f'<div class="fn"><div class="fn-l"><b>{E(label)}</b>{lose}</div>'
                 f'<div class="fn-bar"><i style="width:{100 * n / top:.1f}%"></i></div><b class="fn-n">{n}</b></div>')
        prev = n
    return f'<div class="card card-pad an-card"><h3>Funnel for leads added in this period</h3>{rows}</div>'


def _kw_card(title: str, rows: list[tuple[str, int]], link: bool = True, tone: str = "") -> str:
    if not rows:
        return f'<div class="card card-pad an-card"><h3>{E(title)}</h3><p class="muted small">No replies yet.</p></div>'
    chips = "".join(
        (f'<a class="kw {tone}" href="/replies?q={E(w.replace(" ", "+"))}">{E(w)} <b>{c}</b></a>' if link else f'<span class="kw">{E(w)} <b>{c}</b></span>')
        for w, c in rows)
    return f'<div class="card card-pad an-card"><h3>{E(title)}</h3><div class="kws">{chips}</div></div>'


def render(d: dict[str, Any], p: Period, tok: str, err: str | None, dry_run: bool) -> str:
    c, pv = d["cur"], d["prev"]
    from urllib.parse import quote
    tabs = "".join(f'<a class="seg{" on" if p.key == k else ""}" href="/analytics?range={k}">{E(l)}</a>' for k, l in PRESETS if k != "custom")
    today = datetime.now(p.tz).date().isoformat()
    form = (f'<form class="range-form" method="get" action="/analytics"><input type=hidden name=range value=custom>'
            f'<label>From <input type=date name=from value="{p.first.isoformat() if p.key == "custom" else ""}" max="{today}" required></label>'
            f'<label>To <input type=date name=to value="{p.last.isoformat() if p.key == "custom" else ""}" max="{today}" required></label>'
            f'<button class="btn btn-ghost btn-sm">Show</button></form>')
    qs = f"range={p.key}" + (f"&from={p.first.isoformat()}&to={p.last.isoformat()}" if p.key == "custom" else "")
    export = (f'<div class="bar-btns"><a class="btn btn-ghost btn-sm" href="/analytics/export?{qs}&format=xlsx">{ui.icon("download", 14)} Excel</a>'
              f'<a class="btn btn-ghost btn-sm" href="/analytics/export?{qs}&format=csv">CSV</a></div>')
    head = (f'<div class="an-top"><div><div class="segs">{tabs}<span class="seg-sep"></span>{form}</div>'
            f'<p class="muted small">Showing <b>{E(p.label)}</b> ({p.first.strftime("%d %b")}'
            f'{"" if p.first == p.last else " to " + p.last.strftime("%d %b %Y")}), times in {E(str(p.tz))}. '
            f'Arrows compare with the previous {p.days} day(s).</p></div>{export}</div>')
    notes = ""
    if err:
        notes += f'<div class="banner t-red">{ui.icon("alert")}<div>{E(err)} Showing the last 7 days.</div></div>'
    if dry_run:
        notes += (f'<div class="banner t-blue">{ui.icon("search")}<div>The app is in test mode (dry run): test emails are not '
                  f'counted as sent.</div></div>')
    pos_rate = _pct(c["positive"], c["replies"])
    kpis = ('<div class="kpis an-kpis">'
            + _kpi("Emails sent", c["sent"], c["sent"], pv["sent"], f'{c["leads_emailed"]} different people')
            + _kpi("Replies", c["replies"], c["replies"], pv["replies"])
            + _kpi("Positive replies", c["positive"], c["positive"], pv["positive"],
                   f'{_fmt_rate(pos_rate)} of replies' if pos_rate is not None else "Hot lead, question or referral", "green")
            + _kpi("Hot leads", c["hot"], c["hot"], pv["hot"], "asked for a call or showed interest", "green")
            + _kpi("Meetings booked", c["meetings"], c["meetings"], pv["meetings"], "marked by you on a lead", "green")
            + _kpi("Reply rate", _fmt_rate(d["cohort"]["rate"]), None, None,
                   f'{d["cohort"]["replied"]} of {d["cohort"]["n"]} people first emailed in this period' if d["cohort"]["n"] else "no first emails in this period")
            + _kpi("Opt-outs", c["optouts"], c["optouts"], pv["optouts"], "asked us to stop", "red", bad_up=True)
            + _kpi("Bounced", c["bounced"], c["bounced"], pv["bounced"], "address did not work", "red", bad_up=True)
            + _kpi("New leads", c["new_leads"], c["new_leads"], pv["new_leads"], "added to the app")
            + '</div>')
    if c["sent"] == 0 and c["replies"] == 0 and c["new_leads"] == 0:
        kpis += f'<div class="card">{ui.empty("Nothing happened in this period", "Pick another period, or start emailing some leads.", "inbox")}</div>'
    # reply types
    tot = max(sum(d["types"].values()), 1)
    trow = []
    for k, (label, _tone) in ui.INTENT.items():
        n = d["types"].get(k, 0)
        trow.append([ui.intent_badge(k), str(n), f'<div class="rbar"><i style="width:{100 * n / tot:.0f}%"></i></div><b>{_pct(n, sum(d["types"].values())) or 0:g}%</b>'])
    types = f'<div class="card an-card"><h3 class="an-h">What the replies were</h3>' + ui.table(["Type", "Replies", "Share"], trow) + "</div>"
    small = ""
    if 0 < c["replies"] < MIN_SAMPLE:
        small = (f'<div class="banner t-blue">{ui.icon("search")}<div>Only {c["replies"]} replies in this period. '
                 f'Keywords and rates below are a small sample: treat them as hints, not facts.</div></div>')
    kw = d["keywords"]
    ops = d["ops"]
    ops_html = ('<div class="card an-card"><h3 class="an-h">Sourcing and quality</h3>' + ui.table(["Measure", "Value"], [
        ["Apollo email reveals (credits) used", f'<b>{ops["apollo_reveals"]}</b> in {ops["runs"]} run(s)'],
        ["Leads added", str(ops["added"])],
        ["Below the fit score (Low fit)", f'{ops["low_fit"]} ({_fmt_rate(_pct(ops["low_fit"], ops["added"]))})'],
        ["Failed the copy check", f'{ops["copy_failed"]} ({_fmt_rate(_pct(ops["copy_failed"], ops["added"]))})'],
    ]) + '<p class="muted small" style="padding:10px 16px">Claude usage is not stored by the app: see the Usage page in the Anthropic console.</p></div>')
    meet = ""
    if d["meetings"]:
        meet = ('<div class="card an-card"><h3 class="an-h">Meetings booked</h3>' + ui.table(["Lead", "Company", "Date"], [
            [f'<a href="/leads/{m["id"]}">{E(m["name"])}</a>', E(m["company"] or "-"), E(m["at"])] for m in d["meetings"]]) + "</div>")
    grid = lambda *cards: '<div class="an-grid">' + "".join(cards) + "</div>"
    body = (notes + head + kpis + _chart(d["series"], d["mode"]) + grid(_funnel(d["funnel"]), types) + small
            + ui.section("What works", "".join([
                grid(_rate_table("Which email got the reply", d["steps"], "Email", "No emails sent in this period."),
                     _rate_table("By angle", d["by_angle"], "Angle")),
                grid(_rate_table("By fit score", d["by_score"], "Score"), _rate_table("By subject line", d["by_subject"], "Subject")),
                grid(_rate_table("By day first email was sent", d["by_day"], "Day"), _rate_table("By hour first email was sent", d["by_hour"], "Hour")),
                grid(_rate_table("By industry", d["by_industry"], "Industry"), _rate_table("By country", d["by_country"], "Country")),
            ]), sub="Reply rate = people who replied, out of the people whose first email was sent in this period.")
            + ui.section("Keywords", "".join([
                grid(_kw_card("Most used words in replies", kw["words"]), _kw_card("Most used phrases in replies", kw["phrases"])),
                grid(_kw_card("Themes (similar words grouped)", kw["groups"], link=False),
                     _kw_card("Words in positive replies", kw["positive"], tone="good")),
                grid(_kw_card("Words in opt-out replies", kw["optout"], tone="bad"),
                     _rate_table("Job-title words and reply rate", kw["title_rates"], "Word", "Needs at least 2 people sharing a word.")),
                grid(_rate_table("Subject-line words and reply rate", kw["subject_rates"], "Word", "Needs at least 2 emails sharing a word."), ops_html),
            ]), sub="Click a word to read the replies that contain it.")
            + (meet or ""))
    return f'<div class="analytics">{body}</div>'


# ------------------------------------------------------------------ export
def export_xlsx(d: dict[str, Any], p: Period) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    from .leads_io import safe_cell
    wb = Workbook()
    head_fill = PatternFill("solid", fgColor="3B2FC9")

    def sheet(title, header, rows, first=False):
        ws = wb.active if first else wb.create_sheet(title)
        ws.title = title
        ws.append(header)
        for r in rows:
            ws.append([safe_cell(x) for x in r])
        for i, h in enumerate(header, 1):
            c = ws.cell(1, i)
            c.font, c.fill = Font(bold=True, color="FFFFFF"), head_fill
            ws.column_dimensions[get_column_letter(i)].width = max(14, min(48, len(str(h)) + 6))
        ws.freeze_panes = "A2"
    c, pv = d["cur"], d["prev"]
    sheet("Summary", ["Measure", p.label, "Previous period"], [
        ["Emails sent", c["sent"], pv["sent"]], ["People emailed", c["leads_emailed"], pv["leads_emailed"]],
        ["Replies", c["replies"], pv["replies"]], ["Positive replies", c["positive"], pv["positive"]],
        ["Hot leads", c["hot"], pv["hot"]], ["Meetings booked", c["meetings"], pv["meetings"]],
        ["Opt-outs", c["optouts"], pv["optouts"]], ["Bounced", c["bounced"], pv["bounced"]], ["New leads", c["new_leads"], pv["new_leads"]],
        ["Reply rate % (people first emailed in period)", d["cohort"]["rate"], ""]], first=True)
    sheet("Time series", ["Period", "Sent", "Replies"], [[b["label"], b["sent"], b["replies"]] for b in d["series"]])
    sheet("Reply types", ["Type", "Replies"], [[ui.INTENT.get(k, (k,))[0], d["types"].get(k, 0)] for k in ui.INTENT])
    sheet("Funnel", ["Step", "Leads"], [list(x) for x in d["funnel"]])
    for name, key in (("Email step", "steps"), ("Angle", "by_angle"), ("Fit score", "by_score"), ("Subject", "by_subject"),
                      ("Weekday", "by_day"), ("Hour", "by_hour"), ("Industry", "by_industry"), ("Country", "by_country"),
                      ("Title words", None), ("Subject words", None)):
        rows = d[key] if key else d["keywords"]["title_rates" if name == "Title words" else "subject_rates"]
        sheet(name, [name, "Leads", "Replied", "Reply rate %"], [[r["label"], r["n"], r["replied"], r["rate"]] for r in rows])
    kw = d["keywords"]
    sheet("Keywords", ["Word or phrase", "Replies containing it", "Kind"],
          [[w, n, "word"] for w, n in kw["words"]] + [[w, n, "phrase"] for w, n in kw["phrases"]] + [[w, n, "theme"] for w, n in kw["groups"]])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def export_csv(d: dict[str, Any], p: Period) -> bytes:
    import csv
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["period", "emails_sent", "replies"])
    for b in d["series"]:
        w.writerow([b["label"], b["sent"], b["replies"]])
    return ("﻿" + buf.getvalue()).encode("utf-8")
