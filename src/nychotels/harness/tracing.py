"""Tracing: the one global OpenTelemetry TracerProvider and the `span()` helper (architecture §9).

`init_tracing()` runs once per process, before the first SDK call. Spans export over
OTLP/HTTP to Langfuse when LANGFUSE_BASE_URL, LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY
are all set (auth built from the keys), otherwise to `var/logs/spans.jsonl`.
LLM spans (`anthropic.messages.create`) come from the Anthropic SDK; this module only
adds our own `nychotels.*`-attributed spans around them. `grouped()` stamps Langfuse's
session, trace name and tags on every span started inside it, the SDK's included (nested
groups merge their tags). Per-call content policy (`content_policy()`, set by the LLM client
from `CallSpec.trace_content`): `full` exports prompts and completions as the SDK emits them,
`redacted` keeps each content attribute but replaces its text with its length, `none` drops
them. Every span also carries the tag `env:dev|prod` (spec 24, from `init_tracing(env=...)`, `dev` when
not given) and the resource attribute `deployment.environment`.

Denylist (spec 19): every span of a trace named in `CONTENT_FREE_TRACES` (`chat.turn`) loses
its message-content attributes and exception text (`DENYLIST_KEYS`, `DENYLIST_PREFIXES`) at
export, whatever its content policy: chat text reaches a span only through spec 20's hook (`llm.set_redacted_content`).
"""

from __future__ import annotations

import json
import os
from base64 import b64encode
from collections.abc import Generator, Sequence
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Literal, cast

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace import Span as SdkSpan
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Span, Status, StatusCode
from opentelemetry.util.types import Attributes, AttributeValue

from nychotels.paths import PROJECT_ROOT

DEFAULT_SPANS_FILE = PROJECT_ROOT / "var" / "logs" / "spans.jsonl"
ATTR_PREFIX = "nychotels."
TRACER_NAME = "nychotels"

_provider: TracerProvider | None = None  # the only module-level mutable state in harness


TraceContent = Literal["full", "redacted", "none"]
TAGS_KEY = "langfuse.trace.tags"
CONTENT_KEYS = frozenset(
    {
        "gen_ai.input.messages",
        "gen_ai.output.messages",
        "gen_ai.system_instructions",
        "gen_ai.tool.call.arguments",
    }
)

# Traces whose spans never export content (spec 19): user, assistant and tool text stays local.
CONTENT_FREE_TRACES = frozenset({"chat.turn"})
TRACE_NAME_KEY = "langfuse.trace.name"
DENYLIST_KEYS = CONTENT_KEYS | {
    "gen_ai.prompt",
    "gen_ai.completion",
    "gen_ai.tool.call.result",
    "input.value",
    "output.value",
    "langfuse.observation.input",
    "langfuse.observation.output",
    "exception.message",
    "exception.stacktrace",
}
DENYLIST_PREFIXES = ("gen_ai.prompt.", "gen_ai.completion.", "gen_ai.input.", "gen_ai.output.")

_grouping: ContextVar[dict[str, AttributeValue] | None] = ContextVar("grouping", default=None)
_content_policy: ContextVar[TraceContent] = ContextVar("content_policy", default="full")


@contextmanager
def content_policy(policy: TraceContent) -> Generator[None]:
    """Spans started inside export their prompt/completion content per `policy`."""
    token = _content_policy.set(policy)
    try:
        yield
    finally:
        _content_policy.reset(token)


def _scrub(
    attrs: Attributes, policy: TraceContent, denylist: bool = False
) -> dict[str, AttributeValue]:
    out: dict[str, AttributeValue] = {}
    for key, value in (attrs or {}).items():
        if denylist and (key in DENYLIST_KEYS or key.startswith(DENYLIST_PREFIXES)):
            continue
        if key not in CONTENT_KEYS:
            out[key] = value
        elif policy == "redacted":
            out[key] = f"[redacted {len(str(value))} chars]"
    return out


class _SpanPolicy(SpanProcessor):
    """Stamps grouping, tags and the content policy on start; strips content on end, then
    hands the span to the exporting processor."""

    def __init__(self, inner: SpanProcessor, env_tag: str | None) -> None:
        self.inner = inner
        self.env_tag = env_tag

    def on_start(self, span: Span, parent_context: Context | None = None) -> None:
        # Langfuse reads these per span, so each span needs them, not only the root.
        attrs = dict(_grouping.get() or {})
        if self.env_tag:
            attrs[TAGS_KEY] = _merge_tags(_tags_of(attrs), (self.env_tag,))
        if attrs:
            span.set_attributes(attrs)
        policy = _content_policy.get()
        if policy != "full":
            span.set_attribute(ATTR_PREFIX + "trace_content", policy)
        self.inner.on_start(cast(SdkSpan, span), parent_context)

    def on_end(self, span: ReadableSpan) -> None:
        attrs = span.attributes or {}
        policy = attrs.get(ATTR_PREFIX + "trace_content")
        if attrs.get(TRACE_NAME_KEY) in CONTENT_FREE_TRACES:
            span = _scrubbed_copy(span, "none", denylist=True)
        elif policy in ("redacted", "none"):
            span = _scrubbed_copy(span, policy)
        self.inner.on_end(span)

    def shutdown(self) -> None:
        self.inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.inner.force_flush(timeout_millis)


def _scrubbed_copy(
    span: ReadableSpan, policy: TraceContent, denylist: bool = False
) -> ReadableSpan:
    events = [
        Event(e.name, _scrub(e.attributes, policy, denylist), e.timestamp) for e in span.events
    ]
    return ReadableSpan(
        name=span.name,
        context=span.get_span_context(),
        parent=span.parent,
        resource=span.resource,
        attributes=_scrub(span.attributes, policy, denylist),
        events=events,
        links=span.links,
        kind=span.kind,
        status=span.status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


def _tags_of(attrs: dict[str, AttributeValue]) -> tuple[str, ...]:
    value = attrs.get(TAGS_KEY)
    return (
        tuple(str(t) for t in value)
        if isinstance(value, Sequence) and not isinstance(value, str)
        else ()
    )


def _merge_tags(*groups: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(t for g in groups for t in g))


@contextmanager
def grouped(session_id: str, trace_name: str, tags: Sequence[str]) -> Generator[None]:
    """Spans started here belong to this Langfuse session and trace name, with these tags
    (added to the tags of any enclosing group)."""
    outer = _grouping.get() or {}
    token = _grouping.set(
        {
            "langfuse.session.id": session_id,
            "langfuse.trace.name": trace_name,
            TAGS_KEY: _merge_tags(_tags_of(outer), tags),
        }
    )
    try:
        yield
    finally:
        _grouping.reset(token)


class JsonlSpanExporter(SpanExporter):
    """Appends one JSON object per finished span to a local file."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            for s in spans:
                f.write(json.dumps(_span_record(s), default=str) + "\n")
        return SpanExportResult.SUCCESS


def _span_record(s: ReadableSpan) -> dict[str, object]:
    ctx = s.get_span_context()
    return {
        "name": s.name,
        "trace_id": f"{ctx.trace_id:032x}" if ctx else None,
        "span_id": f"{ctx.span_id:016x}" if ctx else None,
        "parent_span_id": f"{s.parent.span_id:016x}" if s.parent else None,
        "start_ns": s.start_time,
        "end_ns": s.end_time,
        "status": s.status.status_code.name,
        "attributes": dict(s.attributes or {}),
        "events": [{"name": e.name, "attributes": dict(e.attributes or {})} for e in s.events],
    }


def env_exporter(spans_file: Path | None = None) -> SpanExporter:
    """Langfuse over OTLP/HTTP when its three env vars are set, else the JSONL file."""
    base = os.environ.get("LANGFUSE_BASE_URL")
    public = os.environ.get("LANGFUSE_PUBLIC_KEY")
    secret = os.environ.get("LANGFUSE_SECRET_KEY")
    if not (base and public and secret):
        return JsonlSpanExporter(spans_file or DEFAULT_SPANS_FILE)
    token = b64encode(f"{public}:{secret}".encode()).decode()
    return OTLPSpanExporter(
        endpoint=f"{base.rstrip('/')}/api/public/otel/v1/traces",
        headers={
            "Authorization": f"Basic {token}",
            "x-langfuse-ingestion-version": "4",  # show new traces and sessions right away
        },
    )


def init_tracing(
    service_name: str,
    *,
    spans_file: Path | None = None,
    exporter: SpanExporter | None = None,
    env: str | None = None,
) -> TracerProvider:
    """Register the global TracerProvider (idempotent) and return it.

    `exporter` overrides the env-based choice (tests pass an in-memory one); `env`
    (`dev` or `prod`, default `dev`) becomes the tag `env:<env>` on every span and the resource
    attribute `deployment.environment`."""
    global _provider
    if _provider is not None:
        return _provider
    if exporter is None:
        exporter = env_exporter(spans_file)
    env = env or "dev"
    provider = TracerProvider(
        resource=Resource.create({"service.name": service_name, "deployment.environment": env})
    )
    provider.add_span_processor(_SpanPolicy(BatchSpanProcessor(exporter), f"env:{env}"))
    trace.set_tracer_provider(provider)
    _provider = provider
    return provider


def shutdown_tracing() -> None:
    """Flush and stop the exporter. Call before the process exits."""
    if _provider is not None:
        _provider.shutdown()


def tracer_provider() -> trace.TracerProvider:
    return _provider or trace.get_tracer_provider()


@contextmanager
def span(name: str, **attrs: AttributeValue | None) -> Generator[Span]:
    """Start a child span; keyword attributes are recorded as `nychotels.<key>` (None skipped)."""
    tracer = tracer_provider().get_tracer(TRACER_NAME)
    with tracer.start_as_current_span(name) as s:
        set_attrs(s, **attrs)
        try:
            yield s
        except BaseException as e:
            s.set_status(Status(StatusCode.ERROR, type(e).__name__))
            raise


def start_detached(name: str, parent: Span | None = None, **attrs: AttributeValue | None) -> Span:
    """A span the caller ends. No parent means a new trace. Enter it with `resume()`, as often
    as needed: one trace can then cover work done in several sittings."""
    context = Context() if parent is None else trace.set_span_in_context(parent, Context())
    s = tracer_provider().get_tracer(TRACER_NAME).start_span(name, context=context)
    set_attrs(s, **attrs)
    return s


def resume(s: Span) -> AbstractContextManager[Span]:
    """Make a detached span current without ending it on exit."""
    return trace.use_span(s, end_on_exit=False)


def mark_error(s: Span, message: str) -> None:
    """Flag a span as an error (Langfuse level ERROR) without raising."""
    s.set_status(Status(StatusCode.ERROR, message))


def set_attrs(s: Span, **attrs: AttributeValue | None) -> None:
    for key, value in attrs.items():
        if value is not None:
            s.set_attribute(ATTR_PREFIX + key, value)


def set_current_attrs(**attrs: AttributeValue | None) -> None:
    """`set_attrs` on whichever span is current (no-op outside one)."""
    set_attrs(trace.get_current_span(), **attrs)


def current_trace_id() -> str | None:
    ctx = trace.get_current_span().get_span_context()
    return f"{ctx.trace_id:032x}" if ctx.is_valid else None


def current_span_id() -> str | None:
    ctx = trace.get_current_span().get_span_context()
    return f"{ctx.span_id:016x}" if ctx.is_valid else None


def trace_url(trace_id: str, base_url: str | None) -> str | None:
    """Link to a trace in Langfuse. Pass `settings.runtime.langfuse_public_base_url`
    (LANGFUSE_PUBLIC_BASE_URL, the project URL, e.g. http://localhost:3001/project/<id>);
    None when unset."""
    return f"{base_url.rstrip('/')}/traces/{trace_id}" if base_url else None


def session_url(session_id: str, base_url: str | None) -> str | None:
    """Link to a Langfuse session (one pipeline run); None without the project URL."""
    return f"{base_url.rstrip('/')}/sessions/{session_id}" if base_url else None
