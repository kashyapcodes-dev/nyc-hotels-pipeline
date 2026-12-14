"""Agent: a declarative LLM worker (prompt, tools, model role, limits) and its tool loop.

`Agent.run(input, ctx)` is a manual loop: call the model; if it asked for tools, run every
tool_use block (async handlers concurrently) and send all results back in one user
message; repeat until a final answer, `max_turns` calls, or `budget_usd` spent. The final
answer is the role's typed `output_model`; one repair round on a validation failure.

Failures are data: the result is `Ok` or `Failed(kind, detail)`; the pipeline decides.
Each run writes exactly one `pipeline.agent_runs` row through `RunLog` (opened `running`,
finalized on exit, success or failure). Agents persist nothing else.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import anthropic
from anthropic.types.beta import BetaMessageParam, BetaToolUnionParam
from pydantic import BaseModel, ConfigDict, JsonValue

from nychotels.domain.models import AgentRole, AgentRunEnd, AgentRunStart, RunStatus
from nychotels.harness.cassette import CassetteMiss
from nychotels.harness.cost import Usage
from nychotels.harness.llm import LLM, CallResult, CallSpec, LLMError, MaxTokensError, RefusalError
from nychotels.harness.tools import ToolContext, ToolRegistry
from nychotels.harness.tracing import current_span_id, current_trace_id, set_attrs, span
from nychotels.settings import ModelRole

NO_TRACE = "0" * 32  # tracing not initialized (should not happen outside unit tests)

REPAIR_PROMPT = (
    "Your final answer did not match the required output schema:\n{error}\n"
    "Reply again with only the corrected final answer."
)

type FailureKind = Literal[
    "refusal", "max_turns", "budget", "invalid_output", "api_error", "timeout"
]


class RunLog(Protocol):
    """Writes pipeline.agent_runs. Implemented in `store` (AgentRunRepo); fakes in tests."""

    def start(self, run: AgentRunStart) -> uuid.UUID: ...

    def finish(self, run_id: uuid.UUID, end: AgentRunEnd) -> None: ...


@dataclass(frozen=True)
class AgentContext:
    llm: LLM
    run_log: RunLog
    pipeline_run_id: uuid.UUID | None = None
    task_id: uuid.UUID | None = None
    hotel_id: uuid.UUID | None = None


class _Result(BaseModel):
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    usage: Usage
    cost_usd: float
    turns: int
    run_id: uuid.UUID
    trace_id: str


class Ok[OutputT: BaseModel](_Result):
    output: OutputT


class Failed(_Result):
    kind: FailureKind
    detail: str


type AgentResult[T: BaseModel] = Ok[T] | Failed


@dataclass
class RunState:
    """Everything one run accumulates, in one place: the run row id, the trace id and the
    running totals. `fail` and `end` build the result and the run row's final state from it."""

    run_id: uuid.UUID
    trace_id: str
    usage: Usage = field(default_factory=Usage)
    cost_usd: float = 0.0
    turns: int = 0
    tool_calls: int = 0
    cli_turns: int = 0
    replayed: bool = False

    def add(self, usage: Usage, cost: float) -> None:
        self.usage = self.usage + usage
        self.cost_usd += cost

    def fail(self, kind: FailureKind, detail: str) -> Failed:
        return Failed(kind=kind, detail=detail, **self._result_fields())

    def ok[OutputT: BaseModel](self, output: OutputT) -> Ok[OutputT]:
        return Ok(output=output, **self._result_fields())

    def _result_fields(self) -> dict[str, Any]:
        return {
            "usage": self.usage,
            "cost_usd": self.cost_usd,
            "turns": self.turns,
            "run_id": self.run_id,
            "trace_id": self.trace_id,
        }

    def end(self, failure: str | None, error: str | None) -> AgentRunEnd:
        summary: dict[str, JsonValue] = {"replayed": self.replayed, "turns": self.turns}
        if self.cli_turns:
            summary["cli_turns"] = self.cli_turns
        if failure is not None:
            summary["failure"] = failure
        return AgentRunEnd(
            status=RunStatus.FAILED if failure else RunStatus.SUCCEEDED,
            input_tokens=self.usage.input_tokens,
            output_tokens=self.usage.output_tokens,
            cache_read_tokens=self.usage.cache_read_tokens,
            cache_write_tokens=self.usage.cache_write_tokens,
            tool_calls=self.tool_calls,
            web_search_requests=self.usage.web_search_requests,
            cost_usd=self.cost_usd,
            error=error,
            output_summary=summary,
        )


@dataclass(frozen=True)
class Classified:
    """How a failed model call ends the run: its kind, detail and what the call still cost."""

    kind: FailureKind
    detail: str
    usage: Usage | None = None
    cost_usd: float = 0.0


def _classify(exc: Exception) -> Classified | None:
    """Map an exception from `LLM.call` to a failure kind; None means it is not an agent outcome
    and must propagate: a missing recording is a setup bug, and an auth or permission error
    would fail every call the same way (stop the run, do not retry tasks). A new failure kind
    is one clause here."""
    match exc:
        case CassetteMiss() | anthropic.AuthenticationError() | anthropic.PermissionDeniedError():
            return None
        case RefusalError():
            return Classified("refusal", f"category={exc.category}", exc.usage, exc.cost_usd)
        case MaxTokensError():
            return Classified("invalid_output", str(exc), exc.usage, exc.cost_usd)
        case LLMError():
            return Classified("api_error", str(exc), exc.usage, exc.cost_usd)
        case anthropic.APITimeoutError() | TimeoutError():
            return Classified("timeout", type(exc).__name__)
        case anthropic.APIError():
            return Classified("api_error", f"{type(exc).__name__}: {exc}")
        case _:
            return None


@dataclass(frozen=True)
class Agent[InputT: BaseModel, OutputT: BaseModel]:
    name: str
    role: AgentRole
    model_role: ModelRole
    version: str
    prompt_version: str
    system: str
    output_model: type[OutputT]
    tools: ToolRegistry
    max_turns: int = 8
    budget_usd: float = 0.50
    # Anthropic-hosted tools (e.g. capped server web search); they run inside the API call.
    server_tools: tuple[BetaToolUnionParam, ...] = ()

    def render_input(self, input: InputT) -> str:
        return input.model_dump_json(indent=2)

    async def run(self, input: InputT, ctx: AgentContext) -> AgentResult[OutputT]:
        with span(f"agent.{self.name}", agent=self.name, role=self.role.value) as s:
            trace_id = current_trace_id() or NO_TRACE
            run_id = ctx.run_log.start(
                AgentRunStart(
                    agent_role=self.role,
                    agent_version=self.version,
                    prompt_version=self.prompt_version,
                    model=ctx.llm.model_for(self.model_role),
                    trace_id=trace_id,
                    span_id=current_span_id(),
                    pipeline_run_id=ctx.pipeline_run_id,
                    task_id=ctx.task_id,
                    hotel_id=ctx.hotel_id,
                )
            )
            set_attrs(s, agent_run_id=str(run_id), hotel_id=_str(ctx.hotel_id))
            state = RunState(run_id=run_id, trace_id=trace_id)
            try:
                result = await self._loop(input, ctx, state)
            except BaseException as e:  # unexpected crash: finalize the row, then re-raise
                ctx.run_log.finish(run_id, state.end("crash", f"{type(e).__name__}: {e}"))
                set_attrs(s, outcome="crash")
                raise
            if isinstance(result, Failed):
                ctx.run_log.finish(run_id, state.end(result.kind, result.detail))
            else:
                ctx.run_log.finish(run_id, state.end(None, None))
            set_attrs(
                s,
                turns=state.turns,
                tool_calls=state.tool_calls,
                cost_usd=state.cost_usd,
                outcome=result.kind if isinstance(result, Failed) else "ok",
            )
            return result

    async def _loop(
        self, input: InputT, ctx: AgentContext, state: RunState
    ) -> AgentResult[OutputT]:
        tool_ctx = ToolContext(
            agent_run_id=state.run_id, hotel_id=ctx.hotel_id, task_id=ctx.task_id
        )
        messages: list[BetaMessageParam] = [{"role": "user", "content": self.render_input(input)}]
        repaired = False
        while True:
            if state.turns >= self.max_turns:
                return state.fail("max_turns", f"no final answer after {state.turns} calls")
            if state.cost_usd >= self.budget_usd:
                return state.fail(
                    "budget", f"spent ${state.cost_usd:.4f} of ${self.budget_usd:.2f}"
                )
            try:
                call = await ctx.llm.call(self._spec(messages))
            except Exception as e:
                failure = _classify(e)
                if failure is None:
                    raise
                if failure.usage is not None:
                    state.add(failure.usage, failure.cost_usd)
                return state.fail(failure.kind, failure.detail)
            state.turns += 1
            state.add(call.usage, call.cost_usd)
            state.cli_turns += call.cli_turns
            state.replayed = state.replayed or call.replayed
            messages.append({"role": "assistant", "content": call.content})

            if call.stop_reason == "tool_use":
                runs = await self.tools.execute(call.tool_uses, tool_ctx)
                state.tool_calls += len(runs)
                messages.append({"role": "user", "content": [r.result for r in runs]})
                continue

            output, error = self._final(call)
            if output is not None:
                return state.ok(output)
            if repaired:
                return state.fail("invalid_output", error)
            repaired = True
            messages.append({"role": "user", "content": REPAIR_PROMPT.format(error=error)})

    def _spec(self, messages: list[BetaMessageParam]) -> CallSpec:
        return CallSpec(
            agent=self.name,
            role=self.model_role,
            system=self.system,
            messages=list(messages),
            tools=[*self.tools.definitions(), *self.server_tools],
            output_model=self.output_model,
        )

    def _final(self, call: CallResult) -> tuple[OutputT | None, str]:
        if isinstance(call.parsed, self.output_model):
            return call.parsed, ""
        return None, call.parse_error or "no final answer in the response"


def _str(value: uuid.UUID | None) -> str | None:
    return str(value) if value is not None else None
