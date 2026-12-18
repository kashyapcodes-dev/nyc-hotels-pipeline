"""Data and figures for the local `/dashboard` (spec 23): aggregate `ops.v_dash_*` views read as
`app_pipeline`, plus the eval suites table from `evals/results/latest.json`.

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
from nychotels.review_ui.charts import BarRow, BarsChart, Chart, Datum, Seg, StackedChart, StackRow

EVAL_LATEST = PROJECT_ROOT / "evals" / "results" / "latest.json"
DASH = "\u2013"  # shown for a value the results file lacks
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
    passed: int
    cases: int
    threshold: str
    mode: str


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

    def first_pass_split_chart(self) -> BarsChart:
        """Per batch: published hotels with no human claim vs those that needed one.

        The view exposes only the rounded rate, so the count is round(rate x published);
        batches with nothing published or no rate are left out, never zero.
        """
        rows = []
        for k in self.kpis:
            if not k.published or k.first_pass_rate is None:
                continue
            first = min(k.published, round(k.first_pass_rate * k.published))
            rows.append(
                BarRow(
                    f"{k.batch} ({k.published} published)",
                    (
                        Seg("first-pass", first, tip=f"{k.batch}: {first} published first-pass"),
                        Seg(
                            "needed a human claim",
                            k.published - first,
                            tip=f"{k.batch}: {k.published - first} published needed a human claim",
                        ),
                    ),
                )
            )
        return BarsChart(
            "Published hotels: first-pass or human claim",
            "Per batch, published hotels split into first-pass (no human claim) and those that "
            "needed a human claim, as a share of published. Batches with none published are omitted.",
            rows,
            share=True,
            series=("first-pass", "needed a human claim"),
        )

    def verification_chart(self) -> BarsChart:
        names = ("supports", "contradicts", "inconclusive")
        ranked = sorted(
            (v for v in self.verification if v.total > 0),
            key=lambda v: (-(v.contradicts + v.inconclusive) / v.total, v.attribute),
        )
        return BarsChart(
            "Verification outcomes per field",
            "Per attribute, the share of verifications that support, contradict or are "
            "inconclusive, sorted by contradicts plus inconclusive, highest first.",
            [
                BarRow(
                    f"{v.attribute} ({v.total})",
                    tuple(
                        Seg(n, c, tip=f"{v.attribute}: {c} {n}")
                        for n, c in zip(
                            names, (v.supports, v.contradicts, v.inconclusive), strict=True
                        )
                    ),
                )
                for v in ranked
            ],
            share=True,
            series=names,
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
    doc = json.loads(path.read_text())
    mode = str(doc.get("mode") or DASH)
    rows = []
    for s in doc.get("suites", []):
        cases = s.get("cases") or []
        t = s.get("threshold")
        rows.append(
            EvalRow(
                str(s["suite"]),
                sum(1 for c in cases if c.get("passed")),
                len(cases),
                DASH if t is None else f"{float(t):g}",
                mode,
            )
        )
    return sorted(rows, key=lambda e: e.suite)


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
