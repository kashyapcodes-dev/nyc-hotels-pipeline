"""`hotels harness smoke --replay`: the committed cassette drives the echo agent, no network."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx2
import pytest
from conftest import flushed
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from nychotels.harness.agent import Failed, Ok
from nychotels.harness.smoke import EchoOut, run_smoke
from nychotels.settings import load_settings


def test_smoke_replay(spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    result, log = asyncio.run(run_smoke(load_settings(), replay=True))

    assert isinstance(result, Ok) and result.output == EchoOut(echoed="hello from nychotels")
    assert result.cost_usd == 0.0 and result.turns == 2
    (end,) = log.finished.values()
    assert end.output_summary["replayed"] is True and end.tool_calls == 1

    finished = flushed(spans)
    (agent,) = [s for s in finished if s.name == "agent.echo"]
    assert agent.context is not None
    agent_span_id = agent.context.span_id
    children = [s.name for s in finished if s.parent and s.parent.span_id == agent_span_id]
    assert children.count("anthropic.messages.create") == 2 and "tool.echo" in children
    assert f"{agent.context.trace_id:032x}" == result.trace_id


def test_failed_live_run_keeps_committed_cassette(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    committed = tmp_path / "smoke"
    committed.mkdir()
    (committed / "old.json").write_text("{}")
    api = httpx2.MockTransport(lambda r: httpx2.Response(400, json={"type": "error"}))

    result, _ = asyncio.run(
        run_smoke(load_settings(), replay=False, cassette_dir=committed, transport=api)
    )

    assert isinstance(result, Failed) and result.kind == "api_error"
    assert [p.name for p in committed.iterdir()] == ["old.json"]
    assert list(tmp_path.iterdir()) == [committed]  # staging dir cleaned up
