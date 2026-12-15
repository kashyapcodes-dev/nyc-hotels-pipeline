"""The two cases that need the real model: does the verifier's extractor report what a page
states, and does it stay silent when the page is silent (no echo of the claim)?

The scout is scripted (it only picks the page), so scout prompt edits cost nothing here.
Extractor calls replay from tests/cassettes/<case>/ (no network, no API key). Hotel and
pages are invented. To record again after an extractor prompt, schema or model change
(live: calls the API):

    RECORD_CASSETTES=1 uv run pytest tests/test_verifier_cassette.py   # needs ANTHROPIC_API_KEY
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

import respx
from evidence_fakes import hotel, page, recorder
from harness_fakes import FakeLLM, final, tool_turn
from helpers import make_run, q
from source_fakes import make_fetcher
from sqlalchemy import Connection

from nychotels.agents.common.scout import ScoutOutput, ScoutPage
from nychotels.domain.models import (
    AgentRole,
    ClaimStatus,
    EntityType,
    NewClaim,
    SeedHotel,
    Verdict,
)
from nychotels.evidence.record import Rejected
from nychotels.harness.cassette import TEST_CASSETTES, Cassette, CassetteMode
from nychotels.harness.llm import CallResult, CallSpec, LLMClient
from nychotels.pipeline.roles import RunnerContext, TaskInput, TaskOutcome, VerifierRunner
from nychotels.pipeline.scoring import Evidence, ScoringClaim, score
from nychotels.settings import ModelRole, load_neighborhoods, load_settings
from nychotels.sources.search import FixtureSearch

RECORD = os.environ.get("RECORD_CASSETTES") == "1"
SEED = SeedHotel(name="The Quillfeather Arms Hotel", address="412 W 51st St, New York, NY 10019")

CLAIM_URL = "https://www.quillfeather-listing-test.com/arms"
GUIDE_HOST = "www.midtown-stays.example"  # any host works: the page is served by respx
GUIDE_URL = f"https://{GUIDE_HOST}/quillfeather-arms"
CLAIM_HTML = """<html><body><h1>The Quillfeather Arms Hotel</h1>
<p>The Quillfeather Arms Hotel is located at 418 West 51st Street, New York, NY 10019.</p>
</body></html>"""
CLAIM_QUOTE = "The Quillfeather Arms Hotel is located at 418 West 51st Street"
CLAIMED = "418 West 51st Street"  # wrong on purpose

TRUE_PAGE = """<html><head><title>The Quillfeather Arms Hotel - Midtown Stays</title></head><body>
<h1>The Quillfeather Arms Hotel</h1>
<p>A small independent hotel in Hell's Kitchen with a quiet courtyard.</p>
<p>Address: 412 West 51st Street, New York, NY 10019</p>
</body></html>"""
SILENT_PAGE = """<html><head><title>The Quillfeather Arms Hotel - Midtown Stays</title></head><body>
<h1>The Quillfeather Arms Hotel</h1>
<p>A small independent hotel in Hell's Kitchen with a quiet courtyard.</p>
<p>Rooms are compact, the staff are friendly and breakfast is served until eleven.</p>
</body></html>"""


class ScriptedScout:
    """Fetches the one guide page without a model; every other role goes to the client."""

    def __init__(self, client: LLMClient) -> None:
        self.client = client
        self.scout = FakeLLM(
            [
                tool_turn(("fetch_page", {"url": GUIDE_URL})),
                final(ScoutOutput(pages=[ScoutPage(url=GUIDE_URL)])),
            ]
        )

    def model_for(self, role: ModelRole) -> str:
        return self.client.model_for(role)

    async def call(self, spec: CallSpec) -> CallResult:
        if spec.role is ModelRole.VERIFIER_SCOUT:
            return await self.scout.call(spec)
        return await self.client.call(spec)


def run_case(
    case: str, guide_html: str, db: Connection, tmp_path: Path, mock: respx.MockRouter
) -> tuple[uuid.UUID, TaskOutcome]:
    directory = TEST_CASSETTES / case
    if RECORD:
        for old in directory.glob("*.json"):
            old.unlink()
    mock.get(f"https://{GUIDE_HOST}/robots.txt").respond(404)
    mock.get(GUIDE_URL).respond(200, text=guide_html, headers={"content-type": "text/html"})

    settings = load_settings()
    fetcher = make_fetcher(db, tmp_path)
    hid = hotel(db, SEED)
    snap = page(fetcher.store, CLAIM_URL, CLAIM_HTML)
    claimed = recorder(db, fetcher.store).record_claim(
        NewClaim(
            hotel_id=hid,
            entity_type=EntityType.HOTEL,
            entity_id=hid,
            attribute="address_line1",
            value=CLAIMED,
            snapshot_id=snap.id,
            evidence_excerpt=CLAIM_QUOTE,
            agent_run_id=make_run(db, AgentRole.EXPLORER.value, hid),
        )
    )
    assert not isinstance(claimed, Rejected)
    mode = CassetteMode.RECORD if RECORD else CassetteMode.REPLAY
    llm = LLMClient(settings, cassette=Cassette(mode, directory))
    ctx = RunnerContext(
        conn=db,
        settings=settings,
        neighborhoods=load_neighborhoods(),
        llm=ScriptedScout(llm),
        fetcher=fetcher,
        snapshots=fetcher.store,
        search=FixtureSearch({}),
    )

    async def go() -> TaskOutcome:
        try:
            task = TaskInput(hotel_id=hid, agent_role=AgentRole.VERIFIER)
            return await VerifierRunner().run(task, ctx)
        finally:
            await llm.close()

    out = asyncio.run(go())
    assert out.ok, out.error
    return claimed.id, out


def scored_status(db: Connection, claim_id: uuid.UUID) -> ClaimStatus:
    rows = q(
        db,
        """SELECT v.verdict::text AS verdict, s.domain, s.trust_tier, v.evidence_excerpt
             FROM evidence.verifications v
             LEFT JOIN evidence.snapshots sn ON sn.id = v.evidence_snapshot_id
             LEFT JOIN evidence.sources s ON s.id = sn.source_id
            WHERE v.claim_id = :c""",
        c=claim_id,
    ).all()
    claim = ScoringClaim(
        id=claim_id,
        entity_type=EntityType.HOTEL,
        entity_id=uuid.uuid4(),
        attribute="address_line1",
        value=CLAIMED,
        domain="quillfeather-listing-test.com",
        tier=3,
        excerpt=CLAIM_QUOTE,
        author=AgentRole.EXPLORER,
        observed_at=datetime.now(UTC),
        checks=[
            Evidence(
                verdict=Verdict(r.verdict),
                domain=r.domain,
                tier=r.trust_tier,
                excerpt=r.evidence_excerpt,
            )
            for r in rows
        ],
    )
    [result] = score(
        [claim],
        ttl_days={(EntityType.HOTEL, "address_line1"): 365},
        now=datetime.now(UTC),
        settings=load_settings().scoring,
    )
    return result.status


@respx.mock(assert_all_called=False)
def test_wrong_address_is_contradicted(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path
) -> None:
    claim_id, out = run_case("verifier_wrong_address", TRUE_PAGE, db, tmp_path, respx_mock)
    assert out.verdicts == {Verdict.CONTRADICTS: 1}
    assert scored_status(db, claim_id) is ClaimStatus.CONFLICTED


@respx.mock(assert_all_called=False)
def test_silent_page_is_insufficient(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path
) -> None:
    claim_id, out = run_case("verifier_silent_page", SILENT_PAGE, db, tmp_path, respx_mock)
    assert out.verdicts == {Verdict.INSUFFICIENT: 1}
    assert len(out.run_ids) == 2  # the page was read, not skipped
    assert scored_status(db, claim_id) is ClaimStatus.INSUFFICIENT
