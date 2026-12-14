"""Retro (spec 22): signal SQL, validation, repo transitions, triggers, grants, run behavior."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import db_url_for_tests, recreate_database
from harness_fakes import FakeLLM, final
from helpers import q, raises
from sqlalchemy import Connection, Engine, text

from evals.fixtures import retro_db
from nychotels.agents.retro.schemas import (
    Category,
    EvalCaseSkeleton,
    RawFinding,
    RetroOutput,
    Signal,
)
from nychotels.retro import repo, signals
from nychotels.retro import run as retro_run
from nychotels.retro.models import Finding, Status
from nychotels.retro.repo import RetroError
from nychotels.retro.validate import skeleton_ok, validate
from nychotels.settings import RetroSettings
from nychotels.store.db import init_db

CFG = RetroSettings()
B = retro_db.BATCH


@pytest.fixture
def fx(db: Connection) -> Connection:
    retro_db.load_retro_fixture(db)
    return db


def by_id(conn: Connection, **kw: Any) -> dict[str, Signal]:
    return {s.id: s for s in signals.compute(conn, B, CFG, **kw)}


# --------------------------------------------------------------------------- #
# signals
# --------------------------------------------------------------------------- #
def test_every_signal_kind_with_id_value_and_sample_traces(fx: Connection) -> None:
    got = by_id(fx)
    assert set(got) == {
        f"kpi:{B}",
        f"domain_override:{B}:wrong.example",
        f"field_class:{B}:official_url:agent_wrong",
        f"field_class:{B}:postal_code:agent_had_it",
        f"field_reason:{B}:official_url:agent_wrong_value",
        f"field_reason:{B}:postal_code:agent_right_insufficient_sources",
        f"escalations:{B}:explorer",
        f"cost_outlier:{B}:verifier",
    }
    dom = got[f"domain_override:{B}:wrong.example"]
    assert dom.value == 5 and len(dom.trace_ids) == 5
    assert set(dom.trace_ids) == {retro_db.trace(f"explore-{i}") for i in range(5)}
    assert got[f"field_class:{B}:postal_code:agent_had_it"].value == 4
    assert "100% of 4" in got[f"field_class:{B}:postal_code:agent_had_it"].detail
    esc = got[f"escalations:{B}:explorer"]
    assert esc.value == 3 and set(esc.trace_ids) == {
        retro_db.trace(f"failed-{i}") for i in range(3)
    }
    out = got[f"cost_outlier:{B}:verifier"]
    assert out.value == 3 and "ratio 50.0" in out.detail
    assert set(out.trace_ids) == {retro_db.trace(f"verify-{i}") for i in (8, 9, 10)}


def test_kpi_includes_the_previous_batch_and_survives_no_published_hotels(fx: Connection) -> None:
    kpi = by_id(fx)[f"kpi:{B}"]
    assert "hotels=6.0; published=5.0" in kpi.detail
    assert f"previous batch {retro_db.PREVIOUS}: hotels=2.0" in kpi.detail
    q(fx, "UPDATE core.hotels SET status = 'needs_review' WHERE seed_batch = :b", b=B)
    empty = by_id(fx)[f"kpi:{B}"]
    assert empty.value is None  # no published hotel: no division by zero
    assert signals.kpi(fx, "no-such-batch") == []


def test_below_min_count_emits_nothing_but_the_kpi(fx: Connection) -> None:
    got = signals.compute(fx, B, RetroSettings(min_count=6))
    assert [s.id for s in got] == [f"kpi:{B}"]


def test_rerun_gives_identical_ids_and_no_free_text_leaks(fx: Connection) -> None:
    first = signals.compute(fx, B, CFG)
    assert [s.id for s in first] == [s.id for s in signals.compute(fx, B, CFG)]
    blob = json.dumps([s.model_dump() for s in first])
    for secret in (
        retro_db.SECRET_NOTE,
        retro_db.SECRET_VALUE,
        retro_db.SECRET_NAME,
        "secret-value",
    ):
        assert secret not in blob


def test_eval_signal_below_threshold_or_dropped() -> None:
    cur = {
        "a": signals.SuiteResult(pass_rate=0.8, threshold=1.0, ok=False),
        "b": signals.SuiteResult(pass_rate=0.95, threshold=0.9, ok=True),
        "c": signals.SuiteResult(pass_rate=1.0, threshold=1.0, ok=True),
    }
    prev = {"b": signals.SuiteResult(pass_rate=1.0, threshold=0.9, ok=True)}
    got = {s.id: s for s in signals.eval_signals(cur, prev)}
    assert set(got) == {"eval:a", "eval:b"}
    assert "previous committed result 1" in got["eval:b"].detail


def test_signals_source_reads_no_content_columns() -> None:
    src = Path(signals.__file__).read_text()
    for forbidden in ("evidence_excerpt", "e.note", "c.value", "s.body", "last_error", ".error"):
        assert forbidden not in src


# --------------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------------- #
SIGNALS = [
    Signal(id="s1", kind="escalations", subject="x", metric="m", value=1, detail="d",
           trace_ids=["t1", "t2"]),
    Signal(id="s2", kind="eval", subject="y", metric="m", value=1, detail="d", trace_ids=["t2", "t3"]),
]  # fmt: skip


def raw(ids: list[str], category: Category = Category.PROMPT, **kw: Any) -> RawFinding:
    return RawFinding(category=category, title="t", recommendation="r", signal_ids=ids, **kw)


def test_validation_rejects_unknown_empty_and_mixed_ids() -> None:
    out = validate([raw(["nope"]), raw([]), raw(["s1", "nope"]), raw(["s1"])], SIGNALS)
    assert len(out.findings) == 1
    assert out.rejected == {"unknown_signal_id": 2, "no_signal": 1}


def test_valid_finding_gets_code_derived_traces() -> None:
    out = validate([raw(["s1", "s2", "s1"])], SIGNALS)
    assert out.findings[0].trace_ids == ["t1", "t2", "t3"]
    assert out.findings[0].signal_ids == ["s1", "s2"]
    # the model has nowhere to supply trace ids: extra fields are not part of RawFinding
    parsed = RawFinding.model_validate(
        {**raw(["s1"]).model_dump(mode="json"), "trace_ids": ["forged"]}
    )
    assert not hasattr(parsed, "trace_ids")
    assert validate([parsed], SIGNALS).findings[0].trace_ids == ["t1", "t2"]


@pytest.mark.parametrize(
    ("pattern", "ok"),
    [
        ("Fictional Inn page on shop.example lists the wrong zip", True),
        ("The postal_code in config/sources.yaml and settings.toml", True),
        ("see https://www.realhotel.com/x", False),
        ("a page on realhotel.com", False),
        ("a page on www.example", False),
        ("x" * 600, False),
    ],
)
def test_skeleton_must_be_fictional(pattern: str, ok: bool) -> None:
    assert skeleton_ok(EvalCaseSkeleton(suite="s", name="n", pattern=pattern)) is ok


def test_skeleton_only_on_eval_case_category() -> None:
    sk = EvalCaseSkeleton(suite="s", name="n", pattern="fictional pattern")
    kept = validate([raw(["s1"], Category.EVAL_CASE, eval_case_skeleton=sk)], SIGNALS)
    assert len(kept.findings) == 1
    bad = validate([raw(["s1"], Category.PROMPT, eval_case_skeleton=sk)], SIGNALS)
    assert bad.rejected == {"bad_skeleton": 1}


# --------------------------------------------------------------------------- #
# repo transitions, triggers, grants
# --------------------------------------------------------------------------- #
def finding(title: str = "t") -> Finding:
    return Finding(category=Category.PROMPT, title=title, recommendation="r",
                   signal_ids=["s1"], trace_ids=["t1"])  # fmt: skip


def one(db: Connection, title: str = "t") -> str:
    return str(repo.insert(db, B, [finding(title)], None)[0])


def test_accept_with_and_without_commit(db: Connection) -> None:
    a, b = one(db, "a"), one(db, "b")
    got = repo.accept(db, a[:8])
    assert got.status is Status.ACCEPTED and got.decided_at and got.applied_commit is None
    assert (
        repo.accept(db, a, "abc1234").applied_commit == "abc1234"
    )  # a commit may come later, once
    with pytest.raises(RetroError, match="already accepted"):
        repo.accept(db, a, "other")
    assert repo.accept(db, b[:8], "def5678").applied_commit == "def5678"
    with pytest.raises(RetroError, match="already accepted"):
        repo.accept(db, b[:8])


def test_dismiss_needs_note_and_decided_never_reopens(db: Connection) -> None:
    a, b = one(db, "a"), one(db, "b")
    with pytest.raises(RetroError, match="note"):
        repo.dismiss(db, a[:8], "  ")
    got = repo.dismiss(db, a[:8], "not worth it")
    assert got.status is Status.DISMISSED and got.note == "not worth it"
    with pytest.raises(RetroError, match="already dismissed"):
        repo.accept(db, a[:8])
    with pytest.raises(RetroError, match="already dismissed"):
        repo.dismiss(db, a[:8], "again")
    repo.accept(db, b[:8])
    with pytest.raises(RetroError, match="already accepted"):
        repo.dismiss(db, b[:8], "late")


def test_unknown_short_and_ambiguous_ids(db: Connection) -> None:
    ids = [uuid.UUID(int=i) for i in (1, 2)]
    for i in ids:  # two findings whose ids share a long prefix
        q(db, "INSERT INTO ops.retro_findings (id, batch, category, title, recommendation, evidence)"
              " VALUES (:i, :b, 'other', 't', 'r', CAST(:e AS jsonb))",
          i=i, b=B, e='{"signal_ids": ["s"], "trace_ids": []}')  # fmt: skip
    with pytest.raises(RetroError, match="ambiguous"):
        repo.resolve(db, "00000000")
    with pytest.raises(RetroError, match="no finding"):
        repo.resolve(db, "ffffffff")
    with pytest.raises(RetroError, match="at least 8"):
        repo.resolve(db, "0000")
    assert repo.resolve(db, "00000000-0000-0000-0000-000000000002").id == ids[1]


def test_triggers_and_checks(db: Connection) -> None:
    a = one(db)
    raises(db, "UPDATE ops.retro_findings SET title = 'x' WHERE id = :i", "immutable", i=a)
    raises(
        db, "UPDATE ops.retro_findings SET evidence = '{}' WHERE id = :i", "immutable|check", i=a
    )
    raises(db, "INSERT INTO ops.retro_findings (batch, category, title, recommendation, evidence)"
               " VALUES ('b', 'other', 't', 'r', '{\"signal_ids\": [], \"trace_ids\": []}')",
           "check")  # fmt: skip
    raises(db, "INSERT INTO ops.retro_findings (batch, category, title, recommendation, evidence)"
               " VALUES ('b', 'nope', 't', 'r', '{\"signal_ids\": [\"s\"]}')", "check")  # fmt: skip
    repo.accept(db, a)
    raises(db, "DELETE FROM ops.retro_findings WHERE id = :i", "cannot be deleted", i=a)
    b = one(db, "open one")
    q(db, "DELETE FROM ops.retro_findings WHERE id = :i", i=b)  # open rows may go


def test_grants(db: Connection) -> None:
    a = one(db)
    q(db, "SET LOCAL ROLE app_pipeline")
    q(db, "SELECT count(*) FROM ops.retro_findings")
    q(
        db,
        "UPDATE ops.retro_findings SET status = 'accepted', decided_at = now() WHERE id = :i",
        i=a,
    )
    with pytest.raises(Exception, match="permission denied"), db.begin_nested():
        q(db, "UPDATE ops.retro_findings SET note = 'n', title = 't' WHERE id = :i", i=a)
    q(db, "RESET ROLE")
    q(db, "SET LOCAL ROLE app_web")
    with pytest.raises(Exception, match="permission denied"), db.begin_nested():
        q(db, "SELECT count(*) FROM ops.retro_findings")
    q(db, "RESET ROLE")


# --------------------------------------------------------------------------- #
# run behavior (committing database)
# --------------------------------------------------------------------------- #
@pytest.fixture
def engine22() -> Iterator[Engine]:
    eng = recreate_database(db_url_for_tests("_retro22"))
    init_db(eng)
    with eng.begin() as c:
        retro_db.load_retro_fixture(c)
    yield eng
    eng.dispose()


def llm_with(findings: list[RawFinding]) -> FakeLLM:
    return FakeLLM([final(RetroOutput(findings=findings))])


def sig_id(kind: str) -> str:
    return {"d": f"domain_override:{B}:wrong.example", "k": f"kpi:{B}"}[kind]


def run(engine: Engine, llm: FakeLLM, tmp_path: Path, **kw: Any) -> retro_run.RetroResult:
    return asyncio.run(
        retro_run.run(engine, llm, B, CFG, untrusted_max_chars=40_000, out_dir=tmp_path, **kw)
    )


def test_run_stores_findings_report_and_one_agent_run(engine22: Engine, tmp_path: Path) -> None:
    llm = llm_with([raw([sig_id("d")]), raw(["bogus"])])
    res = run(engine22, llm, tmp_path)
    assert len(res.findings) == 1 and res.rejected == {"unknown_signal_id": 1}
    stored = res.findings[0]
    assert stored.status is Status.OPEN and stored.signal_ids == [sig_id("d")]
    assert len(stored.trace_ids) == 5
    report = (tmp_path / f"{B}.md").read_text()
    assert str(stored.id)[:8] in report and "unknown_signal_id: 1" in report
    with engine22.connect() as c:
        runs = q(c, "SELECT agent_role::text, model, hotel_id, status::text FROM pipeline.agent_runs"
                    " WHERE agent_role = 'retro'").all()  # fmt: skip
        linked = q(c, "SELECT agent_run_id IS NOT NULL FROM ops.retro_findings").scalar_one()
    assert [tuple(r) for r in runs] == [("retro", llm.model_for(retro_role()), None, "succeeded")]
    assert linked


def retro_role() -> Any:
    from nychotels.domain.roles import ModelRole

    return ModelRole.RETRO


def test_prompt_has_no_name_path_or_note(engine22: Engine, tmp_path: Path) -> None:
    llm = llm_with([])
    run(engine22, llm, tmp_path)
    prompt = json.dumps(llm.specs[0].messages) + llm.specs[0].system
    for secret in (retro_db.SECRET_NOTE, retro_db.SECRET_NAME, "secret-value", "/url-", "/zip-"):
        assert secret not in prompt
    assert "wrong.example" in prompt  # domains are allowed


def test_run_refuses_then_force_replaces_only_open(engine22: Engine, tmp_path: Path) -> None:
    run(engine22, llm_with([raw([sig_id("d")]), raw([sig_id("k")])]), tmp_path)
    with engine22.connect() as c:
        first = repo.list_findings(c, B)
    with pytest.raises(RetroError, match="--force"):
        run(engine22, llm_with([]), tmp_path)
    with engine22.begin() as c:
        repo.accept(c, str(first[0].id))
    again = run(engine22, llm_with([raw([sig_id("k")])]), tmp_path, force=True)
    with engine22.connect() as c:
        now = repo.list_findings(c, B)
    assert [f.id for f in now if f.status is Status.ACCEPTED] == [first[0].id]  # decided kept
    assert first[1].id not in {f.id for f in now}  # the other open one was replaced
    assert len(again.findings) == 1 and len(now) == 2


def test_no_signals_means_no_model_call_and_no_rows(engine22: Engine, tmp_path: Path) -> None:
    llm = llm_with([])
    res = asyncio.run(
        retro_run.run(
            engine22, llm, "empty-batch", CFG, untrusted_max_chars=40_000, out_dir=tmp_path
        )
    )
    assert llm.specs == [] and res.findings == []
    assert "No signals" in (tmp_path / "empty-batch.md").read_text()
    with engine22.connect() as c:
        assert repo.count(c, "empty-batch") == 0
        assert (
            q(c, "SELECT count(*) FROM pipeline.agent_runs WHERE agent_role = 'retro'").scalar_one()
            == 0
        )


def test_run_changes_no_tracked_file(engine22: Engine, tmp_path: Path) -> None:
    import subprocess

    root = Path(__file__).resolve().parents[1]

    def state() -> str:
        return subprocess.run(["git", "status", "--porcelain"], cwd=root, capture_output=True,
                              text=True, check=True).stdout  # fmt: skip

    before = state()
    run(engine22, llm_with([raw([sig_id("d")])]), tmp_path)
    assert state() == before
    assert text  # sqlalchemy text import used by fixtures elsewhere


def test_cli_list_accept_dismiss(
    engine22: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from nychotels.cli import app

    run(engine22, llm_with([raw([sig_id("d")]), raw([sig_id("k")])]), tmp_path)
    monkeypatch.setenv("DATABASE_URL", engine22.url.render_as_string(hide_password=False))
    cli = CliRunner()
    listed = cli.invoke(app, ["retro", "list", "--batch", B, "--status", "open"])
    assert listed.exit_code == 0 and listed.output.count("  prompt  open  t") == 2
    first, second = (ln.split()[0] for ln in listed.output.splitlines())
    done = cli.invoke(app, ["retro", "accept", first, "--commit", "abc1234"])
    assert done.exit_code == 0 and "accepted" in done.output and "abc1234" in done.output
    again = cli.invoke(app, ["retro", "accept", first])
    assert again.exit_code == 1 and "already accepted" in again.output
    assert cli.invoke(app, ["retro", "dismiss", second]).exit_code != 0  # --note is required
    out = cli.invoke(app, ["retro", "dismiss", second, "--note", "no"])
    assert out.exit_code == 0 and "dismissed" in out.output
    refused = cli.invoke(app, ["retro", "run", "--batch", B])
    assert refused.exit_code == 1 and "--force" in refused.output


def test_retro_grounding_grader_has_teeth_and_the_parked_case_matches_the_fixture(
    fx: Connection,
) -> None:
    from evals.cases import EVALS_DIR
    from evals.suites.retro import RetroObserved, RetroSuite, grade_retro

    suite = RetroSuite("retro_grounding")
    parked = suite.load_case(EVALS_DIR / "pending" / "spec22" / "planted_patterns.yaml")
    computed = by_id(fx)
    assert {w.signal for w in parked.expect.want} <= set(computed)  # the planted signals exist
    nothing = RetroObserved(signals=list(computed.values()), kept=[], rejected={})
    assert len(grade_retro(parked, nothing)) == 2  # a run that finds neither pattern fails
    forged = Finding(category=Category.OTHER, title="t", recommendation="r",
                     signal_ids=["made-up"], trace_ids=[])  # fmt: skip
    cites_nothing_real = RetroObserved(signals=list(computed.values()), kept=[forged], rejected={})
    assert any("unknown" in p for p in grade_retro(parked, cites_nothing_real))
