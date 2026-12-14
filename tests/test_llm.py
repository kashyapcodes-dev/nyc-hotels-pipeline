"""LLMClient through the real SDK against a mock HTTP transport: request shape, stop reasons,
structured output, retries, and cassette record -> replay (zero network)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import anthropic
import httpx2
import pytest
from conftest import flushed
from harness_fakes import api_message, mock_api, settings
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import BaseModel, field_validator

from nychotels.harness.cassette import Cassette, CassetteMiss, CassetteMode
from nychotels.harness.llm import (
    FALLBACK_BETA,
    CallResult,
    CallSpec,
    LLMClient,
    MaxTokensError,
    RefusalError,
)
from nychotels.harness.tracing import span
from nychotels.settings import ModelRole, load_settings


class Out(BaseModel):
    answer: str

    @field_validator("answer")
    @classmethod
    def _not_empty(cls, v: str) -> str:
        if not v:
            raise ValueError("answer must not be empty")
        return v


SPEC = CallSpec(
    agent="tester",
    role=ModelRole.EXPLORER_SCOUT,
    system="You test.",
    messages=[{"role": "user", "content": "hi"}],
    tools=[{"name": "echo", "description": "d", "input_schema": {"type": "object"}}],
    output_model=Out,
)

TEXT_OK = [{"type": "text", "text": '{"answer": "42"}'}]


@pytest.fixture(autouse=True)
def fake_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The mock transport never checks it; the SDK only needs one to build requests."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")


def call(client: LLMClient, spec: CallSpec = SPEC) -> CallResult:
    async def go() -> CallResult:
        try:
            return await client.call(spec)
        finally:
            await client.close()

    return asyncio.run(go())


def test_request_shape_and_parsed_output(spans: InMemorySpanExporter) -> None:
    transport, seen = mock_api(lambda body, n: api_message(TEXT_OK, "end_turn"))
    result = call(LLMClient(settings(), transport=transport))

    assert result.parsed == Out(answer="42") and result.stop_reason == "end_turn"
    assert result.usage.cache_read_tokens == 2000 and not result.replayed
    # sonnet-5-5: 1000*2 + 100*10 + 2000*0.10 per MTok
    assert result.cost_usd == pytest.approx(3200 / 1e6)

    body = seen[0]["body"]
    assert body["model"] == "claude-sonnet-5-5" and body["max_tokens"] == 16000
    assert body["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert body["output_config"]["effort"] == "medium"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["fallbacks"] == "default" and FALLBACK_BETA in seen[0]["beta"]
    for banned in ("temperature", "top_p", "top_k", "tool_choice", "thinking"):
        assert banned not in body
    assert any(s.name == "anthropic.messages.create" for s in flushed(spans))


def test_tool_use_turn_returns_blocks() -> None:
    tool = [{"type": "tool_use", "id": "toolu_1", "name": "echo", "input": {"text": "a"}}]
    transport, _ = mock_api(lambda body, n: api_message(tool, "tool_use"))
    result = call(LLMClient(settings(), transport=transport))
    assert result.stop_reason == "tool_use" and result.parsed is None
    assert [u.name for u in result.tool_uses] == ["echo"]
    block = result.content[0]
    assert isinstance(block, dict) and block["type"] == "tool_use"


def test_invalid_output_is_reported_not_raised() -> None:
    bad = [{"type": "text", "text": '{"answer": ""}'}]
    transport, _ = mock_api(lambda body, n: api_message(bad, "end_turn"))
    result = call(LLMClient(settings(), transport=transport))
    assert result.parsed is None and "answer must not be empty" in (result.parse_error or "")
    assert result.cost_usd > 0  # the failed attempt is still paid for


def test_refusal_raises_with_category_and_cost() -> None:
    details = {"type": "refusal", "category": "cyber", "explanation": None}
    transport, _ = mock_api(lambda b, n: api_message([], "refusal", stop_details=details))
    with pytest.raises(RefusalError) as e:
        call(LLMClient(settings(), transport=transport))
    assert e.value.category == "cyber" and e.value.cost_usd > 0


def test_max_tokens_raises() -> None:
    transport, _ = mock_api(lambda b, n: api_message([{"type": "text", "text": "{"}], "max_tokens"))
    with pytest.raises(MaxTokensError):
        call(LLMClient(settings(), transport=transport))


def test_pause_turn_resumes_with_paused_content() -> None:
    paused = [{"type": "text", "text": "working"}]
    transport, seen = mock_api(
        lambda b, n: (
            api_message(paused, "pause_turn") if n == 0 else api_message(TEXT_OK, "end_turn")
        )
    )
    result = call(LLMClient(settings(), transport=transport))
    assert len(seen) == 2 and result.parsed == Out(answer="42")
    assert seen[1]["body"]["messages"][-1]["role"] == "assistant"
    assert result.usage.input_tokens == 2000  # both requests counted


def test_retries_overloaded_then_succeeds(spans: InMemorySpanExporter) -> None:
    def respond(body: dict[str, Any], n: int) -> httpx2.Response | dict[str, Any]:
        if n < 2:
            return httpx2.Response(
                529, json={"type": "error", "error": {"type": "overloaded_error"}}
            )
        return api_message(TEXT_OK, "end_turn")

    transport, seen = mock_api(respond)
    with span("outer"):
        assert call(LLMClient(settings(), transport=transport)).parsed == Out(answer="42")
    assert len(seen) == 3
    (outer,) = [s for s in flushed(spans) if s.name == "outer"]
    assert [e.name for e in outer.events] == ["retry", "retry"]


def test_bad_request_is_not_retried() -> None:
    bad = {"type": "error", "error": {"type": "invalid_request_error", "message": "no"}}
    transport, seen = mock_api(lambda b, n: httpx2.Response(400, json=bad))
    with pytest.raises(anthropic.BadRequestError):
        call(LLMClient(settings(), transport=transport))
    assert len(seen) == 1


def test_cassette_record_then_replay_without_network(tmp_path: Path) -> None:
    transport, seen = mock_api(lambda b, n: api_message(TEXT_OK, "end_turn"))
    recorded = call(
        LLMClient(settings(), cassette=Cassette(CassetteMode.RECORD, tmp_path), transport=transport)
    )
    assert len(seen) == 1 and len(list(tmp_path.glob("*.json"))) == 1
    stored = next(tmp_path.glob("*.json")).read_text()
    assert "x-api-key" not in stored.lower()

    replayed = call(LLMClient(settings(), cassette=Cassette(CassetteMode.REPLAY, tmp_path)))
    assert len(seen) == 1  # no new HTTP
    assert replayed.parsed == recorded.parsed and replayed.usage == recorded.usage
    assert replayed.replayed and replayed.cost_usd == 0.0


def test_cassette_miss_names_agent_and_key(tmp_path: Path) -> None:
    client = LLMClient(settings(), cassette=Cassette(CassetteMode.REPLAY, tmp_path))
    with pytest.raises(CassetteMiss) as e:
        call(client)
    assert e.value.agent == "tester" and len(e.value.key) == 64
    assert "tester" in str(e.value)


def test_a_model_without_server_fallback_sends_none() -> None:
    transport, seen = mock_api(lambda b, n: api_message(TEXT_OK, "end_turn"))
    haiku = load_settings(environ={"NYCHOTELS_PROFILE": "haiku"})
    call(LLMClient(haiku, transport=transport))
    assert "fallbacks" not in seen[0]["body"] and seen[0]["beta"] is None
    assert seen[0]["body"]["model"] == "claude-haiku-5-5"


def _fails(kind: str) -> Any:
    def respond(body: dict[str, Any], n: int) -> httpx2.Response:
        if kind == "status":
            return httpx2.Response(500, json={"type": "error", "error": {"type": "api_error"}})
        if kind == "html":
            return httpx2.Response(502, text="<html>bad gateway</html>")
        if kind == "connect":
            raise httpx2.ConnectError("refused")
        raise httpx2.ReadTimeout("slow")

    return respond


@pytest.mark.parametrize(
    ("kind", "error"),
    [
        ("status", anthropic.InternalServerError),
        ("html", anthropic.InternalServerError),
        ("connect", anthropic.APIConnectionError),
        ("timeout", anthropic.APITimeoutError),
    ],
)
def test_a_failed_call_is_recorded_and_replays_the_same_error(
    tmp_path: Path, kind: str, error: type[Exception]
) -> None:
    transport, _ = mock_api(_fails(kind))
    with pytest.raises(error):
        call(
            LLMClient(
                settings(), cassette=Cassette(CassetteMode.RECORD, tmp_path), transport=transport
            )
        )
    with pytest.raises(error):
        call(LLMClient(settings(), cassette=Cassette(CassetteMode.REPLAY, tmp_path)))


def test_a_later_success_overwrites_a_failure_and_is_kept(tmp_path: Path) -> None:
    def respond(body: dict[str, Any], n: int) -> httpx2.Response | dict[str, Any]:
        return api_message(TEXT_OK, "end_turn") if n == 1 else _fails("status")(body, n)

    transport, _ = mock_api(respond)

    def record() -> CallResult:
        cassette = Cassette(CassetteMode.RECORD, tmp_path)
        return call(LLMClient(settings(), cassette=cassette, transport=transport))

    record()  # fails once, then the retry succeeds
    with pytest.raises(anthropic.InternalServerError):
        record()  # the same request failing later must not replace the answer
    replayed = call(LLMClient(settings(), cassette=Cassette(CassetteMode.REPLAY, tmp_path)))
    assert replayed.parsed == Out(answer="42")
