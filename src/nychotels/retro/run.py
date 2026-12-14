"""`hotels retro run`: signals -> (no signals: report only) -> agent -> validation -> rows ->
report. Writes only `ops.retro_findings`, its one `agent_runs` row and `var/retro/<batch>.md`;
it edits no prompt, config, eval file or domain table."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import Engine

from nychotels.agents.retro import retro as agent
from nychotels.agents.retro.schemas import RetroInput, Signal
from nychotels.domain.base import FrozenModel
from nychotels.harness.agent import AgentContext, Failed
from nychotels.harness.llm import LLM
from nychotels.retro import repo, report
from nychotels.retro import signals as sig
from nychotels.retro.models import RejectReason, StoredFinding
from nychotels.retro.repo import RetroError
from nychotels.retro.validate import validate
from nychotels.settings import RetroSettings
from nychotels.store.pipeline_repo import AgentRunRepo


class RetroResult(FrozenModel):
    batch: str
    signals: list[Signal]
    findings: list[StoredFinding]
    rejected: dict[RejectReason, int]
    cost_usd: float
    trace_id: str | None
    failure: str | None
    report_path: Path | None


async def run(
    engine: Engine,
    llm: LLM,
    batch: str,
    cfg: RetroSettings,
    *,
    untrusted_max_chars: int,
    evals: tuple[sig.EvalResults, sig.EvalResults | None] | None = None,
    force: bool = False,
    out_dir: Path = report.RETRO_DIR,
) -> RetroResult:
    with engine.connect() as c:
        if repo.count(c, batch) and not force:
            raise RetroError(
                f"findings already exist for batch {batch}; --force replaces the open ones"
            )
        signals = sig.compute(c, batch, cfg, evals)
    if not signals:
        path = report.write(batch, report.render(batch, [], [], {}, 0.0, None), out_dir)
        return RetroResult(
            batch=batch,
            signals=[],
            findings=[],
            rejected={},
            cost_usd=0.0,
            trace_id=None,
            failure=None,
            report_path=path,
        )

    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as log:
        ctx = AgentContext(llm=llm, run_log=AgentRunRepo(log))
        result = await agent.build(cfg.budget_usd, untrusted_max_chars).run(
            RetroInput(batch=batch, signals=signals), ctx
        )
    if isinstance(result, Failed):
        return RetroResult(
            batch=batch,
            signals=signals,
            findings=[],
            rejected={},
            cost_usd=result.cost_usd,
            trace_id=result.trace_id,
            failure=f"{result.kind}: {result.detail}",
            report_path=None,
        )
    checked = validate(result.output.findings, signals)
    with engine.begin() as c:
        if force:
            repo.delete_open(c, batch)
        new_ids = set(repo.insert(c, batch, checked.findings, result.run_id))
        stored = [f for f in repo.list_findings(c, batch) if f.id in new_ids]
    path = report.write(
        batch,
        report.render(batch, signals, stored, checked.rejected, result.cost_usd, result.trace_id),
        out_dir,
    )
    return RetroResult(
        batch=batch,
        signals=signals,
        findings=stored,
        rejected=checked.rejected,
        cost_usd=result.cost_usd,
        trace_id=result.trace_id,
        failure=None,
        report_path=path,
    )
