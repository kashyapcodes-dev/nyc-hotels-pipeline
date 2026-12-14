"""Who/why context for the claim audit trigger (spec 12).

`audit.log_claim_change()` reads transaction-local settings; callers (gate, worker, review)
set them once at transaction start. Unset values become NULL, actor falls back to 'system'.
"""

from __future__ import annotations

from sqlalchemy import Connection, text

_SET = text("SELECT set_config(:name, :value, true)")


def set_context(
    conn: Connection,
    *,
    actor: str | None = None,
    trace_id: str | None = None,
    decision_id: int | None = None,
    scoring_version: str | None = None,
) -> None:
    """Set the audit context for the rest of this transaction (only the values given)."""
    given = {
        "actor": actor,
        "trace_id": trace_id,
        "decision_id": None if decision_id is None else str(decision_id),
        "scoring_version": scoring_version,
    }
    for name, value in given.items():
        if value is not None:
            conn.execute(_SET, {"name": f"nychotels.{name}", "value": value})
