"""ClaudeBrain request construction + structured-output parsing, with a stub Anthropic client."""
import json
from types import SimpleNamespace as NS

import anthropic
import httpx

from outbound.brain.claude import ClaudeBrain
from outbound.config import load_settings


class StubMessages:
    def __init__(self, replies, reject_structured=False):
        self.calls, self.replies, self.reject = [], list(replies), reject_structured

    def create(self, **kw):
        self.calls.append(kw)
        if self.reject and "output_config" in kw:
            req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
            raise anthropic.BadRequestError("output_config not supported", response=httpx.Response(400, request=req), body=None)
        data, stop = self.replies.pop(0)
        usage = NS(input_tokens=100, output_tokens=50, cache_read_input_tokens=80)
        if "tools" in kw:
            return NS(stop_reason="tool_use", usage=usage, content=[NS(type="tool_use", input=data)])
        return NS(stop_reason=stop, usage=usage, content=[NS(type="text", text=json.dumps(data))])


CLS = {"intent": "INFO_REQUEST", "confidence": 1.4, "summary": "asks", "return_date": None, "reengage_date": None,
       "referral_name": None, "referral_email": None, "referral_title": None, "questions": ["price?"],
       "suggested_reply": "Hi"}


def brain(stub):
    s = load_settings(anthropic_api_key="x")
    return ClaudeBrain(s, client=NS(messages=stub))


def test_structured_output_request_and_parse():
    stub = StubMessages([(CLS, "end_turn")])
    b = brain(stub)
    out = b.classify({"first_name": "A"}, [], "how much?")
    assert out.intent == "INFO_REQUEST" and out.confidence == 1.0  # clamped
    kw = stub.calls[0]
    assert kw["model"] == "claude-haiku-5-5"
    assert kw["output_config"]["format"]["type"] == "json_schema"
    assert kw["output_config"]["format"]["schema"]["additionalProperties"] is False
    assert kw["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "temperature" not in kw
    assert b.usage["calls"] == 1 and b.usage["cache_read_tokens"] == 80


def test_max_tokens_retry_doubles_budget():
    stub = StubMessages([(CLS, "max_tokens"), (CLS, "end_turn")])
    b = brain(stub)
    b.classify({}, [], "x")
    assert stub.calls[1]["max_tokens"] == 2 * stub.calls[0]["max_tokens"]


def test_fallback_to_forced_tool_use():
    stub = StubMessages([(CLS, "tool_use"), (CLS, "tool_use")], reject_structured=True)
    b = brain(stub)
    out = b.classify({}, [], "x")
    assert out.intent == "INFO_REQUEST"
    assert stub.calls[-1]["tool_choice"] == {"type": "tool", "name": "reply_classification"}
    b.classify({}, [], "y")  # remembers: no more structured attempts
    assert "output_config" not in stub.calls[-1]
