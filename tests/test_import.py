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
        assert a.icp_score == 8 and a.timezone == "Asia/Kolkata" and a.company.name == "Acme One" and a.status == LeadStatus.NEW
        assert b.company.domain == "beta-two.com"  # taken from the email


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


def test_incomplete_email_text_and_placeholders_fail(eng):
    base = {"email": "z@zed.com", "first_name": "Zed"}
    r = leads_io.validate_rows(eng, [
        (2, {**base, "email_subject": "Hello", "email_1": LONG}),
        (3, {**base, "email": "y@zed.com", "email_subject": "Hi", "email_1": LONG, "email_2": LONG, "email_3": "Hi {{first_name}} this is long enough text"}),
        (4, {**base, "email": "w@zed.com", "email_subject": "Hi", "email_1": LONG, "email_2": LONG, "email_3": "short"}),
        (5, {**base, "email": "v@zed.com", "email_subject": "Hi", "email_1": LONG, "email_2": LONG, "email_3": LONG}),
    ])
    assert "incomplete" in r[0]["problems"][0] and "email_2, email_3" in r[0]["problems"][0]
    assert any("placeholder" in p for p in r[1]["problems"])
    assert any("too short" in p for p in r[2]["problems"])
    assert r[3]["problems"] == []


def test_xlsx_import_with_own_emails_is_ready_and_sendable(eng):
    row = {k: "" for k in leads_io.KEYS}
    row.update(email="meera@lakehouse.io", first_name="Meera", company_name="Lakehouse", icp_score=9, employees=120,
               email_subject="Quick question", email_1=LONG, email_2=LONG + " two", email_3=LONG + " three", own_signature="yes")
    with client(eng) as c:
        r = upload(c, "l.xlsx", xlsx([[row[k] for k in leads_io.KEYS]]), "application/octet-stream")
        assert "written by you" in r.text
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


def test_claude_option_scores_and_writes_for_leads_without_text(eng):
    with client(eng) as c:
        r = upload(c, "x.csv", (HEAD + "ai1@ai-corp.com,Ana,,VP Data,AI Corp,ai-corp.com,,\n").encode())
        assert "Let Claude score and write" in r.text
        confirm(c, r.text)  # no run_ai: stays NEW
    with eng.db.session() as s:
        lid = s.scalar(select(Lead.id).where(Lead.email == "ai1@ai-corp.com"))
        assert s.get(Lead, lid).status == LeadStatus.NEW
    stats = leads_io.run_ai_for(eng, [lid])
    assert sum(stats.values()) == 1
    with eng.db.session() as s:
        assert s.get(Lead, lid).status in (LeadStatus.READY, LeadStatus.DISCARDED_LOW_ICP, LeadStatus.COPY_FAILED)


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
