"""
Provider layer: the pipeline talks to `LLM`, not to a vendor SDK, so Groq and Claude
can be swapped with LLM_PROVIDER and compared on the same eval set.

Two capabilities are needed:
- extract():   one call with a strict JSON schema (structured output)
- run_tools(): a tool-calling loop that ends when the model calls the finish tool

Each call returns token usage, latency and cost so runs can be traced and budgeted.
"""
import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)

# USD per 1M tokens (input, output). Groq: console.groq.com model pages; Claude: Anthropic pricing.
PRICES = {
    "openai/gpt-oss-120b": (0.15, 0.60),
    "openai/gpt-oss-20b": (0.075, 0.30),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}

# Server-side refusal fallback for Claude (routes a declined request to another model)
ANTHROPIC_BETAS = ["server-side-fallback-2026-07-01"]


@dataclass
class Usage:
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0
    latency_ms: float = 0.0

    @property
    def cost_usd(self) -> float:
        price_in, price_out = PRICES.get(self.model, (0.0, 0.0))
        return round((self.input_tokens * price_in + self.output_tokens * price_out) / 1_000_000, 6)

    def add(self, input_tokens: int, output_tokens: int, latency_ms: float) -> None:
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        self.calls += 1
        self.latency_ms += latency_ms

    def as_dict(self) -> dict:
        return {"provider": self.provider, "model": self.model, "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens, "calls": self.calls,
                "latency_ms": round(self.latency_ms), "cost_usd": self.cost_usd}


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict  # JSON schema of the arguments


@dataclass
class ToolRun:
    result: dict | None                          # arguments of the finish tool, None if never called
    calls: list[dict] = field(default_factory=list)  # [{"tool", "arguments", "ok"}]


ToolCaller = Callable[[str, dict], Awaitable[str]]


class LLM(Protocol):
    provider: str
    model: str

    async def extract(self, system: str, user: str, schema: type[T], usage: Usage) -> T: ...

    async def run_tools(self, system: str, user: str, tools: list[ToolSpec], call: ToolCaller,
                        finish_tool: ToolSpec, usage: Usage, max_turns: int = 6) -> ToolRun: ...


class LLMError(RuntimeError):
    pass


def _elapsed_ms(start: float) -> float:
    return (time.perf_counter() - start) * 1000


# ─── Groq (OpenAI-compatible chat completions) ─────────────────────────────────

class GroqLLM:
    provider = "groq"

    def __init__(self, model: str | None = None, client=None):
        from groq import AsyncGroq

        self.model = model or os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
        self.client = client or AsyncGroq(max_retries=int(os.getenv("LLM_MAX_RETRIES", "6")))

    async def extract(self, system: str, user: str, schema: type[T], usage: Usage, attempts: int = 2) -> T:
        from groq import BadRequestError

        start = time.perf_counter()
        try:
            response = await self.client.chat.completions.create(
                model=self.model,
                temperature=0,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                response_format={"type": "json_schema", "json_schema": {
                    "name": schema.__name__, "schema": schema.model_json_schema(), "strict": True}},
            )
        except BadRequestError as exc:
            # Groq occasionally returns an empty generation that fails its own schema check
            if attempts > 1 and "json_validate_failed" in str(exc):
                return await self.extract(system, user, schema, usage, attempts - 1)
            raise
        usage.add(response.usage.prompt_tokens, response.usage.completion_tokens, _elapsed_ms(start))
        return schema.model_validate_json(response.choices[0].message.content)

    async def run_tools(self, system, user, tools, call, finish_tool, usage, max_turns=6) -> ToolRun:
        specs = [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                   "parameters": t.parameters}} for t in [*tools, finish_tool]]
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        run = ToolRun(result=None)
        for _ in range(max_turns):
            start = time.perf_counter()
            response = await self.client.chat.completions.create(
                model=self.model, temperature=0, messages=messages, tools=specs, tool_choice="auto")
            usage.add(response.usage.prompt_tokens, response.usage.completion_tokens, _elapsed_ms(start))
            message = response.choices[0].message
            if not message.tool_calls:
                messages.append({"role": "assistant", "content": message.content or ""})
                messages.append({"role": "user", "content": f"Call {finish_tool.name} with your decision."})
                continue
            messages.append({"role": "assistant", "content": message.content or "", "tool_calls": [
                {"id": c.id, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments}}
                for c in message.tool_calls]})
            for tool_call in message.tool_calls:
                arguments = _parse_arguments(tool_call.function.arguments)
                if tool_call.function.name == finish_tool.name:
                    run.result = arguments
                    run.calls.append({"tool": finish_tool.name, "arguments": arguments, "ok": True})
                    return run
                content = await call(tool_call.function.name, arguments)
                run.calls.append({"tool": tool_call.function.name, "arguments": arguments, "ok": '"success":true' in content})
                messages.append({"role": "tool", "tool_call_id": tool_call.id, "content": content})
        return run


# ─── Claude (official Anthropic SDK) ───────────────────────────────────────────

class AnthropicLLM:
    provider = "anthropic"

    def __init__(self, model: str | None = None, client=None):
        from anthropic import AsyncAnthropic

        self.model = model or os.getenv("ANTHROPIC_MODEL", "claude-opus-5-5")
        self.client = client or AsyncAnthropic(max_retries=int(os.getenv("LLM_MAX_RETRIES", "6")))

    @staticmethod
    def _check(response) -> None:
        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            raise LLMError(f"Model declined the request ({getattr(details, 'category', None)})")

    async def extract(self, system: str, user: str, schema: type[T], usage: Usage) -> T:
        start = time.perf_counter()
        response = await self.client.beta.messages.parse(
            model=self.model,
            max_tokens=16000,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_format=schema,
            betas=ANTHROPIC_BETAS,
            fallbacks="default",
        )
        usage.add(response.usage.input_tokens, response.usage.output_tokens, _elapsed_ms(start))
        self._check(response)
        if response.parsed_output is None:
            raise LLMError(f"No structured output (stop_reason={response.stop_reason})")
        return response.parsed_output

    async def run_tools(self, system, user, tools, call, finish_tool, usage, max_turns=6) -> ToolRun:
        specs = [{"name": t.name, "description": t.description, "input_schema": t.parameters}
                 for t in [*tools, finish_tool]]
        messages: list[dict[str, Any]] = [{"role": "user", "content": user}]
        run = ToolRun(result=None)
        for _ in range(max_turns):
            start = time.perf_counter()
            response = await self.client.beta.messages.create(
                model=self.model, max_tokens=16000, system=system, messages=messages, tools=specs,
                betas=ANTHROPIC_BETAS, fallbacks="default")
            usage.add(response.usage.input_tokens, response.usage.output_tokens, _elapsed_ms(start))
            self._check(response)
            messages.append({"role": "assistant", "content": response.content})
            tool_uses = [b for b in response.content if b.type == "tool_use"]
            if not tool_uses:
                messages.append({"role": "user", "content": f"Call {finish_tool.name} with your decision."})
                continue
            results = []
            for block in tool_uses:
                if block.name == finish_tool.name:
                    run.result = dict(block.input)
                    run.calls.append({"tool": finish_tool.name, "arguments": run.result, "ok": True})
                    return run
                content = await call(block.name, dict(block.input))
                run.calls.append({"tool": block.name, "arguments": dict(block.input), "ok": '"success":true' in content})
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": content})
            messages.append({"role": "user", "content": results})  # all results in one message
        return run


def _parse_arguments(raw: str | None) -> dict:
    try:
        parsed = json.loads(raw or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def get_llm(provider: str | None = None, model: str | None = None) -> LLM:
    provider = (provider or os.getenv("LLM_PROVIDER", "groq")).lower()
    if provider == "groq":
        return GroqLLM(model)
    if provider == "anthropic":
        return AnthropicLLM(model)
    raise ValueError(f"Unknown LLM_PROVIDER '{provider}' (use groq or anthropic)")
