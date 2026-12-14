"""Structured JSON logs (architecture §9), correlated with traces.

Every line carries `trace_id` and `span_id` from the current span, plus whatever is bound
with `bound()` (`pipeline_run_id`, `hotel_id`). Log ids, statuses and counts only: never
keys, page bodies, evidence excerpts or exception messages (they can quote a page).
Lines go to stderr and, once `init_logging(path)` ran, to that file.
"""

from __future__ import annotations

import sys
from collections.abc import MutableMapping
from pathlib import Path
from typing import Any, TextIO

import structlog

from nychotels.harness.tracing import current_span_id, current_trace_id

bound = structlog.contextvars.bound_contextvars  # `with bound(hotel_id=...):`


def _trace_ids(
    _logger: Any, _method: str, event: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    event["trace_id"] = current_trace_id()
    event["span_id"] = current_span_id()
    return event


class _Tee:
    def __init__(self, path: Path | None) -> None:
        self.file: TextIO | None = None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.file = path.open("a", encoding="utf-8")

    def msg(self, message: str) -> None:
        print(message, file=sys.stderr, flush=True)
        if self.file is not None:
            print(message, file=self.file, flush=True)

    debug = info = warning = error = critical = exception = msg


_PROCESSORS: list[Any] = [
    structlog.contextvars.merge_contextvars,
    structlog.processors.add_log_level,
    structlog.processors.TimeStamper(fmt="iso", utc=True),
    _trace_ids,
    structlog.processors.JSONRenderer(sort_keys=True),
]


def init_logging(path: Path | None = None) -> None:
    sink = _Tee(path)
    structlog.configure(
        processors=_PROCESSORS,
        logger_factory=lambda *_: sink,
        cache_logger_on_first_use=False,
    )


def get_logger(name: str) -> Any:
    # initial values keep the proxy lazy: `bind()` here would freeze the default config
    return structlog.get_logger(module=name)
