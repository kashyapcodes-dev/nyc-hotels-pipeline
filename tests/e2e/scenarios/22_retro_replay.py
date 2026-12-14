"""Spec 22, replay (offline, $0): the retro run over a fixture batch of spec 12 audit rows.

`evals/fixtures/retro_db.py` loads fictional batch `fx1` (planted patterns: a source domain
overridden five times, a field the agent always had right, escalations, cost outliers) into a
throwaway database; `retro run` replays the committed cassette `tests/cassettes/retro/`. Asserts:
findings rows (all open, every cited id a computed signal, traces code-derived), the report file,
one `agent_runs` row (role retro, no hotel), then `retro list`, `accept --commit` and
`dismiss --note` through the CLI update state, and a rerun without `--force` is refused.

The cassette is paid to record (~$0.10): `NYCHOTELS_E2E_RECORD=1 uv run pytest
tests/e2e/scenarios/22_retro_replay.py` (needs ANTHROPIC_API_KEY; replaces it). Until it exists
the scenario skips with `UNMET-PENDING`; the same flow runs against a scripted model in
`tests/test_retro.py`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import db_url_for_tests, recreate_database
from e2e.recording import _credentials
from e2e.scenario_registry import E2ERun, recording, scenario
from sqlalchemy import Engine, text
from typer.testing import CliRunner

from evals.fixtures.retro_db import BATCH, load_retro_fixture
from nychotels.cli import app
from nychotels.harness.cassette import Cassette, CassetteMiss, CassetteMode
from nychotels.harness.llm import LLMClient
from nychotels.paths import REPO_ROOT
from nychotels.retro import repo
from nychotels.retro import run as retro_run
from nychotels.retro.models import Status
from nychotels.settings import RetroSettings, load_settings
from nychotels.store.db import init_db

CASSETTE = REPO_ROOT / "tests" / "cassettes" / "retro"


@pytest.fixture
def engine() -> Iterator[Engine]:
    eng = recreate_database(db_url_for_tests("_retro_e2e"))
    init_db(eng)
    with eng.begin() as c:
        load_retro_fixture(c)
    yield eng
    eng.dispose()


@scenario("retro_replay", mode="replay")
def test_retro_replay(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, e2e: E2ERun
) -> None:
    if not recording() and not any(CASSETTE.glob("*.json")):
        pytest.skip(f"UNMET-PENDING: no cassette at {CASSETTE}; record: see this file's docstring")
    _credentials(monkeypatch)
    settings = load_settings()
    cfg = settings.section("retro", RetroSettings)
    cassette = Cassette(CassetteMode.RECORD if recording() else CassetteMode.REPLAY, CASSETTE)
    llm = LLMClient(settings, cassette=cassette)

    async def go() -> retro_run.RetroResult:
        try:
            return await retro_run.run(
                engine,
                llm,
                BATCH,
                cfg,
                untrusted_max_chars=settings.harness.untrusted_max_chars,
                out_dir=tmp_path,
            )
        finally:
            await llm.close()

    try:
        result = asyncio.run(go())
    except CassetteMiss as e:
        pytest.fail(f"cassette out of date ({e}); re-record: see this file's docstring")
    assert result.failure is None
    known = {s.id for s in result.signals}
    assert known and result.findings, "the planted patterns must yield findings"
    assert all(f.status is Status.OPEN and set(f.signal_ids) <= known for f in result.findings)
    assert (tmp_path / f"{BATCH}.md").is_file()
    with engine.connect() as c:
        runs = c.execute(
            text(
                "SELECT hotel_id, status::text FROM pipeline.agent_runs WHERE agent_role = 'retro'"
            )
        ).all()
        assert [tuple(r) for r in runs] == [(None, "succeeded")]
        assert repo.count(c, BATCH) == len(result.findings)

    monkeypatch.setenv("DATABASE_URL", engine.url.render_as_string(hide_password=False))
    cli = CliRunner()
    listed = cli.invoke(app, ["retro", "list", "--batch", BATCH, "--status", "open"])
    assert listed.exit_code == 0 and len(listed.output.splitlines()) == len(result.findings)
    first = listed.output.splitlines()[0].split()[0]
    accepted = cli.invoke(app, ["retro", "accept", first, "--commit", "abc1234"])
    assert accepted.exit_code == 0 and "abc1234" in accepted.output
    if len(result.findings) > 1:
        second = listed.output.splitlines()[1].split()[0]
        assert cli.invoke(app, ["retro", "dismiss", second, "--note", "n/a"]).exit_code == 0
    assert cli.invoke(app, ["retro", "run", "--batch", BATCH]).exit_code == 1  # no --force
    e2e.counts.update(signals=len(result.signals), findings=len(result.findings))
