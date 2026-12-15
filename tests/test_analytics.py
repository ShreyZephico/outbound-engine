import io
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import select

from outbound import analytics
from outbound.app import create_app, viewer_password
from outbound.db import Company, Lead, LeadStatus, Message, Reply

AUTH = ("admin", "pw")
UTC = ZoneInfo("UTC")
NOW = datetime(2026, 12, 2, 15, 0)  # the engine test clock


def client(eng):
    return TestClient(create_app(eng, start_scheduler=False))


def seed(eng):
    """Wed 2 Dec (today), Tue 1 Dec (yesterday), Mon 23 Nov (older). Times are UTC."""
    d = lambda day, h: datetime(2026, 12, day, h, 0) if day >= 1 else datetime(2026, 11, 23, h, 0)
    with eng.db.session() as s:
        comp = Company(domain="acme.com", name="Acme", data={"industry": "software", "country": "India"})
        s.add(comp)
        s.flush()
        L = []
        for i, (angle, score, title) in enumerate([("funding", 9, "Head of Data"), ("linkedin_post", 8, "Head of Data"),
                                                     ("funding", 7, "CTO"), ("funding", 9, "CTO")], 1):
            l = Lead(email=f"u{i}@acme.com", first_name=f"U{i}", company_id=comp.id, status=LeadStatus.QUEUED, icp_score=score,
                     angle=angle, title=title, created_at=d(1, 9), copy={"email_step_1": "x"}, person_data={"country": "India"})
            s.add(l)
            L.append(l)
        s.flush()
        ids = [l.id for l in L]

        def out(i, step, at, subject="Databricks engineers for Acme"):
            s.add(Message(lead_id=ids[i], direction="out", step=step, subject=subject, text="hello", at=at))
        out(0, 1, d(1, 10)); out(1, 1, d(1, 11)); out(2, 1, d(1, 12), "Another subject"); out(3, 1, d(2, 9))
        out(0, 2, d(2, 10)); out(1, 2, d(2, 11)); out(2, 3, d(2, 12))
        s.add(Message(lead_id=ids[0], direction="out", step=1, subject="dry", text="t", at=d(2, 8), dry_run=True))  # not counted

        def rep(i, intent, text, at):
            s.add(Reply(lead_id=ids[i], intent=intent, text=text, created_at=at))
        rep(0, "HIGH_INTENT", "Sounds great, can you send pricing details and set up a call tomorrow?", d(2, 13))
        rep(1, "HARD_NO", "Not interested, please remove me and stop emailing.\n\nOn Mon, 1 Dec wrote:\n> pricing pricing pricing", d(2, 14))
        rep(2, "NOT_NOW", "Busy this quarter, reach out later next month.", d(1, 20))
        L[0].positive_reply = True
        L[0].meeting_booked_at = d(2, 14)
        L[1].status = LeadStatus.DO_NOT_CONTACT
        # an older lead, outside the 2-day window
        old = Lead(email="old@acme.com", first_name="Old", status=LeadStatus.READY, created_at=d(0, 9))
        s.add(old)
    return ids


def test_period_presets_and_custom_rules():
    tz = ZoneInfo("Asia/Kolkata")
    now = datetime(2026, 12, 2, 20, 0)  # 01:30 IST on 3 Dec: "today" is already the 3rd in India
    p, err = analytics.resolve_period("today", None, None, tz, now)
    assert (p.first, p.last, err) == (date(2026, 12, 3), date(2026, 12, 3), None)
    assert p.start == datetime(2026, 12, 2, 18, 30) and p.end == datetime(2026, 12, 3, 18, 30)
    y, _ = analytics.resolve_period("yesterday", None, None, tz, now)
    assert y.first == date(2026, 12, 2)
    w, _ = analytics.resolve_period("7d", None, None, tz, now)
    assert w.days == 7 and w.last == date(2026, 12, 3)
    assert analytics.resolve_period("30d", None, None, tz, now)[0].days == 30
    c, err = analytics.resolve_period("custom", "2026-11-20", "2026-11-25", tz, now)
    assert c.days == 6 and err is None and "20 Nov 2026 to 25 Nov 2026" == c.label
    assert analytics.resolve_period("custom", "2026-11-25", "2026-11-20", tz, now)[0].first == date(2026, 11, 20)  # swapped
    one, _ = analytics.resolve_period("custom", "2026-11-20", None, tz, now)
    assert one.days == 1
    for bad in [("nope", "x"), ("", ""), ("2027-01-01", "2027-01-05"), ("2020-01-01", "2026-12-01")]:
        p, err = analytics.resolve_period("custom", *bad, tz, now)
        assert err and p.key == "7d", bad
    assert analytics.resolve_period("garbage", None, None, tz, now)[0].key == "7d"
    cl, _ = analytics.resolve_period("custom", "2026-12-01", "2027-02-01", tz, now)  # end clipped to today
    assert cl.last == date(2026, 12, 3)
    assert w.prev.last == w.first - timedelta(days=1) and w.prev.days == 7


def test_numbers_for_a_period_and_previous_period(eng):
    ids = seed(eng)
    p, _ = analytics.resolve_period("custom", "2026-12-01", "2026-12-02", UTC, NOW)
    d = analytics.compute(eng, p)
    c = d["cur"]
    assert (c["sent"], c["leads_emailed"], c["replies"], c["positive"], c["hot"], c["optouts"], c["meetings"]) == (7, 4, 3, 1, 1, 1, 1)
    assert c["new_leads"] == 4 and d["prev"]["sent"] == 0
    # reply rate: 4 people were first emailed in the period; 3 replied
    assert d["cohort"] == {"n": 4, "replied": 3, "rate": 75.0}
    types = d["types"]
    assert types == {"HIGH_INTENT": 1, "HARD_NO": 1, "NOT_NOW": 1}
    # which email got the reply: u1 replied after email 2; u2 after email 1... attribution is the latest email before the reply
    steps = {r["label"]: (r["n"], r["replied"]) for r in d["steps"]}
    assert steps["Email 1"][0] == 4 and steps["Follow-up (day 3)"] == (2, 2) and steps["Breakup (day 7)"] == (1, 0)
    assert steps["Email 1"][1] == 1  # u3 (NOT_NOW) replied on 1 Dec after only email 1
    funnel = dict(d["funnel"])
    assert funnel["Leads added"] == 4 and funnel["First email sent"] == 4 and funnel["Replied"] == 3 and funnel["Meeting booked"] == 1
    angle = {r["label"]: (r["n"], r["replied"]) for r in d["by_angle"]}
    assert angle["Funding"] == (3, 2) and angle["LinkedIn post"] == (1, 1)
    assert {r["label"]: r["n"] for r in d["by_score"]} == {"9": 2, "8": 1, "7": 1}
    # previous period (the 2 days before) holds the Mon 23 Nov lead only
    p1, _ = analytics.resolve_period("custom", "2026-12-02", "2026-12-02", UTC, NOW)
    one = analytics.compute(eng, p1)
    assert one["mode"] == "hour" and len(one["series"]) == 24 and one["cur"]["sent"] == 4 and one["prev"]["sent"] == 3
    assert sum(b["sent"] for b in one["series"]) == 4 and one["series"][9]["sent"] == 1
    # dry-run emails are never counted, a day with nothing is zero not an error
    empty = analytics.compute(eng, analytics.resolve_period("custom", "2026-10-01", "2026-10-03", UTC, NOW)[0])
    assert empty["cur"]["sent"] == 0 and empty["cohort"]["rate"] is None and empty["by_angle"] == []
    long = analytics.compute(eng, analytics.resolve_period("custom", "2026-01-01", "2026-12-02", UTC, NOW)[0])
    assert long["mode"] == "week" and long["cur"]["sent"] == 7


def test_keywords_ignore_quoted_text_and_group_similar_words():
    assert "pricing" not in analytics.clean_reply("Please send cost.\n\nOn Mon, 1 Dec 2026 at 10:00 Ram wrote:\n> pricing pricing")
    assert analytics.clean_reply("ok\n> quoted line\nnext") == "ok\nnext"
    kw = analytics.keyword_stats([
        ("HIGH_INTENT", "What is the price? Also happy to jump on a call."), ("INFO_REQUEST", "Share your pricing and cost details"),
        ("HARD_NO", "Not interested. Remove me, stop."), ("NOT_NOW", "Busy, reach out next quarter"),
        ("HIGH_INTENT", "Sure, send details and a meeting slot")])
    groups = dict(kw["groups"])
    assert groups["Pricing and budget"] == 2 and groups["Meeting or call"] == 2 and groups["Send details"] == 2
    assert groups["Not interested / stop"] == 1 and groups["Not now / timing"] == 1
    words = dict(kw["words"])
    assert words["details"] == 2 and "the" not in words and "also" not in words
    assert kw["n"] == 5 and ("remove", 1) in kw["optout"] and "price" in dict(kw["positive"])
    assert analytics.keyword_stats([])["words"] == []


def test_page_all_ranges_empty_and_seeded(eng):
    with client(eng) as c:
        for q in ["", "?range=today", "?range=yesterday", "?range=7d", "?range=30d",
                  "?range=custom&from=2026-12-01&to=2026-12-02", "?range=custom&from=bad&to=bad", "?range=custom&from=2020-01-01&to=2026-12-02"]:
            r = c.get("/analytics" + q, auth=AUTH)
            assert r.status_code == 200 and "Analytics" in r.text, q
        assert "Nothing happened in this period" in c.get("/analytics?range=today", auth=AUTH).text
        assert "Pick a valid start" in c.get("/analytics?range=custom&from=bad&to=bad", auth=AUTH).text
        seed(eng)
        page = c.get("/analytics?range=custom&from=2020-01-01&to=2026-12-02", auth=AUTH).text
        for needle in ("Emails sent", "Hot leads", "Meetings booked", "Reply rate", "Funnel for leads added", "What the replies were",
                       "By angle", "Most used words in replies", "Themes (similar words grouped)", "Which email got the reply",
                       "Meetings booked</h3>", "/replies?q="):
            assert needle in page, needle
        assert 'href="/analytics?range=today"' in page and 'name=from' in page and 'name=to' in page
    with client(eng) as c2:
        assert c2.get("/analytics").status_code in (303, 401)


def test_export_files_and_permissions(eng):
    seed(eng)
    with client(eng) as c:
        r = c.get("/analytics/export?range=custom&from=2026-12-01&to=2026-12-02&format=xlsx", auth=AUTH)
        assert r.status_code == 200 and "attachment" in r.headers["content-disposition"] and "2026-12-01_2026-12-02" in r.headers["content-disposition"]
        wb = load_workbook(io.BytesIO(r.content))
        assert {"Summary", "Time series", "Reply types", "Funnel", "Angle", "Keywords"} <= set(wb.sheetnames)
        summ = {row[0].value: row[1].value for row in wb["Summary"].iter_rows(min_row=2)}
        assert summ["Emails sent"] == 7 and summ["Replies"] == 3 and summ["Meetings booked"] == 1
        csv = c.get("/analytics/export?range=custom&from=2026-12-01&to=2026-12-02&format=csv", auth=AUTH)
        lines = csv.content.decode("utf-8-sig").strip().splitlines()
        assert lines[0] == "period,emails_sent,replies" and len(lines) == 3
        viewer = ("viewer", viewer_password(eng))
        assert c.get("/analytics?range=7d", auth=viewer).status_code == 200  # viewers may look
        assert c.get("/analytics/export?format=xlsx", auth=viewer).status_code == 403  # but not download
        assert c.get("/analytics/export").status_code in (303, 401)


def test_meeting_booked_button_counts_in_analytics(eng):
    ids = seed(eng)
    with client(eng) as c:
        page = c.get(f"/leads/{ids[2]}", auth=AUTH).text
        assert "Meeting booked" in page and 'name=booked value="1"' in page
        tk = re.search(r"name=csrf value='([0-9a-f]+)'", page).group(1)
        assert c.post(f"/leads/{ids[2]}/meeting", auth=AUTH, data={"booked": "1", "csrf": "bad"}).status_code == 403
        assert c.post("/leads/99999/meeting", auth=AUTH, data={"booked": "1", "csrf": tk}).status_code == 404
        r = c.post(f"/leads/{ids[2]}/meeting", auth=AUTH, data={"booked": "1", "csrf": tk}, follow_redirects=False)
        assert r.status_code == 303 and "counts%20in%20Analytics" in r.headers["location"]
        with eng.db.session() as s:
            assert s.get(Lead, ids[2]).meeting_booked_at == NOW
        assert "Undo" in c.get(f"/leads/{ids[2]}", auth=AUTH).text
        a = c.get("/analytics?range=custom&from=2026-12-02&to=2026-12-02", auth=AUTH).text
        assert "U3" in a  # listed under Meetings booked
        c.post(f"/leads/{ids[2]}/meeting", auth=AUTH, data={"booked": "0", "csrf": tk})
        with eng.db.session() as s:
            assert s.get(Lead, ids[2]).meeting_booked_at is None
        # a lead that is not in a conversation yet has no meeting button
        with eng.db.session() as s:
            ready = s.scalar(select(Lead.id).where(Lead.status == LeadStatus.READY))
        assert "name=booked" not in c.get(f"/leads/{ready}", auth=AUTH).text


def test_viewer_cannot_mark_meeting_and_replies_keyword_filter(eng):
    ids = seed(eng)
    with client(eng) as c:
        v = ("viewer", viewer_password(eng))
        assert c.post(f"/leads/{ids[0]}/meeting", auth=v, data={"booked": "0", "csrf": "x"}).status_code in (401, 403)
        txt = c.get("/replies?q=quarter", auth=AUTH).text
        assert "Busy this quarter" in txt and "Sounds great" not in txt
        assert "Sounds great" in c.get("/replies", auth=AUTH).text


def test_existing_database_gets_the_new_column(tmp_path):
    import sqlite3
    from outbound.db import Database
    f = tmp_path / "old.db"
    con = sqlite3.connect(f)
    con.execute("CREATE TABLE leads (id INTEGER PRIMARY KEY, email VARCHAR(320))")
    con.commit(); con.close()
    Database(f"sqlite:///{f}").create_all()
    con = sqlite3.connect(f)
    assert "meeting_booked_at" in {r[1] for r in con.execute("PRAGMA table_info(leads)")}
