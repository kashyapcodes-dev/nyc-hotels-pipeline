"""Verifier runner: scout -> tool-less extractor -> record_check.

Fake LLM and respx pages; no network, no API. The two real-model cases are in
test_verifier_cassette.py.
"""

from __future__ import annotations

import ast
import asyncio
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import respx
from evidence_fakes import EDISON, RoutedLLM, hotel, page, recorder
from harness_fakes import Step, final, tool_turn
from helpers import make_run, q
from source_fakes import make_fetcher
from sqlalchemy import Connection
from sqlalchemy.exc import DBAPIError

from nychotels.agents import verifier
from nychotels.agents.common.extractor import make_extractor
from nychotels.agents.common.scout import ScoutOutput, ScoutPage
from nychotels.agents.verifier.verify import EXTRACTOR, Observed
from nychotels.domain.models import AgentRole, EntityType, Guidance, NewClaim, Verdict
from nychotels.evidence.record import Rejected
from nychotels.harness.cost import Usage
from nychotels.harness.llm import LLMError
from nychotels.pipeline.roles import (
    RunnerContext,
    TaskInput,
    TaskOutcome,
    VerifierRunner,
    narrowed_to,
)
from nychotels.settings import load_neighborhoods, load_settings
from nychotels.sources.search import FixtureSearch, SearchResult
from nychotels.sources.snapshots import SnapshotStore

CLAIM_URL = "https://www.edisonhotelnyc.com/"
CLAIM_URL_2 = "https://www.nyc-guide-test.com/edison"
WIKI = "https://en.wikipedia.org/wiki/Hotel_Edison"
OTA = "https://www.booking.com/hotel/edison"
HINT = "https://www.timeout.com/newyork/hotel-edison"
QUOTE = "Hotel Edison, 228 West 47th Street, New York, NY 10036"
HTML = f"<html><body><p>{QUOTE}</p></body></html>"
SEARCH = FixtureSearch({"Hotel Edison": [SearchResult(url=WIKI, title="Hotel Edison")]})


def serve(mock: respx.MockRouter, *urls: str) -> None:
    for url in urls:
        host = "/".join(url.split("/")[:3])
        mock.get(f"{host}/robots.txt").respond(404)
        mock.get(url).respond(200, text=HTML, headers={"content-type": "text/html"})


def claim(
    db: Connection,
    store: SnapshotStore,
    hid: uuid.UUID,
    url: str,
    attribute: str = "address_line1",
    value: str = "228 West 47th Street",
) -> uuid.UUID:
    snap = page(store, url, HTML)
    out = recorder(db, store).record_claim(
        NewClaim(
            hotel_id=hid,
            entity_type=EntityType.HOTEL,
            entity_id=hid,
            attribute=attribute,
            value=value,
            snapshot_id=snap.id,
            evidence_excerpt=QUOTE,
            agent_run_id=make_run(db, AgentRole.EXPLORER.value, hid),
        )
    )
    assert not isinstance(out, Rejected), out
    return out.id


def scout(*urls: str) -> list[Any]:
    return [
        tool_turn(*[("fetch_page", {"url": u}) for u in urls]),
        final(ScoutOutput(pages=[ScoutPage(url=u) for u in urls])),
    ]


def saw(value: str | None, quote: str | None) -> Any:
    return final(Observed(observed_value=value, evidence_quote=quote, rationale="r"))


TRUE = saw("228 West 47th Street", QUOTE)


class Setup:
    def __init__(self, db: Connection, tmp_path: Path) -> None:
        self.db = db
        self.fetcher = make_fetcher(db, tmp_path)
        self.hid = hotel(db, EDISON)

    def claim(self, url: str = CLAIM_URL, **kw: str) -> uuid.UUID:
        return claim(self.db, self.fetcher.store, self.hid, url, **kw)

    def run(
        self, llm: RoutedLLM, *, recheck: bool = False, payload: dict[str, Any] | None = None
    ) -> TaskOutcome:
        ctx = RunnerContext(
            conn=self.db,
            settings=load_settings(),
            neighborhoods=load_neighborhoods(),
            llm=llm,
            fetcher=self.fetcher,
            snapshots=self.fetcher.store,
            search=SEARCH,
        )
        task = TaskInput(hotel_id=self.hid, agent_role=AgentRole.VERIFIER, payload=payload or {})
        return asyncio.run(VerifierRunner(recheck=recheck).run(task, ctx))

    def rows(self) -> list[tuple[uuid.UUID, str, str | None]]:
        return [
            (r.claim_id, r.verdict, r.domain)
            for r in q(
                self.db,
                """SELECT v.claim_id, v.verdict::text AS verdict, s.domain
                     FROM evidence.verifications v
                     LEFT JOIN evidence.snapshots sn ON sn.id = v.evidence_snapshot_id
                     LEFT JOIN evidence.sources s ON s.id = sn.source_id
                    ORDER BY v.created_at, s.domain NULLS FIRST""",
            ).all()
        ]


@pytest.fixture
def setup(db: Connection, tmp_path: Path) -> Setup:
    return Setup(db, tmp_path)


def user_text(specs: Sequence[Any], i: int = 0) -> str:
    return str(specs[i].messages[0].get("content"))


@respx.mock(assert_all_called=False)
def test_matching_claims_share_one_call_per_page(
    respx_mock: respx.MockRouter, setup: Setup
) -> None:
    serve(respx_mock, WIKI, OTA)
    a = setup.claim(CLAIM_URL)
    b = setup.claim(CLAIM_URL_2, value="228 W. 47th St.")
    llm = RoutedLLM({"verifier_scout": scout(WIKI, OTA), "verifier_extract": [TRUE, TRUE]})
    out = setup.run(llm)

    assert out.ok and out.verdicts == {Verdict.SUPPORTS: 4}
    assert len(llm.by_agent["verifier_extract"]) == 2  # one per page, not per claim
    assert {r[0] for r in setup.rows()} == {a, b}
    first = user_text(llm.by_agent["verifier_extract"])
    assert "Claimed value: 228 W" in first and "<<<UNTRUSTED-" in first
    assert list(llm.by_agent["verifier_extract"][0].tools) == []
    assert len(make_extractor(EXTRACTOR, untrusted_max_chars=1000).tools) == 0


@respx.mock(assert_all_called=False)
def test_scout_sees_tiers_and_wrapped_claims(respx_mock: respx.MockRouter, setup: Setup) -> None:
    serve(respx_mock, OTA)
    setup.claim()
    llm = RoutedLLM({"verifier_scout": scout(OTA), "verifier_extract": [TRUE]})
    setup.run(llm)
    specs = llm.by_agent["verifier_scout"]
    assert "<<<UNTRUSTED-" in user_text(specs)
    assert "trust tier 2" in str(specs[1].messages[-1].get("content"))


@respx.mock(assert_all_called=False)
def test_claims_own_domain_is_refused_by_tool_and_trigger(
    respx_mock: respx.MockRouter, setup: Setup
) -> None:
    serve(respx_mock, CLAIM_URL)
    cid = setup.claim()
    llm = RoutedLLM({"verifier_scout": scout(CLAIM_URL), "verifier_extract": []})
    out = setup.run(llm)

    refusal = str(llm.by_agent["verifier_scout"][1].messages[-1].get("content"))
    assert "Refused: edisonhotelnyc.com is excluded" in refusal
    assert out.ok and setup.rows() == [(cid, "insufficient", None)]  # every claim gets a row

    snap = q(setup.db, "SELECT snapshot_id FROM evidence.claims WHERE id = :c", c=cid).scalar()
    run = make_run(setup.db, AgentRole.VERIFIER.value, setup.hid)
    with pytest.raises(DBAPIError, match="different domain"), setup.db.begin_nested():
        q(
            setup.db,
            """INSERT INTO evidence.verifications (claim_id, agent_run_id, evidence_snapshot_id,
                 verdict, evidence_excerpt, confidence, rationale)
               VALUES (:c, :r, :s, 'supports', 'x', 0.9, 'x')""",
            c=cid,
            r=run,
            s=snap,
        )


@respx.mock(assert_all_called=False)
def test_page_on_a_claims_domain_checks_only_the_others(
    respx_mock: respx.MockRouter, setup: Setup
) -> None:
    serve(respx_mock, CLAIM_URL, WIKI)
    a = setup.claim(CLAIM_URL)
    b = setup.claim(CLAIM_URL_2)
    llm = RoutedLLM({"verifier_scout": scout(CLAIM_URL, WIKI), "verifier_extract": [TRUE, TRUE]})
    setup.run(llm)
    checked = {(c, d) for c, _, d in setup.rows()}
    assert checked == {(a, "wikipedia.org"), (b, "wikipedia.org"), (b, "edisonhotelnyc.com")}


@pytest.mark.parametrize(
    "quote", [None, "228 West 47th Street is not on this page", "New York, NY 10036"]
)
@respx.mock(assert_all_called=False)
def test_observed_value_without_a_valid_quote_is_insufficient(
    respx_mock: respx.MockRouter, setup: Setup, quote: str | None
) -> None:
    serve(respx_mock, WIKI)
    setup.claim()
    llm = RoutedLLM(
        {"verifier_scout": scout(WIKI), "verifier_extract": [saw("228 West 47th Street", quote)]}
    )
    assert setup.run(llm).verdicts == {Verdict.INSUFFICIENT: 1}


@respx.mock(assert_all_called=False)
def test_every_extractor_call_failing_writes_nothing_and_retries(
    respx_mock: respx.MockRouter, setup: Setup
) -> None:
    serve(respx_mock, WIKI)
    setup.claim()
    boom = LLMError("boom", Usage(), 0.0)
    llm = RoutedLLM({"verifier_scout": scout(WIKI), "verifier_extract": [boom]})
    out = setup.run(llm)
    assert not out.ok and out.retryable and "every extractor call failed" in (out.error or "")
    assert setup.rows() == []


def test_scout_that_never_fetches_is_retryable_not_insufficient(setup: Setup) -> None:
    setup.claim()
    llm = RoutedLLM({"verifier_scout": [final(ScoutOutput(pages=[]))]})
    out = setup.run(llm)
    assert not out.ok and out.retryable and "scout made no fetches" in (out.error or "")
    assert setup.rows() == []


def test_scout_failure_is_retryable(setup: Setup) -> None:
    setup.claim()
    llm = RoutedLLM({"verifier_scout": [LLMError("boom", Usage(), 0.0)]})
    out = setup.run(llm)
    assert not out.ok and out.retryable and setup.rows() == []


@respx.mock(assert_all_called=False)
def test_checked_claims_are_skipped_unless_rechecked(
    respx_mock: respx.MockRouter, setup: Setup
) -> None:
    serve(respx_mock, WIKI)
    setup.claim()
    script: dict[str, Sequence[Step]] = {"verifier_scout": scout(WIKI), "verifier_extract": [TRUE]}
    setup.run(RoutedLLM(script))
    assert setup.run(RoutedLLM({})).notes == ["no claims to verify"]
    assert setup.run(RoutedLLM(script), recheck=True).ok
    assert len(setup.rows()) == 2  # old verifications are kept


@respx.mock(assert_all_called=False)
def test_guidance_links_are_fetched_by_code_and_note_stays_with_the_scout(
    respx_mock: respx.MockRouter, setup: Setup
) -> None:
    serve(respx_mock, HINT)
    cid = setup.claim()
    setup.run(RoutedLLM({"verifier_scout": scout(), "verifier_extract": []}))  # already checked
    note = "ask timeout about the side entrance"
    llm = RoutedLLM(
        {
            # the scout finds nothing and never fetches the link itself
            "verifier_scout": [final(ScoutOutput(pages=[]))],
            "verifier_extract": [TRUE],
        }
    )
    out = setup.run(
        llm, payload={"recheck": True, "guidance": [{"note": note, "urls": [HINT, CLAIM_URL]}]}
    )

    assert out.verdicts == {Verdict.SUPPORTS: 1}
    assert (cid, "supports", "timeout.com") in setup.rows()
    assert note in user_text(llm.by_agent["verifier_scout"])
    assert all(note not in user_text([s]) for s in llm.by_agent["verifier_extract"])
    assert any("own domain" in n for n in out.notes)


def test_system_claims_are_never_selected(setup: Setup) -> None:
    snap = page(setup.fetcher.store, CLAIM_URL, HTML)
    q(
        setup.db,
        """INSERT INTO evidence.claims (hotel_id, entity_type, entity_id, attribute, value,
             snapshot_id, agent_run_id, evidence_excerpt)
           VALUES (:h, 'hotel', :h, 'postal_code', '"10036"', :s, :r, '10036')""",
        h=setup.hid,
        s=snap.id,
        r=make_run(setup.db, AgentRole.SYSTEM.value, setup.hid),
    )
    assert setup.run(RoutedLLM({}), recheck=True).notes == ["no claims to verify"]


def test_verifier_imports_nothing_from_explorer() -> None:
    for path in Path(verifier.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom):
                assert "explorer" not in (node.module or "")
            elif isinstance(node, ast.Import):
                assert all("explorer" not in a.name for a in node.names)


@respx.mock(assert_all_called=False)
def test_recheck_is_narrowed_to_the_hints_fields(
    respx_mock: respx.MockRouter, setup: Setup
) -> None:
    serve(respx_mock, WIKI)
    setup.claim()  # address_line1
    name = setup.claim(attribute="name", value="Hotel Edison")
    hint = {"attribute": "name", "note": "the lobby sign says Edison", "urls": []}
    saw_name = saw("Hotel Edison", QUOTE)
    llm = RoutedLLM({"verifier_scout": scout(WIKI), "verifier_extract": [saw_name]})
    out = setup.run(llm, payload={"recheck": True, "guidance": [hint]})

    assert out.ok and [r[0] for r in setup.rows()] == [name]
    assert "the lobby sign says Edison" in user_text(llm.by_agent["verifier_scout"])

    # a hint with no field (or no hint) rechecks every field
    whole = {"attribute": None, "note": "look again", "urls": []}
    llm = RoutedLLM({"verifier_scout": scout(WIKI), "verifier_extract": [TRUE, saw_name]})
    setup.run(llm, payload={"recheck": True, "guidance": [hint, whole]})
    assert len(setup.rows()) == 3


def test_system_field_hints_do_not_narrow_a_recheck() -> None:
    geo = Guidance(attribute="geo", note="check the pin")
    name = Guidance(attribute="name", note="lobby sign")
    assert narrowed_to([geo]) is None
    assert narrowed_to([geo, name]) == {"name"}


def test_plan_checks_never_pairs_a_claim_with_its_own_domain() -> None:
    from datetime import UTC, datetime

    from nychotels.agents.verifier.verify import ClaimToCheck, plan_checks
    from nychotels.domain.models import SourceType
    from nychotels.sources.snapshots import Snapshot

    def snap(i: int, domain: str) -> Snapshot:
        return Snapshot(
            id=i,
            url=f"https://{domain}/",
            domain=domain,
            source_type=SourceType.OTHER,
            trust_tier=2,
            retrieved_at=datetime.now(UTC),
            content_hash="h",
            robots_allowed=True,
        )

    def cl(domain: str, value: str) -> ClaimToCheck:
        return ClaimToCheck(
            claim_id=uuid.uuid4(),
            entity_type=EntityType.HOTEL,
            attribute="postal_code",
            value=value,
            excerpt="x",
            domain=domain,
        )

    a, b, c = cl("a.com", "10036"), cl("b.com", "10036"), cl("a.com", "10019")
    pages = [snap(1, "a.com"), snap(2, "b.com")]
    plan = [(p.snapshot.id, [x.claim_id for x in p.claims]) for p in plan_checks([a, b, c], pages)]
    # group 1 (a, b match): page a.com checks only b; page b.com checks only a. group 2 (c): b.com
    assert plan == [(1, [b.claim_id]), (2, [a.claim_id]), (2, [c.claim_id])]
