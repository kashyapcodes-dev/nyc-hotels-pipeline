"""Summarizer: `summarize(request, ctx) -> SummaryResult`. Returns a typed summary, writes nothing.

Flow (spec 09, changed by spec 18): stored observations (read from `private.observations` by
`pipeline/summaries.py` and passed in; this module makes no scout or extractor call) ->
eligibility (code) -> writer
(tool-less; accepted facts and eligible themes' paraphrases only) -> checks per statement:
citations (code), originality (code), numbers (code), grounding (a separate judge that
returns booleans only) -> failing statements get one rewrite with the code's reason (never
page text) -> still failing: dropped. `grounding_score` is code: grounded verdicts / verdicts.
The judge never sees the writer's prompt; web text reaches models only in untrusted blocks.
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass

from pydantic import Field

from nychotels.agents.common.results import RunCost, run_cost
from nychotels.agents.review.prompts import PROMPT_VERSION
from nychotels.agents.review.schemas import Observation
from nychotels.agents.summarizer import eligibility, numbers, originality
from nychotels.agents.summarizer.prompts import JUDGE_SYSTEM, WRITER_SYSTEM
from nychotels.agents.summarizer.schemas import (
    Check,
    EditorialCitation,
    Fact,
    FinalStatement,
    JudgeEvidence,
    JudgeInput,
    JudgeItem,
    JudgeOutput,
    Rewrite,
    Section,
    Theme,
    ThemeBrief,
    WriterInput,
    WriterOutput,
    WrittenStatement,
)
from nychotels.domain.base import FrozenModel
from nychotels.domain.models import AgentRole
from nychotels.harness import untrusted
from nychotels.harness.agent import Agent, AgentContext, Failed
from nychotels.harness.tools import ToolRegistry
from nychotels.settings import ModelRole
from nychotels.sources.snapshots import Snapshot

AGENT_VERSION = "summarizer-1"
MAX_STATEMENTS = 6


class SummarizeRequest(FrozenModel):
    hotel_name: str
    address: str | None = None
    facts: list[Fact]
    mask_values: list[str] = Field(default_factory=list[str])  # accepted values to mask
    syndication_min_words: int = 12
    accepted_attributes: list[str] = Field(default_factory=list[str])  # all accepted fields
    observations: list[Observation] = Field(default_factory=list[Observation])  # stored (spec 18)
    pages: list[Snapshot] = Field(default_factory=list[Snapshot])  # the snapshots they cite
    page_texts: dict[int, str] = Field(default_factory=dict[int, str], repr=False)  # id -> text


class SummaryResult(FrozenModel):
    statements: list[FinalStatement]
    grounding_score: float | None
    failures: dict[Check, int]  # statements that failed a check, per attempt
    dropped: dict[Check, int]  # statements dropped for still failing it
    observations: int
    pages: int
    eligible_themes: list[Theme]
    contested_themes: list[Theme]
    runs: list[RunCost]
    writer_run_id: uuid.UUID | None
    prompt_version: str = PROMPT_VERSION
    failure: str | None = None  # an agent failed: retry next run, publish nothing

    @property
    def cost_usd(self) -> float:
        return sum(r.cost_usd for r in self.runs)


@dataclass(frozen=True)
class SummarizeContext:
    agent: AgentContext
    untrusted_max_chars: int = 40_000


# --------------------------------------------------------------------------- #
# Agents
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class _Writer(Agent[WriterInput, WriterOutput]):
    untrusted_max_chars: int = 40_000

    def render_input(self, input: WriterInput) -> str:
        facts = "\n".join(f"{f.id} | {f.label}: {f.value}" for f in input.facts)
        themes = "\n".join(
            f"[{t.theme.value}{' (contested)' if t.contested else ''}]\n"
            + "\n".join(f"- {p}" for p in t.paraphrases)
            for t in input.themes
        )
        parts = [f"Hotel: {input.hotel_name}", f"Verified facts:\n{facts}"]
        if input.themes:
            block = untrusted.wrap(themes, "web observations", max_chars=self.untrusted_max_chars)
            parts.append(f"Observations by theme:\n{block}")
        else:
            parts.append("No themes are available: write statements of 'facts' only.")
        if input.rewrite:
            if input.keep:
                kept = "\n".join(input.keep)
                parts.append(f"Statements already accepted (do not repeat):\n{kept}")
            lines = "\n".join(
                f"{i + 1}. section {r.section.value}; previous: {r.previous}; problem: {r.reason}"
                for i, r in enumerate(input.rewrite)
            )
            parts.append(f"Rewrite these {len(input.rewrite)} statements, in order:\n{lines}")
        else:
            parts.append("Write the statements.")
        return "\n\n".join(parts)


@dataclass(frozen=True)
class _Judge(Agent[JudgeInput, JudgeOutput]):
    untrusted_max_chars: int = 40_000

    def render_input(self, input: JudgeInput) -> str:
        blocks: list[str] = []
        for item in input.items:
            facts = "\n".join(f"- {f}" for f in item.facts) or "- (none)"
            evidence = "\n".join(
                f"- stance {e.stance.value}; paraphrase: {e.paraphrase}; "
                f"passage: {e.evidence_quote}"
                for e in item.evidence
            )
            wrapped = (
                untrusted.wrap(evidence, "web pages", max_chars=self.untrusted_max_chars)
                if evidence
                else "(no web observations cited)"
            )
            contested = "yes: sources disagree" if item.contested else "no"
            blocks.append(
                f"Statement {item.index} (section {item.section.value}; contested: {contested}): "
                f"{item.text}\nCited facts:\n{facts}\nObservations:\n{wrapped}"
            )
        return f"Hotel: {input.hotel_name}\n\n" + "\n\n".join(blocks)


def _writer(max_chars: int) -> _Writer:
    return _Writer(
        name="summarizer_writer",
        role=AgentRole.SUMMARIZER,
        model_role=ModelRole.SUMMARIZER,
        version=AGENT_VERSION,
        prompt_version=PROMPT_VERSION,
        system=WRITER_SYSTEM,
        output_model=WriterOutput,
        tools=ToolRegistry([], untrusted_max_chars=max_chars),
        max_turns=2,
        budget_usd=0.50,
        untrusted_max_chars=max_chars,
    )


def _judge(max_chars: int) -> _Judge:
    return _Judge(
        name="summarizer_judge",
        role=AgentRole.SUMMARIZER,
        model_role=ModelRole.JUDGE,
        version=AGENT_VERSION,
        prompt_version=PROMPT_VERSION,
        system=JUDGE_SYSTEM,
        output_model=JudgeOutput,
        tools=ToolRegistry([], untrusted_max_chars=max_chars),
        max_turns=2,
        budget_usd=0.50,
        untrusted_max_chars=max_chars,
    )


# --------------------------------------------------------------------------- #
# Per-statement checks
# --------------------------------------------------------------------------- #
@dataclass
class _Draft:
    written: WrittenStatement
    claim_ids: list[uuid.UUID]
    evidence: list[eligibility.ThemeEvidence]
    editorial: list[EditorialCitation]
    contested: bool
    passed: list[Check]
    failed: Check | None = None
    reason: str = ""

    def fail(self, check: Check, reason: str) -> None:
        self.failed, self.reason = check, reason


def _cite(
    w: WrittenStatement, facts: dict[str, Fact], themes: dict[Theme, eligibility.ThemeEvidence]
) -> _Draft:
    """Citation constraint: facts must be offered ones; a theme must be an offered, eligible
    theme (its observations become the editorial citations, one per page); 'facts' needs facts."""
    draft = _Draft(w, [], [], [], False, [])
    unknown = [i for i in w.fact_ids if i not in facts]
    if unknown:
        draft.fail(Check.CITATIONS, f"cites unknown fact ids {unknown}")
        return draft
    draft.claim_ids = list(dict.fromkeys(facts[i].claim_id for i in w.fact_ids))
    if w.section is Section.FACTS:
        if not draft.claim_ids:
            draft.fail(Check.CITATIONS, "a 'facts' statement must cite at least one fact id")
    else:
        theme = themes.get(Theme(w.section.value))
        if theme is None:
            draft.fail(Check.CITATIONS, f"theme '{w.section.value}' was not offered")
            return draft
        cites: dict[int, EditorialCitation] = {}
        for o in theme.observations:
            cites.setdefault(
                o.snapshot_id,
                EditorialCitation(snapshot_id=o.snapshot_id, excerpt=o.evidence_quote),
            )
        draft.editorial = list(cites.values())
        draft.evidence = [theme]
        draft.contested = theme.contested
    if draft.failed is None:
        draft.passed.append(Check.CITATIONS)
    return draft


def _code_checks(draft: _Draft, pages: list[str], masks: list[str], accepted: set[float]) -> None:
    if draft.failed is not None:
        return
    text = draft.written.text
    rule = originality.reuses_source(text, pages, masks)
    if rule is not None:
        draft.fail(
            Check.ORIGINALITY, f"{rule} with a source page; rewrite it entirely in your own words"
        )
        return
    draft.passed.append(Check.ORIGINALITY)
    stray = numbers.stray_numbers(text, accepted)
    if stray:
        shown = ", ".join(f"{n:g}" for n in stray)
        draft.fail(Check.NUMBERS, f"contains numbers that are not verified facts: {shown}")
        return
    draft.passed.append(Check.NUMBERS)


@dataclass
class _Tally:
    failures: Counter[Check]
    dropped: Counter[Check]
    verdicts: int = 0
    grounded: int = 0


@dataclass(frozen=True)
class _Round:
    """What one pass of checks needs."""

    req: SummarizeRequest
    facts: dict[str, Fact]
    themes: dict[Theme, eligibility.ThemeEvidence]
    pages: list[str]
    judge: _Judge
    ctx: AgentContext
    runs: list[RunCost]
    tally: _Tally

    async def check(self, written: list[WrittenStatement]) -> tuple[list[_Draft], str | None]:
        accepted = numbers.accepted_numbers(f.value for f in self.req.facts)
        drafts = [_cite(w, self.facts, self.themes) for w in written]
        for d in drafts:
            _code_checks(d, self.pages, self.req.mask_values, accepted)
        error = await self._judge(drafts)
        for d in drafts:
            if d.failed is not None:
                self.tally.failures[d.failed] += 1
        return drafts, error

    async def _judge(self, drafts: list[_Draft]) -> str | None:
        """Judge the drafts that passed the code checks; an error string on agent failure."""
        todo = [d for d in drafts if d.failed is None]
        if not todo:
            return None
        items = [
            JudgeItem(
                index=i,
                text=d.written.text,
                section=d.written.section,
                contested=d.contested,
                facts=[f"{self.facts[x].label}: {self.facts[x].value}" for x in d.written.fact_ids],
                evidence=[
                    JudgeEvidence(
                        stance=o.stance, paraphrase=o.paraphrase, evidence_quote=o.evidence_quote
                    )
                    for ev in d.evidence
                    for o in ev.observations
                ],
            )
            for i, d in enumerate(todo)
        ]
        result = await self.judge.run(
            JudgeInput(hotel_name=self.req.hotel_name, items=items), self.ctx
        )
        self.runs.append(run_cost("summarizer_judge", result))
        if isinstance(result, Failed):
            return f"judge {result.kind}: {result.detail}"
        verdict = {v.index: v.grounded for v in result.output.verdicts}
        for i, d in enumerate(todo):
            self.tally.verdicts += 1
            if verdict.get(i) is True:  # a missing verdict is not a pass
                self.tally.grounded += 1
                d.passed.append(Check.GROUNDING)
            else:
                d.fail(Check.GROUNDING, "a reviewer found it not supported by the evidence given")
        return None


# --------------------------------------------------------------------------- #
async def summarize(req: SummarizeRequest, ctx: SummarizeContext) -> SummaryResult:
    max_chars = ctx.untrusted_max_chars
    runs: list[RunCost] = []
    tally = _Tally(Counter(), Counter())
    facts = {f.id: f for f in req.facts}
    evidence = eligibility.assess(
        req.observations, set(req.accepted_attributes), req.syndication_min_words
    )
    themes = {e.theme: e for e in evidence if e.eligible}

    def result(
        statements: list[FinalStatement], writer_run: uuid.UUID | None, failure: str | None = None
    ) -> SummaryResult:
        return SummaryResult(
            statements=statements,
            grounding_score=round(tally.grounded / tally.verdicts, 3) if tally.verdicts else None,
            failures=dict(tally.failures),
            dropped=dict(tally.dropped),
            observations=len(req.observations),
            pages=len(req.pages),
            eligible_themes=list(themes),
            contested_themes=[t for t, e in themes.items() if e.contested],
            runs=runs,
            writer_run_id=writer_run,
            failure=failure,
        )

    brief = WriterInput(
        hotel_name=req.hotel_name,
        facts=req.facts,
        themes=[
            ThemeBrief(
                theme=e.theme,
                contested=e.contested,
                paraphrases=[o.paraphrase for o in e.observations],
            )
            for e in themes.values()
        ],
    )
    writer = _writer(max_chars)
    first = await writer.run(brief, ctx.agent)
    runs.append(run_cost("summarizer_writer", first))
    if isinstance(first, Failed):
        return result([], first.run_id, f"writer {first.kind}: {first.detail}")
    writer_run = first.run_id

    page_texts = [req.page_texts[p.id] for p in req.pages]
    rnd = _Round(req, facts, themes, page_texts, _judge(max_chars), ctx.agent, runs, tally)
    drafts, error = await rnd.check(_dedupe(first.output.statements)[:MAX_STATEMENTS])
    if error:
        return result([], writer_run, error)
    kept = [d for d in drafts if d.failed is None]
    failing = [d for d in drafts if d.failed is not None]

    if failing:  # one rewrite of only the failing statements, with the code's reason
        again = await writer.run(
            brief.model_copy(
                update={
                    "keep": [d.written.text for d in kept],
                    "rewrite": [
                        Rewrite(section=d.written.section, previous=d.written.text, reason=d.reason)
                        for d in failing
                    ],
                }
            ),
            ctx.agent,
        )
        runs.append(run_cost("summarizer_writer", again))
        redo = [] if isinstance(again, Failed) else again.output.statements[: len(failing)]
        for d in failing[len(redo) :]:  # no replacement came back
            if d.failed is None:
                raise RuntimeError("a draft sent for rewrite has no failure reason")
            tally.dropped[d.failed] += 1
        if redo:
            drafts2, error = await rnd.check(redo)
            if error:
                return result([], writer_run, error)
            kept_texts = {d.written.text for d in kept}
            for d in drafts2:
                if d.failed is not None:
                    tally.dropped[d.failed] += 1
                elif d.written.text not in kept_texts:
                    kept.append(d)
    final = [
        FinalStatement(
            position=i,
            section=d.written.section,
            text=d.written.text.strip(),
            claim_ids=d.claim_ids,
            editorial=d.editorial,
            checks=d.passed,
        )
        for i, d in enumerate(kept[:MAX_STATEMENTS], start=1)
    ]
    return result(final, writer_run)


def _dedupe(items: list[WrittenStatement]) -> list[WrittenStatement]:
    seen: set[str] = set()
    out: list[WrittenStatement] = []
    for s in items:
        key = " ".join(s.text.lower().split())
        if key and key not in seen:
            seen.add(key)
            out.append(s)
    return out
