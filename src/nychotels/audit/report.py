"""`hotels audit report`: the three `ops` views as markdown tables or JSON (spec 12).

Read-only. The numbers are for people (and the later dashboard / retro, which may only
propose); nothing here feeds prompts, config or policy.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, NamedTuple

from sqlalchemy import Engine

from nychotels.store.audit_repo import AuditRepo, OpsView


class ViewSpec(NamedTuple):
    view: OpsView
    title: str


VIEWS = {
    "batch_kpis": ViewSpec(OpsView.BATCH_KPIS, "Batch KPIs"),
    "field_interventions": ViewSpec(OpsView.FIELD_INTERVENTIONS, "Field interventions"),
    "domain_corrections": ViewSpec(OpsView.DOMAIN_CORRECTIONS, "Domain corrections"),
}


def collect(engine: Engine, batch: str | None = None) -> dict[str, list[dict[str, Any]]]:
    with engine.connect() as conn:
        repo = AuditRepo(conn)
        return {name: repo.report(spec.view, batch) for name, spec in VIEWS.items()}


def _cell(v: Any) -> str:
    if v is None:
        return "-"
    return f"{v:g}" if isinstance(v, Decimal) else str(v)


def table(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "_no rows_"
    cols = list(rows[0])
    lines = ["| " + " | ".join(cols) + " |", "|" + "|".join("---" for _ in cols) + "|"]
    lines += ["| " + " | ".join(_cell(r[c]) for c in cols) + " |" for r in rows]
    return "\n".join(lines)


def to_markdown(data: dict[str, list[dict[str, Any]]]) -> str:
    return "\n\n".join(f"## {VIEWS[k].title}\n\n{table(rows)}" for k, rows in data.items())


def to_json(data: dict[str, list[dict[str, Any]]]) -> str:
    def default(o: object) -> Any:
        return float(o) if isinstance(o, Decimal) else str(o)

    return json.dumps(data, indent=2, default=default)
