"""Spec 22, live (replays its recording, $0; `make e2e-record SCENARIO=22` re-records, ~$1):
`retro run` on batch `seed20`, over the audit data of the frozen development database copy
(run `hotels audit backfill` on the development database first).

Asserts: at least one signal, every stored finding cites only computed signals, the report
`var/retro/seed20.md` exists, the run's cost is under the per-run cap. Setup problems FAIL. The
report (`E2ERun.sections`, `var/e2e/report.md`) has counts and cost only.
"""

from __future__ import annotations

import asyncio

import pytest
from e2e.recording import scenario_db
from e2e.scenario_registry import E2ERun, recording, scenario
from sqlalchemy import text

from nychotels.domain.roles import ModelRole
from nychotels.harness.cassette import Cassette, CassetteMiss, CassetteMode
from nychotels.harness.llm import LLMClient
from nychotels.retro import repo, report
from nychotels.retro import run as retro_run
from nychotels.settings import RetroSettings, load_settings

EST_USD = 1.0
BATCH = "seed20"


@scenario("retro_live", mode="live", est_cost_usd=EST_USD)
def test_retro_live(monkeypatch: pytest.MonkeyPatch, e2e: E2ERun) -> None:
    with scenario_db("22_retro", monkeypatch) as rec:
        settings = load_settings()
        cfg = settings.section("retro", RetroSettings)
        directory = rec.dir / "retro"
        if recording():
            directory.mkdir(parents=True, exist_ok=True)
        elif not directory.is_dir():
            pytest.fail("retro_live: no recording; re-record (paid): make e2e-record SCENARIO=22")
        llm = LLMClient(
            settings,
            cassette=Cassette(
                CassetteMode.RECORD if recording() else CassetteMode.REPLAY, directory
            ),
        )

        async def go() -> retro_run.RetroResult:
            try:
                return await retro_run.run(
                    rec.engine,
                    llm,
                    BATCH,
                    cfg,
                    untrusted_max_chars=settings.harness.untrusted_max_chars,
                    force=True,
                )
            finally:
                await llm.close()

        try:
            result = asyncio.run(go())
        except CassetteMiss as e:
            pytest.fail(
                f"recording out of date ({e}); re-record (paid): make e2e-record SCENARIO=22"
            )
        assert result.failure is None, result.failure
        assert result.signals, "no signals for seed20: run `hotels audit backfill` first"
        known = {s.id for s in result.signals}
        with rec.engine.connect() as c:
            stored = repo.list_findings(c, BATCH)
            e2e.charge_runs(
                c,
                list(
                    c.execute(
                        text("SELECT id FROM pipeline.agent_runs WHERE agent_role = 'retro'")
                    ).scalars()
                ),
            )
        assert all(set(f.signal_ids) <= known for f in stored)
        assert (report.RETRO_DIR / f"{BATCH}.md").is_file()
        assert result.cost_usd < cfg.budget_usd
        rejected = sum(result.rejected.values())
        e2e.counts.update(signals=len(result.signals), findings=len(stored), rejected=rejected)
        e2e.sections.append(
            "\n".join(
                [
                    "## Spec 22 live: retro on seed20",
                    "",
                    f"{len(result.signals)} signals, {len(stored)} findings, {rejected} rejected; "
                    f"model `{settings.model_settings(ModelRole.RETRO).model}` "
                    f"cost ${result.cost_usd:.4f}.",
                ]
            )
        )
