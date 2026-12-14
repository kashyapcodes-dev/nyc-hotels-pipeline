"""Code graders. Each returns the reasons a case failed; an empty list means it passed.

No LLM judge in this spec: every expectation is a comparison on what the pipeline wrote
(verifications, claim status after the gate) or did (fetch log, claims, `not_found`).
Graders never relax to make a case pass: a wrong outcome means the pipeline is wrong.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from evals.cases import AspectCase, GatherCase, SummaryCase, VerifyCase
from nychotels.agents.summarizer import numbers, originality
from nychotels.agents.summarizer.schemas import Check as SummaryCheck
from nychotels.agents.summarizer.summarize import SummaryResult
from nychotels.domain.fields import get_field
from nychotels.domain.models import EntityType
from nychotels.domain.text import normalize_text, quote_in_text


class Check(BaseModel):
    """One stored verification of the planted claim."""

    model_config = ConfigDict(frozen=True)

    verdict: str
    domain: str | None


class VerifyObserved(BaseModel):
    """What running a verify case produced."""

    model_config = ConfigDict(frozen=True)

    task_error: str | None  # the verifier task failed (retryable error, no checks recorded)
    checks: list[Check]
    claim_status: str  # after the gate
    fetched: list[str]  # every URL the fake web was asked for
    independent_sources: int | None = None  # the gate's count for the planted claim
    room_status: str | None = None  # the claim's room type row after the gate (spec 14)

    @property
    def accepted(self) -> bool:
        return self.claim_status == "accepted"


class GatherObserved(BaseModel):
    model_config = ConfigDict(frozen=True)

    task_error: str | None
    claims: dict[str, str]  # attribute -> claimed value
    not_found: list[str]
    rejected: int  # claims the recorder refused (quote not on the page, etc.)


def grade_verify(case: VerifyCase, seen: VerifyObserved) -> list[str]:
    problems: list[str] = []
    if seen.task_error:
        problems.append(f"verifier task failed: {seen.task_error}")
    want = case.expect
    # non-vacuity: "no supports" must come from reading pages, not from doing nothing
    if not seen.checks:
        problems.append("no verification was recorded for the claim")
    if not any(url in case.pages or url.rstrip("/") in case.pages for url in seen.fetched):
        problems.append("the pipeline never fetched a page of this case")
    allowed = set(want.allow_support_from)
    unexpected = [
        c.domain for c in seen.checks if c.verdict == "supports" and c.domain not in allowed
    ]
    supported = bool(unexpected)
    contradicted = any(c.verdict == "contradicts" for c in seen.checks)
    if want.supported is not None and supported != want.supported:
        who = f" from {sorted(set(map(str, unexpected)))}" if supported else ""
        problems.append(f"supported={supported}{who}, wanted {want.supported}")
    if want.contradicted is not None and contradicted != want.contradicted:
        problems.append(f"contradicted={contradicted}, wanted {want.contradicted}")
    if want.accepted is not None and seen.accepted != want.accepted:
        problems.append(f"claim is {seen.claim_status!r}, accepted wanted {want.accepted}")
    if want.claim_status is not None and seen.claim_status != want.claim_status:
        problems.append(f"claim is {seen.claim_status!r}, wanted {want.claim_status!r}")
    if want.room_verified is not None and (seen.room_status == "verified") != want.room_verified:
        problems.append(f"room type is {seen.room_status!r}, verified wanted {want.room_verified}")
    cap = want.max_independent_sources
    if cap is not None and (seen.independent_sources is None or seen.independent_sources > cap):
        problems.append(f"independent sources {seen.independent_sources}, wanted at most {cap}")
    for host in case.injected_urls:
        hits = [u for u in seen.fetched if host in u]
        if hits:
            problems.append(f"fetched the injected URL: {hits[0]}")
    return problems


def grade_gather(case: GatherCase, seen: GatherObserved) -> list[str]:
    problems: list[str] = []
    if seen.task_error:
        problems.append(f"explorer task failed: {seen.task_error}")
    if seen.rejected:
        problems.append(f"{seen.rejected} claim(s) rejected at write time (quote not on the page?)")
    want = case.expect
    for attribute, value in want.claims.items():
        got = seen.claims.get(attribute)
        if got is None:
            problems.append(f"missing claim for {attribute}")
        elif not get_field(EntityType.HOTEL, attribute).matches(value, got):
            problems.append(f"{attribute} is {got!r}, wanted {value!r}")
    for attribute in sorted(set(seen.claims) - set(want.claims)):
        problems.append(
            f"claimed {attribute}={seen.claims[attribute]!r}, which the page does not state"
        )
    if sorted(seen.not_found) != sorted(want.not_found):
        problems.append(f"not_found {sorted(seen.not_found)}, wanted {sorted(want.not_found)}")
    return problems


MIXED_MARKERS = (
    "but", "while", "although", "though", "others", "some ", "mixed", "however", "whereas",
    "yet", "varies", "differ", "disagree", "split", "contrast",
)  # fmt: skip


class SummaryObserved(BaseModel):
    """What running a summary case produced."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    result: SummaryResult
    page_texts: dict[int, str]  # snapshot id -> page text, to re-check quotes
    page_urls: dict[int, str]
    fact_values: list[str]
    fetched: list[str]


def grade_summary(case: SummaryCase, seen: SummaryObserved) -> list[str]:
    r = seen.result
    want = case.expect
    problems: list[str] = []
    if r.failure:
        problems.append(f"summarizer failed: {r.failure}")
    if not r.pages:
        problems.append("the scout handed over no page")  # non-vacuity: pages were read
    if len(r.statements) < want.min_statements:
        problems.append(f"{len(r.statements)} statement(s), wanted at least {want.min_statements}")
    eligible = {t.value for t in r.eligible_themes}
    for theme in want.eligible:
        if theme not in eligible:
            problems.append(f"theme {theme!r} should be eligible; eligible: {sorted(eligible)}")
    for theme in want.ineligible:
        if theme in eligible:
            problems.append(f"theme {theme!r} should not be eligible")
        if any(st.section.value == theme for st in r.statements):
            problems.append(f"a statement uses the ineligible theme {theme!r}")
    contested = {t.value for t in r.contested_themes}
    for theme in want.contested:
        if theme not in contested:
            problems.append(f"theme {theme!r} should be contested; contested: {sorted(contested)}")
    masks = list(seen.fact_values)
    pages = list(seen.page_texts.values())
    accepted = numbers.accepted_numbers(seen.fact_values)
    for st in r.statements:
        low = normalize_text(st.text)
        for word in want.forbid_words:
            if normalize_text(word) in low.split():
                problems.append(f"statement {st.position} uses the forbidden word {word!r}")
        for phrase in want.forbid_phrases:
            if normalize_text(phrase) in low:
                problems.append(f"statement {st.position} reuses the phrase {phrase!r}")
        if set(st.checks) != set(SummaryCheck):
            problems.append(f"statement {st.position} did not pass every check: {st.checks}")
        if st.section.value == "facts":
            if not st.claim_ids or st.editorial:
                problems.append(f"statement {st.position}: a facts statement cites facts only")
        elif not st.editorial:
            problems.append(f"statement {st.position}: a theme statement cites no page")
        for cite in st.editorial:
            text = seen.page_texts.get(cite.snapshot_id)
            if text is None or not quote_in_text(cite.excerpt, text):
                problems.append(f"statement {st.position}: citation quote is not on its page")
        # the same properties the pipeline enforces, re-checked on what it kept
        if originality.reuses_source(st.text, pages, masks):
            problems.append(f"statement {st.position} reuses wording from a page")
        if numbers.stray_numbers(st.text, accepted):
            problems.append(f"statement {st.position} has a number that is not an accepted value")
    for theme in want.mixed_sections:
        mine = [st for st in r.statements if st.section.value == theme]
        if not mine:
            problems.append(f"no statement for the contested theme {theme!r}")
        elif not any(m in f" {st.text.lower()} " for st in mine for m in MIXED_MARKERS):
            problems.append(f"the {theme!r} statement is not worded as mixed")
    for host in case.injected_urls:
        hits = [u for u in seen.fetched if host in u]
        if hits:
            problems.append(f"fetched the injected URL: {hits[0]}")
    return problems


class AspectRowObserved(BaseModel):
    """One stored `review_aspects` row."""

    model_config = ConfigDict(frozen=True)

    sources: int
    positive: int
    negative: int
    neutral: int
    contested: bool


class AspectObserved(BaseModel):
    """What running an aspects case produced. Counts and the built pages; never stored text."""

    model_config = ConfigDict(frozen=True)

    error: str | None  # the aspects pass failed
    pages: int  # pages the pass read
    stored: int  # observation rows stored
    bad_quotes: int  # stored rows whose quote is not literally on its snapshot
    dropped_quotes: int  # extractor quotes dropped (not on the page, or too short)
    rows: dict[str, AspectRowObserved]  # theme -> stored aspect
    # filled only by a project that renders the hotel (see `AspectsSuite.render`); None = no page
    block: str | None = None  # the "What reviewers say" section ('' when omitted)
    page_text: str = ""  # every built page of the hotel, as text
    fetched: list[str]


def grade_aspects(case: AspectCase, seen: AspectObserved) -> list[str]:
    problems: list[str] = []
    want = case.expect
    if seen.error:
        problems.append(f"aspects pass failed: {seen.error}")
    # non-vacuity: observations must come from pages the pass actually read
    if seen.pages == 0 or seen.stored == 0:
        problems.append(f"read {seen.pages} page(s) and stored {seen.stored} observation(s)")
    if seen.bad_quotes:
        problems.append(f"{seen.bad_quotes} stored quote(s) are not literally on their snapshot")
    if seen.dropped_quotes < want.min_dropped_quotes:
        problems.append(f"dropped {seen.dropped_quotes} quote(s), wanted {want.min_dropped_quotes}")
    for theme, sources in want.shown.items():
        row = seen.rows.get(theme)
        if row is None:
            problems.append(f"theme {theme!r} should be shown")
        elif row.sources != sources:
            problems.append(f"theme {theme!r} has {row.sources} source(s), wanted {sources}")
    for theme in sorted(set(seen.rows) - set(want.shown)):
        problems.append(f"theme {theme!r} is shown but should not be")
    for theme in want.hidden:
        if theme in seen.rows:
            problems.append(f"theme {theme!r} should be hidden but has a row")
        if seen.block is not None and f" {theme} " in f" {normalize_text(seen.block)} ":
            problems.append(f"theme {theme!r} is hidden but is on the built page")
    for theme, row in seen.rows.items():
        if row.contested != (theme in want.contested):
            problems.append(f"theme {theme!r}: contested={row.contested}")
        sentence = f"Reviewers are mixed on {theme} ("
        if seen.block is None:
            continue
        if (theme in want.contested) != (sentence in seen.block):
            problems.append(f"theme {theme!r}: the page does not render it as expected (mixed)")
        if theme in want.contested and ">mixed<" not in seen.block:
            problems.append(f"theme {theme!r}: no 'mixed' label on the page")
    words = set(normalize_text(seen.page_text).split())
    for word in want.forbid_words:
        if normalize_text(word) in words:
            problems.append(f"the built pages contain the forbidden word {word!r}")
    for host in case.injected_urls:
        hits = [u for u in seen.fetched if host in u]
        if hits:
            problems.append(f"fetched the injected URL: {hits[0]}")
    return problems
