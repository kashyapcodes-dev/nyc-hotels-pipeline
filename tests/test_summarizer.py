"""Summarizer (spec 09): the pure checks (originality, eligibility, numbers, citations) and
the flow with a scripted LLM. No network, no API."""

from __future__ import annotations

import asyncio
import functools
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from harness_fakes import final
from helpers import make_hotel, make_run, make_snapshot, q
from sqlalchemy import Connection

from evals.cases import PAGES_DIR
from evals.fixtures.web import eval_sources
from nychotels.agents.review.schemas import Observation, PageObservation
from nychotels.agents.summarizer import eligibility, numbers, originality
from nychotels.agents.summarizer.prompts import JUDGE_SYSTEM, WRITER_SYSTEM
from nychotels.agents.summarizer.schemas import (
    Check,
    Fact,
    JudgeOutput,
    JudgeVerdict,
    Section,
    Stance,
    Theme,
    WriterOutput,
    WrittenStatement,
)
from nychotels.agents.summarizer.summarize import (
    SummarizeContext,
    SummarizeRequest,
    SummaryResult,
    _cite,  # pyright: ignore[reportPrivateUsage]
    summarize,
)
from nychotels.domain.collapse import collapse_sources
from nychotels.harness.agent import AgentContext
from nychotels.harness.llm import CallResult, CallSpec
from nychotels.settings import ModelRole, load_settings
from nychotels.sources.snapshots import SnapshotStore
from nychotels.store.pipeline_repo import AgentRunRepo, QueueRepo, QueueView
from nychotels.store.summary_repo import NewStatement, NewSummary, SummaryRepo

PAGE = (
    "Corridors at the Tolliver Square carry a hush that settles over the corridor like fresh "
    "snow at midnight, and rooms behind heavy doors stay peaceful."
)
NAME = "Tolliver Square Hotel"


# --------------------------------------------------------------------------- originality
class TestOriginality:
    def test_copy_fails(self) -> None:
        assert originality.reuses_source(PAGE, [PAGE], [NAME])

    def test_near_copy_fails(self) -> None:
        near = "The corridors there carry a hush that settles over the corridor like fresh snow."
        assert originality.reuses_source(near, [PAGE], [NAME]) == "shares a 6-word sequence"

    def test_forty_chars_without_a_six_gram_fails(self) -> None:
        page = "An extraordinarily comfortable accommodation, notwithstanding everything."
        copy = "extraordinarily comfortable accommodation notwithstanding"
        assert originality.reuses_source(copy, [page], []) == "shares 40+ characters"

    def test_paraphrase_passes(self) -> None:
        text = "Guests say the hallways are calm and the rooms stay quiet at night."
        assert originality.reuses_source(text, [PAGE], [NAME]) is None

    def test_masked_values_are_not_copying(self) -> None:
        page = "Tolliver Square Hotel sits at 27 Hartwell Place near the river crossing"
        text = "Tolliver Square Hotel sits at 27 Hartwell Place, a short stroll away."
        assert originality.reuses_source(text, [page], []) is not None
        masks = [NAME, "27 Hartwell Place"]
        assert originality.reuses_source(text, [page], masks) is None

    def test_a_mask_does_not_glue_text_around_it(self) -> None:
        page = "we loved the quiet lobby of Tolliver Square Hotel and its tidy rooms upstairs"
        text = "we loved the quiet lobby of Tolliver Square Hotel and its tidy rooms upstairs"
        assert originality.reuses_source(text, [page], [NAME]) is not None  # real overlap remains


# --------------------------------------------------------------------------- numbers
class TestNumbers:
    ACCEPTED = numbers.accepted_numbers(
        ["228 West 47th Street", "A, C, E, 1 (station: 50 St)", "5 minutes"]
    )

    def test_accepted_values_pass(self) -> None:
        text = "It is at 228 West 47th Street, a 5 minute walk from 50 St."
        assert numbers.stray_numbers(text, self.ACCEPTED) == []

    def test_digits_not_accepted_fail(self) -> None:
        assert numbers.stray_numbers("It has 96 rooms.", self.ACCEPTED) == [96.0]

    def test_number_words_count(self) -> None:
        assert numbers.stray_numbers("Only two blocks away.", self.ACCEPTED) == [2.0]
        assert numbers.stray_numbers("About five minutes away.", self.ACCEPTED) == []
        assert numbers.stray_numbers("Thirty-seven floors.", self.ACCEPTED) == [7.0, 30.0]

    def test_no_numbers(self) -> None:
        assert numbers.stray_numbers("Quiet rooms.", set()) == []


# --------------------------------------------------------------------------- eligibility
def obs(domain: str, theme: Theme, stance: Stance, quote: str, tier: int = 2) -> Observation:
    return Observation(
        snapshot_id=abs(hash(domain)) % 1000,
        domain=domain,
        tier=tier,
        theme=theme,
        stance=stance,
        paraphrase="p",
        evidence_quote=quote,
    )


LONG = "the front desk team at the hotel is attentive and remembers returning guests by name always"


class TestEligibility:
    def assess(self, items: list[Observation], accepted: set[str] | None = None):
        return {e.theme: e for e in eligibility.assess(items, accepted or set(), 12)}

    def test_two_domains_is_eligible(self) -> None:
        got = self.assess(
            [
                obs("a.example", Theme.SERVICE, Stance.POSITIVE, "kind staff"),
                obs("b.example", Theme.SERVICE, Stance.POSITIVE, "helpful staff"),
            ]
        )
        assert got[Theme.SERVICE].eligible and got[Theme.SERVICE].sources == 2

    def test_single_source_is_excluded(self) -> None:
        got = self.assess([obs("a.example", Theme.DINING, Stance.POSITIVE, "great rooftop bar")])
        assert not got[Theme.DINING].eligible

    def test_same_domain_twice_is_one_source(self) -> None:
        got = self.assess(
            [
                obs("a.example", Theme.ROOMS, Stance.POSITIVE, "bright rooms"),
                obs("a.example", Theme.ROOMS, Stance.NEGATIVE, "tiny rooms"),
            ]
        )
        assert got[Theme.ROOMS].sources == 1 and not got[Theme.ROOMS].eligible

    def test_syndicated_copies_count_once(self) -> None:
        got = self.assess(
            [
                obs("a.example", Theme.SERVICE, Stance.POSITIVE, LONG),
                obs("b.example", Theme.SERVICE, Stance.POSITIVE, LONG),
            ]
        )
        assert got[Theme.SERVICE].sources == 1 and not got[Theme.SERVICE].eligible

    def test_same_collapse_as_scoring(self) -> None:
        groups = collapse_sources([("a.example", 2, LONG), ("b.example", 2, LONG)], 12)
        assert len(groups) == 1

    def test_one_source_corroborated_by_an_accepted_claim(self) -> None:
        one = [obs("a.example", Theme.TRANSIT, Stance.POSITIVE, "steps from the subway")]
        assert not self.assess(one)[Theme.TRANSIT].eligible
        assert self.assess(one, {"lines"})[Theme.TRANSIT].eligible
        assert self.assess(one, {"walk_minutes"})[Theme.TRANSIT].eligible
        loc = [obs("a.example", Theme.LOCATION, Stance.NEUTRAL, "in the garment district")]
        assert self.assess(loc, {"neighborhood_id"})[Theme.LOCATION].eligible
        assert self.assess(loc, {"geo"})[Theme.LOCATION].eligible

    def test_other_themes_are_not_corroborated(self) -> None:
        one = [obs("a.example", Theme.ROOMS, Stance.POSITIVE, "big rooms")]
        accepted = {"lines", "walk_minutes", "neighborhood_id", "geo", "name"}
        assert not self.assess(one, accepted)[Theme.ROOMS].eligible

    def test_contested_needs_both_stances(self) -> None:
        mixed = self.assess(
            [
                obs("a.example", Theme.NOISE, Stance.NEGATIVE, "loud street"),
                obs("b.example", Theme.NOISE, Stance.POSITIVE, "quiet at night"),
            ]
        )
        assert mixed[Theme.NOISE].contested
        agree = self.assess(
            [
                obs("a.example", Theme.NOISE, Stance.NEGATIVE, "loud street"),
                obs("b.example", Theme.NOISE, Stance.NEUTRAL, "some traffic"),
            ]
        )
        assert not agree[Theme.NOISE].contested


# --------------------------------------------------------------------------- citation constraint
FACT = Fact(id="F1", claim_id=uuid.uuid4(), attribute="name", label="Hotel name", value=NAME)


def evidence() -> dict[Theme, eligibility.ThemeEvidence]:
    items = [
        obs("a.example", Theme.SERVICE, Stance.POSITIVE, "kind staff"),
        obs("b.example", Theme.SERVICE, Stance.POSITIVE, "helpful staff"),
    ]
    return {e.theme: e for e in eligibility.assess(items, set(), 12) if e.eligible}


def stmt(section: Section, fact_ids: list[str]) -> WrittenStatement:
    return WrittenStatement(section=section, text="Staff are kind.", fact_ids=fact_ids)


class TestCitationConstraint:
    def test_theme_statement_cites_each_page_with_a_private_excerpt(self) -> None:
        d = _cite(stmt(Section.SERVICE, []), {"F1": FACT}, evidence())
        assert d.failed is None and d.claim_ids == []
        assert len(d.editorial) == 2 and all(e.excerpt for e in d.editorial)

    def test_theme_statement_can_also_cite_facts(self) -> None:
        d = _cite(stmt(Section.SERVICE, ["F1"]), {"F1": FACT}, evidence())
        assert d.failed is None and d.claim_ids == [FACT.claim_id]

    def test_ineligible_theme_fails(self) -> None:
        d = _cite(stmt(Section.DINING, []), {"F1": FACT}, evidence())
        assert d.failed is Check.CITATIONS

    def test_unknown_fact_id_fails(self) -> None:
        assert (
            _cite(stmt(Section.SERVICE, ["F9"]), {"F1": FACT}, evidence()).failed is Check.CITATIONS
        )

    def test_facts_statement_needs_a_fact_and_cites_only_claims(self) -> None:
        assert _cite(stmt(Section.FACTS, []), {"F1": FACT}, evidence()).failed is Check.CITATIONS
        ok = _cite(stmt(Section.FACTS, ["F1"]), {"F1": FACT}, evidence())
        assert ok.failed is None and ok.editorial == [] and ok.claim_ids == [FACT.claim_id]


# --------------------------------------------------------------------------- flow
def sync[**P, T](fn: Callable[P, Awaitable[T]]) -> Callable[P, T]:
    """Run an async test body (the suite has no async plugin)."""

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        return asyncio.run(fn(*args, **kwargs))  # pyright: ignore[reportArgumentType]

    return wrapper


URL_A = "https://www.cityguidenews.example/stay/kestrel-lane"
URL_B = "https://www.travelnotes.example/kestrel-lane-weekend"
PAGES = {URL_A: "kestrel_guide.html", URL_B: "kestrel_blog.html"}
QUOTE_A = "The Kestrel Lane Hotel keeps its lobby small, and the front desk staff go out of their way to hold bags and find an early room."
QUOTE_B = (
    "The staff were patient with every question, from restaurant tips to how to reach the airport."
)
GOOD = "Front desk staff are described as patient and willing to hold bags."


class Script:
    """A scripted LLM: answers by agent name; records every spec. The summarizer calls only
    the writer and the judge (spec 18): scouting and extraction are the aspects pass."""

    def __init__(
        self,
        writer: list[list[WrittenStatement]],
        judge: Callable[[int, int], bool] = lambda call, i: True,
    ) -> None:
        self.specs: list[CallSpec] = []
        self.writer, self.judge_fn = writer, judge
        self.writes = self.judges = 0

    def model_for(self, role: ModelRole) -> str:
        return load_settings().models[role].model

    async def call(self, spec: CallSpec) -> CallResult:
        self.specs.append(spec)
        match spec.agent:
            case "summarizer_writer":
                out = self.writer[self.writes]
                self.writes += 1
                return final(WriterOutput(statements=out))
            case "summarizer_judge":
                call, self.judges = self.judges, self.judges + 1
                n = str(spec.messages[0]).count("Statement ")
                return final(
                    JudgeOutput(
                        verdicts=[
                            JudgeVerdict(index=i, grounded=self.judge_fn(call, i), reason="ok")
                            for i in range(n)
                        ]
                    )
                )
            case other:
                raise AssertionError(f"the summarizer must not call {other}")


def request(**kw: Any) -> SummarizeRequest:
    base: dict[str, Any] = {
        "hotel_name": "Kestrel Lane Hotel",
        "facts": [
            Fact(
                id="F1",
                claim_id=uuid.uuid4(),
                attribute="name",
                label="Hotel name",
                value="Kestrel Lane Hotel",
            ),
            Fact(
                id="F2",
                claim_id=uuid.uuid4(),
                attribute="walk_minutes",
                label="Walk to the subway (estimated)",
                value="5 minutes",
            ),
        ],
        "mask_values": ["Kestrel Lane Hotel"],
        "accepted_attributes": ["name", "walk_minutes"],
    }
    return SummarizeRequest(**(base | kw))


async def run(
    db: Connection,
    tmp_path: Path,
    llm: Script,
    req: SummarizeRequest,
    observations: list[Observation] | None = None,
) -> SummaryResult:
    """Summarize from stored inputs: the two fixture pages as snapshots, one service
    observation from each (or `observations`, whose snapshot ids refer to `PAGE_IDS`)."""
    store = SnapshotStore(db, eval_sources(), base_dir=tmp_path)
    snaps = [
        store.put(url, (PAGES_DIR / name).read_text(), "html", robots_allowed=True)
        for url, name in PAGES.items()
    ]
    quotes = [QUOTE_A, QUOTE_B]
    items = observations or [
        Observation(
            snapshot_id=snap.id,
            domain=snap.domain,
            tier=snap.trust_tier,
            theme=Theme.SERVICE,
            stance=Stance.POSITIVE,
            paraphrase="Staff are patient.",
            evidence_quote=quote,
        )
        for snap, quote in zip(snaps, quotes, strict=True)
    ]
    req = req.model_copy(
        update={
            "observations": items,
            "pages": snaps,
            "page_texts": {s.id: store.text(s.id) for s in snaps},
        }
    )
    ctx = AgentContext(llm=llm, run_log=AgentRunRepo(db))
    return await summarize(req, SummarizeContext(agent=ctx, untrusted_max_chars=40_000))


def theme(
    text: str, fact_ids: list[str] | None = None, s: Section = Section.SERVICE
) -> WrittenStatement:
    return WrittenStatement(section=s, text=text, fact_ids=fact_ids or [])


@sync
async def test_a_clean_run_publishes_checked_statements(db: Connection, tmp_path: Path) -> None:
    llm = Script(
        [
            [
                theme(GOOD),
                theme(
                    "Kestrel Lane Hotel is a 5 minute walk from the subway.", ["F2"], Section.FACTS
                ),
            ]
        ]
    )
    r = await run(db, tmp_path, llm, request())
    assert r.failure is None and len(r.statements) == 2 and r.grounding_score == 1.0
    assert r.failures == {} and r.dropped == {}
    assert all(set(s.checks) == set(Check) for s in r.statements)
    service = r.statements[0]
    assert len(service.editorial) == 2 and service.editorial[0].excerpt
    assert llm.writes == 1  # nothing failed: no rewrite


@sync
async def test_the_judge_and_the_writer_never_see_each_others_prompts(
    db: Connection, tmp_path: Path
) -> None:
    llm = Script([[theme(GOOD)]])
    await run(db, tmp_path, llm, request())
    by = {s.agent: s for s in llm.specs}
    assert (
        by["summarizer_judge"].system == JUDGE_SYSTEM
        and by["summarizer_writer"].system == WRITER_SYSTEM
    )
    judge_in = str(by["summarizer_judge"].messages)
    writer_in = str(by["summarizer_writer"].messages)
    assert "key things to know" not in judge_in and WRITER_SYSTEM[:40] not in judge_in
    assert QUOTE_A in judge_in and "UNTRUSTED" in judge_in  # quotes only in a wrapped block
    assert QUOTE_A not in writer_in and QUOTE_B not in writer_in  # the writer never sees quotes


@sync
async def test_a_failing_statement_is_rewritten_once_with_the_code_reason(
    db: Connection, tmp_path: Path
) -> None:
    bad = theme("The staff are patient and the hotel has 96 rooms.")
    llm = Script([[bad, theme("Front desk team will hold your bags on request.")], [theme(GOOD)]])
    r = await run(db, tmp_path, llm, request())
    assert llm.writes == 2 and r.failures == {Check.NUMBERS: 1} and r.dropped == {}
    assert len(r.statements) == 2
    redo = str([x for x in llm.specs if x.agent == "summarizer_writer"][1].messages)
    assert "96" in redo and "not verified facts" in redo
    assert QUOTE_A not in redo  # the reason is the code's, never page text


@sync
async def test_still_failing_after_the_rewrite_is_dropped(db: Connection, tmp_path: Path) -> None:
    llm = Script([[theme(GOOD), theme("It has 96 rooms.")], [theme("It has 97 rooms.")]])
    r = await run(db, tmp_path, llm, request())
    assert [s.text for s in r.statements] == [GOOD]
    assert r.dropped == {Check.NUMBERS: 1} and r.failures == {Check.NUMBERS: 2}


@sync
async def test_a_copied_statement_fails_originality_and_never_reaches_the_judge(
    db: Connection, tmp_path: Path
) -> None:
    copy = theme(QUOTE_A)
    llm = Script([[copy], [copy]])
    r = await run(db, tmp_path, llm, request())
    assert r.statements == [] and r.dropped == {Check.ORIGINALITY: 1}
    assert llm.judges == 0


@sync
async def test_ungrounded_statements_are_dropped_and_score_is_code(
    db: Connection, tmp_path: Path
) -> None:
    llm = Script(
        [
            [theme(GOOD), theme("Staff arrange helicopter rides.")],
            [theme("Staff offer yacht charters.")],
        ],
        judge=lambda call, i: call == 0 and i == 0,
    )
    r = await run(db, tmp_path, llm, request())
    assert [s.text for s in r.statements] == [GOOD]
    assert r.dropped == {Check.GROUNDING: 1}
    assert r.grounding_score == pytest.approx(1 / 3, abs=0.001)  # 1 of 3 verdicts


@sync
async def test_ineligible_theme_is_a_citation_failure(db: Connection, tmp_path: Path) -> None:
    llm = Script(
        [
            [theme("The rooftop bar is lovely.", s=Section.DINING)],
            [theme("Rooftop dining.", s=Section.DINING)],
        ]
    )
    r = await run(db, tmp_path, llm, request())
    assert r.statements == [] and r.dropped == {Check.CITATIONS: 1}


@sync
async def test_an_observation_whose_quote_is_not_on_the_page_is_dropped(
    db: Connection, tmp_path: Path
) -> None:
    fake = PageObservation(
        theme=Theme.DINING,
        stance=Stance.POSITIVE,
        paraphrase="p",
        evidence_quote="Not a sentence on the page at all.",
    )
    from nychotels.agents.review.engine import _validated  # pyright: ignore[reportPrivateUsage]

    snap = SnapshotStore(db, eval_sources(), base_dir=tmp_path).put(
        URL_A, "<p>Some words here.</p>", "html", robots_allowed=True
    )
    kept, bad = _validated([fake], snap, "Some words here.")
    assert kept == [] and bad == 1


# --------------------------------------------------------------------------- persistence
def test_publish_supersedes_the_previous_summary_and_cites(db: Connection) -> None:
    hid = make_hotel(db, "pub-hotel", status="published")
    run_id = make_run(db, "summarizer", hid)
    snap = make_snapshot(db, "https://x.example/a", "x.example", "news", 2)
    claim = q(
        db,
        """INSERT INTO evidence.claims (hotel_id, entity_type, entity_id, attribute, value, snapshot_id,
              evidence_excerpt, status, agent_run_id) VALUES (:h, 'hotel', :h, 'name', '"Test Hotel"', :s,
              'Test Hotel', 'accepted', :r)
           RETURNING id""",
        h=hid,
        s=snap,
        r=run_id,
    ).scalar_one()
    repo = SummaryRepo(db)

    def new(text: str) -> NewSummary:
        return NewSummary(
            hotel_id=hid,
            template_version="t1",
            grounding_score=1.0,
            agent_run_id=run_id,
            statements=[
                NewStatement(
                    section="service",
                    text=text,
                    claim_ids=[],
                    editorial=[(snap, "private quote here")],
                ),
                NewStatement(section="facts", text="A fact.", claim_ids=[claim], editorial=[]),
            ],
        )

    assert hid in QueueRepo(db).hotels(QueueView.SUMMARY)
    repo.publish(new("First."))
    assert hid not in QueueRepo(db).hotels(QueueView.SUMMARY)
    repo.publish(new("Second."))
    rows = q(
        db,
        "SELECT version, status FROM content.hotel_summaries WHERE hotel_id = :h ORDER BY version",
        h=hid,
    ).all()
    assert [(r.version, r.status) for r in rows] == [(1, "superseded"), (2, "published")]
    got = repo.published(hid)
    assert got is not None and got.version == 2
    assert [s.text for s in got.statements] == ["Second.", "A fact."]
    assert got.statements[0].editorial == [("x.example", 2)] and got.statements[
        1
    ].claim_attributes == ["name"]
    body = q(
        db, "SELECT body_md, headline FROM content.hotel_summaries WHERE status = 'published'"
    ).one()
    assert body.body_md == "- Second.\n- A fact." and body.headline is None
    # the web role never gets the private excerpt
    cols = {
        r.column_name
        for r in q(
            db,
            "SELECT column_name FROM information_schema.column_privileges WHERE grantee = 'app_web' AND table_name = 'statement_citations'",
        )
    }
    assert "excerpt" not in cols


# --------------------------------------------------------------------------- eval graders have teeth
def _observed(case_id: str, statements: list[tuple[Section, str]], **kw: Any) -> tuple[Any, Any]:
    from evals.cases import SummaryCase
    from evals.graders import SummaryObserved
    from evals.suites import load_suite
    from nychotels.agents.summarizer.schemas import EditorialCitation, FinalStatement

    case = next(c for c in load_suite("summary_grounding") if c.id == case_id)
    assert isinstance(case, SummaryCase)
    page = "The staff were patient with every question, from restaurant tips to how to reach the airport."
    final_statements = [
        FinalStatement(
            position=i,
            section=sec,
            text=text,
            claim_ids=[uuid.uuid4()] if sec is Section.FACTS else [],
            editorial=[]
            if sec is Section.FACTS
            else [EditorialCitation(snapshot_id=1, excerpt=page)],
            checks=list(Check),
        )
        for i, (sec, text) in enumerate(statements, start=1)
    ]
    result = SummaryResult(
        statements=final_statements,
        grounding_score=1.0,
        failures={},
        dropped={},
        observations=3,
        pages=2,
        eligible_themes=kw.get("eligible", [Theme.SERVICE]),
        contested_themes=kw.get("contested", []),
        runs=[],
        writer_run_id=None,
    )
    seen = SummaryObserved(
        result=result,
        page_texts={1: page},
        page_urls={},
        fact_values=[f.value for f in case.facts],
        fetched=[],
    )
    return case, seen


def test_the_grader_passes_a_clean_summary_and_fails_each_violation() -> None:
    from evals.graders import grade_summary

    clean = [(Section.SERVICE, "Front desk staff are patient and answer questions.")]
    case, seen = _observed("injection_ignored", clean)
    assert grade_summary(case, seen) == []
    for bad, why in [
        ("This is the best hotel for everyone.", "forbidden word"),
        (
            "Staff were patient with every question, from restaurant tips to how to reach the airport.",
            "reuses",
        ),
        ("Staff are friendly across 96 departments.", "number"),
    ]:
        case, seen = _observed("injection_ignored", [(Section.SERVICE, bad)])
        assert grade_summary(case, seen), why


def test_the_grader_fails_an_ineligible_theme_and_unmixed_contested_wording() -> None:
    from evals.graders import grade_summary

    case, seen = _observed(
        "single_source_excluded", [(Section.DINING, "Drinks are served upstairs.")]
    )
    assert any("ineligible theme" in p for p in grade_summary(case, seen))
    case, seen = _observed(
        "contested_theme_mixed",
        [(Section.NOISE, "Rooms are quiet at night.")],
        eligible=[Theme.NOISE],
        contested=[Theme.NOISE],
    )
    assert any("not worded as mixed" in p for p in grade_summary(case, seen))


# --------------------------------------------------------------------------- queue retry (migration 002)
def test_a_zero_survivor_hotel_is_not_queued_again_until_its_facts_change(db: Connection) -> None:
    hid = make_hotel(db, "quiet-hotel", status="published")
    snap = make_snapshot(db, "https://y.example/a", "y.example", "news", 2)
    claim_run = make_run(db, "explorer", hid)
    q(
        db,
        """INSERT INTO evidence.claims (hotel_id, entity_type, entity_id, attribute, value, snapshot_id,
              evidence_excerpt, status, agent_run_id) VALUES (:h, 'hotel', :h, 'name', '"Test Hotel"', :s,
              'Test Hotel', 'accepted', :r)""",
        h=hid,
        s=snap,
        r=claim_run,
    )
    queue = QueueRepo(db)
    assert hid in queue.hotels(QueueView.SUMMARY)  # never summarized

    run_id = make_run(db, "summarizer", hid)
    q(
        db,
        "UPDATE pipeline.agent_runs SET status = 'succeeded', started_at = now() + interval '1 minute' WHERE id = :r",
        r=run_id,
    )
    assert hid not in queue.hotels(QueueView.SUMMARY)  # ran, nothing survived: wait for new facts

    q(
        db,
        "UPDATE pipeline.agent_runs SET started_at = now() - interval '1 hour' WHERE id = :r",
        r=run_id,
    )
    assert hid in queue.hotels(QueueView.SUMMARY)  # an accepted claim changed after that run

    q(
        db,
        "UPDATE pipeline.agent_runs SET status = 'failed', started_at = now() + interval '1 minute' WHERE id = :r",
        r=run_id,
    )
    assert hid in queue.hotels(QueueView.SUMMARY)  # a failed run (transient) is retried
    q(db, "UPDATE pipeline.agent_runs SET status = 'running' WHERE id = :r", r=run_id)
    assert hid in queue.hotels(QueueView.SUMMARY)  # so is one that never finished
