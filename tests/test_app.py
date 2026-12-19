import re

from fastapi.testclient import TestClient
from sqlalchemy import select

from outbound.app import create_app
from outbound.db import Lead, LeadStatus, ScheduledAction
from outbound.loops.inbox import poll_inbox
from outbound.loops.replies import process_pending_events
from outbound.loops.sourcing import run_sourcing

AUTH = ("admin", "pw")


def client(eng):
    return TestClient(create_app(eng, start_scheduler=False))


def inbound(eng, email, text):
    """A prospect replies: Zoho inbox -> poller -> engine."""
    eng.mail.simulate_inbound(email, text)
    if eng.db.kv_get("inbox_cursor_ms") is None:
        eng.db.kv_set("inbox_cursor_ms", 0)
    poll_inbox(eng)
    process_pending_events(eng)


def test_health_is_public_and_minimal(eng):
    with client(eng) as c:
        # status only: database + scheduler state, nothing about settings, counts or keys
        assert c.get("/health").json() == {"ok": True, "db": "ok", "scheduler": "off"}
        assert c.post("/webhooks/instantly", json={}).status_code in (404, 405)  # the old webhook is gone


def test_unsubscribe_link_is_public_and_works(eng):
    from outbound.loops.sending import unsub_token
    run_sourcing(eng, limit=1)
    with eng.db.session() as s:
        email = s.scalars(select(Lead.email).where(Lead.status == LeadStatus.QUEUED)).first()
    tok = unsub_token(eng, email)
    with client(eng) as c:  # no login: recipients are not users
        page = c.get(f"/u/{tok}")
        assert page.status_code == 200 and "Unsubscribe" in page.text and email in page.text
        with eng.db.session() as s:
            assert s.scalar(select(Lead).where(Lead.email == email)).status == LeadStatus.QUEUED  # GET alone changes nothing
        assert "unsubscribed" in c.post(f"/u/{tok}").text
        assert "not valid" in c.get("/u/garbage").text
    with eng.db.session() as s:
        assert s.scalar(select(Lead).where(Lead.email == email)).status == LeadStatus.DO_NOT_CONTACT
        assert [a.status for a in s.scalars(select(ScheduledAction).where(ScheduledAction.kind == "seq_email"))] == ["cancelled"]


def test_reply_in_zoho_inbox_reaches_dashboard(eng):
    run_sourcing(eng)
    with eng.db.session() as s:
        email = s.scalars(select(Lead.email).where(Lead.status == LeadStatus.QUEUED)).first()
    inbound(eng, email, "Please remove me")
    with eng.db.session() as s:
        assert s.scalar(select(Lead).where(Lead.email == email)).status == LeadStatus.DO_NOT_CONTACT
    with client(eng) as c:
        assert "Please remove me" in c.get("/replies", auth=AUTH).text


def test_dashboard_requires_auth_and_approval_with_csrf(eng):
    eng.s.auto_reply_enabled = False
    run_sourcing(eng)
    with eng.db.session() as s:
        email = s.scalars(select(Lead.email).where(Lead.status == LeadStatus.QUEUED)).first()
    with client(eng) as c:
        assert c.get("/review").status_code == 401
        inbound(eng, email, "Does it integrate with HubSpot?")
        page = c.get("/review", auth=AUTH)
        assert page.status_code == 200 and "Your to-do" in page.text and "/approvals/" in page.text
        with eng.db.session() as s:
            aid = s.scalar(select(ScheduledAction.id).where(ScheduledAction.kind == "send_reply"))
        ap = c.get(f"/approvals/{aid}", auth=AUTH)
        token = re.search(r"name=csrf value='([0-9a-f]+)'", ap.text).group(1)
        assert c.post(f"/approvals/{aid}", auth=AUTH, data={"action": "approve", "body": "x", "csrf": "bad"}).status_code == 403
        r = c.post(f"/approvals/{aid}", auth=AUTH, data={"action": "approve", "body": "Hi,\n\nYes.", "csrf": token},
                   follow_redirects=False)
        assert r.status_code == 303
    with eng.db.session() as s:
        a = s.get(ScheduledAction, aid)
        assert a.status == "pending" and a.payload["body"] == "Hi,\n\nYes." and a.payload["human_approved"]


def test_stats_and_linkedin_csv(eng):
    run_sourcing(eng)
    with client(eng) as c:
        st = c.get("/stats", auth=AUTH).json()
        assert st["leads_by_status"]["QUEUED"] >= 1
        csv_text = c.get("/linkedin-tasks.csv", auth=AUTH).text
        assert csv_text.startswith("name,title,company,linkedin_url,connection_note") and csv_text.count("\n") >= 2


def test_leads_sorting_and_followups_page(eng):
    eng.s.auto_reply_enabled = False
    run_sourcing(eng)
    with eng.db.session() as s:
        ql = s.scalars(select(Lead).where(Lead.status == LeadStatus.QUEUED)).first()
        email, name = ql.email, ql.full_name
    with client(eng) as c:
        inbound(eng, email, "Not right now, please check back 2027-03-01.")
        # every sort key works in both directions, and fit sorts high -> low
        for key in ("name", "company", "status", "fit", "angle", "followup", "updated", "added"):
            for d in ("asc", "desc"):
                assert c.get(f"/leads?sort={key}&dir={d}", auth=AUTH).status_code == 200
        txt = c.get("/leads?sort=fit&dir=desc", auth=AUTH).text
        scores = [int(x) for x in re.findall(r'class="score s-\w+"[^>]*>(\d+)<small>', txt)]
        assert scores == sorted(scores, reverse=True)
        # lead with a follow-up comes first when sorted by soonest follow-up
        txt = c.get("/leads?sort=followup&dir=asc", auth=AUTH).text
        assert txt.index(email) < txt.index("<tbody>") + 2000
        fu = c.get("/followups", auth=AUTH)
        assert fu.status_code == 200 and "Upcoming" in fu.text and name in fu.text
        assert c.get("/followups?dir=desc", auth=AUTH).status_code == 200


def test_replies_page_shows_next_step(eng):
    eng.s.auto_reply_enabled = False
    run_sourcing(eng)
    with eng.db.session() as s:
        emails = s.scalars(select(Lead.email).where(Lead.status == LeadStatus.QUEUED)).all()[:3]
    with client(eng) as c:
        for em, text in zip(emails, ["Not right now, please check back 2027-03-01.",
                                     "Does it integrate with HubSpot?", "Please unsubscribe me."]):
            inbound(eng, em, text)
        txt = c.get("/replies", auth=AUTH).text
        assert "Next step" in txt and "Follow-up on" in txt and "Draft waiting for your approval" in txt
        assert "Blocked for good" in txt
        for st in ("you", "scheduled", "done", "closed"):
            assert c.get(f"/replies?step={st}", auth=AUTH).status_code == 200


def test_stats_report_page(eng):
    run_sourcing(eng)
    with client(eng) as c:
        r = c.get("/report", auth=AUTH)
        assert r.status_code == 200
        assert "Leads by status" in r.text and "Sending health" in r.text and "Claude usage" in r.text
        assert c.get("/stats", auth=AUTH).status_code == 200  # JSON stays for developers


def test_viewer_login_can_look_but_not_change(eng):
    from outbound.app import viewer_password
    eng.s.auto_reply_enabled = False
    run_sourcing(eng)
    with client(eng) as c:
        lead = eng.db.session().__enter__().scalars(select(Lead)).first()
        vp = viewer_password(eng)
        view = ("viewer", vp)
        page = c.get("/review", auth=view)
        assert page.status_code == 200 and "View-only preview" in page.text and 'class="viewer"' in page.text
        assert "View-only preview" not in c.get("/review", auth=AUTH).text
        assert c.get("/review", auth=("viewer", "wrong")).status_code == 401
        token = re.search(r'name="csrf" value="([^"]+)"', c.get("/review", auth=AUTH).text)
        r = c.post(f"/leads/{lead.id}/push", auth=view, data={"csrf": token.group(1) if token else ""})
        assert r.status_code == 403


def test_login_page_and_session(eng):
    with client(eng) as c:
        r = c.get("/review", headers={"accept": "text/html"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/login")
        assert "Sign in" in c.get("/login").text
        bad = c.post("/login", data={"username": "admin", "password": "nope"}, follow_redirects=False)
        assert bad.status_code == 303 and "error=1" in bad.headers["location"]
        ok = c.post("/login", data={"username": "admin", "password": "pw", "next": "/leads"}, follow_redirects=False)
        assert ok.status_code == 303 and ok.headers["location"] == "/leads" and "ob_session" in ok.headers["set-cookie"]
        page = c.get("/review")
        assert page.status_code == 200 and "Log out" in page.text and "View-only preview" not in page.text
        c.get("/logout")
        assert c.get("/review").status_code == 401


def test_viewer_session_is_read_only(eng):
    from outbound.app import viewer_password
    with client(eng) as c:
        c.post("/login", data={"username": "viewer", "password": viewer_password(eng)})
        page = c.get("/review")
        assert page.status_code == 200 and "View-only preview" in page.text
        assert c.post("/leads/1/push", data={"csrf": "x"}).status_code == 403


def test_nothing_private_is_public(eng):
    with client(eng) as c:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert c.get(path).status_code == 404
        assert set(c.get("/health").json()) == {"ok", "db", "scheduler"}
        for path in ("/review", "/leads", "/leads/1", "/followups", "/approvals", "/approvals/1", "/replies",
                     "/system", "/report", "/stats", "/linkedin-tasks.csv"):
            r = c.get(path, headers={"accept": "text/html"}, follow_redirects=False)
            assert r.status_code == 303 and r.headers["location"].startswith("/login"), path
            assert c.get(path).status_code == 401, path
        assert "no-store" in c.get("/login").headers["cache-control"]


def test_start_emailing_asks_for_a_time_and_sends_exactly_then(eng):
    from datetime import datetime, timedelta

    from outbound.loops.replies import run_due_actions
    eng.s.dry_run = True
    run_sourcing(eng, limit=1)  # leaves the lead READY, waiting for the human
    eng.s.dry_run = False
    with eng.db.session() as s:
        lid = s.scalars(select(Lead.id).where(Lead.status == LeadStatus.READY)).first()
    with client(eng) as c:
        page = c.get(f"/leads/{lid}", auth=AUTH).text
        assert "When should the first email go out?" in page and "Pick a date and time" in page and 'type="datetime-local"' in page
        tok = re.search(r"name=csrf value='([0-9a-f]+)'", page).group(1)
        url = f"/leads/{lid}/push"
        # a time in the past, or nonsense, is refused and nothing is queued
        for bad in ("2020-01-01T10:00", "not-a-time", ""):
            c.post(url, auth=AUTH, data={"csrf": tok, "when": "at", "send_at": bad})
        with eng.db.session() as s:
            assert s.get(Lead, lid).status == LeadStatus.READY
        # Sunday 3:00 AM India time: far outside business hours, but it is what the person asked for
        r = c.post(url, auth=AUTH, data={"csrf": tok, "when": "at", "send_at": "2026-12-06T03:00"}, follow_redirects=False)
        assert r.status_code == 303
        flash = c.get(r.headers["location"], auth=AUTH).text
        assert "Email 1 will go out Sun 6 Dec, 3:00 AM IST." in flash and "&lt;time" not in flash  # plain, readable text
        assert "Inbox checked" in c.get("/system", auth=AUTH).text and "&lt;time" not in c.get("/system", auth=AUTH).text
    with eng.db.session() as s:
        a = s.scalar(select(ScheduledAction).where(ScheduledAction.kind == "seq_email"))
        assert a.run_at == datetime(2026, 12, 5, 21, 30) and a.payload == {"step": 1, "exact": True}  # IST -> UTC
    eng.clock[0] = a.run_at - timedelta(minutes=1)
    assert run_due_actions(eng) == [] and eng.mail.sent == []
    eng.clock[0] = a.run_at + timedelta(minutes=1)
    assert run_due_actions(eng) == ["sent"] and len(eng.mail.sent) == 1


def test_start_emailing_as_soon_as_possible_still_uses_business_hours(eng):
    eng.s.dry_run = True
    run_sourcing(eng, limit=1)
    eng.s.dry_run = False
    with eng.db.session() as s:
        lid = s.scalars(select(Lead.id).where(Lead.status == LeadStatus.READY)).first()
    with client(eng) as c:
        tok = re.search(r"name=csrf value='([0-9a-f]+)'", c.get(f"/leads/{lid}", auth=AUTH).text).group(1)
        assert c.post(f"/leads/{lid}/push", auth=AUTH, data={"csrf": tok, "when": "asap"}, follow_redirects=False).status_code == 303
    with eng.db.session() as s:
        assert s.scalar(select(ScheduledAction).where(ScheduledAction.kind == "seq_email")).payload == {"step": 1}


def test_write_an_email_from_the_lead_page(eng):
    run_sourcing(eng, limit=1)
    with eng.db.session() as s:
        lead = s.scalars(select(Lead).where(Lead.status == LeadStatus.QUEUED)).first()
        lid, email = lead.id, lead.email
    inbound(eng, email, "Yes let's connect on Monday, please share the google meet link")
    with client(eng) as c:
        page = c.get(f"/leads/{lid}", auth=AUTH).text
        assert "Write an email" in page and "Conversation" in page and "google meet link" in page
        tok = re.search(r"name=csrf value='([0-9a-f]+)'", page).group(1)
        url = f"/leads/{lid}/email"
        assert c.post(url, auth=AUTH, data={"csrf": "bad", "subject": "s", "body": "x"}).status_code == 403
        c.post(url, auth=AUTH, data={"csrf": tok, "subject": "Re: hi", "body": "  "})        # empty: refused
        assert eng.mail.sent == []
        r = c.post(url, auth=AUTH, data={"csrf": tok, "subject": "Re: hi", "body": "Meet link: https://meet.google.com/x"},
                   follow_redirects=False)
        assert r.status_code == 303
        after = c.get(f"/leads/{lid}", auth=AUTH).text
        assert "meet.google.com/x" in after and "You" in after
    assert eng.mail.sent[-1]["to"] == email


def test_popup_notifications_for_new_events(eng):
    run_sourcing(eng, limit=1)
    with eng.db.session() as s:
        lead = s.scalars(select(Lead).where(Lead.status == LeadStatus.QUEUED)).first()
        lid, email = lead.id, lead.email
    with client(eng) as c:
        assert c.get("/api/notifications").status_code in (401, 403, 303)          # needs the login
        base = c.get("/api/notifications?after=-1", auth=AUTH).json()
        assert base["items"] == []                                                   # a fresh tab starts quietly
        inbound(eng, email, "Yes please send the meeting link")
        got = c.get(f"/api/notifications?after={base['latest']}", auth=AUTH).json()
        assert got["latest"] > base["latest"]
        reply = [i for i in got["items"] if i["kind"] == "reply"]
        assert reply and reply[0]["url"] == f"/leads/{lid}"                          # click opens that lead
        assert c.get(f"/api/notifications?after={got['latest']}", auth=AUTH).json()["items"] == []
        assert "/api/notifications" in c.get("/leads", auth=AUTH).text               # the page polls it


def test_popup_for_reply_in_a_conversation_you_own(eng):
    run_sourcing(eng, limit=1)
    with eng.db.session() as s:
        lead = s.scalars(select(Lead).where(Lead.status == LeadStatus.QUEUED)).first()
        lid, email = lead.id, lead.email
        lead.status = LeadStatus.HANDED_OFF
        lead.auto_reply_locked = True
    with client(eng) as c:
        base = c.get("/api/notifications?after=-1", auth=AUTH).json()["latest"]
        inbound(eng, email, "Great, see you Monday")
        items = c.get(f"/api/notifications?after={base}", auth=AUTH).json()["items"]
        assert [i["url"] for i in items if i["kind"] == "reply"] == [f"/leads/{lid}"]


def test_fetch_leads_button_is_credit_light_and_does_not_email(eng):
    import time
    from outbound.db import ScheduledAction
    with client(eng) as c:
        page = c.get("/leads", auth=AUTH).text
        assert "Fetch leads now" in page and "How many leads should I fetch?" in page
        tok = re.search(r"name=csrf value='([0-9a-f]+)'", page).group(1)
        base = c.get("/api/notifications?after=-1", auth=AUTH).json()["latest"]
        assert c.post("/leads/fetch", auth=AUTH, data={"csrf": "bad", "count": 2}).status_code == 403
        assert c.post("/leads/fetch", auth=AUTH, data={"csrf": tok, "count": 2}, follow_redirects=False).status_code == 303
        for _ in range(100):                                   # it runs in the background
            if (eng.db.kv_get("manual_fetch") or {}).get("state") == "done":
                break
            time.sleep(0.1)
        state = eng.db.kv_get("manual_fetch")
        assert state["state"] == "done" and state["requested"] == 2
        assert state["stats"]["people_enriched"] <= 4                          # never more than 2 reveals per wanted lead
        with eng.db.session() as s:
            ready = s.scalars(select(Lead).where(Lead.status == LeadStatus.READY)).all()
            assert 1 <= len(ready) <= 2                                        # stops at READY ...
            assert not s.scalars(select(ScheduledAction)).all()                # ... nothing is queued or emailed
        assert eng.mail.sent == []
        assert "Last fetch" in c.get("/leads", auth=AUTH).text
        got = c.get(f"/api/notifications?after={base}", auth=AUTH).json()["items"]
        assert any(i["kind"] == "fetch" and i["url"] == "/leads" for i in got)   # pop-up when it finishes
        big = c.post("/leads/fetch", auth=AUTH, data={"csrf": tok, "count": 999}, follow_redirects=False)
        assert big.status_code == 303
        time.sleep(1.5)
        assert (eng.db.kv_get("manual_fetch") or {})["requested"] == 50         # capped at 50


def test_login_locks_after_too_many_wrong_passwords(eng, monkeypatch):
    import outbound.app as appmod
    monkeypatch.setattr(appmod.time, "sleep", lambda s: None)
    appmod._LOGIN_FAILS.clear()
    with client(eng) as c:
        for _ in range(8):
            assert c.post("/login", data={"username": "admin", "password": "wrong"}, follow_redirects=False).status_code == 303
        assert c.post("/login", data={"username": "admin", "password": "wrong"}).status_code == 429
        assert c.post("/login", data={"username": "admin", "password": "pw"}).status_code == 429   # even the right one, while locked
    appmod._LOGIN_FAILS.clear()
