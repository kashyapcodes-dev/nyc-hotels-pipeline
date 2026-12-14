"""Span policy (F21): per-call content control, tag merging, env tag. In-memory, no network."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from nychotels.harness.tracing import _SpanPolicy, content_policy, grouped

PROMPT = "secret prompt text"


@pytest.fixture
def setup() -> Iterator[tuple[TracerProvider, InMemorySpanExporter]]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(_SpanPolicy(SimpleSpanProcessor(exporter), env_tag="env:test"))
    yield provider, exporter
    provider.shutdown()


def _llm_span(provider: TracerProvider) -> None:
    with provider.get_tracer("t").start_as_current_span("llm") as s:
        s.set_attribute("gen_ai.input.messages", PROMPT)
        s.set_attribute("gen_ai.usage.input_tokens", 7)
        s.add_event("e", {"gen_ai.output.messages": PROMPT})


def _export(
    policy: str, setup: tuple[TracerProvider, InMemorySpanExporter]
) -> tuple[dict[str, Any], dict[str, Any]]:
    provider, exporter = setup
    with content_policy(policy):  # type: ignore[arg-type]
        _llm_span(provider)
    (span,) = exporter.get_finished_spans()
    return dict(span.attributes or {}), dict(span.events[0].attributes or {})


def test_full_keeps_content(setup) -> None:
    attrs, event = _export("full", setup)
    assert attrs["gen_ai.input.messages"] == PROMPT
    assert event["gen_ai.output.messages"] == PROMPT


def test_redacted_keeps_length_only(setup) -> None:
    attrs, event = _export("redacted", setup)
    assert attrs["gen_ai.input.messages"] == f"[redacted {len(PROMPT)} chars]"
    assert PROMPT not in str(event)
    assert attrs["gen_ai.usage.input_tokens"] == 7


def test_none_drops_content(setup) -> None:
    attrs, event = _export("none", setup)
    assert "gen_ai.input.messages" not in attrs
    assert "gen_ai.output.messages" not in event
    assert attrs["gen_ai.usage.input_tokens"] == 7


def test_tags_merge_across_nested_groups_and_env_tag(setup) -> None:
    provider, exporter = setup
    with grouped("s", "outer", ["a", "b"]), grouped("s", "inner", ["b", "c"]):
        _llm_span(provider)
    (span,) = exporter.get_finished_spans()
    assert (span.attributes or {})["langfuse.trace.tags"] == ("a", "b", "c", "env:test")
