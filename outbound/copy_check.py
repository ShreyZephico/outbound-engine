"""Deterministic quality gate for AI-written copy. Anything that fails goes back to Claude once with the
error list; a second failure discards the lead instead of sending something embarrassing."""
from __future__ import annotations

import json
import re

from .brain.prompts import DEFAULT_BANNED
from .brain.schemas import CopyResult

_PLACEHOLDER = re.compile(r"\[[^\]]{1,40}\]|\{\{?[^}]{1,40}\}?\}|<[a-z _]{2,30}>", re.I)
_LINK = re.compile(r"https?://|www\.", re.I)
_WORD = re.compile(r"[A-Za-z0-9'’-]+")
_TOKEN = re.compile(r"[a-z0-9]{4,}")
_GENERIC_ANGLES = {"role_pain", "industry_pain"}
# words Claude naturally uses when paraphrasing a fact; they say nothing about whether the fact is real
_PARAPHRASE = set("""raised raising round recent recently post posts posted wrote writing about their your company team
launched launch launching hiring hires hired using uses used congrats congratulations stage founded based growing growth
announced just shared sharing building built mentioned funding linkedin profile headline article with from that this they
have been were will into over more role title works working currently leads leading head noticed seems looks like""".split())


def words(text: str) -> int:
    return len(_WORD.findall(text))


def _body_words(text: str) -> int:
    lines = text.strip().splitlines()
    if lines and lines[0].lower().startswith(("hi ", "hey ", "hello ")):
        lines = lines[1:]
    return words("\n".join(lines))


def _grounded(fact: str, context_tokens: set[str]) -> bool:
    """A fact is grounded if >=60% of its distinctive words (names, numbers, nouns) appear in the context.
    Invented specifics ('your Series C', 'your podcast with X', '50% growth') fail this."""
    toks = set(_TOKEN.findall(fact.lower())) - _PARAPHRASE
    if not toks:
        return True
    return len(toks & context_tokens) / len(toks) >= 0.6


def check_copy(copy: CopyResult, context: dict, rules: dict, offer: dict | None = None) -> tuple[CopyResult, list[str]]:
    """Returns (possibly auto-fixed copy, list of problems). Empty list == pass."""
    errs: list[str] = []
    max_words = int(rules.get("max_words_step_1", 90))
    banned = DEFAULT_BANNED + [b.lower() for b in rules.get("banned_phrases", [])]
    first = (context.get("person", {}).get("first_name") or "").strip()

    # auto-fixes
    copy.subject_line = copy.subject_line.strip().strip('"').lower()
    copy.linkedin_note = copy.linkedin_note.strip()

    n = words(copy.subject_line)
    if n < 1 or n > 5:
        errs.append(f"subject_line must be 1-5 words (got {n})")
    if first and first.lower() in copy.subject_line:
        errs.append("subject_line must not contain the first name")

    b1 = _body_words(copy.email_step_1)
    if b1 > max_words:
        errs.append(f"email_step_1 is {b1} words; max {max_words}")
    if b1 < 25:
        errs.append(f"email_step_1 is only {b1} words; write at least 25")
    if words(copy.email_step_2) > 80:
        errs.append("email_step_2 must be under 80 words")
    if words(copy.email_step_3) > 60:
        errs.append("email_step_3 must be under 60 words")
    if len(copy.linkedin_note) > 280:
        errs.append(f"linkedin_note is {len(copy.linkedin_note)} chars; max 280")
    if first and not copy.email_step_1.lower().lstrip().startswith(("hi " + first.lower(), "hey " + first.lower(),
                                                                       "hello " + first.lower())):
        errs.append(f"email_step_1 must open with 'Hi {first},'")

    for field in ("subject_line", "email_step_1", "email_step_2", "email_step_3", "linkedin_note"):
        val = getattr(copy, field)
        if _PLACEHOLDER.search(val):
            errs.append(f"{field} contains an unfilled placeholder: {_PLACEHOLDER.search(val).group(0)}")
        low = val.lower()
        for b in banned:
            if b in low:
                errs.append(f"{field} uses banned phrase '{b}'")
    if not rules.get("allow_links_step_1", False) and _LINK.search(copy.email_step_1):
        errs.append("email_step_1 must not contain links (deliverability)")

    # anti-hallucination: every cited fact must be traceable to the context we gave Claude
    ctx_tokens = set(_TOKEN.findall(json.dumps([context, offer or {}], default=str).lower()))
    if copy.angle not in _GENERIC_ANGLES and not copy.facts_used:
        errs.append("personalised angle chosen but facts_used is empty")
    for f in copy.facts_used:
        if not _grounded(f, ctx_tokens):
            errs.append(f"fact not found in CONTEXT (do not invent): '{f[:80]}'")
    return copy, errs
