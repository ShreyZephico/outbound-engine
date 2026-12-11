from datetime import date, datetime
from random import Random
from zoneinfo import ZoneInfo

from outbound.brain.schemas import CopyResult
from outbound.copy_check import check_copy
from outbound.kb import KnowledgeBase
from outbound.timing import add_business_days, schedule_on_date, schedule_reply

NY = ZoneInfo("America/New_York")
CTX = {"person": {"first_name": "Dana", "title": "VP Growth"},
       "company": {"name": "Orbitly", "funding_stage": "Series A", "industry": "B2B SaaS"},
       "linkedin": {"recent_posts": [{"text": "We are hiring three SDRs in Austin", "date": "2026-11-20"}]}}


def good_copy(**kw):
    base = dict(angle="linkedin_post", facts_used=["hiring three SDRs in Austin"], subject_line="Three SDRs",
                icebreaker="Saw you're hiring three SDRs in Austin.",
                email_step_1="Hi Dana,\n\nSaw you're hiring three SDRs in Austin. New reps usually burn their first month "
                             "figuring out who to call.\n\nWe give each rep a ranked daily account list from your CRM. "
                             "One 40-person team doubled meetings per rep in a quarter.\n\nWorth a 15-minute look?",
                email_step_2="Hi Dana,\n\nOne more thought: setup is about two days. Open to a look?",
                email_step_3="Hi Dana,\n\nI'll close the loop here. Happy to help later.",
                linkedin_note="Hi Dana, saw Orbitly is hiring SDRs in Austin. Would be glad to connect.")
    base.update(kw)
    return CopyResult(**base)


def test_good_copy_passes_and_subject_lowercased():
    c, errs = check_copy(good_copy(), CTX, {})
    assert errs == [] and c.subject_line == "three sdrs"


def test_copy_violations_detected():
    c, errs = check_copy(good_copy(
        subject_line="hey dana quick question about pipeline",
        email_step_1="Hi [Name],\n\nI hope this email finds you well. Check https://x.com " + "word " * 120,
        facts_used=["your Series C raise of $40M led by Sequoia"]), CTX, {})
    joined = " | ".join(errs)
    for needle in ["1-5 words", "first name", "words; max", "placeholder", "banned phrase", "links", "not found in CONTEXT",
                   "must open with 'Hi Dana,'"]:
        assert needle in joined, needle


def test_paraphrased_fact_is_grounded():
    _, errs = check_copy(good_copy(facts_used=["Congrats on the Series A round at Orbitly"]), CTX, {})
    assert errs == []


def test_reply_delay_inside_business_hours():
    now = datetime(2026, 12, 2, 15, 0)  # Wed 10:00 NY
    for seed in range(20):
        t = schedule_reply(now, NY, (15, 60), (9, 17), Random(seed))
        mins = (t - now).total_seconds() / 60
        assert 15 <= mins <= 60


def test_reply_after_hours_moves_to_next_business_morning():
    now = datetime(2026, 12, 4, 22, 30)  # Fri 17:30 NY -> must land Monday morning
    t = schedule_reply(now, NY, (15, 60), (9, 17), Random(3))
    local = t.replace(tzinfo=ZoneInfo("UTC")).astimezone(NY)
    assert local.weekday() == 0 and 9 <= local.hour < 10


def test_schedule_on_weekend_rolls_forward():
    t = schedule_on_date(date(2026, 12, 5), NY, (9, 17), Random(1))  # Saturday
    local = t.replace(tzinfo=ZoneInfo("UTC")).astimezone(NY)
    assert local.date() == date(2026, 12, 7) and 9 <= local.hour < 17


def test_business_days():
    assert add_business_days(date(2026, 12, 4), 1) == date(2026, 12, 7)  # Fri -> Mon


def test_kb_small_is_whole_and_large_uses_bm25(tmp_path):
    (tmp_path / "a.md").write_text("# Integrations\nWe integrate with HubSpot and Salesforce.\n\n# Pricing\nFrom $500/mo.")
    kb = KnowledgeBase(tmp_path)
    assert "HubSpot" in kb.context_for("anything") and "$500" in kb.context_for("anything")
    big = KnowledgeBase(tmp_path, whole_kb_max_chars=10)
    ctx = big.context_for("does it integrate with hubspot")
    assert ctx.startswith("[a.md]\n# Integrations")
