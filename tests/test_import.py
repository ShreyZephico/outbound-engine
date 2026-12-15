import io
import re

from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from sqlalchemy import select

from outbound import leads_io
from outbound.app import create_app
from outbound.db import Company, Lead, LeadStatus, Suppression

AUTH = ("admin", "pw")
HEAD = "email,first_name,last_name,title,company_name,company_domain,icp_score,timezone\n"
LONG = "Hi there, this is a real email body that is long enough to pass."


def client(eng):
    return TestClient(create_app(eng, start_scheduler=False))


def tok(c):
    return re.search(r"name=csrf value='([0-9a-f]+)'", c.get("/leads/import", auth=AUTH).text).group(1)


def upload(c, name, data, ctype="text/csv"):
    return c.post("/leads/import/check", auth=AUTH, data={"csrf": tok(c)}, files={"file": (name, data, ctype)})


def confirm(c, page_text, **extra):
    token = re.search(r'name=token value="([^"]+)"', page_text).group(1)
    return c.post("/leads/import/confirm", auth=AUTH, data={"csrf": tok(c), "token": token, **extra})


def wait_ready(eng, email, timeout=10):
    import time
    end = time.time() + timeout
    while time.time() < end:
        with eng.db.session() as s:
            l = s.scalar(select(Lead).where(Lead.email == email))
            if l.status != LeadStatus.NEW:
                return l.status
        time.sleep(0.1)
    raise AssertionError("Claude did not finish")


def xlsx(rows, headers=None, sheet="Leads"):
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    ws.append(headers or leads_io.KEYS)
    for r in rows:
        ws.append(r)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def test_templates_have_all_columns(eng):
    with client(eng) as c:
        r = c.get("/leads/import/template.xlsx", auth=AUTH)
        assert r.status_code == 200 and "spreadsheetml" in r.headers["content-type"]
        wb = load_workbook(io.BytesIO(r.content))
        assert wb.sheetnames == ["Leads", "Example", "Instructions"]
        assert [c.value for c in wb["Leads"][1]] == leads_io.KEYS
        assert wb["Example"].max_row == 4
        csvr = c.get("/leads/import/template.csv", auth=AUTH)
        assert csvr.content.decode("utf-8-sig").strip().split(",") == leads_io.KEYS
        assert c.get("/leads/import/template.xlsx").status_code in (303, 401)  # needs login


def test_empty_template_is_rejected_with_clear_message(eng):
    try:
        leads_io.parse_upload("t.xlsx", leads_io.build_template_xlsx())
    except leads_io.ImportFileError as e:
        assert "no lead rows" in str(e)
    else:
        raise AssertionError("expected an error")


def test_csv_import_creates_every_valid_lead(eng):
    csv = HEAD + "a1@acme-one.com,Asha,Rao,CTO,Acme One,acme-one.com,8,Asia/Kolkata\nb1@beta-two.com,Ben,,CEO,Beta Two,,,\n"
    with client(eng) as c:
        r = upload(c, "leads.csv", csv.encode())
        assert r.status_code == 200 and "rows read" in r.text and "ready to import" in r.text
        done = confirm(c, r.text)
        assert "2 lead(s) imported" in done.text
    with eng.db.session() as s:
        a = s.scalar(select(Lead).where(Lead.email == "a1@acme-one.com"))
        b = s.scalar(select(Lead).where(Lead.email == "b1@beta-two.com"))
        assert a.icp_score == 8 and a.timezone == "Asia/Kolkata" and a.company.name == "Acme One"  # your score is kept
        assert b.company.domain == "beta-two.com"  # taken from the email
    assert wait_ready(eng, "b1@beta-two.com") == LeadStatus.READY  # Claude filled the gaps in the background
    with eng.db.session() as s:
        b = s.scalar(select(Lead).where(Lead.email == "b1@beta-two.com"))
        assert b.icp_score and b.copy["subject_line"] and b.copy["email_step_3"] and b.linkedin_note
        assert s.scalar(select(Lead).where(Lead.email == "a1@acme-one.com")).copy["email_step_1"]


def test_every_failure_reason_is_reported_per_row(eng):
    with eng.db.session() as s:
        s.add(Suppression(value="blocked.com", kind="domain", reason="test"))
        s.add(Lead(email="dup@exists.com", first_name="Old", status=LeadStatus.READY))
    csv = (HEAD +
           "good@ok-corp.com,Gina,,,,,,\n"          # 2 ok
           ",NoMail,,,,,,\n"                         # 3 email missing
           "not-an-email,Bad,,,,,,\n"                # 4 invalid
           "nofirst@ok-corp.com,,,,,,,\n"            # 5 first name missing
           "good@ok-corp.com,Gina Again,,,,,,\n"     # 6 duplicate in file
           "dup@exists.com,Dup,,,,,,\n"              # 7 already in app
           "x@blocked.com,Blocked,,,,,,\n"           # 8 suppressed
           "s@score-corp.com,Sc,,,,,11,\n"           # 9 score
           "t@tz-corp.com,Tz,,,,,,Mars/Base\n"       # 10 timezone
           )
    with client(eng) as c:
        text = upload(c, "x.csv", csv.encode()).text
    assert "9 rows read" in text.replace("<b>", "").replace("</b>", "") or ">9<" in text
    for needle in ("email is missing", "is not a valid email address", "first_name is missing",
                   "already on row 2 of this file", "already in the app as lead", "do-not-contact",
                   "icp_score &#x27;11&#x27; must be a whole number from 1 to 10", "timezone"):
        assert needle in text, needle
    results = leads_io.validate_rows(eng, [(i, dict(zip(HEAD.strip().split(","), line.split(",")))) for i, line in enumerate(csv.splitlines()[1:], 2)])
    assert [bool(r["problems"]) for r in results] == [False, True, True, True, True, True, True, True, True]


def test_placeholders_and_short_text_fail_but_partial_text_is_allowed(eng):
    base = {"email": "z@zed.com", "first_name": "Zed"}
    r = leads_io.validate_rows(eng, [
        (2, {**base, "email_subject": "Hello", "email_1": LONG}),  # partial: Claude fills the rest
        (3, {**base, "email": "y@zed.com", "email_3": "Hi {{first_name}} this is long enough text"}),
        (4, {**base, "email": "w@zed.com", "email_2": "short"}),
        (5, {**base, "email": "v@zed.com", "email_subject": "Hi", "email_1": LONG, "email_2": LONG, "email_3": LONG}),
    ])
    assert r[0]["problems"] == []
    assert any("placeholder" in p for p in r[1]["problems"])
    assert any("too short" in p for p in r[2]["problems"])
    assert r[3]["problems"] == []


def test_partial_text_is_kept_and_gaps_are_filled_by_claude(eng, monkeypatch):
    from outbound.brain.schemas import ScoreResult
    monkeypatch.setattr(eng.brain, "score", lambda ctx: ScoreResult(icp_score=8, reasoning="Good fit", best_hook=None))
    csv = HEAD.strip() + ",email_1,linkedin_note" + chr(10) + "par@part.com,Pat,,,,,,," + chr(34) + LONG + " mine" + chr(34) + "," + chr(10)
    with client(eng) as c:
        r = upload(c, "p.csv", csv.encode())
        assert "Claude will fill the gaps" in r.text and "Claude fills: fit score" in r.text
        confirm(c, r.text)
    assert wait_ready(eng, "par@part.com") == LeadStatus.READY
    with eng.db.session() as s:
        l = s.scalar(select(Lead).where(Lead.email == "par@part.com"))
        assert l.copy["email_step_1"] == LONG + " mine"  # your text is kept
        assert l.icp_score and l.copy["subject_line"] and l.copy["email_step_2"] and l.linkedin_note  # the rest is AI


def test_xlsx_import_with_own_emails_is_ready_and_sendable(eng):
    row = {k: "" for k in leads_io.KEYS}
    row.update(email="meera@lakehouse.io", first_name="Meera", company_name="Lakehouse", icp_score=9, employees=120,
               email_subject="Quick question", email_1=LONG, email_2=LONG + " two", email_3=LONG + " three", own_signature="yes")
    with client(eng) as c:
        row["linkedin_note"] = "Hi Meera, let us connect."
        r = upload(c, "l.xlsx", xlsx([[row[k] for k in leads_io.KEYS]]), "application/octet-stream")
        assert "all from your file" in r.text and "Claude will fill" not in r.text
        assert "1 lead(s) imported" in confirm(c, r.text).text
    with eng.db.session() as s:
        l = s.scalar(select(Lead).where(Lead.email == "meera@lakehouse.io"))
        assert l.status == LeadStatus.READY and l.icp_score == 9
        assert l.copy["subject_line"] == "Quick question" and l.copy["own_signature"] is True
        assert l.company.data["employees"] == 120
        lid = l.id
    from outbound.loops.sourcing import push_lead
    push_lead(eng, lid)  # the imported copy plugs into the normal sequence
    with eng.db.session() as s:
        assert s.get(Lead, lid).status == LeadStatus.QUEUED


def test_header_aliases_and_full_name_and_ignored_columns(eng):
    csv = "Work Email,Name,Job Title,Company,Favourite colour\nsam.lee@aliasco.com,Sam Lee,CFO,AliasCo,blue\n"
    with client(eng) as c:
        r = upload(c, "a.csv", csv.encode())
        assert "Favourite colour" in r.text  # reported as ignored
        confirm(c, r.text)
    with eng.db.session() as s:
        l = s.scalar(select(Lead).where(Lead.email == "sam.lee@aliasco.com"))
        assert (l.first_name, l.last_name, l.title) == ("Sam", "Lee", "CFO")


def test_semicolon_csv_and_cp1252_encoding(eng):
    raw = "email;first_name;company_name\nrené@fr-corp.com;René;Café Corp\n".encode("cp1252")
    rows, _ = leads_io.parse_upload("e.csv", raw)
    assert rows[0][1]["first_name"] == "René" and rows[0][1]["company_name"] == "Café Corp"


def test_bad_files_get_a_clear_message(eng):
    for name, data, msg in [("x.pdf", b"x", "Upload an .xlsx"), ("x.xls", b"x", "Old .xls"), ("x.csv", b"", "empty"),
                            ("x.csv", b"foo,bar\n1,2\n", "Required columns not found"),
                            ("x.xlsx", b"not a zip", "valid .xlsx"), ("x.csv", b"email,first_name\n", "no lead rows")]:
        try:
            leads_io.parse_upload(name, data)
        except leads_io.ImportFileError as e:
            assert msg in str(e), (name, str(e))
        else:
            raise AssertionError(name)
    with client(eng) as c:
        r = upload(c, "x.pdf", b"x")
        assert "Upload an .xlsx" in r.text or "Upload+an+.xlsx" in str(r.url)


def test_failed_rows_download_and_double_confirm(eng):
    csv = HEAD + "ok@okay.com,Ok,,,,,,\nbad-email,Bad,,,,,,\n=cmd@evil.com,Evil,,,,,,\n"
    with client(eng) as c:
        r = upload(c, "x.csv", csv.encode())
        token = re.search(r'name=token value="([^"]+)"', r.text).group(1)
        f = c.get(f"/leads/import/failed/{token}.csv", auth=AUTH)
        body = f.content.decode("utf-8-sig")
        assert body.splitlines()[0].startswith("row_in_your_file,problem,email,first_name")
        assert "bad-email" in body and "not a valid email address" in body and "ok@okay.com" not in body
        first = confirm(c, r.text)
        assert "1 lead(s) imported" in first.text and "2 row(s) were not imported" in first.text
        assert c.get(f"/leads/import/failed/{token}.csv", auth=AUTH).status_code == 200  # still downloadable
        again = c.post("/leads/import/confirm", auth=AUTH, data={"csrf": tok(c), "token": token}, follow_redirects=False)
        assert again.status_code == 303 and "expired" in again.headers["location"]
        assert c.get("/leads/import/failed/nope.csv", auth=AUTH).status_code == 404
    with eng.db.session() as s:
        assert s.scalar(select(Lead).where(Lead.email == "ok@okay.com")) is not None
        assert s.scalar(select(Lead).where(Lead.email == "bad-email")) is None


def test_csrf_and_login_required(eng):
    with client(eng) as c:
        assert c.post("/leads/import/check", auth=AUTH, data={"csrf": "bad"}, files={"file": ("a.csv", b"x", "text/csv")}).status_code == 403
        assert c.post("/leads/import/check", files={"file": ("a.csv", b"x", "text/csv")}).status_code in (303, 401)
        assert c.get("/leads/export").status_code in (303, 401)
        r = c.post("/leads/import/confirm", auth=AUTH, data={"csrf": "bad", "token": "x"})
        assert r.status_code == 403


def test_nothing_is_lost_when_claude_fails_on_one_lead(eng, monkeypatch):
    real_run = leads_io.run_ai_for
    with client(eng) as c:
        r = upload(c, "x.csv", (HEAD + "ai1@ai-corp.com,Ana,,VP Data,AI Corp,ai-corp.com,,\nai2@ai-corp.com,Bo,,CTO,AI Corp,ai-corp.com,,\n").encode())
        monkeypatch.setattr(leads_io, "run_ai_for", lambda e, ids: None)  # keep both leads at NEW for this check
        confirm(c, r.text)
    with eng.db.session() as s:
        ids = list(s.scalars(select(Lead.id).where(Lead.email.like("ai%@ai-corp.com")).order_by(Lead.id)))
        assert all(s.get(Lead, i).status == LeadStatus.NEW for i in ids)
    orig = eng.brain.score
    calls = []

    def flaky(ctx):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return orig(ctx)
    monkeypatch.setattr(eng.brain, "score", flaky)
    stats = real_run(eng, ids)
    assert stats["errors"] == 1 and stats["ready"] == 1
    with eng.db.session() as s:
        assert sorted(s.get(Lead, i).status for i in ids) == [LeadStatus.NEW, LeadStatus.READY]


def test_export_round_trip_and_formula_safety(eng):
    with eng.db.session() as s:
        comp = Company(domain="exp.com", name="=HYPERLINK(1)", data={"industry": "IT"})
        s.add(comp)
        s.flush()
        s.add(Lead(email="e1@exp.com", first_name="Eve", last_name="Q", company_id=comp.id, status=LeadStatus.READY, icp_score=7,
                   copy={"subject_line": "S", "email_step_1": LONG, "email_step_2": LONG, "email_step_3": LONG, "own_signature": False}))
        s.add(Lead(email="e2@exp.com", first_name="Dan", status=LeadStatus.REJECTED))
    with client(eng) as c:
        r = c.get("/leads/export?format=xlsx", auth=AUTH)
        ws = load_workbook(io.BytesIO(r.content))["Leads"]
        head = [x.value for x in ws[1]]
        assert head[:len(leads_io.KEYS)] == leads_io.KEYS and head[-2:] == ["status", "created_at"]
        rows = {row[0].value: row for row in ws.iter_rows(min_row=2)}
        assert set(rows) == {"e1@exp.com", "e2@exp.com"}
        assert rows["e1@exp.com"][head.index("company_name")].value == "'=HYPERLINK(1)"  # cannot run as a formula
        assert rows["e1@exp.com"][head.index("email_1")].value == LONG
        only = c.get("/leads/export?format=csv&status=READY", auth=AUTH)
        assert only.content.decode("utf-8-sig").count("@exp.com") == 1 and "text/csv" in only.headers["content-type"]
        assert "Import leads" in c.get("/leads", auth=AUTH).text and "Export Excel" in c.get("/leads", auth=AUTH).text
        # the exported file can be uploaded again: both rows are reported as already in the app
        again = upload(c, "back.xlsx", r.content, "application/octet-stream")
        assert again.text.count("already in the app") >= 2


def test_viewer_cannot_export_or_import(eng):
    with client(eng) as c:
        from outbound.app import viewer_password
        v = ("viewer", viewer_password(eng))
        assert c.get("/leads/export", auth=v).status_code == 403
        assert c.post("/leads/import/check", auth=v, data={"csrf": "x"}, files={"file": ("a.csv", b"x", "text/csv")}).status_code in (401, 403)


def test_row_limit(eng):
    rows = "".join(f"u{i}@bulk.com,N{i}\n" for i in range(leads_io.MAX_ROWS + 1))
    try:
        leads_io.parse_upload("b.csv", ("email,first_name\n" + rows).encode())
    except leads_io.ImportFileError as e:
        assert "limit" in str(e)
    else:
        raise AssertionError("expected limit error")


def test_score_from_file_skips_our_icp_scoring(eng, monkeypatch):
    csv = HEAD + "sc@score-demo.com,Sia,,CEO,Score Demo,score-demo.com,9," + chr(10)
    with client(eng) as c:
        monkeypatch.setattr(eng.brain, "score", lambda ctx: (_ for _ in ()).throw(AssertionError("scoring must not run")))
        r = upload(c, "s.csv", csv.encode())
        confirm(c, r.text)
        assert wait_ready(eng, "sc@score-demo.com") == LeadStatus.READY
    with eng.db.session() as s:
        l = s.scalar(select(Lead).where(Lead.email == "sc@score-demo.com"))
        assert l.icp_score == 9 and "from your file" in l.icp_reasoning and l.copy["email_step_1"]


def test_delete_single_and_bulk_with_dialog(eng):
    from outbound.db import AuditLog, Message, ScheduledAction
    from outbound.loops.sourcing import run_sourcing
    run_sourcing(eng, limit=2)  # mock leads, emailed (QUEUED) with messages and scheduled emails
    with eng.db.session() as s:
        ids = list(s.scalars(select(Lead.id).order_by(Lead.id)))
        assert len(ids) >= 2
        company_count = s.query(Company).count()
    with client(eng) as c:
        page = c.get(f"/leads/{ids[0]}", auth=AUTH).text
        assert "Delete this lead?" in page and "This cannot be undone" in page and "active sequence" in page
        lst = c.get("/leads", auth=AUTH).text
        assert 'name=ids value="%d"' % ids[0] in lst and "Delete the selected leads?" in lst
        tk = re.search(r"name=csrf value='([0-9a-f]+)'", page).group(1)
        assert c.post("/leads/delete", auth=AUTH, data={"ids": ids[0], "csrf": "bad"}).status_code == 403
        none = c.post("/leads/delete", auth=AUTH, data={"csrf": tk}, follow_redirects=False)
        assert "Select%20at%20least%20one" in none.headers["location"]
        r = c.post("/leads/delete", auth=AUTH, data={"ids": ids[0], "csrf": tk, "next": f"/leads/{ids[0]}"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/leads?")  # not back to the deleted page
        assert c.get(f"/leads/{ids[0]}", auth=AUTH).status_code == 404
        r = c.post("/leads/delete", auth=AUTH, data={"ids": ids[1:], "csrf": tk}, follow_redirects=False)
        assert "deleted%20permanently" in r.headers["location"]
        again = c.post("/leads/delete", auth=AUTH, data={"ids": ids[0], "csrf": tk}, follow_redirects=False)
        assert "already%20gone" in again.headers["location"]
    with eng.db.session() as s:
        assert s.query(Lead).count() == 0
        for m in (Message, ScheduledAction):
            assert s.query(m).filter(m.lead_id.in_(ids)).count() == 0
        assert s.query(AuditLog).filter(AuditLog.lead_id.in_(ids)).count() == 0
        assert s.query(Company).count() == company_count  # companies stay
        assert s.scalar(select(AuditLog).where(AuditLog.event == "leads_deleted")) is not None


def test_viewer_cannot_delete(eng):
    from outbound.app import viewer_password
    with eng.db.session() as s:
        s.add(Lead(email="keep@keep.com", first_name="Keep", status=LeadStatus.READY))
        lid = s.scalar(select(Lead.id))
    with client(eng) as c:
        r = c.post("/leads/delete", auth=("viewer", viewer_password(eng)), data={"ids": lid, "csrf": "x"})
        assert r.status_code in (401, 403)
    with eng.db.session() as s:
        assert s.query(Lead).count() == 1


def test_low_score_from_file_gets_no_emails_and_no_claude_calls(eng, monkeypatch):
    csv = HEAD + "low@low-demo.com,Lou,,CEO,Low Demo,low-demo.com,4," + chr(10)
    for name in ("score", "write_copy"):
        monkeypatch.setattr(eng.brain, name, lambda *a, **k: (_ for _ in ()).throw(AssertionError("Claude must not be called")))
    with client(eng) as c:
        r = upload(c, "l.csv", csv.encode())
        assert "score below 7" in r.text and "Low fit" in r.text
        done = confirm(c, r.text)
        assert "1 lead(s) imported" in done.text and "working on" not in done.text
    with eng.db.session() as s:
        l = s.scalar(select(Lead).where(Lead.email == "low@low-demo.com"))
        assert l.status == LeadStatus.DISCARDED_LOW_ICP and l.icp_score == 4 and not l.copy and not l.linkedin_note
        assert "below the minimum 7" in l.icp_reasoning


def test_low_score_with_own_emails_is_still_low_fit(eng):
    row = {k: "" for k in leads_io.KEYS}
    row.update(email="own@low-demo.com", first_name="Own", icp_score=3, email_subject="S", email_1=LONG, email_2=LONG, email_3=LONG)
    with client(eng) as c:
        r = upload(c, "l.xlsx", xlsx([[row[k] for k in leads_io.KEYS]]), "application/octet-stream")
        confirm(c, r.text)
    with eng.db.session() as s:
        assert s.scalar(select(Lead).where(Lead.email == "own@low-demo.com")).status == LeadStatus.DISCARDED_LOW_ICP


def test_claude_low_score_means_no_emails_written(eng, monkeypatch):
    from outbound.brain.schemas import ScoreResult
    written = []
    monkeypatch.setattr(eng.brain, "write_copy", lambda *a, **k: written.append(1))
    monkeypatch.setattr(eng.brain, "score", lambda ctx: ScoreResult(icp_score=3, reasoning="Not a fit", best_hook=None))
    real_run = leads_io.run_ai_for
    monkeypatch.setattr(leads_io, "run_ai_for", lambda e, ids: None)
    with client(eng) as c:
        r = upload(c, "x.csv", (HEAD + "cl@cl-demo.com,Cleo,,CTO,Cl Demo,cl-demo.com,," + chr(10)).encode())
        confirm(c, r.text)
    with eng.db.session() as s:
        lid = s.scalar(select(Lead.id).where(Lead.email == "cl@cl-demo.com"))
    stats = real_run(eng, [lid])
    assert stats["discarded"] == 1 and not written
    with eng.db.session() as s:
        l = s.get(Lead, lid)
        assert l.status == LeadStatus.DISCARDED_LOW_ICP and l.icp_score == 3 and not l.copy


def test_score_at_minimum_passes_and_writes(eng):
    csv = HEAD + "ok7@ok-demo.com,Ola,,CEO,Ok Demo,ok-demo.com,7," + chr(10)
    with client(eng) as c:
        r = upload(c, "o.csv", csv.encode())
        assert "score below" not in r.text
        confirm(c, r.text)
    assert wait_ready(eng, "ok7@ok-demo.com") == LeadStatus.READY


def test_progress_bar_tracks_every_imported_lead(eng, monkeypatch):
    from outbound.brain.schemas import ScoreResult
    scores = {"p1@prog-demo.com": 8, "p2@prog-demo.com": 3}
    monkeypatch.setattr(eng.brain, "score", lambda ctx: ScoreResult(
        icp_score=scores[ctx["lead"]["email"]] if "lead" in ctx and "email" in ctx["lead"] else 8, reasoning="r", best_hook=None))
    rows = [
        "p1@prog-demo.com,Pia,,CEO,Prog One,prog-demo.com,,", "p2@prog-demo.com,Pol,,CEO,Prog Two,prog2-demo.com,,",
        "p3@prog-demo.com,Pam,,CEO,Prog Three,prog3-demo.com,2,",  # low score from file: finished at once
    ]
    with client(eng) as c:
        r = upload(c, "p.csv", (HEAD + chr(10).join(rows) + chr(10)).encode())
        done = confirm(c, r.text)
        assert 'id="prog"' in done.text and "Progress" in done.text and "Low fit: no emails written" in done.text
        token = re.search(r'data-token="([^"]+)"', done.text).group(1)
        wait_ready(eng, "p1@prog-demo.com")
        wait_ready(eng, "p2@prog-demo.com")
        import time
        for _ in range(50):
            d = c.get(f"/leads/import/progress.json?token={token}", auth=AUTH).json()
            if d["finished"]:
                break
            time.sleep(0.1)
        assert d["finished"] and d["percent"] == 100 and d["total"] == 3 and d["done"] == 3
        states = {i["email"]: i["state"] for i in d["items"]}
        assert states["p3@prog-demo.com"] == "low" and states["p1@prog-demo.com"] in ("ready", "low")
        assert c.get("/leads/import/progress.json?token=nope", auth=AUTH).status_code == 404
        assert c.get(f"/leads/import/progress.json?token={token}").status_code in (303, 401)


def test_progress_percent_math(eng):
    p = {"token": "t", "items": [{"state": "ready"}, {"state": "working"}, {"state": "waiting"}, {"state": "low"}]}
    v = leads_io.progress_view(p)
    assert (v["done"], v["total"], v["percent"], v["finished"]) == (2, 4, 50, False)
    assert leads_io.progress_view({"token": "t", "items": []})["percent"] == 100
