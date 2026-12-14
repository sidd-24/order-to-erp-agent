"""Both provider adapters against fake SDK clients: request shape, tool loop, usage and cost."""
import asyncio
import json
from types import SimpleNamespace as NS

import pytest

from intake.llm import AnthropicLLM, GroqLLM, LLMError, ToolSpec, Usage, get_llm
from intake.models import ExtractedOrder
from tests.conftest import line, order

SEARCH = ToolSpec("search_products", "search", {"type": "object", "properties": {"query": {"type": "string"}}})
SUBMIT = ToolSpec("submit_match", "submit", {"type": "object", "properties": {"sku": {"type": ["string", "null"]}}})
EXTRACTED = order(line(1, "SKF 6205-2RSH", 4))


class Recorder:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    async def __call__(self, **kwargs):
        self.requests.append({**kwargs, "messages": list(kwargs.get("messages", []))})   # snapshot: the loop keeps appending
        return self.responses.pop(0)


async def echo_tool(name, arguments):
    return json.dumps({"success": True, "results": [{"sku": "BRG-6205-2RS"}]})


# ─── Claude ────────────────────────────────────────────────────────────────────

def anthropic_client(parse=None, create=None):
    return NS(beta=NS(messages=NS(parse=parse, create=create)))


def claude_message(content, stop_reason="end_turn", parsed=None):
    return NS(content=content, stop_reason=stop_reason, parsed_output=parsed,
              usage=NS(input_tokens=1200, output_tokens=300), stop_details=None)


def test_claude_extract_uses_structured_output_and_refusal_fallback():
    parse = Recorder([claude_message([], parsed=EXTRACTED)])
    llm = AnthropicLLM("claude-opus-5-5", client=anthropic_client(parse=parse))
    usage = Usage("anthropic", "claude-opus-5-5")
    result = asyncio.run(llm.extract("system", "user", ExtractedOrder, usage))
    request = parse.requests[0]
    assert result == EXTRACTED
    assert request["output_format"] is ExtractedOrder and request["model"] == "claude-opus-5-5"
    assert request["fallbacks"] == "default" and request["betas"] == ["server-side-fallback-2026-07-01"]
    assert "temperature" not in request
    assert usage.cost_usd == pytest.approx((1200 * 4 + 300 * 20) / 1e6)


def test_claude_refusal_raises():
    parse = Recorder([claude_message([], stop_reason="refusal")])
    llm = AnthropicLLM("claude-opus-5-5", client=anthropic_client(parse=parse))
    with pytest.raises(LLMError, match="declined"):
        asyncio.run(llm.extract("s", "u", ExtractedOrder, Usage("anthropic", "claude-opus-5-5")))


def test_claude_tool_loop_returns_finish_arguments():
    create = Recorder([
        claude_message([NS(type="tool_use", id="t1", name="search_products", input={"query": "6205"})], "tool_use"),
        claude_message([NS(type="tool_use", id="t2", name="submit_match", input={"sku": "BRG-6205-2RS"})], "tool_use"),
    ])
    llm = AnthropicLLM("claude-opus-5-5", client=anthropic_client(create=create))
    run = asyncio.run(llm.run_tools("s", "u", [SEARCH], echo_tool, SUBMIT, Usage("anthropic", "claude-opus-5-5")))
    assert run.result == {"sku": "BRG-6205-2RS"}
    assert [c["tool"] for c in run.calls] == ["search_products", "submit_match"]
    second = create.requests[1]["messages"]
    assert second[-1]["role"] == "user" and second[-1]["content"][0]["type"] == "tool_result"
    assert second[-1]["content"][0]["tool_use_id"] == "t1"
    assert {t["name"] for t in create.requests[0]["tools"]} == {"search_products", "submit_match"}


# ─── Groq ──────────────────────────────────────────────────────────────────────

def groq_response(content=None, tool_calls=None):
    return NS(choices=[NS(message=NS(content=content, tool_calls=tool_calls))],
              usage=NS(prompt_tokens=800, completion_tokens=200))


def groq_client(create):
    return NS(chat=NS(completions=NS(create=create)))


def test_groq_extract_uses_strict_json_schema():
    create = Recorder([groq_response(EXTRACTED.model_dump_json())])
    llm = GroqLLM("openai/gpt-oss-120b", client=groq_client(create))
    usage = Usage("groq", "openai/gpt-oss-120b")
    assert asyncio.run(llm.extract("s", "u", ExtractedOrder, usage)) == EXTRACTED
    response_format = create.requests[0]["response_format"]
    assert response_format["type"] == "json_schema" and response_format["json_schema"]["strict"] is True
    assert usage.cost_usd == pytest.approx((800 * 0.15 + 200 * 0.60) / 1e6)


def test_groq_extract_retries_once_on_invalid_json():
    import groq
    import httpx

    error = groq.BadRequestError("json_validate_failed", body=None,
                                 response=httpx.Response(400, request=httpx.Request("POST", "https://api.groq.com")))
    calls = {"n": 0}

    async def create(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise error
        return groq_response(EXTRACTED.model_dump_json())

    llm = GroqLLM("openai/gpt-oss-120b", client=groq_client(create))
    assert asyncio.run(llm.extract("s", "u", ExtractedOrder, Usage("groq", "openai/gpt-oss-120b"))) == EXTRACTED
    assert calls["n"] == 2


def test_groq_tool_loop_nudges_when_model_answers_in_text():
    call = lambda i, name, args: NS(id=i, function=NS(name=name, arguments=json.dumps(args)))
    create = Recorder([
        groq_response("I think it is the 2RS"),
        groq_response(tool_calls=[call("c1", "search_products", {"query": "6205"})]),
        groq_response(tool_calls=[call("c2", "submit_match", {"sku": None})]),
    ])
    llm = GroqLLM("openai/gpt-oss-120b", client=groq_client(create))
    usage = Usage("groq", "openai/gpt-oss-120b")
    run = asyncio.run(llm.run_tools("s", "u", [SEARCH], echo_tool, SUBMIT, usage))
    assert run.result == {"sku": None} and usage.calls == 3
    assert "submit_match" in create.requests[1]["messages"][-1]["content"]
    assert create.requests[2]["messages"][-1] == {"role": "tool", "tool_call_id": "c1", "content": run_content()}


def run_content():
    return json.dumps({"success": True, "results": [{"sku": "BRG-6205-2RS"}]})


def test_unknown_provider_is_rejected():
    with pytest.raises(ValueError):
        get_llm("openai")
