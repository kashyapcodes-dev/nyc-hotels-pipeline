"""Fakes for harness tests: a scripted LLM, canned Messages API bodies, an in-memory RunLog."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

import httpx2
from anthropic.types.beta import BetaToolUseBlock
from pydantic import BaseModel

from nychotels.harness.cost import Usage
from nychotels.harness.llm import CallResult, CallSpec
from nychotels.harness.smoke import PrintRunLog
from nychotels.settings import ModelRole, Settings, load_settings

__all__ = ["FakeLLM", "PrintRunLog", "api_message", "final", "mock_api", "settings", "tool_turn"]


def settings(**retry: float) -> Settings:
    """Repo settings with fast retries (no real sleeping in tests)."""
    s = load_settings()
    policy = s.harness.retry.model_copy(update={"base_delay_s": 0.0, "max_delay_s": 0.0, **retry})
    return s.model_copy(update={"harness": s.harness.model_copy(update={"retry": policy})})


# --------------------------------------------------------------------------- #
# Scripted LLM (agent loop tests)
# --------------------------------------------------------------------------- #
type Step = CallResult | Exception


class FakeLLM:
    """Returns (or raises) the scripted steps in order; records every CallSpec."""

    def __init__(self, steps: Sequence[Step] | Callable[[int], Step]) -> None:
        self.steps = steps
        self.specs: list[CallSpec] = []

    def model_for(self, role: ModelRole) -> str:
        return settings().models[role].model

    async def call(self, spec: CallSpec) -> CallResult:
        self.specs.append(spec)
        n = len(self.specs) - 1
        step = self.steps(n) if callable(self.steps) else self.steps[n]
        if isinstance(step, Exception):
            raise step
        return step


def _result(**kw: Any) -> CallResult:
    base: dict[str, Any] = {
        "parsed": None,
        "parse_error": None,
        "content": [],
        "tool_uses": [],
        "usage": Usage(input_tokens=10, output_tokens=5),
        "cost_usd": 0.001,
        "latency_ms": 1,
        "model": "claude-sonnet-5-5",
        "replayed": False,
    }
    return CallResult(**(base | kw))


def tool_turn(*calls: tuple[str, dict[str, Any]], cost: float = 0.001) -> CallResult:
    uses = [
        BetaToolUseBlock(type="tool_use", id=f"toolu_{i}", name=name, input=args)
        for i, (name, args) in enumerate(calls)
    ]
    return _result(
        stop_reason="tool_use",
        tool_uses=uses,
        content=[u.to_dict(mode="json") for u in uses],
        cost_usd=cost,
    )


def final(parsed: BaseModel | None, parse_error: str | None = None) -> CallResult:
    text = parsed.model_dump_json() if parsed else "{}"
    return _result(
        stop_reason="end_turn",
        parsed=parsed,
        parse_error=parse_error,
        content=[{"type": "text", "text": text}],
    )


# --------------------------------------------------------------------------- #
# Canned HTTP (LLMClient tests)
# --------------------------------------------------------------------------- #
def api_message(
    content: list[dict[str, Any]],
    stop_reason: str,
    *,
    stop_details: dict[str, Any] | None = None,
    model: str = "claude-sonnet-5-5",
) -> dict[str, Any]:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "stop_details": stop_details,
        "usage": {
            "input_tokens": 1000,
            "output_tokens": 100,
            "cache_read_input_tokens": 2000,
            "cache_creation_input_tokens": 0,
        },
    }


def mock_api(
    respond: Callable[[dict[str, Any], int], httpx2.Response | dict[str, Any]],
) -> tuple[httpx2.MockTransport, list[dict[str, Any]]]:
    """A MockTransport standing in for the API. `respond(body, n)` gets the decoded request
    body and the call index; returns a message body (200) or a full Response."""
    seen: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        seen.append({"body": body, "beta": request.headers.get("anthropic-beta")})
        out = respond(body, len(seen) - 1)
        return out if isinstance(out, httpx2.Response) else httpx2.Response(200, json=out)

    return httpx2.MockTransport(handler), seen
