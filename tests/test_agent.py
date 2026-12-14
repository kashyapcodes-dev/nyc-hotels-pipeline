"""Agent loop against a scripted fake LLM: tools, errors, limits, repair, refusal, run rows."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from conftest import flushed
from harness_fakes import FakeLLM, PrintRunLog, final, tool_turn
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import BaseModel, ConfigDict

from nychotels.domain.models import AgentRole, RunStatus
from nychotels.harness.agent import Agent, AgentContext, AgentResult, Failed, Ok, RunState
from nychotels.harness.cost import Usage
from nychotels.harness.llm import LLMError, RefusalError
from nychotels.harness.tools import Tool, ToolContext, ToolRegistry
from nychotels.settings import ModelRole


class In(BaseModel):
    q: str


class Out(BaseModel):
    answer: str


class TextArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str


def _upper(args: TextArgs, ctx: ToolContext) -> str:
    return args.text.upper()


def _boom(args: TextArgs, ctx: ToolContext) -> str:
    raise RuntimeError("handler exploded")


def make_agent(
    *tools: Tool[TextArgs], max_turns: int = 5, budget_usd: float = 1.0
) -> Agent[In, Out]:
    return Agent(
        name="t",
        role=AgentRole.EXPLORER,
        model_role=ModelRole.EXPLORER_SCOUT,
        version="v1",
        prompt_version="p1",
        system="test",
        output_model=Out,
        tools=ToolRegistry(list(tools), untrusted_max_chars=100),
        max_turns=max_turns,
        budget_usd=budget_usd,
    )


def run(agent: Agent[In, Out], llm: FakeLLM, log: PrintRunLog | None = None) -> AgentResult[Out]:
    log = log or PrintRunLog()
    ctx = AgentContext(llm=llm, run_log=log)
    return asyncio.run(agent.run(In(q="x"), ctx))


def tool_results(llm: FakeLLM, call: int) -> list[dict[str, object]]:
    last = llm.specs[call].messages[-1]
    assert last["role"] == "user"
    content = last["content"]
    assert isinstance(content, list)
    return [dict(b) for b in content]  # type: ignore[arg-type]


def test_multi_tool_turn_runs_async_handlers_concurrently(spans: InMemorySpanExporter) -> None:
    barrier = asyncio.Barrier(2)

    async def meet(args: TextArgs, ctx: ToolContext) -> str:
        async with asyncio.timeout(1):  # deadlocks (-> TimeoutError) if run one by one
            await barrier.wait()
        return f"met:{args.text}"

    agent = make_agent(
        Tool("meet", "", TextArgs, meet),
        Tool("upper", "", TextArgs, _upper),
    )
    llm = FakeLLM(
        [
            tool_turn(("meet", {"text": "a"}), ("upper", {"text": "b"}), ("meet", {"text": "c"})),
            final(Out(answer="done")),
        ]
    )
    log = PrintRunLog()
    result = run(agent, llm, log)

    assert isinstance(result, Ok) and result.output == Out(answer="done")
    assert result.turns == 2
    results = tool_results(llm, 1)  # all three results in ONE user message, in call order
    assert [r["content"] for r in results] == ["met:a", "B", "met:c"]
    assert [r["tool_use_id"] for r in results] == ["toolu_0", "toolu_1", "toolu_2"]
    assert not any(r.get("is_error") for r in results)

    (end,) = log.finished.values()
    assert end.status is RunStatus.SUCCEEDED and end.tool_calls == 3
    assert end.output_summary == {"replayed": False, "turns": 2}
    assert len(log.started) == 1

    names = [s.name for s in flushed(spans)]
    assert names.count("tool.meet") == 2 and "tool.upper" in names and "agent.t" in names


def test_tool_failures_become_is_error_results() -> None:
    agent = make_agent(Tool("boom", "", TextArgs, _boom), Tool("upper", "", TextArgs, _upper))
    llm = FakeLLM(
        [
            tool_turn(("boom", {"text": "a"}), ("nope", {}), ("upper", {"wrong": 1})),
            final(Out(answer="ok")),
        ]
    )
    result = run(agent, llm)
    assert isinstance(result, Ok)
    boom, unknown, bad_args = tool_results(llm, 1)
    assert boom["is_error"] and "handler exploded" in str(boom["content"])
    assert unknown["is_error"] and "unknown tool" in str(unknown["content"])
    assert bad_args["is_error"] and "invalid arguments" in str(bad_args["content"])


def test_max_turns() -> None:
    agent = make_agent(Tool("upper", "", TextArgs, _upper), max_turns=3)
    llm = FakeLLM(lambda n: tool_turn(("upper", {"text": "a"})))
    log = PrintRunLog()
    result = run(agent, llm, log)
    assert isinstance(result, Failed) and result.kind == "max_turns"
    assert len(llm.specs) == 3 and result.turns == 3
    (end,) = log.finished.values()
    assert end.status is RunStatus.FAILED and end.output_summary["failure"] == "max_turns"


def test_budget_stops_before_next_call() -> None:
    agent = make_agent(Tool("upper", "", TextArgs, _upper), budget_usd=0.5)
    llm = FakeLLM(lambda n: tool_turn(("upper", {"text": "a"}), cost=0.3))
    result = run(agent, llm)
    assert isinstance(result, Failed) and result.kind == "budget"
    assert len(llm.specs) == 2 and result.cost_usd == pytest.approx(0.6)


def test_invalid_output_gets_one_repair() -> None:
    llm = FakeLLM([final(None, "answer: field required"), final(Out(answer="fixed"))])
    result = run(make_agent(), llm)
    assert isinstance(result, Ok) and result.output.answer == "fixed"
    repair = llm.specs[1].messages[-1]
    assert repair["role"] == "user" and "answer: field required" in str(repair["content"])


def test_invalid_output_twice_fails() -> None:
    llm = FakeLLM([final(None, "bad"), final(None, "still bad")])
    result = run(make_agent(), llm)
    assert isinstance(result, Failed) and result.kind == "invalid_output"
    assert result.detail == "still bad" and len(llm.specs) == 2


def test_refusal_is_typed_failure_and_counts_cost() -> None:
    llm = FakeLLM([RefusalError("cyber", Usage(input_tokens=7), 0.25)])
    log = PrintRunLog()
    result = run(make_agent(), llm, log)
    assert isinstance(result, Failed) and result.kind == "refusal"
    assert "cyber" in result.detail and result.cost_usd == 0.25
    (end,) = log.finished.values()
    assert end.status is RunStatus.FAILED and end.input_tokens == 7 and end.cost_usd == 0.25


def test_llm_error_is_api_error() -> None:
    llm = FakeLLM([LLMError("weird stop", Usage(), 0.0)])
    result = run(make_agent(), llm)
    assert isinstance(result, Failed) and result.kind == "api_error"


def test_crash_still_finalizes_run_row() -> None:
    llm = FakeLLM([KeyError("bug")])
    log = PrintRunLog()
    with pytest.raises(KeyError):
        run(make_agent(), llm, log)
    (end,) = log.finished.values()
    assert end.status is RunStatus.FAILED and "KeyError" in (end.error or "")


def test_classify_maps_each_failure_and_lets_setup_errors_propagate() -> None:
    import anthropic
    import httpx2

    from nychotels.harness.agent import _classify
    from nychotels.harness.cassette import CassetteMiss
    from nychotels.harness.llm import MaxTokensError

    u = Usage(input_tokens=1)
    got = _classify(RefusalError("cyber", u, 0.5))
    assert got and (got.kind, got.detail, got.usage, got.cost_usd) == (
        "refusal",
        "category=cyber",
        u,
        0.5,
    )
    got = _classify(MaxTokensError("hit max", u, 0.1))
    assert got and got.kind == "invalid_output" and got.usage == u
    got = _classify(LLMError("boom", u, 0.2))
    assert got and got.kind == "api_error" and got.cost_usd == 0.2
    got = _classify(TimeoutError())
    assert got and (got.kind, got.detail, got.usage) == ("timeout", "TimeoutError", None)
    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    got = _classify(anthropic.APITimeoutError(request=req))
    assert got and got.kind == "timeout"
    got = _classify(anthropic.APIConnectionError(request=req))
    assert got and got.kind == "api_error" and got.usage is None
    resp = httpx2.Response(401, request=req)
    assert _classify(anthropic.AuthenticationError("x", response=resp, body=None)) is None
    assert _classify(CassetteMiss("k")) is None
    assert _classify(RuntimeError("bug")) is None


def test_run_end_records_cli_turns_only_when_present() -> None:
    state = RunState(run_id=uuid.uuid4(), trace_id="t" * 32)
    assert "cli_turns" not in state.end(None, None).output_summary
    state.cli_turns = 5
    assert state.end(None, None).output_summary["cli_turns"] == 5
