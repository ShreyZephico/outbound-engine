"""Deterministic offline stand-in for Claude. Used by `outbound demo` and the test-suite so the whole
pipeline can run with zero API keys. Same interface as ClaudeBrain; obviously not as smart."""
from __future__ import annotations

import re
from datetime import date, timedelta

from .schemas import Classification, CopyResult, DraftResult, LearningsResult, ReengageResult, ScoreResult

_DATE = re.compile(r"(20\d\d-\d\d-\d\d)")


class FakeBrain:
    def __init__(self, settings=None):
        self.s = settings
        self.usage = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0}

    def _tick(self):
        self.usage["calls"] += 1

    def score(self, context: dict) -> ScoreResult:
        self._tick()
        c, p = context.get("company", {}), context.get("person", {})
        if "_demo_score" in c:
            score = int(c["_demo_score"])
        else:
            score = 5 + (2 if p.get("title") else 0) + (1 if context.get("linkedin") else 0)
        hook = None
        li = context.get("linkedin") or {}
        if li.get("recent_posts"):
            hook = li["recent_posts"][0]["text"][:120]
        elif c.get("funding_stage"):
            hook = f"{c['name']} raised a {c['funding_stage']} round"
        return ScoreResult(icp_score=score, reasoning=f"[fake] {c.get('industry')} / {p.get('title')}",
                           disqualifier=None if score >= 4 else "outside ICP", best_hook=hook)

    def write_copy(self, context: dict, best_hook, learnings, feedback=None) -> CopyResult:
        self._tick()
        c, p = context["company"], context["person"]
        offer = (self.s.offer if self.s else {}) or {}
        first = p.get("first_name") or "there"
        if best_hook and (context.get("linkedin") or {}).get("recent_posts"):
            post = context["linkedin"]["recent_posts"][0]["text"]
            angle, opener, fact = "linkedin_post", f"Your recent post on rebuilding outbound at {c['name']} caught my eye.", post
        elif c.get("funding_stage"):
            angle, opener = "funding", f"Congrats on the {c['funding_stage']} round at {c['name']}."
            fact = f"funding_stage: {c['funding_stage']}"
        else:
            angle, opener = "role_pain", f"Most {p.get('title') or 'leaders'}s at {c.get('industry') or 'B2B'} companies tell us pipeline is the bottleneck."
            fact = None
        body1 = (f"Hi {first},\n\n{opener}\n\n{offer.get('one_liner', 'We help teams book more meetings')}. "
                 f"{(offer.get('proof_points') or ['Teams like yours see results in weeks'])[0]}.\n\n"
                 f"{offer.get('cta', 'Worth a quick look?')}")
        return CopyResult(
            angle=angle, facts_used=[fact] if fact else [],
            subject_line=f"{(c.get('name') or 'quick').split()[0].lower()} pipeline",
            icebreaker=opener, email_step_1=body1,
            email_step_2=f"Hi {first},\n\nOne more angle: {(offer.get('value_props') or ['less manual prospecting'])[0]}. Open to a look?",
            email_step_3=f"Hi {first},\n\nI'll close the loop here. If pipeline becomes a priority, happy to help.",
            linkedin_note=f"Hi {first}, {opener[:200]} Would be glad to connect.",
        )

    def classify(self, lead: dict, thread: list, reply_text: str) -> Classification:
        self._tick()
        t = reply_text.lower()
        m = _DATE.search(reply_text)
        if any(k in t for k in ["unsubscribe", "remove me", "stop emailing", "not interested"]):
            return Classification(intent="HARD_NO", confidence=0.97, summary="Asked to stop.")
        if any(k in t for k in ["out of office", "on leave", "vacation", "auto-reply", "automatic reply"]):
            rd = m.group(1) if m else (date.today() + timedelta(days=7)).isoformat()
            return Classification(intent="OUT_OF_OFFICE", confidence=0.95, summary="Auto-reply.", return_date=rd)
        if any(k in t for k in ["next quarter", "not right now", "reach out in", "check back"]):
            return Classification(intent="NOT_NOW", confidence=0.88, summary="Timing.",
                                  reengage_date=m.group(1) if m else None,
                                  suggested_reply="Totally fair — I'll check back then.")
        if "talk to" in t or "reach out to" in t:
            em = re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", reply_text)
            return Classification(intent="REFERRAL", confidence=0.9, summary="Referred to a colleague.",
                                  referral_email=em.group(0) if em else None,
                                  suggested_reply="Thanks — I'll reach out to them directly.")
        if any(k in t for k in ["book a call", "let's talk", "demo", "available", "send a proposal", "calendar"]):
            return Classification(intent="HIGH_INTENT", confidence=0.93, summary="Wants to meet.",
                                  suggested_reply="Great — does Tuesday or Wednesday afternoon work?")
        if "?" in t:
            qs = [q.strip() + "?" for q in reply_text.split("?") if q.strip()][:3]
            return Classification(intent="INFO_REQUEST", confidence=0.86, summary="Asked questions.", questions=qs,
                                  suggested_reply="Good question — ...")
        return Classification(intent="OTHER", confidence=0.4, summary="Unclear.", suggested_reply="")

    def draft_reply(self, lead: dict, thread: list, reply_text: str, kb_text: str) -> DraftResult:
        self._tick()
        words = {w for w in re.findall(r"[a-z]{5,}", reply_text.lower())}
        facts = [ln.strip("-• ").strip() for ln in kb_text.splitlines()
                 if ln.strip() and words & set(re.findall(r"[a-z]{5,}", ln.lower()))][:3]
        first = lead.get("first_name") or "there"
        cal = (self.s.offer.get("calendar_link") if self.s else "") or ""
        if not facts:
            return DraftResult(can_answer_from_kb=False, reply_body=f"Hi {first},\n\nGood question — let me check.",
                               risk_flags=["not in knowledge base"])
        flags = ["pricing"] if "price" in reply_text.lower() or "cost" in reply_text.lower() else []
        return DraftResult(can_answer_from_kb=True, kb_facts_used=facts, risk_flags=flags,
                           reply_body=f"Hi {first},\n\n" + " ".join(facts) + f"\n\nHappy to walk you through it: {cal}")

    def reengage(self, lead: dict, thread: list, reason: str) -> ReengageResult:
        self._tick()
        return ReengageResult(reply_body=f"Hi {lead.get('first_name') or 'there'},\n\nHope the break was good. "
                                         "Still worth a quick look at the note below?")

    def learnings(self, stats: dict) -> LearningsResult:
        self._tick()
        ranked = sorted(stats.get("angles", {}).items(), key=lambda kv: kv[1].get("reply_rate", 0), reverse=True)
        if not ranked:
            return LearningsResult(guidelines=[])
        best = ranked[0][0]
        return LearningsResult(guidelines=[f"Prefer the '{best}' angle when the signal exists; it has the best reply rate."])

    def ping(self) -> str:
        return "ok (fake)"
