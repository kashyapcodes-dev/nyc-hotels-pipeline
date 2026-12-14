"""Logs are JSON lines carrying the trace and the bound run/hotel ids."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
import structlog

from nychotels.harness.tracing import span
from nychotels.obs.logging import bound, get_logger, init_logging


@pytest.fixture(autouse=True)
def _restore() -> Iterator[None]:
    yield
    structlog.reset_defaults()


def test_json_lines_with_ids_even_for_loggers_made_before_init(
    tmp_path: Path, spans: object
) -> None:
    log = get_logger("early")  # modules do this at import
    path = tmp_path / "logs" / "p.jsonl"
    init_logging(path)
    with span("x"), bound(pipeline_run_id="r1", hotel_id="h1"):
        log.info("task_finished", status="succeeded")
    line = json.loads(path.read_text())
    assert (line["event"], line["pipeline_run_id"], line["hotel_id"]) == (
        "task_finished",
        "r1",
        "h1",
    )
    assert len(line["trace_id"]) == 32 and len(line["span_id"]) == 16
