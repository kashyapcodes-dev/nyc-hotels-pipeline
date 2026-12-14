"""Data and figures for the local `/dashboard` (spec 23): aggregate `ops.v_dash_*` views read as
`app_pipeline`, plus suite pass rates from `evals/results/latest.json`.

Nothing here carries a hotel id, slug, name, claim value or text: the views are aggregate by
construction and this module reads only their columns. Batches that have not run are absent
(their KPI is null), never zero-filled. `build` is pure given the connection and the results
file, so the page bytes are deterministic.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import Connection, text

from nychotels.paths import PROJECT_ROOT
from nychotels.review_ui.charts import Chart, Datum, StackedChart, StackRow

EVAL_LATEST = PROJECT_ROOT / "evals" / "results" / "latest.json"
BATCH_ORDER = ("seed20", "b1", "b2", "b3", "b4")


def _order(batch: str) -> int:
    return BATCH_ORDER.index(batch) if batch in BATCH_ORDER else len(BATCH_ORDER)


def _f(x: object) -> float | None:
    return None if x is None else float(x)  # type: ignore[arg-type]


@dataclass(frozen=True)
class FunnelRow:
    batch: str
    loaded: int
    published: int
    needs_review: int
    rejected: int
    other: int


@dataclass(frozen=True)
class KpiRow:
    batch: str
    published: int
    human_claims: int
    claims_per_published: float | None
    first_pass_rate: float | None


@dataclass(frozen=True)
class VerificationRow:
    attribute: str
    supports: int
    contradicts: int
    inconclusive: int
    total: int


@dataclass(frozen=True)
class CostRow:
    batch: str
    published: int
    cost_usd: float
    per_published_usd: float | None


@dataclass(frozen=True)
class LatencyRow:
    role: str
    runs: int
    p95_s: float


@dataclass(frozen=True)
class EvalRow:
    suite: str
    pass_rate_pct: float


@dataclass(frozen=True)
class Dashboard:
    funnel: list[FunnelRow]
    kpis: list[KpiRow]
    verification: list[VerificationRow]
    cost: list[CostRow]
    latency: list[LatencyRow]
    evals: list[EvalRow]

    # ---- figures (each is the chart and its table's rows come from the lists above)
    def funnel_chart(self) -> StackedChart:
        return StackedChart(
            "Funnel per batch",
            "Hotels loaded per seed batch by status: published, needs review, rejected, other.",
            ("published", "needs review", "rejected", "other"),
            [
                StackRow(
                    r.batch, (r.published, r.needs_review, r.rejected, r.other), _order(r.batch)
                )
                for r in self.funnel
            ],
        )

    def claims_chart(self) -> Chart:
        return Chart(
            "Human claims per published hotel",
            "Human claims divided by published hotels, by batch. Batches not yet run are omitted.",
            [
                Datum(k.batch, k.claims_per_published, _order(k.batch))
                for k in self.kpis
                if k.claims_per_published is not None
            ],
        )

    def first_pass_chart(self) -> Chart:
        return Chart(
            "First-pass publish rate",
            "Share of published hotels that needed no human claim, by batch.",
            [
                Datum(k.batch, k.first_pass_rate * 100, _order(k.batch))
                for k in self.kpis
                if k.first_pass_rate is not None
            ],
            unit="%",
        )

    def verification_chart(self) -> StackedChart:
        return StackedChart(
            "Verification outcomes per field",
            "Verifications per attribute: supports, contradicts, inconclusive.",
            ("supports", "contradicts", "inconclusive"),
            [
                StackRow(v.attribute, (v.supports, v.contradicts, v.inconclusive))
                for v in self.verification
            ],
        )

    def cost_chart(self) -> Chart:
        return Chart(
            "Cost per published hotel",
            "Agent run cost divided by published hotels, by batch, in US dollars.",
            [
                Datum(c.batch, c.per_published_usd, _order(c.batch))
                for c in self.cost
                if c.per_published_usd is not None
            ],
            unit=" USD",
        )

    def latency_chart(self) -> Chart:
        return Chart(
            "p95 latency per role",
            "95th percentile of agent run latency per role, in seconds.",
            [Datum(r.role, r.p95_s) for r in self.latency],
            unit=" s",
        )


def _evals(path: Path) -> list[EvalRow]:
    if not path.is_file():
        return []
    suites = json.loads(path.read_text()).get("suites", [])
    return sorted(
        (EvalRow(str(s["suite"]), float(s["pass_rate"]) * 100) for s in suites),
        key=lambda e: e.suite,
    )


def build(conn: Connection, eval_results: Path = EVAL_LATEST) -> Dashboard:
    def rows(sql: str) -> list:
        return list(conn.execute(text(sql)).mappings())

    funnel = [
        FunnelRow(
            r["seed_batch"],
            r["loaded"],
            r["published"],
            r["needs_review"],
            r["rejected"],
            r["other"],
        )
        for r in rows("SELECT * FROM ops.v_dash_funnel")
    ]
    kpis = [
        KpiRow(
            r["seed_batch"],
            r["published"],
            int(r["human_claims"] or 0),
            _f(r["human_claims_per_published"]),
            _f(r["first_pass_publish_rate"]),
        )
        for r in rows("SELECT * FROM ops.v_dash_batch_kpis")
    ]
    verification = [
        VerificationRow(
            r["attribute"], r["supports"], r["contradicts"], r["inconclusive"], r["total"]
        )
        for r in rows("SELECT * FROM ops.v_dash_verification_rates")
    ]
    cost = [
        CostRow(
            r["seed_batch"], r["published"], float(r["cost_usd"]), _f(r["cost_per_published_usd"])
        )
        for r in rows("SELECT * FROM ops.v_dash_cost")
    ]
    latency = [
        LatencyRow(r["role"], r["runs"], float(r["p95_latency_ms"]) / 1000)
        for r in rows("SELECT * FROM ops.v_dash_latency")
    ]
    return Dashboard(
        sorted(funnel, key=lambda r: (_order(r.batch), r.batch)),
        sorted(kpis, key=lambda r: (_order(r.batch), r.batch)),
        sorted(verification, key=lambda r: r.attribute),
        sorted(cost, key=lambda r: (_order(r.batch), r.batch)),
        sorted(latency, key=lambda r: r.role),
        _evals(eval_results),
    )
