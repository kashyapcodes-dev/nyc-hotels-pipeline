"""Review actions and read model (spec 07): how a person resolves the review queue.

- `models`: `ReviewError`, `Resolution`, `Regated`, `ItemView`.
- `deps`: `ReviewDeps` wiring, `check_serve`, `ServeRefused`.
- `queries`: the read side (open items, one item's view, the one-line summary).
- `actions`: the writes (approve, correct, research again, reject hotel, retry, hint, note, station).

The public API is re-exported here (`__all__`), so callers keep `from nychotels.pipeline import review`.
"""

from __future__ import annotations

from nychotels.pipeline.review.actions import (
    MAX_LINKS,
    RUN_HINT,
    accept_station,
    apply_note,
    approve,
    correct,
    deactivate_hint,
    reason_tag,
    record_view,
    reject_hotel,
    research_again,
    retry_task,
    value_line,
)
from nychotels.pipeline.review.deps import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    ReviewDeps,
    ServeRefused,
    check_serve,
)
from nychotels.pipeline.review.models import (
    ItemView,
    Regated,
    Resolution,
    ReviewError,
)
from nychotels.pipeline.review.queries import (
    OFFICIAL_URL,
    field_of,
    open_items,
    split_official,
    summarize,
    view,
)

__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "MAX_LINKS",
    "OFFICIAL_URL",
    "RUN_HINT",
    "ItemView",
    "Regated",
    "Resolution",
    "ReviewDeps",
    "ReviewError",
    "ServeRefused",
    "accept_station",
    "apply_note",
    "approve",
    "check_serve",
    "correct",
    "deactivate_hint",
    "field_of",
    "open_items",
    "reason_tag",
    "record_view",
    "reject_hotel",
    "research_again",
    "retry_task",
    "split_official",
    "summarize",
    "value_line",
    "view",
]
