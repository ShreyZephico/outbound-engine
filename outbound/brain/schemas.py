"""Output contracts for every Claude call: JSON Schemas (sent to the API) + pydantic models (validation)."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

ANGLES = ["linkedin_post", "linkedin_profile", "company_news", "funding", "hiring",
          "tech_stack", "role_pain", "industry_pain"]
INTENTS = ["HARD_NO", "OUT_OF_OFFICE", "NOT_NOW", "REFERRAL", "INFO_REQUEST", "HIGH_INTENT", "OTHER"]


def _obj(props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


S = {"type": "string"}
NS = {"anyOf": [{"type": "string"}, {"type": "null"}]}
STRS = {"type": "array", "items": {"type": "string"}}

SCORE_SCHEMA = _obj({
    "icp_score": {"type": "integer", "description": "1-10 fit against the ICP"},
    "reasoning": {**S, "description": "2-3 sentences, cite the evidence"},
    "disqualifier": {**NS, "description": "hard disqualifier found, else null"},
    "best_hook": {**NS, "description": "the single most specific, verifiable fact to open with, else null"},
})

COPY_SCHEMA = _obj({
    "angle": {"type": "string", "enum": ANGLES},
    "facts_used": {**STRS, "description": "verbatim facts from CONTEXT that the copy relies on"},
    "subject_line": S,
    "icebreaker": S,
    "email_step_1": S,
    "email_step_2": S,
    "email_step_3": S,
    "linkedin_note": S,
})

CLASSIFY_SCHEMA = _obj({
    "intent": {"type": "string", "enum": INTENTS},
    "confidence": {"type": "number", "description": "0.0-1.0"},
    "summary": S,
    "return_date": {**NS, "description": "YYYY-MM-DD for OUT_OF_OFFICE, else null"},
    "reengage_date": {**NS, "description": "YYYY-MM-DD for NOT_NOW if they named a time, else null"},
    "referral_name": NS,
    "referral_email": NS,
    "referral_title": NS,
    "questions": {**STRS, "description": "explicit questions the prospect asked"},
    "suggested_reply": {**S, "description": "a draft a human could send; empty for HARD_NO / OUT_OF_OFFICE"},
})

DRAFT_SCHEMA = _obj({
    "can_answer_from_kb": {"type": "boolean"},
    "reply_body": S,
    "kb_facts_used": STRS,
    "risk_flags": {**STRS, "description": "pricing commitments, discounts, legal/security claims, competitor claims, anything not in KB"},
})

REENGAGE_SCHEMA = _obj({"reply_body": S})

LEARNINGS_SCHEMA = _obj({"guidelines": STRS})


# ------------------------------------------------------------------ models
class ScoreResult(BaseModel):
    icp_score: int
    reasoning: str
    disqualifier: str | None = None
    best_hook: str | None = None

    @field_validator("icp_score")
    @classmethod
    def clamp(cls, v: int) -> int:
        return max(1, min(10, v))


class CopyResult(BaseModel):
    angle: Literal[tuple(ANGLES)]  # type: ignore[valid-type]
    facts_used: list[str] = Field(default_factory=list)
    subject_line: str
    icebreaker: str
    email_step_1: str
    email_step_2: str
    email_step_3: str
    linkedin_note: str


class Classification(BaseModel):
    intent: Literal[tuple(INTENTS)]  # type: ignore[valid-type]
    confidence: float
    summary: str
    return_date: str | None = None
    reengage_date: str | None = None
    referral_name: str | None = None
    referral_email: str | None = None
    referral_title: str | None = None
    questions: list[str] = Field(default_factory=list)
    suggested_reply: str = ""

    @field_validator("confidence")
    @classmethod
    def clamp(cls, v: float) -> float:
        return max(0.0, min(1.0, float(v)))


class DraftResult(BaseModel):
    can_answer_from_kb: bool
    reply_body: str
    kb_facts_used: list[str] = Field(default_factory=list)
    risk_flags: list[str] = Field(default_factory=list)


class ReengageResult(BaseModel):
    reply_body: str


class LearningsResult(BaseModel):
    guidelines: list[str]
