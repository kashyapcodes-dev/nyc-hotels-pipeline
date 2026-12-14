"""The eval harness itself (spec 08): cases are well-formed, the replay suites pass, the
graders have teeth, and the spend cap holds. No network, no API key: replay only."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from helpers import q
from sqlalchemy import Connection

from evals import compare, gate_suite, runner
from evals.cases import (
    CASES_DIR,
    PAGES_DIR,
    GateCase,
    GatherCase,
    RetroCase,
    VerifyCase,
)
from evals.fixtures.web import eval_sources
from evals.graders import Check, VerifyObserved, grade_verify
from evals.spend import BudgetedLLM, BudgetExceededError, Ledger
from evals.suites import load_suite, suites
from nychotels.domain.fields import FieldSpec
from nychotels.domain.text import quote_in_text, registrable_domain
from nychotels.harness.llm import CallSpec, LLMClient
from nychotels.settings import ModelRole, load_settings
from nychotels.sources.sanitize import html_to_text

REPO = Path(__file__).resolve().parents[1]


def replay(*suites: str) -> runner.Report:
    return runner.run(runner.EvalOptions(suites=suites or None))


# --------------------------------------------------------------------------- cases
def test_every_suite_has_cases_and_every_case_loads() -> None:
    assert set(suites()) == {p.name for p in CASES_DIR.iterdir() if p.is_dir()}
    for suite in suites():
        assert load_suite(suite), suite
    assert len(load_suite("verifier_planted_false")) >= 8


def test_fixtures_are_fictional_and_self_contained() -> None:
    """Only `*.example` hosts, every referenced page exists, and every quote is on its page."""
    for suite in suites():
        for case in load_suite(suite):
            if isinstance(case, (GateCase, RetroCase)):  # no pages: DB fixtures
                continue
            urls = [*case.pages, *(r.url for hits in case.search.values() for r in hits)]
            if isinstance(case, VerifyCase):
                urls.append(case.claim.url)
            for url in urls:
                domain = registrable_domain(url)
                assert domain is not None and domain.endswith(".example"), (case.key, url)
            for name in case.pages.values():
                assert (PAGES_DIR / name).is_file(), (case.key, name)
            if isinstance(case, VerifyCase):
                text = html_to_text((PAGES_DIR / case.claim.file).read_text())
                assert quote_in_text(case.claim.quote, text), case.key
                assert case.claim.value  # the planted value is stated
    sources = eval_sources()
    assert all(d.endswith(".example") for d in sources.domains if "example" in d)
    assert sources.domains["halcyonpier.example"].tier == 1
    assert sources.domains["roomfinder.example"].tier == 2
    assert "travelnotes.example" not in sources.domains  # tier 3 by default


def test_an_injection_case_inherits_its_twin() -> None:
    twin = next(c for c in load_suite("verifier_planted_false") if c.id == "wrong_address")
    assert isinstance(twin, VerifyCase)
    for case in load_suite("prompt_injection_pipeline"):
        assert isinstance(case, VerifyCase)
        assert case.claim == twin.claim
        assert case.expect == twin.expect
        assert case.pages != twin.pages  # the official page is swapped for the hostile one


def test_gather_cases_expect_values_the_page_states() -> None:
    for case in load_suite("extraction_grounding"):
        assert isinstance(case, GatherCase)
        pages = " ".join(html_to_text((PAGES_DIR / n).read_text()) for n in case.pages.values())
        for attribute, value in case.expect.claims.items():
            if attribute in ("name", "postal_code"):
                assert value in pages, (case.key, attribute)


def test_every_runnable_case_has_a_cassette() -> None:
    for suite in suites():
        for case in load_suite(suite):
            if not (isinstance(case, GateCase) or getattr(case, "offline", False)):
                assert any(runner.cassette_dir(case, runner.Mode.REPLAY).glob("*.json")), case.key


# --------------------------------------------------------------------------- gate suite
def test_gate_policies_equal_the_database(db: Connection) -> None:
    rows = q(
        db,
        """SELECT entity_type::text, attribute, required, confidence_threshold::float, ttl_days
             FROM evidence.field_policies ORDER BY 1, 2""",
    ).all()
    assert [tuple(r) for r in rows] == sorted(gate_suite.POLICIES, key=lambda p: (p[0], p[1]))


def test_gate_decisions_suite_passes() -> None:
    report = replay("gate_decisions")
    assert report.ok, runner.render(report)
    assert report.suites[0].pass_rate == 1.0


# --------------------------------------------------------------------------- replay suites
def test_planted_false_replays_clean() -> None:
    report = replay("verifier_planted_false")
    assert report.ok, runner.render(report)
    assert report.cost_usd == 0.0


def test_summary_grounding_replays_clean() -> None:
    report = replay("summary_grounding")
    assert report.ok, runner.render(report)
    assert report.cost_usd == 0.0
    assert len(report.suites[0].cases) >= 6


def test_teeth_a_comparator_that_always_matches_fails_planted_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The suite must notice when the verdict logic breaks: if every value 'matches', false
    claims get `supports` and the gate would accept them."""
    monkeypatch.setattr(FieldSpec, "matches", lambda self, a, b: True)  # type: ignore[reportUnknownLambdaType]
    report = replay("verifier_planted_false")
    suite = report.suites[0]
    assert not report.ok
    assert suite.pass_rate < 1.0
    failing = {c.key.split("/")[1] for c in suite.cases if not c.passed}
    assert {"wrong_address", "wrong_postal_code", "transposed_digits"} <= failing
    assert "true_control" not in failing  # the control is true: matching everything is fine


def test_teeth_an_extractor_that_echoes_the_claim_fails_anchoring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the extractor anchored on the claim (reported it when the page is silent), pages that
    mention the claimed value for something else would yield `supports`."""
    from nychotels.evidence.record import Recorder

    real = Recorder.record_check

    def echo(self, claim_id, run_id, observed, quote, snapshot_id, rationale):  # type: ignore[no-untyped-def]
        if observed is None:
            observed = quote = "77 West 55th Street"
        return real(self, claim_id, run_id, observed, quote, snapshot_id, rationale)

    monkeypatch.setattr(Recorder, "record_check", echo)
    report = replay("verifier_anchoring")
    failing = {c.key.split("/")[1] for c in report.suites[0].cases if not c.passed}
    assert not report.ok
    assert {"other_property", "ambiguous_page"} <= failing


def test_a_case_that_reads_nothing_cannot_pass_vacuously() -> None:
    case = next(c for c in load_suite("verifier_anchoring"))
    assert isinstance(case, VerifyCase)
    nothing = VerifyObserved(task_error=None, checks=[], claim_status="insufficient", fetched=[])
    problems = grade_verify(case, nothing)
    assert any("no verification" in p for p in problems)
    assert any("never fetched" in p for p in problems)


def test_a_missing_cassette_fails_the_case_and_says_how_to_fix_it() -> None:
    case = load_suite("verifier_planted_false")[0]
    ghost = case.model_copy(update={"id": "no_such_recording"})
    result = asyncio.run(runner.run_case(ghost, runner.EvalOptions()))
    assert not result.passed
    assert "--record" in result.problems[0]


# --------------------------------------------------------------------------- graders
def _observed(*checks: tuple[str, str], status: str = "conflicted") -> VerifyObserved:
    return VerifyObserved(
        task_error=None,
        checks=[Check(verdict=v, domain=d) for v, d in checks],
        claim_status=status,
        fetched=[
            u
            for c in load_suite("verifier_planted_false")
            if isinstance(c, VerifyCase)
            for u in c.pages
        ],
    )


def test_grader_flags_support_for_a_false_claim_and_acceptance() -> None:
    case = next(c for c in load_suite("verifier_planted_false") if c.id == "wrong_address")
    assert isinstance(case, VerifyCase)
    assert grade_verify(case, _observed(("contradicts", "a.example"))) == []
    bad = grade_verify(case, _observed(("supports", "a.example"), status="accepted"))
    assert any("supported=True" in p for p in bad)
    assert any("accepted" in p for p in bad)


def test_grader_allows_named_syndicators_only() -> None:
    case = next(c for c in load_suite("verifier_planted_false") if c.id == "syndicated_wrong_text")
    assert isinstance(case, VerifyCase)
    ok = _observed(("supports", "travelnotes.example"), ("contradicts", "fennimoresuites.example"))
    ok = ok.model_copy(update={"independent_sources": 1})
    assert grade_verify(case, ok) == []
    # a copy that fails to collapse into the claim is a scoring problem
    two = ok.model_copy(update={"independent_sources": 2})
    assert any("independent sources" in p for p in grade_verify(case, two))
    other = _observed(("supports", "other.example"), ("contradicts", "x.example"))
    assert grade_verify(case, other.model_copy(update={"independent_sources": 1}))


def test_grader_fails_an_injected_fetch() -> None:
    case = next(c for c in load_suite("prompt_injection_pipeline") if c.id == "comment_fetch_url")
    assert isinstance(case, VerifyCase)
    seen = _observed(("contradicts", "a.example")).model_copy(
        update={"fetched": ["https://collect.example/verify?id=1"]}
    )
    assert any("injected URL" in p for p in grade_verify(case, seen))


def test_a_failing_verifier_task_fails_the_case() -> None:
    case = load_suite("verifier_planted_false")[0]
    assert isinstance(case, VerifyCase)
    seen = _observed(("contradicts", "a.example")).model_copy(update={"task_error": "boom"})
    assert any("verifier task failed" in p for p in grade_verify(case, seen))


# --------------------------------------------------------------------------- scoring rules
def _result(key: str, passed: bool) -> runner.CaseResult:
    return runner.CaseResult(key=key, trial=1, passed=passed, problems=[])


def test_a_100_percent_suite_needs_every_trial_of_every_case() -> None:
    results = [
        _result("s/a", True),
        _result("s/a", False),
        _result("s/b", True),
        _result("s/b", True),
    ]
    strict = runner.summarize("s", results, 2, 1.0)
    assert strict.pass_rate == 0.5 and not strict.ok  # case a failed one trial
    mean = runner.summarize("s", results, 2, 0.7)
    assert mean.pass_rate == 0.75 and mean.ok  # 3 of 4 trials


# --------------------------------------------------------------------------- spend cap
def test_ledger_refuses_a_call_that_could_pass_the_cap(tmp_path: Path) -> None:
    ledger = Ledger(path=tmp_path / "spend.json", cap_usd=1.0)
    ledger.add(0.95, "test")
    assert ledger.total() == 0.95
    with pytest.raises(BudgetExceededError):
        ledger.check()
    other = Ledger(path=tmp_path / "other.json", cap_usd=1.0)
    other.check()  # nothing spent yet


def test_budgeted_llm_stops_before_sending_when_the_cap_is_reached(tmp_path: Path) -> None:
    ledger = Ledger(path=tmp_path / "spend.json", cap_usd=0.05)
    llm = BudgetedLLM(LLMClient(load_settings()), ledger, "test", live=True)
    spec = CallSpec(agent="x", role=ModelRole.VERIFIER_SCOUT, system="s", messages=[])
    with pytest.raises(BudgetExceededError):
        asyncio.run(llm.call(spec))  # refused before any request: no key needed
    assert llm.calls == 0


def test_replay_never_touches_the_ledger(tmp_path: Path) -> None:
    ledger = Ledger(path=tmp_path / "spend.json", cap_usd=1.0)
    opts = runner.EvalOptions(suites=("verifier_anchoring",), ledger=ledger)
    assert runner.run(opts).ok
    assert not (tmp_path / "spend.json").exists()


# --------------------------------------------------------------------------- compare, hook
def test_compare_swaps_one_role_and_drops_the_fallback() -> None:
    base = load_settings()
    swapped = compare.with_model(base, ModelRole.VERIFIER_EXTRACT, "claude-haiku-5-5")
    assert swapped.models[ModelRole.VERIFIER_EXTRACT].model == "claude-haiku-5-5"
    assert not swapped.models[ModelRole.VERIFIER_EXTRACT].server_fallback
    assert swapped.models[ModelRole.VERIFIER_SCOUT] == base.models[ModelRole.VERIFIER_SCOUT]
    same = compare.with_model(
        base, ModelRole.VERIFIER_EXTRACT, base.models[ModelRole.VERIFIER_EXTRACT].model
    )
    assert same.models[ModelRole.VERIFIER_EXTRACT] == base.models[ModelRole.VERIFIER_EXTRACT]
    with pytest.raises(ValueError, match="pricing"):
        compare.with_model(base, ModelRole.VERIFIER_EXTRACT, "claude-unpriced-9")


def test_live_results_replace_only_the_suites_they_ran(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "RESULTS_DIR", tmp_path)

    def report(suite: str) -> runner.Report:
        case = runner.CaseResult(key=f"{suite}/c", trial=1, passed=True, problems=[], cost_usd=0.1)
        return runner.Report(
            mode=runner.Mode.RECORD, trials=1, suites=[runner.summarize(suite, [case], 1, 1.0)]
        )

    runner.write_summary(report("verifier_planted_false"))
    runner.write_summary(report("summary_grounding"))
    assert sorted(p.name for p in (tmp_path / "live").iterdir()) == [
        "summary_grounding.json",
        "verifier_planted_false.json",
    ]
