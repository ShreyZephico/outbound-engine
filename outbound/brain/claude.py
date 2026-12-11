"""Claude API wrapper. Every call returns schema-validated data via Structured Outputs
(output_config.format = json_schema), with an automatic fallback to forced tool-use."""
from __future__ import annotations

import json
import logging
from datetime import date
from typing import Any, TypeVar

import anthropic
from pydantic import BaseModel

from . import prompts
from .schemas import (
    CLASSIFY_SCHEMA, COPY_SCHEMA, DRAFT_SCHEMA, LEARNINGS_SCHEMA, REENGAGE_SCHEMA, SCORE_SCHEMA,
    Classification, CopyResult, DraftResult, LearningsResult, ReengageResult, ScoreResult,
)

log = logging.getLogger("outbound.claude")
T = TypeVar("T", bound=BaseModel)


class BrainError(RuntimeError):
    pass


def _ctx(label: str, obj: Any) -> str:
    return f"{label}:\n```json\n{json.dumps(obj, indent=2, ensure_ascii=False, default=str)}\n```"


def format_thread(thread: list[dict]) -> str:
    lines = []
    for m in thread[-8:]:
        who = "PROSPECT" if m.get("direction") == "inbound" else "US"
        lines.append(f"[{m.get('at') or ''}] {who} — subject: {m.get('subject') or ''}\n{(m.get('text') or '').strip()}")
    return "\n\n---\n\n".join(lines) or "(no earlier messages available)"


class ClaudeBrain:
    def __init__(self, settings, client: anthropic.Anthropic | None = None):
        self.s = settings
        self.client = client or anthropic.Anthropic(api_key=settings.anthropic_api_key, max_retries=4)
        self.usage = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0}
        self._structured_ok = True

    # ------------------------------------------------------------ plumbing
    def _track(self, resp: Any) -> None:
        u = getattr(resp, "usage", None)
        self.usage["calls"] += 1
        if u:
            self.usage["input_tokens"] += getattr(u, "input_tokens", 0) or 0
            self.usage["output_tokens"] += getattr(u, "output_tokens", 0) or 0
            self.usage["cache_read_tokens"] += getattr(u, "cache_read_input_tokens", 0) or 0

    def _call(self, model: str, system: str, user: str, schema: dict, out: type[T],
              name: str, max_tokens: int = 1500) -> T:
        sys_blocks = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        msgs = [{"role": "user", "content": user}]
        for attempt in range(2):
            data: Any = None
            if self._structured_ok:
                try:
                    resp = self.client.messages.create(
                        model=model, max_tokens=max_tokens, system=sys_blocks, messages=msgs,
                        output_config={"format": {"type": "json_schema", "schema": schema}},
                    )
                    self._track(resp)
                    if resp.stop_reason == "max_tokens":
                        max_tokens *= 2
                        continue
                    if resp.stop_reason == "refusal":
                        raise BrainError(f"{name}: model declined")
                    data = json.loads("".join(b.text for b in resp.content if b.type == "text"))
                except anthropic.BadRequestError as e:
                    log.warning("structured outputs rejected (%s); switching to tool-use mode", e)
                    self._structured_ok = False
            if data is None and not self._structured_ok:
                resp = self.client.messages.create(
                    model=model, max_tokens=max_tokens, system=sys_blocks, messages=msgs,
                    tools=[{"name": name, "description": f"Return the {name} result", "input_schema": schema}],
                    tool_choice={"type": "tool", "name": name},
                )
                self._track(resp)
                if resp.stop_reason == "max_tokens":
                    max_tokens *= 2
                    continue
                block = next((b for b in resp.content if b.type == "tool_use"), None)
                if block is None:
                    raise BrainError(f"{name}: no tool_use block returned")
                data = block.input
            if data is not None:
                return out.model_validate(data)
        raise BrainError(f"{name}: output truncated twice")

    # ------------------------------------------------------------- public
    def score(self, context: dict) -> ScoreResult:
        return self._call(self.s.model_fast, prompts.score_system(self.s.offer, self.s.icp.get("icp", {})),
                          _ctx("CONTEXT", context), SCORE_SCHEMA, ScoreResult, "icp_score", 600)

    def write_copy(self, context: dict, best_hook: str | None, learnings: list[str],
                   feedback: list[str] | None = None) -> CopyResult:
        user = f"TODAY: {date.today().isoformat()}\n\n{_ctx('CONTEXT', context)}\n\nSUGGESTED HOOK: {best_hook or 'none'}"
        if feedback:
            user += "\n\nYOUR PREVIOUS DRAFT FAILED THESE CHECKS — fix all of them:\n" + "\n".join(f"- {f}" for f in feedback)
        return self._call(self.s.model_writer,
                          prompts.copy_system(self.s.offer, self.s.icp.get("icp", {}), self.s.copy_rules, learnings),
                          user, COPY_SCHEMA, CopyResult, "outbound_copy", 2000)

    def classify(self, lead: dict, thread: list[dict], reply_text: str) -> Classification:
        user = (f"TODAY: {date.today().isoformat()}\n\n{_ctx('LEAD', lead)}\n\nTHREAD SO FAR:\n{format_thread(thread)}"
                f"\n\nNEW REPLY TO CLASSIFY:\n\"\"\"\n{reply_text.strip()}\n\"\"\"")
        return self._call(self.s.model_fast, prompts.classify_system(self.s.offer), user,
                          CLASSIFY_SCHEMA, Classification, "reply_classification", 1200)

    def draft_reply(self, lead: dict, thread: list[dict], reply_text: str, kb_text: str) -> DraftResult:
        user = (f"KNOWLEDGE BASE:\n<<<\n{kb_text}\n>>>\n\n{_ctx('LEAD', lead)}\n\nTHREAD:\n{format_thread(thread)}"
                f"\n\nPROSPECT'S LATEST MESSAGE:\n\"\"\"\n{reply_text.strip()}\n\"\"\"")
        return self._call(self.s.model_writer, prompts.draft_system(self.s.offer), user,
                          DRAFT_SCHEMA, DraftResult, "kb_reply", 1200)

    def reengage(self, lead: dict, thread: list[dict], reason: str) -> ReengageResult:
        user = (f"TODAY: {date.today().isoformat()}\nREASON WE PAUSED: {reason}\n\n{_ctx('LEAD', lead)}"
                f"\n\nTHREAD:\n{format_thread(thread)}")
        return self._call(self.s.model_writer, prompts.reengage_system(self.s.offer), user,
                          REENGAGE_SCHEMA, ReengageResult, "reengage", 600)

    def learnings(self, stats: dict) -> LearningsResult:
        return self._call(self.s.model_writer, prompts.LEARNINGS_SYSTEM, _ctx("PERFORMANCE", stats),
                          LEARNINGS_SCHEMA, LearningsResult, "learnings", 800)

    def ping(self) -> str:
        resp = self.client.messages.create(model=self.s.model_fast, max_tokens=5,
                                           messages=[{"role": "user", "content": "Reply with: ok"}])
        self._track(resp)
        return "".join(b.text for b in resp.content if b.type == "text").strip()
