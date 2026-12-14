"""LLMClient: the only path to the Messages API, and the only place the SDK client is built.

One `call(spec)` = one assistant turn: model/effort/max_tokens from the role's config,
system prompt + tool definitions marked as a cache prefix, structured output through the
SDK parse helper, retries (`retry.py`), cassette (`cassette.py`), SDK OpenTelemetry spans
in content mode, cost. Every `stop_reason` is handled explicitly:

- `end_turn`, `tool_use` -> CallResult
- `pause_turn`           -> resend with the paused content appended (bounded)
- `max_tokens`           -> MaxTokensError
- `refusal`              -> RefusalError(category); content is not read
- anything else          -> UnexpectedStopError

Refusals: server-side fallbacks are on (`fallbacks="default"`) unless the role's model sets
`server_fallback = false` (some models have none), so the API re-runs a declined request on the
model's default fallback; a RefusalError means the model, or the whole chain, refused.
No sampling params, no forced tool_choice, no prefill, no thinking config (adaptive default).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any, Generic, Literal, Protocol, TypeVar

import anthropic
import httpx2
from anthropic.types.beta import (
    BetaContentBlockParam,
    BetaMessage,
    BetaMessageParam,
    BetaToolUnionParam,
    BetaToolUseBlock,
)
from opentelemetry.trace import Span
from pydantic import BaseModel, ValidationError

from nychotels.harness.cassette import Cassette, CassetteMiss, CassetteMode, CassetteTransport
from nychotels.harness.cost import Usage, cost_usd
from nychotels.harness.retry import with_retries
from nychotels.harness.tracing import TraceContent, content_policy, tracer_provider
from nychotels.settings import ModelRole, ModelSettings, Settings

FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_PAUSE_RESUMES = 4
_REPLAY_API_KEY = "cassette-replay"  # replay sends nothing; the SDK still wants a credential


CONTENT_ATTR_PREFIX = "nychotels.content."


def set_redacted_content(span: Span, key: str, text: str, redact: Callable[[str], str]) -> None:
    """The one way chat text reaches a span (spec 20): `redact` is applied before the attribute
    is set, so a caller cannot attach unredacted text. The `chat.turn` exporter denylist
    (`harness/tracing.py`) still strips every other message-content attribute."""
    span.set_attribute(CONTENT_ATTR_PREFIX + key, redact(text))


class LLMError(Exception):
    """A call finished without a usable turn. Carries what it cost."""

    def __init__(self, message: str, usage: Usage, cost_usd: float) -> None:
        super().__init__(message)
        self.usage = usage
        self.cost_usd = cost_usd


class RefusalError(LLMError):
    def __init__(self, category: str | None, usage: Usage, cost_usd: float) -> None:
        super().__init__(f"model refused (category={category})", usage, cost_usd)
        self.category = category


class MaxTokensError(LLMError):
    pass


class UnexpectedStopError(LLMError):
    pass


# Covariant: a spec or result for a specific output model is also one for `BaseModel`, which is
# what the untyped `LLM` protocol and its fakes use.
_T_co = TypeVar("_T_co", bound=BaseModel, covariant=True, default=BaseModel)


@dataclass(frozen=True)
class CallSpec(Generic[_T_co]):
    """One request. A dataclass, not pydantic: it holds SDK TypedDicts, which must not be re-validated."""

    agent: str  # names the caller in errors (e.g. CassetteMiss)
    role: ModelRole
    system: str
    messages: Sequence[BetaMessageParam]
    tools: Sequence[BetaToolUnionParam] = ()  # client tool definitions + server tools
    output_model: type[_T_co] | None = None
    # What the span keeps of prompt/completion text (tracing.py): all, lengths only, or nothing.
    trace_content: TraceContent = "full"


@dataclass(frozen=True)
class CallResult(Generic[_T_co]):
    parsed: _T_co | None  # set on end_turn when output_model validated
    parse_error: str | None  # set on end_turn when it did not
    content: list[BetaContentBlockParam]  # the assistant turn, ready to append to messages
    tool_uses: list[BetaToolUseBlock]
    stop_reason: Literal["end_turn", "tool_use"]
    usage: Usage
    cost_usd: float
    latency_ms: int
    model: str
    replayed: bool
    # `claude -p` only: the CLI's own turn count. Its WebSearch runs inside the call and is not
    # in `tool_calls` or `web_search_requests`; a schema call with no search is 2 turns.
    cli_turns: int = 0


class LLM(Protocol):
    def model_for(self, role: ModelRole) -> str: ...

    async def call(self, spec: CallSpec) -> CallResult: ...


def build_request[T: BaseModel](
    spec: CallSpec[T], cfg: ModelSettings, messages: Sequence[BetaMessageParam] | None = None
) -> dict[str, Any]:
    """The keyword arguments of one Messages API `parse` call, as a pure function of the spec and
    the role's model settings (`messages` replaces `spec.messages` when a paused turn is resumed).
    Everything that decides the request bytes is here: no sampling params, no forced tool_choice,
    no prefill, no thinking config; one cache breakpoint on the system prompt."""
    return {
        "model": cfg.model,
        "max_tokens": cfg.max_tokens,
        # Stable per agent: tools render before system, so this one breakpoint caches both.
        "system": [{"type": "text", "text": spec.system, "cache_control": {"type": "ephemeral"}}],
        "messages": list(spec.messages if messages is None else messages),
        "tools": list(spec.tools) if spec.tools else anthropic.omit,
        "output_config": {"effort": cfg.effort},
        "output_format": spec.output_model if spec.output_model else anthropic.omit,
        "fallbacks": "default" if cfg.server_fallback else anthropic.omit,
        "betas": [FALLBACK_BETA] if cfg.server_fallback else anthropic.omit,
    }


class LLMClient:
    def __init__(
        self,
        settings: Settings,
        *,
        cassette: Cassette | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self.replaying = cassette is not None and cassette.mode is CassetteMode.REPLAY
        http_client = None
        if cassette is not None and cassette.mode is not CassetteMode.OFF:
            inner = None if self.replaying else (transport or httpx2.AsyncHTTPTransport())
            http_client = anthropic.DefaultAsyncHttpxClient(
                transport=CassetteTransport(cassette, inner)
            )
        elif transport is not None:
            http_client = anthropic.DefaultAsyncHttpxClient(transport=transport)
        self._client = anthropic.AsyncAnthropic(
            api_key=_REPLAY_API_KEY if self.replaying else None,
            max_retries=0,  # retry.py owns retries
            timeout=settings.harness.retry.attempt_timeout_s,
            http_client=http_client,
            open_telemetry={
                "tracer_provider": tracer_provider(),
                "traces": {"content_mode": "content"},
            },
        )

    def model_for(self, role: ModelRole) -> str:
        """Configured model id for a role (the run row records it before the first call)."""
        return self.settings.model_settings(role).model

    async def close(self) -> None:
        await self._client.close()

    async def call[T: BaseModel](self, spec: CallSpec[T]) -> CallResult[T]:
        start = time.monotonic()
        model = self.settings.model_settings(spec.role).model
        messages: list[BetaMessageParam] = list(spec.messages)
        usage = Usage()
        content: list[BetaContentBlockParam] = []
        for _ in range(MAX_PAUSE_RESUMES + 1):
            try:
                msg, parse_error = await with_retries(
                    partial(self._send, spec, messages), self.settings.harness.retry
                )
            except CassetteMiss as e:
                raise CassetteMiss(e.key, spec.agent) from None
            model = msg.model
            usage = usage + _usage(msg)
            cost = self._cost(model, usage)
            if msg.stop_reason == "refusal":
                category = msg.stop_details.category if msg.stop_details else None
                raise RefusalError(category, usage, cost)
            turn = [_to_param(b) for b in msg.content]
            content.extend(turn)
            match msg.stop_reason:
                case "pause_turn":
                    paused: BetaMessageParam = {"role": "assistant", "content": turn}
                    messages = [*messages, paused]
                    continue
                case "end_turn" | "tool_use" as reason:
                    parsed = getattr(msg, "parsed_output", None)
                    return CallResult(
                        parsed=parsed if reason == "end_turn" else None,
                        parse_error=parse_error if reason == "end_turn" else None,
                        content=content,
                        tool_uses=[b for b in msg.content if isinstance(b, BetaToolUseBlock)],
                        stop_reason=reason,
                        usage=usage,
                        cost_usd=cost,
                        latency_ms=int((time.monotonic() - start) * 1000),
                        model=model,
                        replayed=self.replaying,
                    )
                case "max_tokens":
                    raise MaxTokensError(f"hit max_tokens for role {spec.role}", usage, cost)
                case other:
                    raise UnexpectedStopError(f"unexpected stop_reason {other!r}", usage, cost)
        raise UnexpectedStopError(
            f"still paused after {MAX_PAUSE_RESUMES} resumes", usage, self._cost(model, usage)
        )

    def _cost(self, model: str, usage: Usage) -> float:
        return 0.0 if self.replaying else cost_usd(model, usage, self.settings.pricing)

    async def _send[T: BaseModel](
        self, spec: CallSpec[T], messages: list[BetaMessageParam]
    ) -> tuple[BetaMessage, str | None]:
        """One HTTP request. Returns the message and, if the typed output failed validation,
        the error (the raw message is kept so the agent can ask for a repair)."""
        cfg = self.settings.model_settings(spec.role)
        with content_policy(spec.trace_content):
            raw = await self._client.beta.messages.with_raw_response.parse(
                **build_request(spec, cfg, messages)
            )
        try:
            return await raw.parse(), None
        except ValidationError as e:
            return BetaMessage.model_validate(raw.http_response.json()), str(e)


def _usage(msg: BetaMessage) -> Usage:
    u = msg.usage
    return Usage(
        input_tokens=u.input_tokens,
        output_tokens=u.output_tokens,
        cache_read_tokens=u.cache_read_input_tokens or 0,
        cache_write_tokens=u.cache_creation_input_tokens or 0,
        web_search_requests=u.server_tool_use.web_search_requests if u.server_tool_use else 0,
    )


def _to_param(block: object) -> BetaContentBlockParam:
    """Response block -> request param, unchanged (thinking blocks must round-trip as-is)."""
    assert isinstance(block, anthropic.BaseModel)
    return block.to_dict(mode="json")  # type: ignore[return-value]  # same wire shape
