"""Import and export of leads: Excel/CSV template, strict row-by-row validation with a reason for every failure,
a two-step flow (check, then confirm) and an export that can be imported again."""
from __future__ import annotations

import csv
import io
import logging
import re
import secrets
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select

from . import ui
from .db import Company, Lead, LeadStatus, utcnow
from .engine import Engine
from .loops.sending import _RESERVED_TLDS, is_allowed_test
from .loops.sourcing import is_suppressed

log = logging.getLogger("outbound.leads_io")
E = ui.E

MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 2000

# key, required, meaning, example, allowed values / notes
COLUMNS: list[tuple[str, bool, str, str, str]] = [
    ("email", True, "Work email of the person. Must be unique: one lead per address.", "priya.shah@acme.in", "A valid email address"),
    ("first_name", True, "First name, used in the greeting.", "Priya", "Text"),
    ("last_name", False, "Last name.", "Shah", "Text"),
    ("title", False, "Job title.", "Head of Data Engineering", "Text"),
    ("company_name", False, "Company name.", "Acme Analytics", "Text"),
    ("company_domain", False, "Company website. If empty, the domain of the email is used.", "acme.in", "Domain or website address"),
    ("linkedin_url", False, "LinkedIn profile of the person.", "https://www.linkedin.com/in/priya-shah", "Address containing linkedin.com"),
    ("city", False, "City of the person.", "Ahmedabad", "Text"),
    ("country", False, "Country of the person.", "India", "Text"),
    ("timezone", False, "Time zone so emails go out in the person's business hours. Empty = your default.", "Asia/Kolkata", "Name like Asia/Kolkata or America/New_York"),
    ("industry", False, "Company industry.", "Information technology", "Text"),
    ("employees", False, "Company size (number of employees).", "120", "Whole number"),
    ("phone", False, "Phone number (only stored, never used for sending).", "+91 98250 00000", "Text"),
    ("icp_score", False, "How good a fit the lead is. Empty = Claude scores it.", "8", "Whole number 1 to 10"),
    ("email_subject", False, "Subject line of the sequence. Empty = Claude writes it.", "Quick question about your Databricks team", "Text"),
    ("email_1", False, "Body of email 1. Empty = Claude writes it.", "Hi Priya, ...", "Text, at least 20 characters"),
    ("email_2", False, "Body of email 2 (follow-up). Empty = Claude writes it.", "Hi Priya, following up ...", "Text, at least 20 characters"),
    ("email_3", False, "Body of email 3 (last follow-up). Empty = Claude writes it.", "Hi Priya, closing the loop ...", "Text, at least 20 characters"),
    ("linkedin_note", False, "Short LinkedIn connection note. Empty = Claude writes it.", "Hi Priya, would love to connect.", "Text"),
    ("own_signature", False, "yes if your email text already ends with your own signature; no = the app adds the signature.", "no", "yes or no (empty = no)"),
]
KEYS = [c[0] for c in COLUMNS]
REQUIRED = [c[0] for c in COLUMNS if c[1]]
COPY_KEYS = ("email_subject", "email_1", "email_2", "email_3")

_ALIASES = {
    "email": ["email", "e_mail", "email_address", "work_email", "mail"],
    "first_name": ["first_name", "firstname", "first", "given_name"],
    "last_name": ["last_name", "lastname", "last", "surname", "family_name"],
    "full_name": ["name", "full_name", "contact_name", "contact"],
    "title": ["title", "job_title", "designation", "role", "position"],
    "company_name": ["company", "company_name", "organization", "organisation", "account"],
    "company_domain": ["company_domain", "domain", "website", "company_website", "url"],
    "linkedin_url": ["linkedin_url", "linkedin", "linkedin_profile", "linkedin_link"],
    "city": ["city", "location"],
    "country": ["country"],
    "timezone": ["timezone", "time_zone", "tz"],
    "industry": ["industry", "sector"],
    "employees": ["employees", "employee_count", "company_size", "size", "no_of_employees"],
    "phone": ["phone", "mobile", "phone_number", "mobile_number", "contact_number"],
    "icp_score": ["icp_score", "score", "fit", "fit_score"],
    "email_subject": ["email_subject", "subject", "subject_line"],
    "email_1": ["email_1", "email1", "email_step_1", "first_email", "email_one"],
    "email_2": ["email_2", "email2", "email_step_2", "second_email", "email_two"],
    "email_3": ["email_3", "email3", "email_step_3", "third_email", "email_three"],
    "linkedin_note": ["linkedin_note", "linkedin_message", "connection_note"],
    "own_signature": ["own_signature", "has_signature", "signature_included"],
}
_ALIAS_TO_KEY = {a: k for k, al in _ALIASES.items() for a in al}
EXPORT_EXTRA = ["status", "created_at"]

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")
_PLACEHOLDER_RE = re.compile(r"\{\{|\}\}|\[\s*(first|last)?\s*name\s*\]|\[\s*company\s*\]|<\s*(first|name|company)[^>]*>|\bTODO\b|lorem ipsum", re.I)


class ImportFileError(Exception):
    """The whole file cannot be read (wrong type, too big, no header, ...)."""


def _norm_header(h: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(h or "").lower().replace("*", "")).strip("_")


def _cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, datetime):
        return v.isoformat(sep=" ", timespec="minutes")
    return str(v).strip()


def safe_cell(v: Any) -> Any:
    """Stop spreadsheet formula injection in files we hand out (a cell starting with = or @ would run as a formula)."""
    if isinstance(v, str) and v:
        if v[0] in "=@\t\r" or (v[0] in "+-" and not re.fullmatch(r"[+-]?[\d\s().-]+", v)):
            return "'" + v
    return v


# ------------------------------------------------------------------ template
def build_template_xlsx() -> bytes:
    from openpyxl import Workbook
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    wb = Workbook()
    ws = wb.active
    ws.title = "Leads"
    req_fill, opt_fill = PatternFill("solid", fgColor="C0392B"), PatternFill("solid", fgColor="3B2FC9")
    for i, (key, required, meaning, example, allowed) in enumerate(COLUMNS, 1):
        c = ws.cell(1, i, key)
        c.font, c.fill = Font(bold=True, color="FFFFFF"), req_fill if required else opt_fill
        c.alignment = Alignment(vertical="center")
        c.comment = Comment(f"{'REQUIRED. ' if required else 'Optional. '}{meaning}\nAllowed: {allowed}\nExample: {example}", "Outbound")
        ws.column_dimensions[get_column_letter(i)].width = 38 if key.startswith("email_") else max(14, len(key) + 4)
    ws.row_dimensions[1].height = 24
    ws.freeze_panes = "A2"
    dv_sig = DataValidation(type="list", formula1='"yes,no"', allow_blank=True)
    dv_score = DataValidation(type="whole", operator="between", formula1="1", formula2="10", allow_blank=True)
    ws.add_data_validation(dv_sig)
    ws.add_data_validation(dv_score)
    dv_sig.add(f"{get_column_letter(KEYS.index('own_signature') + 1)}2:{get_column_letter(KEYS.index('own_signature') + 1)}2000")
    dv_score.add(f"{get_column_letter(KEYS.index('icp_score') + 1)}2:{get_column_letter(KEYS.index('icp_score') + 1)}2000")

    ex = wb.create_sheet("Example")
    ex.append(KEYS)
    samples = [
        dict(email="priya.shah@acme-analytics.in", first_name="Priya", last_name="Shah", title="Head of Data Engineering",
             company_name="Acme Analytics", company_domain="acme-analytics.in", city="Ahmedabad", country="India",
             timezone="Asia/Kolkata", industry="Information technology", employees="120", icp_score="8"),
        dict(email="john.miller@northwind.com", first_name="John", last_name="Miller", title="CTO", company_name="Northwind",
             company_domain="northwind.com", country="United States", timezone="America/New_York", employees="300"),
        dict(email="meera@lakehouse.io", first_name="Meera", title="Founder", company_name="Lakehouse", company_domain="lakehouse.io",
             icp_score="9", email_subject="Quick question about your data team",
             email_1="Hi Meera,\n\nI saw Lakehouse is growing its data team. We help Databricks teams add engineers fast.\n\nOpen to a 15 minute call?\n\nBest,\nRam",
             email_2="Hi Meera,\n\nFollowing up on my note. Happy to share how we staffed a similar team in two weeks.\n\nBest,\nRam",
             email_3="Hi Meera,\n\nClosing the loop so I do not clutter your inbox. Reply any time if this becomes useful.\n\nBest,\nRam",
             own_signature="yes"),
    ]
    for s in samples:
        ex.append([s.get(k, "") for k in KEYS])
    for i, k in enumerate(KEYS, 1):
        ex.cell(1, i).font = Font(bold=True)
        ex.column_dimensions[get_column_letter(i)].width = 38 if k.startswith("email_") else max(14, len(k) + 4)

    ins = wb.create_sheet("Instructions")
    ins.append(["How to use this file"])
    ins["A1"].font = Font(bold=True, size=14)
    for line in [
        "1. Fill your leads on the sheet 'Leads', one lead per row, starting at row 2. Do not rename or remove the header row.",
        "2. Red headers are required (email, first_name). Blue headers are optional. Hover a header to see its help.",
        "3. icp_score, email_subject, email_1, email_2, email_3 and linkedin_note are optional. Leave any of them empty and Claude fills them in after you confirm the import (uses Claude credits).",
        "   Whatever you write yourself is kept as it is. A row with everything filled needs no Claude and costs nothing.",
        "4. Save the file as .xlsx (or export the 'Leads' sheet as .csv) and upload it on Leads > Import leads.",
        "5. The app first checks every row and shows exactly which rows fail and why. Nothing is saved until you confirm.",
        "6. The sheet 'Example' shows three filled rows. Do not leave the example rows in your 'Leads' sheet.",
        "",
    ]:
        ins.append([line])
    ins.append(["Column", "Required", "Meaning", "Example", "Allowed values"])
    for c in ins[ins.max_row]:
        c.font = Font(bold=True)
    for key, required, meaning, example, allowed in COLUMNS:
        ins.append([key, "yes" if required else "no", meaning, example, allowed])
    for col, w in zip("ABCDE", (18, 10, 78, 40, 44)):
        ins.column_dimensions[col].width = w
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def build_template_csv() -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(KEYS)
    return ("﻿" + buf.getvalue()).encode("utf-8")


# ------------------------------------------------------------------ parsing
def _rows_from_xlsx(data: bytes) -> list[list[str]]:
    from openpyxl import load_workbook
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as e:
        raise ImportFileError(f"This does not look like a valid .xlsx file ({e.__class__.__name__}). "
                              "Download the template again and save your work as .xlsx.") from e
    names = wb.sheetnames
    skip = {"instructions", "example"}
    ws = wb["Leads"] if "Leads" in names else next((wb[n] for n in names if n.lower() not in skip), wb[names[0]])
    out: list[list[str]] = []
    for row in ws.iter_rows(values_only=True):
        out.append([_cell(v) for v in row])
        if len(out) > MAX_ROWS + 50:
            break
    return out


def _rows_from_csv(data: bytes) -> list[list[str]]:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ImportFileError("Cannot read the text encoding of this CSV. Save it as 'CSV UTF-8'.")
    sample = text[:4096]
    try:
        delim = csv.Sniffer().sniff(sample.split("\n", 1)[0] or sample, delimiters=",;\t").delimiter
    except csv.Error:
        delim = ","
    return [[_cell(v) for v in row] for row in csv.reader(io.StringIO(text), delimiter=delim)]


def parse_upload(filename: str, data: bytes) -> tuple[list[tuple[int, dict[str, str]]], list[str]]:
    """Returns ([(sheet row number, {key: text})], ignored column names). Raises ImportFileError for an unreadable file."""
    if not data:
        raise ImportFileError("The file is empty.")
    if len(data) > MAX_BYTES:
        raise ImportFileError(f"The file is bigger than {MAX_BYTES // (1024 * 1024)} MB. Split it into smaller files.")
    name = (filename or "").lower()
    if name.endswith(".xlsx") or name.endswith(".xlsm"):
        raw = _rows_from_xlsx(data)
    elif name.endswith(".csv") or name.endswith(".txt"):
        raw = _rows_from_csv(data)
    elif name.endswith(".xls"):
        raise ImportFileError("Old .xls files are not supported. In Excel use Save As and choose .xlsx or CSV.")
    else:
        raise ImportFileError("Upload an .xlsx (Excel) or .csv file. Download the template to see the format.")
    hdr_i = next((i for i, r in enumerate(raw) if any(c for c in r)), None)
    if hdr_i is None:
        raise ImportFileError("The file has no data.")
    cols: dict[int, str] = {}
    ignored: list[str] = []
    for j, h in enumerate(raw[hdr_i]):
        if not h:
            continue
        key = _ALIAS_TO_KEY.get(_norm_header(h))
        if key and key not in cols.values():
            cols[j] = key
        else:
            ignored.append(h)
    have = set(cols.values())
    if "email" not in have or not ({"first_name", "full_name"} & have):
        raise ImportFileError("Required columns not found. The first row must contain the headers 'email' and 'first_name'. "
                              f"Headers found: {', '.join(h for h in raw[hdr_i] if h) or 'none'}. Use the template.")
    rows: list[tuple[int, dict[str, str]]] = []
    for i in range(hdr_i + 1, len(raw)):
        r = raw[i]
        rec = {k: (r[j] if j < len(r) else "") for j, k in cols.items()}
        if not any(rec.values()):
            continue
        rows.append((i + 1, rec))
    if not rows:
        raise ImportFileError("The file has headers but no lead rows.")
    if len(rows) > MAX_ROWS:
        raise ImportFileError(f"The file has {len(rows)} rows. The limit is {MAX_ROWS} per file; split it.")
    return rows, ignored


# ------------------------------------------------------------------ validation
def clean_domain(raw: str) -> str:
    d = re.sub(r"^https?://", "", (raw or "").strip().lower())
    return d.split("/")[0].split("?")[0].removeprefix("www.").strip()


def _valid_domain(d: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", d))


def normalise(rec: dict[str, str]) -> dict[str, str]:
    rec = {k: (v or "").strip() for k, v in rec.items()}
    if not rec.get("first_name") and rec.get("full_name"):
        parts = rec["full_name"].split(None, 1)
        rec["first_name"], rec["last_name"] = parts[0], (parts[1] if len(parts) > 1 and not rec.get("last_name") else rec.get("last_name", ""))
    rec.pop("full_name", None)
    rec["email"] = rec.get("email", "").lower()
    return {k: rec.get(k, "") for k in KEYS}


def validate_rows(eng: Engine, rows: list[tuple[int, dict[str, str]]]) -> list[dict[str, Any]]:
    """One result per row: {row, data, problems: [str]}. A row with no problems can be imported."""
    results: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    with eng.db.session() as s:
        existing = {e: (i, st) for i, e, st in s.execute(select(Lead.id, Lead.email, Lead.status))}
        for rownum, rec in rows:
            d = normalise(rec)
            p: list[str] = []
            email = d["email"]
            if not email:
                p.append("email is missing")
            elif not _EMAIL_RE.match(email):
                p.append(f"email '{email}' is not a valid email address")
            else:
                if email in seen:
                    p.append(f"duplicate email: same address already on row {seen[email]} of this file")
                else:
                    seen[email] = rownum
                if email in existing:
                    i, st = existing[email]
                    p.append(f"already in the app as lead #{i} (status {ui.STATUS.get(st, (st,))[0]}); not imported again")
                elif is_suppressed(s, email=email) and not is_allowed_test(eng, email):
                    p.append("this address or its domain is on the do-not-contact (suppression) list")
                if not eng.s.mock_mode and email.rsplit(".", 1)[-1] in _RESERVED_TLDS:
                    p.append("demo address (.example/.test/.invalid): it can never be delivered")
            if not d["first_name"]:
                p.append("first_name is missing")
            sc = d["icp_score"]
            if sc:
                if not re.fullmatch(r"\d{1,2}", sc) or not 1 <= int(sc) <= 10:
                    p.append(f"icp_score '{sc}' must be a whole number from 1 to 10")
            if d["employees"] and not re.fullmatch(r"\d{1,7}", d["employees"].replace(",", "")):
                p.append(f"employees '{d['employees']}' must be a whole number")
            if d["timezone"]:
                try:
                    ZoneInfo(d["timezone"])
                except (ZoneInfoNotFoundError, ValueError):
                    p.append(f"timezone '{d['timezone']}' is not valid; use a name like Asia/Kolkata or America/New_York")
            if d["linkedin_url"] and "linkedin.com" not in d["linkedin_url"].lower():
                p.append("linkedin_url must be a linkedin.com address")
            if d["company_domain"] and not _valid_domain(clean_domain(d["company_domain"])):
                p.append(f"company_domain '{d['company_domain']}' is not a valid domain (example: acme.com)")
            if d["own_signature"] and d["own_signature"].lower() not in ("yes", "no", "y", "n", "true", "false", "1", "0"):
                p.append("own_signature must be yes or no")
            filled = [k for k in COPY_KEYS if d[k]]
            for k in filled:
                if k != "email_subject" and len(d[k]) < 20:
                    p.append(f"{k} is too short (at least 20 characters)")
                if k == "email_subject" and len(d[k]) > 150:
                    p.append("email_subject is longer than 150 characters")
                if _PLACEHOLDER_RE.search(d[k]):
                    p.append(f"{k} still contains a placeholder such as {{{{name}}}} or [Name]; replace it with real text")
            results.append({"row": rownum, "data": d, "problems": p})
    return results


# ------------------------------------------------------------------ applying
def _truthy(v: str) -> bool:
    return (v or "").strip().lower() in ("yes", "y", "true", "1")


def has_copy(d: dict[str, str]) -> bool:
    return all(d.get(k) for k in COPY_KEYS)


def fully_filled(d: dict[str, str]) -> bool:
    """Every AI-fillable field is in the file: nothing is left for Claude."""
    return has_copy(d) and bool(d.get("icp_score")) and bool(d.get("linkedin_note"))


def low_given(d: dict[str, str], min_score: int) -> bool:
    """The file's own score is below the minimum fit score: no emails are written for this lead."""
    return bool(d.get("icp_score")) and int(d["icp_score"]) < min_score


def ai_parts(d: dict[str, str]) -> list[str]:
    """What Claude will fill in for this row."""
    out = []
    if not d.get("icp_score"):
        out.append("fit score")
    missing = [k for k in COPY_KEYS if not d.get(k)]
    if missing:
        out.append("emails" if len(missing) == len(COPY_KEYS) else "missing email text")
    if not d.get("linkedin_note"):
        out.append("LinkedIn note")
    return out


def _company_domain(d: dict[str, str]) -> str:
    dom = clean_domain(d["company_domain"])
    if dom:
        return dom
    mail_dom = d["email"].split("@", 1)[1]
    free = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com", "proton.me", "protonmail.com", "live.com",
            "rediffmail.com", "aol.com", "yahoo.in", "googlemail.com"}
    if mail_dom in free:
        slug = re.sub(r"[^a-z0-9]+", "-", (d["company_name"] or d["email"].split("@")[0]).lower()).strip("-") or "lead"
        return f"{slug}.imported"
    return mail_dom


def apply_import(eng: Engine, results: list[dict[str, Any]]) -> dict[str, Any]:
    """Create the leads for rows without problems. Re-checks duplicates (the data may have changed since the check)."""
    created: list[int] = []
    skipped: list[dict[str, Any]] = []
    low_audits: list[dict[str, Any]] = []
    for r in results:
        if r["problems"]:
            continue
        d = r["data"]
        try:
            with eng.db.session() as s:
                if s.scalar(select(Lead.id).where(Lead.email == d["email"])):
                    skipped.append({**r, "problems": ["already in the app (added since the check)"]})
                    continue
                dom = _company_domain(d)
                comp = s.scalar(select(Company).where(Company.domain == dom))
                if comp is None:
                    comp = Company(domain=dom, name=d["company_name"] or None, first_seen_at=utcnow(), data={})
                    s.add(comp)
                    s.flush()
                elif not comp.name and d["company_name"]:
                    comp.name = d["company_name"]
                info = dict(comp.data or {})
                info.update({k: v for k, v in {
                    "name": d["company_name"] or comp.name, "domain": dom, "industry": d["industry"], "country": d["country"],
                    "employees": int(d["employees"].replace(",", "")) if d["employees"] else None}.items() if v})
                comp.data = info
                person = {k: v for k, v in {"city": d["city"], "country": d["country"], "phone": d["phone"],
                                            "imported": True}.items() if v}
                lead = Lead(email=d["email"], first_name=d["first_name"], last_name=d["last_name"] or None,
                            title=d["title"] or None, linkedin_url=d["linkedin_url"] or None, timezone=d["timezone"] or None,
                            company_id=comp.id, person_data=person, signals={}, status=LeadStatus.NEW,
                            icp_score=int(d["icp_score"]) if d["icp_score"] else None)
                given = {k: d[k] for k in COPY_KEYS + ("linkedin_note",) if d[k]}
                if given:
                    lead.person_data = {**person, "import_given": {**given, "own_signature": _truthy(d["own_signature"])}}
                if low_given(d, eng.s.icp_min_score):
                    lead.status = LeadStatus.DISCARDED_LOW_ICP
                    lead.icp_reasoning = (f"Fit score {d['icp_score']} from your file is below the minimum {eng.s.icp_min_score}: "
                                          f"no emails or LinkedIn note were written.")
                    low_audits.append({"email": d["email"], "score": int(d["icp_score"]), "source": "import"})
                elif fully_filled(d):
                    lead.status = LeadStatus.READY
                    lead.angle = "imported"
                    lead.linkedin_note = d["linkedin_note"]
                    lead.copy = {"angle": "imported", "facts_used": [], "subject_line": d["email_subject"], "icebreaker": "",
                                 "email_step_1": d["email_1"], "email_step_2": d["email_2"], "email_step_3": d["email_3"],
                                 "linkedin_note": d["linkedin_note"], "own_signature": _truthy(d["own_signature"])}
                    lead.icp_reasoning = "Imported from a file with the score and email text written by you."
                s.add(lead)
                s.flush()
                created.append(lead.id)
        except Exception as e:  # one bad row must not stop the others
            log.exception("import row %s failed", r["row"])
            skipped.append({**r, "problems": [f"could not be saved: {e.__class__.__name__}"]})
    for a in low_audits:  # written after the lead sessions are closed (SQLite allows one writer at a time)
        eng.db.audit("discarded_low_icp", None, **a)
    return {"created": created, "skipped": skipped}


def complete_lead(eng: Engine, lead_id: int) -> str:
    """Fill what the file left empty (fit score, email text, LinkedIn note) with Claude and keep what the person wrote.
    Flow: score first (the file's score, else Claude's). Only a lead that meets the minimum fit score gets emails and a
    LinkedIn note; below it the lead is marked Low fit and nothing is written. Returns ready|copy_failed|discarded."""
    from .brain.schemas import ANGLES  # noqa: F401  (schema check only)
    from .copy_check import check_copy
    from .loops.sourcing import build_context
    with eng.db.session() as s:
        lead = s.get(Lead, lead_id)
        if lead.linkedin_url and not lead.signals:
            lead.signals = eng.linkedin.fetch(lead.linkedin_url) or {}
        given = dict((lead.person_data or {}).get("import_given") or {})
        had_score = lead.icp_score is not None
        context = build_context(lead, lead.company)
    need_copy = not all(given.get(k) for k in COPY_KEYS) or not given.get("linkedin_note")
    # A score from the file is used as it is: our ICP scoring is skipped (no Claude call). Without one, Claude scores it.
    score = None if had_score else eng.brain.score(context)
    hook = score.best_hook if score else None
    final_score = score.icp_score if score else None
    if final_score is None:
        with eng.db.session() as s:
            final_score = s.get(Lead, lead_id).icp_score
    if final_score < eng.s.icp_min_score or (score is not None and score.disqualifier):
        with eng.db.session() as s:
            lead = s.get(Lead, lead_id)
            if score is not None:
                lead.icp_score, lead.icp_reasoning = score.icp_score, score.reasoning
            else:
                lead.icp_reasoning = f"Fit score {final_score} from your file is below the minimum {eng.s.icp_min_score}."
            lead.status = LeadStatus.DISCARDED_LOW_ICP
        eng.db.audit("discarded_low_icp", lead_id, score=final_score, why=(score.disqualifier or score.reasoning) if score else "score from file")
        return "discarded"
    copy, errs = None, []
    if need_copy:
        learnings = eng.db.kv_get("copy_learnings", []) or []
        copy = eng.brain.write_copy(context, hook, learnings)
        copy, errs = check_copy(copy, context, eng.s.copy_rules, eng.s.offer)
        if errs:
            copy = eng.brain.write_copy(context, hook, learnings, feedback=errs)
            copy, errs = check_copy(copy, context, eng.s.copy_rules, eng.s.offer)
    with eng.db.session() as s:
        lead = s.get(Lead, lead_id)
        if score is not None:
            lead.icp_score, lead.icp_reasoning = score.icp_score, score.reasoning
        else:
            lead.icp_reasoning = "Fit score taken from your file (not scored again)."
        if copy is not None:
            all_emails = all(given.get(k) for k in ("email_1", "email_2", "email_3"))
            c = copy.model_dump()
            c["subject_line"] = given.get("email_subject") or c["subject_line"]
            c["email_step_1"] = given.get("email_1") or c["email_step_1"]
            c["email_step_2"] = given.get("email_2") or c["email_step_2"]
            c["email_step_3"] = given.get("email_3") or c["email_step_3"]
            c["linkedin_note"] = given.get("linkedin_note") or c["linkedin_note"]
            c["own_signature"] = bool(all_emails and given.get("own_signature"))
            lead.copy = c
            lead.angle = c["angle"]
            lead.linkedin_note = c["linkedin_note"]
            if errs:
                lead.status = LeadStatus.COPY_FAILED
                lead.copy = {**c, "qa_errors": errs}
                eng.db.audit("copy_failed", lead_id, errors=errs)
                return "copy_failed"
        lead.status = LeadStatus.READY
    return "ready"


_STATE_OF_STATUS = {LeadStatus.NEW: "waiting", LeadStatus.READY: "ready", LeadStatus.DISCARDED_LOW_ICP: "low",
                    LeadStatus.COPY_FAILED: "copy_failed"}
_FINISHED = ("ready", "low", "copy_failed", "error")


def progress_init(eng: Engine, token: str, lead_ids: list[int]) -> dict[str, Any]:
    """Start the live progress record shown on the Import finished page (one item per imported lead)."""
    items = []
    with eng.db.session() as s:
        for lid in lead_ids:
            l = s.get(Lead, lid)
            items.append({"id": lid, "name": l.full_name or l.email, "email": l.email,
                          "state": _STATE_OF_STATUS.get(l.status, "ready"), "score": l.icp_score})
    prog = {"token": token, "items": items}
    eng.db.kv_set("import_progress", prog)
    return prog


def progress_view(prog: dict[str, Any]) -> dict[str, Any]:
    items = prog.get("items", [])
    done = sum(1 for i in items if i["state"] in _FINISHED)
    total = len(items)
    return {"token": prog.get("token"), "total": total, "done": done, "percent": int(round(100 * done / total)) if total else 100,
            "finished": done == total, "items": items}


def _set_state(eng: Engine, token: str | None, lid: int, state: str) -> None:
    if not token:
        return
    prog = eng.db.kv_get("import_progress") or {}
    if prog.get("token") != token:
        return
    for i in prog.get("items", []):
        if i["id"] == lid:
            i["state"] = state
            if state in _FINISHED:
                with eng.db.session() as s:
                    i["score"] = s.get(Lead, lid).icp_score
    eng.db.kv_set("import_progress", prog)


def run_ai_for(eng: Engine, lead_ids: list[int], token: str | None = None) -> dict[str, int]:
    """Claude completes every imported lead that has gaps (score, emails, LinkedIn note); one failure never stops the rest.
    With a token, each lead's state is written to the live progress record."""
    stats = {"ready": 0, "discarded": 0, "copy_failed": 0, "errors": 0}
    for lid in lead_ids:
        _set_state(eng, token, lid, "working")
        try:
            out = complete_lead(eng, lid)
            stats[out] += 1
            _set_state(eng, token, lid, {"ready": "ready", "discarded": "low", "copy_failed": "copy_failed"}[out])
        except Exception as e:
            stats["errors"] += 1
            log.exception("import AI processing of lead %s failed", lid)
            eng.db.audit("process_error", lid, error=str(e))
            _set_state(eng, token, lid, "error")
    eng.db.audit("import_finished", None, **stats)
    return stats


# ------------------------------------------------------------------ delete
def delete_leads(eng: Engine, ids: list[int]) -> dict[str, Any]:
    """Permanently delete leads with their messages, replies, scheduled emails and history. Companies are kept.
    One audit line records who was removed (email addresses, status, how many emails had gone out)."""
    from .db import AuditLog, Message, Reply, ScheduledAction
    removed: list[dict[str, Any]] = []
    with eng.db.session() as s:
        for lid in dict.fromkeys(int(i) for i in ids):
            lead = s.get(Lead, lid)
            if lead is None:
                continue
            sent = s.query(Message).filter(Message.lead_id == lid, Message.direction == "out").count()
            removed.append({"email": lead.email, "status": lead.status, "emails_sent": sent})
            for model in (Message, Reply, ScheduledAction):
                for row in s.scalars(select(model).where(model.lead_id == lid)).all():
                    s.delete(row)
            for row in s.scalars(select(AuditLog).where(AuditLog.lead_id == lid)).all():
                s.delete(row)
            s.delete(lead)
    if removed:
        eng.db.audit("leads_deleted", None, count=len(removed), leads=removed[:50])
    return {"deleted": len(removed), "removed": removed}


# ------------------------------------------------------------------ reports and files
def new_token() -> str:
    return secrets.token_urlsafe(9)


def failed_csv(results: list[dict[str, Any]]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["row_in_your_file", "problem"] + KEYS)
    for r in results:
        if r["problems"]:
            w.writerow([r["row"], " | ".join(r["problems"])] + [safe_cell(r["data"].get(k, "")) for k in KEYS])
    return ("﻿" + buf.getvalue()).encode("utf-8")


def _export_rows(eng: Engine, status: str | None, q: str | None) -> list[list[Any]]:
    from sqlalchemy import or_
    out = []
    with eng.db.session() as s:
        stmt = select(Lead).outerjoin(Company, Lead.company_id == Company.id)
        if status:
            stmt = stmt.where(Lead.status == status)
        if q:
            like = f"%{q.strip()}%"
            stmt = stmt.where(or_(Lead.email.ilike(like), Lead.first_name.ilike(like), Lead.last_name.ilike(like),
                                  Lead.title.ilike(like), Company.name.ilike(like), Company.domain.ilike(like)))
        for l in s.scalars(stmt.order_by(Lead.id)):
            c, cp, pd = l.company, l.copy or {}, l.person_data or {}
            cd = (c.data if c else {}) or {}
            out.append([l.email, l.first_name, l.last_name, l.title, c.name if c else "",
                        (c.domain if c and not c.domain.endswith(".imported") else ""), l.linkedin_url,
                        pd.get("city"), pd.get("country") or cd.get("country"), l.timezone, cd.get("industry"),
                        cd.get("employees"), pd.get("phone"), l.icp_score, cp.get("subject_line"), cp.get("email_step_1"),
                        cp.get("email_step_2"), cp.get("email_step_3"), l.linkedin_note,
                        "yes" if cp.get("own_signature") else ("no" if cp else ""),
                        l.status, l.created_at.strftime("%Y-%m-%d %H:%M") if l.created_at else ""])
    return out


def export_leads(eng: Engine, fmt: str, status: str | None = None, q: str | None = None) -> tuple[bytes, str, str]:
    rows = [[safe_cell(v) for v in r] for r in _export_rows(eng, status, q)]
    head = KEYS + EXPORT_EXTRA
    stamp = utcnow().strftime("%Y%m%d-%H%M")
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(head)
        w.writerows(rows)
        return ("﻿" + buf.getvalue()).encode("utf-8"), "text/csv; charset=utf-8", f"leads-{stamp}.csv"
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    ws = wb.active
    ws.title = "Leads"
    ws.append(head)
    for r in rows:
        ws.append(r)
    for i, h in enumerate(head, 1):
        c = ws.cell(1, i)
        c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="3B2FC9")
        ws.column_dimensions[get_column_letter(i)].width = 38 if h.startswith("email_") else max(14, len(h) + 4)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    out = io.BytesIO()
    wb.save(out)
    return (out.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", f"leads-{stamp}.xlsx")


# ------------------------------------------------------------------ pages
def _guide_table() -> str:
    rows = [[f"<code>{E(k)}</code>{' <b class=red>required</b>' if req else ''}", E(meaning), E(ex), E(allowed)]
            for k, req, meaning, ex, allowed in COLUMNS]
    return ui.table(["Column", "Meaning", "Example", "Allowed"], rows)


def import_page(tok: str, last: dict[str, Any] | None = None) -> str:
    note = ""
    if last:
        note = (f'<div class="banner t-green">{ui.icon("check-circle")}<div><b>Last import:</b> {last.get("created", 0)} lead(s) '
                f'added, {last.get("failed", 0)} row(s) failed.</div></div>')
    steps = ('<ol class="steps"><li><b>Download the template</b> (Excel or CSV) and fill one lead per row.</li>'
             '<li><b>Upload it here.</b> The app checks every row. Nothing is saved yet.</li>'
             '<li><b>Read the report</b>: how many rows are fine, and for each failed row the exact reason.</li>'
             '<li><b>Confirm</b> to add the good rows. Download the failed rows, fix them, upload again.</li></ol>')
    dl = ('<div class="actions"><a class="btn btn-primary" href="/leads/import/template.xlsx">'
          f'{ui.icon("download", 16)} Excel template (.xlsx)</a>'
          '<a class="btn btn-ghost" href="/leads/import/template.csv">CSV template</a></div>')
    up = (f'<form method=post action="/leads/import/check" enctype="multipart/form-data" class="import-form">{ui.csrf_input(tok)}'
          '<label class="compose-lbl">Choose your filled file (.xlsx or .csv, up to 5 MB and 2000 rows)</label>'
          '<input type=file name=file accept=".xlsx,.xlsm,.csv,.txt" required class="msg-subject">'
          f'<div class="actions"><button class="btn btn-primary">{ui.icon("upload", 16)} Check file</button></div></form>')
    return (f'<div class="imp">{note}<div class="card"><h3>Import leads</h3>{steps}{dl}</div>'
            f'<div class="card"><h3>Upload</h3>{up}</div>'
            f'<div class="card"><h3>What each column means</h3>{_guide_table()}</div></div>')


def report_page(tok: str, token: str, filename: str, results: list[dict[str, Any]], ignored: list[str], min_score: int = 7) -> str:
    ok = [r for r in results if not r["problems"]]
    bad = [r for r in results if r["problems"]]
    low = sum(1 for r in ok if low_given(r["data"], min_score))
    need_ai = sum(1 for r in ok if not fully_filled(r["data"]) and not low_given(r["data"], min_score))
    full = len(ok) - need_ai - low
    todo = [r for r in ok if not fully_filled(r["data"]) and not low_given(r["data"], min_score)]
    n_score = sum(1 for r in todo if not r["data"]["icp_score"])
    n_mail = sum(1 for r in todo if not has_copy(r["data"]))
    n_note = sum(1 for r in todo if not r["data"]["linkedin_note"])
    kpis = (f'<div class="kpis"><div class="kpi"><b>{len(results)}</b><span>rows read</span></div>'
            f'<div class="kpi"><b style="color:var(--green)">{len(ok)}</b><span>ready to import</span></div>'
            f'<div class="kpi"><b style="color:var(--red)">{len(bad)}</b><span>will fail</span></div></div>')
    notes = ""
    if ignored:
        notes += (f'<div class="banner t-blue">{ui.icon("search")}<div><b>Ignored columns:</b> {E(", ".join(ignored))} '
                  f'(not part of the template, so they were skipped).</div></div>')
    # why-fails summary
    why: dict[str, int] = {}
    for r in bad:
        for p in r["problems"]:
            key = re.sub(r"'[^']*'", "'…'", p).split(":")[0].split(" (")[0]
            why[key] = why.get(key, 0) + 1
    why_html = ""
    if why:
        why_html = ('<div class="card"><h3>Why rows fail</h3>' + ui.table(
            ["Reason", "Rows"], [[E(k), f"<b>{v}</b>"] for k, v in sorted(why.items(), key=lambda kv: -kv[1])]) + "</div>")
    fail_html = ""
    if bad:
        fail_rows = [[f"<b>{r['row']}</b>", E(r["data"]["email"] or "-"), E(" ".join(x for x in (r["data"]["first_name"], r["data"]["last_name"]) if x) or "-"),
                      "<ul class=\"why\">" + "".join(f"<li>{E(p)}</li>" for p in r["problems"]) + "</ul>"] for r in bad]
        fail_html = (f'<div class="card"><h3>Failed rows ({len(bad)})</h3>'
                     f'<p class="muted small">Row numbers are the row numbers in your own file.</p>'
                     + ui.table(["Row", "Email", "Name", "What is wrong"], fail_rows) +
                     f'<div class="actions"><a class="btn btn-ghost" href="/leads/import/failed/{E(token)}.csv">'
                     f'{ui.icon("download", 16)} Download the failed rows (CSV with a problem column)</a></div></div>')
    ok_html = ""
    if ok:
        ok_rows = [[str(r["row"]), E(r["data"]["email"]), E(" ".join(x for x in (r["data"]["first_name"], r["data"]["last_name"]) if x)),
                    E(r["data"]["company_name"] or "-"), ("all from your file" if fully_filled(r["data"]) else "Claude fills: " + ", ".join(ai_parts(r["data"])))]
                   for r in ok[:100]]
        more = f'<p class="muted small">Showing the first 100 of {len(ok)}.</p>' if len(ok) > 100 else ""
        ok_html = (f'<div class="card"><h3>Rows that will be imported ({len(ok)})</h3>'
                   + ui.table(["Row", "Email", "Name", "Company", "Score and emails"], ok_rows) + more + "</div>")
    if ok:
        ai = ""
        if need_ai:
            ai = (f'<div class="banner t-blue">{ui.icon("search")}<div><b>Claude will fill the gaps automatically for {need_ai} lead(s)</b>: '
                  f'fit score for {n_score}, emails for {n_mail}, LinkedIn note for {n_note}. Anything you wrote in the file is kept. '
                  f'Claude first checks the fit score: emails and the LinkedIn note are written only when it is at least {min_score}; '
                  f'a lower score is marked Low fit and nothing is written. '
                  f'This uses Claude credits (about 2 calls per lead) and runs in the background after you confirm.</div></div>')
        low_note = (f'<div class="banner t-red">{ui.icon("alert")}<div><b>{low} lead(s) have a score below {min_score}.</b> They are imported as '
                    f'Low fit and no emails or LinkedIn note are written for them.</div></div>' if low else "")
        confirm = (f'<div class="card"><h3>Confirm</h3><form method=post action="/leads/import/confirm">{ui.csrf_input(tok)}'
                   f'<input type=hidden name=token value="{E(token)}">{ai}'
                   f'{low_note}<p class="muted small">{full} lead(s) are complete in your file and become <b>Ready to review</b> straight away with no AI cost. '
                   f'Nothing is emailed: you press Start emailing on each lead.</p>'
                   f'<div class="actions"><button class="btn btn-primary" data-confirm="Import {len(ok)} lead(s) now?">'
                   f'{ui.icon("check-circle", 16)} Import {len(ok)} lead(s)</button>'
                   f'<a class="btn btn-ghost" href="/leads/import">Cancel</a></div></form></div>')
    else:
        confirm = (f'<div class="banner t-red">{ui.icon("alert")}<div><b>Nothing can be imported from this file.</b> '
                   f'Fix the rows below and upload again.</div></div><div class="actions"><a class="btn btn-primary" href="/leads/import">Upload another file</a></div>')
    return (f'<div class="imp"><p class="sec-sub">File: <b>{E(filename)}</b></p>{kpis}{notes}{confirm}{why_html}{fail_html}{ok_html}</div>')


_STATE_LABEL = {"waiting": "Waiting for Claude", "working": "Claude is working…", "ready": "Ready to review",
                "low": "Low fit: no emails written", "copy_failed": "Copy check failed", "error": "Error: not finished"}


def _progress_card(prog: dict[str, Any]) -> str:
    v = progress_view(prog)
    rows = "".join(
        f'<li class="pl st-{E(i["state"])}"><span class="pdot"></span><a href="/leads/{i["id"]}"><b>{E(i["name"])}</b>'
        f'<small>{E(i["email"])}</small></a><span class="pst">{E(_STATE_LABEL.get(i["state"], i["state"]))}</span></li>'
        for i in v["items"])
    labels = E(__import__("json").dumps(_STATE_LABEL))
    return (f'<div class="card imp-prog" id="prog" data-token="{E(v["token"])}" data-labels="{labels}">'
            f'<div class="prog-head"><h3>Progress</h3><b id="prog-pct">{v["percent"]}%</b></div>'
            f'<div class="pbar"><i id="prog-fill" style="width:{v["percent"]}%"></i></div>'
            f'<p class="muted small" id="prog-sum">{v["done"]} of {v["total"]} leads finished'
            f'{"" if not v["finished"] else ". All done."}</p>'
            f'<ul class="plist" id="prog-list">{rows}</ul></div>'
            '<script>(function(){var c=document.getElementById("prog");if(!c)return;var L=JSON.parse(c.dataset.labels),T=c.dataset.token,'
            'F=["ready","low","copy_failed","error"],stop=false;'
            'function draw(d){document.getElementById("prog-pct").textContent=d.percent+"%";document.getElementById("prog-fill").style.width=d.percent+"%";'
            'document.getElementById("prog-sum").textContent=d.done+" of "+d.total+" leads finished"+(d.finished?". All done.":"");'
            'var ul=document.getElementById("prog-list");ul.textContent="";d.items.forEach(function(i){var li=document.createElement("li");'
            'li.className="pl st-"+i.state;var dot=document.createElement("span");dot.className="pdot";var a=document.createElement("a");a.href="/leads/"+i.id;'
            'var b=document.createElement("b");b.textContent=i.name;var s=document.createElement("small");s.textContent=i.email;a.appendChild(b);a.appendChild(s);'
            'var st=document.createElement("span");st.className="pst";st.textContent=(L[i.state]||i.state)+(F.indexOf(i.state)>-1&&i.score!=null&&i.state!="error"?" · "+i.score+"/10":"");'
            'li.appendChild(dot);li.appendChild(a);li.appendChild(st);ul.appendChild(li)});if(d.finished)stop=true}'
            'function poll(){if(stop)return;fetch("/leads/import/progress.json?token="+encodeURIComponent(T),{credentials:"same-origin"})'
            '.then(function(r){return r.ok?r.json():null}).then(function(d){if(d)draw(d)}).catch(function(){})}'
            'poll();setInterval(poll,1500)})();</script>')


def done_page(created: int, failed_rows: list[dict[str, Any]], ai_started: bool, need_ai: int, token: str,
              prog: dict[str, Any] | None = None) -> str:
    fail = ""
    if failed_rows:
        fail = (f'<div class="banner t-red">{ui.icon("alert")}<div><b>{len(failed_rows)} row(s) were not imported.</b> '
                f'<a href="/leads/import/failed/{E(token)}.csv">Download them with the reason</a>.</div></div>')
    ai = _progress_card(prog) if prog and prog.get("items") else ""
    if need_ai and not ai_started:
        ai += f'<div class="banner t-red">{ui.icon("alert")}<div>{need_ai} lead(s) still wait for Claude (status New).</div></div>'
    return (f'<div class="imp"><div class="card"><div class="done-all"><span class="todo-ic t-green">{ui.icon("check-circle", 20)}</span>'
            f'<span class="todo-txt"><b>{created} lead(s) imported</b><small>They are in your Leads list.</small></span></div>'
            f'<div class="actions"><a class="btn btn-primary" href="/leads">Open leads</a>'
            f'<a class="btn btn-ghost" href="/leads/import">Import another file</a></div></div>{ai}{fail}</div>')
