"""Retro signals: fixed SQL over one batch's structured history, returning `Signal` records.

Reads only: `audit.review_events` (action columns, reason tag, auto-class; never `note`),
`ops.v_batch_kpis`, `pipeline.tasks`, `pipeline.agent_runs` (role, status, cost, trace id; never
`error`), `core.hotels` (batch membership), and `evals/results/latest.json`. The per-domain
signal joins `evidence.claims` -> `snapshots` -> `sources` for the source *domain* only: no
claim value, excerpt or page text is selected, and no signal carries a hotel name or URL.
Ids derive from kind + subject + batch, so a rerun on the same data gives the same ids. A signal
other than the KPI one is emitted only when its count reaches `[retro] min_count`.
"""

from __future__ import annotations

import json
import subprocess
from collections import defaultdict
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, text

from nychotels.agents.retro.schemas import Signal
from nychotels.domain.base import FrozenModel
from nychotels.paths import REPO_ROOT
from nychotels.settings import RetroSettings

MAX_TRACES = 5
EVAL_RESULTS = REPO_ROOT / "evals" / "results" / "latest.json"


class SuiteResult(FrozenModel):
    pass_rate: float
    threshold: float
    ok: bool


type EvalResults = dict[str, SuiteResult]


def _num(v: Any) -> float | None:
    return None if v is None else float(v) if isinstance(v, Decimal | int | float) else None


def _traces(items: Sequence[str]) -> list[str]:
    return sorted({t for t in items if t})[:MAX_TRACES]


def compute(
    conn: Connection,
    batch: str,
    cfg: RetroSettings,
    evals: tuple[EvalResults, EvalResults | None] | None = None,
) -> list[Signal]:
    """All signals for `batch`, sorted by id. `evals` = (current, previous committed) results."""
    out = [
        *kpi(conn, batch),
        *domain_overrides(conn, batch, cfg.min_count),
        *field_signals(conn, batch, cfg.min_count),
        *escalations(conn, batch, cfg.min_count),
        *cost_outliers(conn, batch, cfg.min_count, cfg.cost_outlier_x),
        *(eval_signals(*evals) if evals else []),
    ]
    return sorted(out, key=lambda s: s.id)


# --------------------------------------------------------------------------- #
# KPIs
# --------------------------------------------------------------------------- #
_KPI_COLS = (
    "hotels, published, human_claims, human_claims_per_published, review_rows_per_hotel,"
    " first_pass_publish_rate, median_review_minutes"
)


def _kpi_row(conn: Connection, batch: str) -> dict[str, Any] | None:
    row = (
        conn.execute(
            text(f"SELECT {_KPI_COLS} FROM ops.v_batch_kpis WHERE seed_batch = :b"), {"b": batch}
        )
        .mappings()
        .first()
    )
    return None if row is None else dict(row)


def _fmt(row: dict[str, Any]) -> str:
    return "; ".join(f"{k}={_num(v)}" for k, v in row.items())


def kpi(conn: Connection, batch: str) -> list[Signal]:
    row = _kpi_row(conn, batch)
    if row is None:
        return []
    previous = conn.execute(
        text(
            "SELECT seed_batch FROM core.hotels WHERE seed_batch IS NOT NULL"
            " GROUP BY seed_batch"
            " HAVING min(created_at) < (SELECT min(created_at) FROM core.hotels"
            "                           WHERE seed_batch = :b)"
            " ORDER BY min(created_at) DESC LIMIT 1"
        ),
        {"b": batch},
    ).scalar()
    detail = _fmt(row)
    prev_row = _kpi_row(conn, str(previous)) if previous else None
    if previous and prev_row:
        detail += f". previous batch {previous}: {_fmt(prev_row)}"
    return [
        Signal(
            id=f"kpi:{batch}",
            kind="kpi",
            subject=batch,
            metric="human_claims_per_published",
            value=_num(row["human_claims_per_published"]),
            detail=detail,
        )
    ]


# --------------------------------------------------------------------------- #
# Human corrections: by source domain, by field class and reason
# --------------------------------------------------------------------------- #
def domain_overrides(conn: Connection, batch: str, min_count: int) -> list[Signal]:
    rows = conn.execute(
        text(
            "SELECT src.domain, c.id AS claim_id, ar.trace_id::text AS trace"
            " FROM audit.review_events e"
            " JOIN core.hotels h ON h.id = e.hotel_id AND h.seed_batch = :b"
            " CROSS JOIN LATERAL unnest(e.rejected_claim_ids) AS r(claim_id)"
            " JOIN evidence.claims c ON c.id = r.claim_id AND c.asserted_by IS NULL"
            " JOIN evidence.snapshots s ON s.id = c.snapshot_id"
            " JOIN evidence.sources src ON src.id = s.source_id"
            " LEFT JOIN pipeline.agent_runs ar ON ar.id = c.agent_run_id"
            " WHERE e.human_claim_id IS NOT NULL"
        ),
        {"b": batch},
    ).all()
    claims: dict[str, set[Any]] = defaultdict(set)
    traces: dict[str, list[str]] = defaultdict(list)
    for domain, claim_id, trace in rows:
        claims[domain].add(claim_id)
        traces[domain].append(trace)
    return [
        Signal(
            id=f"domain_override:{batch}:{domain}",
            kind="domain_override",
            subject=domain,
            metric="overridden_claims",
            value=float(len(ids)),
            detail=f"{len(ids)} agent claims from this domain were overridden by human claims",
            trace_ids=_traces(traces[domain]),
        )
        for domain, ids in claims.items()
        if len(ids) >= min_count
    ]


def field_signals(conn: Connection, batch: str, min_count: int) -> list[Signal]:
    rows = conn.execute(
        text(
            "SELECT e.id, e.attribute, e.auto_class, e.reason_tag,"
            " coalesce(array(SELECT DISTINCT ar.trace_id::text"
            "   FROM unnest(e.rejected_claim_ids || ARRAY[e.chosen_claim_id]) AS u(cid)"
            "   JOIN evidence.claims c ON c.id = u.cid"
            "   JOIN pipeline.agent_runs ar ON ar.id = c.agent_run_id), '{}') AS traces"
            " FROM audit.review_events e"
            " JOIN core.hotels h ON h.id = e.hotel_id AND h.seed_batch = :b"
            " WHERE e.human_claim_id IS NOT NULL AND e.attribute IS NOT NULL"
        ),
        {"b": batch},
    ).all()
    total: dict[str, int] = defaultdict(int)
    by_class: dict[tuple[str, str], list[str]] = defaultdict(list)
    by_reason: dict[tuple[str, str], list[str]] = defaultdict(list)
    for _id, attribute, auto_class, reason, traces in rows:
        total[attribute] += 1
        if auto_class:
            by_class[(attribute, auto_class)].extend(traces)
        if reason:
            by_reason[(attribute, reason)].extend(traces)
    out: list[Signal] = []
    for (attribute, auto_class), traces in by_class.items():
        n = _count(rows, attribute, "auto_class", auto_class)
        if n >= min_count:
            out.append(
                Signal(
                    id=f"field_class:{batch}:{attribute}:{auto_class}",
                    kind="field_class",
                    subject=attribute,
                    metric="human_claims",
                    value=float(n),
                    detail=f"{round(100 * n / total[attribute])}% of {total[attribute]} human"
                    f" claims on {attribute} were {auto_class}",
                    trace_ids=_traces(traces),
                )
            )
    for (attribute, reason), traces in by_reason.items():
        n = _count(rows, attribute, "reason_tag", reason)
        if n >= min_count:
            out.append(
                Signal(
                    id=f"field_reason:{batch}:{attribute}:{reason}",
                    kind="field_reason",
                    subject=attribute,
                    metric="human_claims",
                    value=float(n),
                    detail=f"{n} of {total[attribute]} human claims on {attribute} had reason {reason}",
                    trace_ids=_traces(traces),
                )
            )
    return out


def _count(rows: Sequence[Any], attribute: str, column: str, value: str) -> int:
    return sum(1 for r in rows if r.attribute == attribute and getattr(r, column) == value)


# --------------------------------------------------------------------------- #
# Runs and tasks
# --------------------------------------------------------------------------- #
def escalations(conn: Connection, batch: str, min_count: int) -> list[Signal]:
    rows = conn.execute(
        text(
            "SELECT t.agent_role::text AS role, t.id AS task_id,"
            " coalesce(array(SELECT ar.trace_id::text FROM pipeline.agent_runs ar"
            "                WHERE ar.task_id = t.id), '{}') AS traces"
            " FROM pipeline.tasks t JOIN core.hotels h ON h.id = t.hotel_id AND h.seed_batch = :b"
            " WHERE t.status = 'escalated'"
        ),
        {"b": batch},
    ).all()
    tasks: dict[str, int] = defaultdict(int)
    traces: dict[str, list[str]] = defaultdict(list)
    for role, _task, t in rows:
        tasks[role] += 1
        traces[role].extend(t)
    return [
        Signal(
            id=f"escalations:{batch}:{role}",
            kind="escalations",
            subject=role,
            metric="escalated_tasks",
            value=float(n),
            detail=f"{n} {role} tasks failed 3 times and were escalated to review",
            trace_ids=_traces(traces[role]),
        )
        for role, n in tasks.items()
        if n >= min_count
    ]


def cost_outliers(conn: Connection, batch: str, min_count: int, factor: float) -> list[Signal]:
    rows = conn.execute(
        text(
            "WITH runs AS ("
            "  SELECT ar.agent_role::text AS role, ar.cost_usd, ar.trace_id::text AS trace"
            "  FROM pipeline.agent_runs ar"
            "  JOIN core.hotels h ON h.id = ar.hotel_id AND h.seed_batch = :b"
            "), med AS ("
            "  SELECT role, percentile_cont(0.5) WITHIN GROUP (ORDER BY cost_usd) AS m"
            "  FROM runs GROUP BY role"
            ") SELECT r.role, r.cost_usd, r.trace, med.m FROM runs r JOIN med USING (role)"
            " WHERE med.m > 0 AND r.cost_usd > :x * med.m ORDER BY r.cost_usd DESC, r.trace"
        ),
        {"b": batch, "x": factor},
    ).all()
    by_role: dict[str, list[Any]] = defaultdict(list)
    for r in rows:
        by_role[r.role].append(r)
    out: list[Signal] = []
    for role, items in by_role.items():
        if len(items) < min_count:
            continue
        ratio = float(items[0].cost_usd) / float(items[0].m)
        out.append(
            Signal(
                id=f"cost_outlier:{batch}:{role}",
                kind="cost_outlier",
                subject=role,
                metric="outlier_runs",
                value=float(len(items)),
                detail=f"{len(items)} {role} runs cost more than {factor:g}x the role median;"
                f" max/median ratio {ratio:.1f}",
                trace_ids=_traces([r.trace for r in items[:MAX_TRACES]]),
            )
        )
    return out


# --------------------------------------------------------------------------- #
# Evals
# --------------------------------------------------------------------------- #
def parse_eval_results(raw: str) -> EvalResults:
    data = json.loads(raw)
    return {
        s["suite"]: SuiteResult(
            pass_rate=float(s["pass_rate"]), threshold=float(s["threshold"]), ok=bool(s["ok"])
        )
        for s in data.get("suites", [])
        if s.get("pass_rate") is not None and s.get("threshold") is not None
    }


def load_eval_results(path: Path = EVAL_RESULTS) -> tuple[EvalResults, EvalResults | None] | None:
    """The working-tree results and the committed (HEAD) ones; None when there are no results.
    A missing git or file reads as no previous results."""
    if not path.is_file():
        return None
    current = parse_eval_results(path.read_text())
    previous: EvalResults | None = None
    try:
        shown = subprocess.run(
            ["git", "show", f"HEAD:{path.relative_to(REPO_ROOT).as_posix()}"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        previous = parse_eval_results(shown.stdout)
    except (OSError, subprocess.CalledProcessError, ValueError):
        previous = None
    return current, previous


def eval_signals(current: EvalResults, previous: EvalResults | None) -> list[Signal]:
    out: list[Signal] = []
    for suite, r in sorted(current.items()):
        before = previous.get(suite) if previous else None
        below = not r.ok or r.pass_rate < r.threshold
        dropped = before is not None and r.pass_rate < before.pass_rate
        if not (below or dropped):
            continue
        detail = f"pass rate {r.pass_rate:g} against threshold {r.threshold:g}"
        if before is not None:
            detail += f"; previous committed result {before.pass_rate:g}"
        out.append(
            Signal(
                id=f"eval:{suite}",
                kind="eval",
                subject=suite,
                metric="pass_rate",
                value=r.pass_rate,
                detail=detail,
            )
        )
    return out
