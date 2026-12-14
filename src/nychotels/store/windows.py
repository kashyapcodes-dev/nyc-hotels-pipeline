"""Transaction-local window settings the `v_queue_*` and aspect views read (`nychotels.*`).

Role: one helper per setting, so every reader that needs a window sets it the same way.
Views fall back to a default (730 review days, 14 refresh days) when it is unset.
"""

from __future__ import annotations

from sqlalchemy import Connection, text


def _set(conn: Connection, guc: str, days: int) -> Connection:
    conn.execute(text("SELECT set_config(:k, :d, true)"), {"k": guc, "d": str(days)})
    return conn


def with_review_window(conn: Connection, days: int) -> Connection:
    """`[reviews] window_days` for `v_queue_summary` and the aspect-sources view. Returns
    `conn` so a reader can chain."""
    return _set(conn, "nychotels.review_window_days", days)


def with_refresh_window(conn: Connection, days: int) -> Connection:
    """`[refresh] window_days` for `v_queue_reverify`."""
    return _set(conn, "nychotels.refresh_window_days", days)
