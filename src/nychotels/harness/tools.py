"""Client tools: definition, strict schema, and execution of one turn's tool_use blocks.

A `Tool` is a name, description, pydantic args model, handler and trust level. Handlers
get their dependencies by closure (a tool factory captures the fetcher, etc.) and the
run's `ToolContext`. Output of `trust="untrusted_output"` tools always goes through
`untrusted.wrap()`. A failing tool (bad args, unknown name, handler exception) becomes a
`tool_result` with `is_error: true`; it never escapes the agent loop.
"""

from __future__ import annotations

import asyncio
import inspect
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import anthropic
from anthropic.types.beta import BetaToolParam, BetaToolResultBlockParam, BetaToolUseBlock
from pydantic import BaseModel, ValidationError

from nychotels.harness import untrusted
from nychotels.harness.tracing import span

type Trust = Literal["trusted", "untrusted_output"]


@dataclass(frozen=True)
class ToolContext:
    """Who is calling: passed to every handler (e.g. to tag snapshots with the run id)."""

    agent_run_id: uuid.UUID
    hotel_id: uuid.UUID | None
    task_id: uuid.UUID | None


@dataclass(frozen=True)
class ToolOutput:
    text: str
    source_url: str | None = None  # shown in the untrusted wrapper


type ToolReturn = str | ToolOutput
type Handler[ArgsT] = Callable[[ArgsT, ToolContext], ToolReturn | Awaitable[ToolReturn]]


@dataclass(frozen=True)
class Tool[ArgsT: BaseModel]:
    name: str
    description: str
    args_model: type[ArgsT]
    handler: Handler[ArgsT]
    trust: Trust = "trusted"

    def definition(self) -> BetaToolParam:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": anthropic.transform_schema(self.args_model),
            "strict": True,
        }


@dataclass(frozen=True)
class ToolRun:
    result: BetaToolResultBlockParam
    is_error: bool


class ToolRegistry:
    def __init__(
        self,
        tools: Sequence[Tool[Any]] = (),
        *,
        untrusted_max_chars: int,
        span_prefix: str = "tool.",  # the chat names its tool spans `chat.tool.<name>`
    ) -> None:
        names = [t.name for t in tools]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate tool names: {names}")
        self._tools = {t.name: t for t in tools}
        self.untrusted_max_chars = untrusted_max_chars
        self.span_prefix = span_prefix

    def __len__(self) -> int:
        return len(self._tools)

    def definitions(self) -> list[BetaToolParam]:
        return [t.definition() for t in self._tools.values()]

    async def execute(self, calls: Sequence[BetaToolUseBlock], ctx: ToolContext) -> list[ToolRun]:
        """Run every call (async handlers concurrently); results keep the calls' order."""
        return list(await asyncio.gather(*(self._run_one(c, ctx) for c in calls)))

    async def _run_one(self, call: BetaToolUseBlock, ctx: ToolContext) -> ToolRun:
        with span(f"{self.span_prefix}{call.name}", tool=call.name, tool_use_id=call.id) as s:
            try:
                text = await self._invoke(call, ctx)
            except Exception as e:  # any tool failure is reported to the model, not raised
                s.set_attribute("nychotels.tool.is_error", True)
                s.record_exception(e)
                return ToolRun(_result(call.id, f"{type(e).__name__}: {e}", True), True)
            return ToolRun(_result(call.id, text, False), False)

    async def _invoke(self, call: BetaToolUseBlock, ctx: ToolContext) -> str:
        tool = self._tools.get(call.name)
        if tool is None:
            raise LookupError(f"unknown tool {call.name!r}")
        try:
            args = tool.args_model.model_validate(call.input)
        except ValidationError as e:
            raise ValueError(f"invalid arguments: {e.errors(include_url=False)}") from e
        out = tool.handler(args, ctx)
        if inspect.isawaitable(out):
            out = await out
        result = out if isinstance(out, ToolOutput) else ToolOutput(text=out)
        if tool.trust == "untrusted_output":
            return untrusted.wrap(
                result.text, result.source_url, max_chars=self.untrusted_max_chars
            )
        return result.text


def _result(tool_use_id: str, text: str, is_error: bool) -> BetaToolResultBlockParam:
    block: BetaToolResultBlockParam = {
        "type": "tool_result",
        "tool_use_id": tool_use_id,
        "content": text,
    }
    if is_error:
        block["is_error"] = True
    return block
