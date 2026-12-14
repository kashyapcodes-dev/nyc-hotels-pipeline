"""`hotels explain SLUG`: why a hotel is where it is. Reads only; re-derives nothing.

Latest gate decision and its reasons, then per field: status, confidence, the stored
`rule_id`, every claim with its verifications, the agent runs with cost, and trace links.
The published summary's statements are listed with their citations (page domains only). Review
aspects (spec 18) are listed as counts and the source domains behind them, never text.
The output contains evidence excerpts: it is for this machine only, never for logs or the
site.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable

from pydantic import JsonValue
from sqlalchemy import Connection

from nychotels.domain.aspects import describe, in_window
from nychotels.domain.base import FrozenModel
from nychotels.domain.gate_reason import (
    FieldReason,
    PromotedReason,
    RejectReason,
    UnacceptedReason,
)
from nychotels.domain.models import ClaimStatus, EntityType
from nychotels.harness.tracing import session_url, trace_url
from nychotels.store.hotel_repo import HotelRepo
from nychotels.store.observation_repo import AspectRepo, ObservationReader
from nychotels.store.review_repo import (
    CheckDetail,
    ClaimDetail,
    DecisionRow,
    ExplainRepo,
    ReviewRow,
    RunDetail,
)
from nychotels.store.summary_repo import SummaryDetail, SummaryRepo

_LIVE_FIRST = {ClaimStatus.ACCEPTED: 0, ClaimStatus.SUPERSEDED: 2, ClaimStatus.REJECTED: 3}


class ClaimReport(FrozenModel):
    claim: ClaimDetail
    checks: list[CheckDetail]


class FieldReport(FrozenModel):
    entity_type: EntityType
    attribute: str
    status: str  # accepted claim's status, else the best live one; 'no_claim'
    confidence: float | None
    rule_id: str | None  # as stored in the decision
    claims: list[ClaimReport]


class AspectReport(FrozenModel):
    """One shown review aspect: stored counts, the display text, the domains counted."""

    theme: str
    text: str
    positive: int
    negative: int
    neutral: int
    sources: int
    contested: bool
    domains: list[str]


class Explanation(FrozenModel):
    slug: str
    name: str
    status: str
    decision: DecisionRow | None
    decision_trace_url: str | None
    decision_session_url: str | None  # the whole pipeline run
    fields: list[FieldReport]
    reviews: list[ReviewRow]
    summary: SummaryDetail | None
    aspects: list[AspectReport] = []
    runs: list[RunDetail]
    cost_usd: float
    trace_urls: list[str]


def _aspects(conn: Connection, hotel_id: uuid.UUID, window_days: int) -> list[AspectReport]:
    """Stored aspects with the domains of the in-window observations behind them (not the
    hotel's own domains). Counts and domains only."""
    observations = ObservationReader(conn)
    now = observations.now()
    own = observations.own_domains(hotel_id)
    stored = observations.all_for(hotel_id)
    return [
        AspectReport(
            theme=a.theme.value,
            text=describe(a),
            positive=a.positive,
            negative=a.negative,
            neutral=a.neutral,
            sources=a.sources,
            contested=a.contested,
            domains=sorted(
                {
                    o.domain
                    for o in stored
                    if o.theme is a.theme
                    and o.domain not in own
                    and in_window(o.observed_at, now, window_days)
                }
            ),
        )
        for a in AspectRepo(conn).for_hotel(hotel_id)
    ]


def explain(
    conn: Connection,
    slug: str,
    langfuse_base_url: str | None = None,
    window_days: int = 730,
) -> Explanation:
    hotel = HotelRepo(conn).get_by_slug(slug)
    repo = ExplainRepo(conn)
    decision = repo.latest_decision(hotel.id)
    rules: dict[tuple[str, str], str] = {}
    rejects: list[str] = []
    for reason in decision.reasons if decision else []:
        if isinstance(reason, FieldReason | UnacceptedReason):
            rules[(reason.entity_type, reason.attribute)] = reason.rule_id
        else:
            rejects.append(reason.rule_id)

    checks: dict[uuid.UUID, list[CheckDetail]] = {}
    for check in repo.checks(hotel.id):
        checks.setdefault(check.claim_id, []).append(check)
    groups: dict[tuple[EntityType, str], list[ClaimDetail]] = {}
    for claim in repo.claims(hotel.id):
        groups.setdefault((claim.entity_type, claim.attribute), []).append(claim)
    for entity_type, attribute in rules:  # required fields nobody claimed
        groups.setdefault((EntityType(entity_type), attribute), [])

    fields: list[FieldReport] = []
    for (etype, attribute), claims in sorted(groups.items()):
        ordered = sorted(
            claims, key=lambda c: (_LIVE_FIRST.get(c.status, 1), -(c.confidence or 0.0))
        )
        top = ordered[0] if ordered else None
        fields.append(
            FieldReport(
                entity_type=etype,
                attribute=attribute,
                status=top.status.value if top else "no_claim",
                confidence=top.confidence if top else None,
                rule_id=rules.get((etype.value, attribute)),
                claims=[ClaimReport(claim=c, checks=checks.get(c.id, [])) for c in ordered],
            )
        )

    runs = repo.runs(hotel.id)
    urls = dict.fromkeys(trace_url(r.trace_id, langfuse_base_url) for r in runs)
    return Explanation(
        slug=hotel.slug,
        name=hotel.name,
        status=hotel.status.value,
        decision=decision,
        decision_trace_url=(
            trace_url(decision.trace_id, langfuse_base_url)
            if decision and decision.trace_id
            else None
        ),
        decision_session_url=(
            session_url(str(decision.pipeline_run_id), langfuse_base_url)
            if decision and decision.pipeline_run_id
            else None
        ),
        fields=fields,
        reviews=repo.open_reviews(hotel.id),
        summary=SummaryRepo(conn).published(hotel.id),
        aspects=_aspects(conn, hotel.id, window_days),
        runs=runs,
        cost_usd=round(sum(r.cost_usd for r in runs), 6),
        trace_urls=[u for u in urls if u],
    )


def render(e: Explanation) -> str:
    out: list[str] = [f"{e.slug}  {e.name}  [{e.status}]"]
    add: Callable[[str], None] = out.append
    d = e.decision
    if d is None:
        add("no gate decision yet")
    else:
        add(
            f"decision {d.decision.value}  confidence {d.hotel_confidence:.3f}  by {d.decided_by}"
            f"  {d.created_at:%Y-%m-%d %H:%M}Z  policy {d.policy_version[:12]}"
        )
        for reason in d.reasons:
            if isinstance(reason, RejectReason | PromotedReason):
                # stored jsonb order: shorter keys first, then alphabetical
                flat = sorted(reason.to_json().items(), key=lambda kv: (len(kv[0]), kv[0]))
                add(f"  {_flat(dict(flat))}")
        add(f"  trace {e.decision_trace_url or d.trace_id}")
        if d.pipeline_run_id:
            add(f"  session {e.decision_session_url or d.pipeline_run_id}")
    for f in e.fields:
        confidence = "-" if f.confidence is None else f"{f.confidence:.3f}"
        add(
            f"\n{f.entity_type.value}.{f.attribute}: {f.status}  confidence {confidence}"
            f"  rule {f.rule_id or '-'}"
        )
        for report in f.claims:
            c = report.claim
            add(
                f"  claim {c.value!r}  [{c.status.value}]  {c.domain} (tier {c.trust_tier})"
                f"  by {c.author_role or 'person'}"
            )
            add(f'    "{_line(c.excerpt)}"')
            for k in report.checks:
                where = f"{k.domain} (tier {k.trust_tier})" if k.domain else "-"
                seen = "" if k.observed_value is None else f"  saw {k.observed_value!r}"
                add(f"    {k.verdict.value}  {where}{seen}")
                if k.excerpt:
                    add(f'      "{_line(k.excerpt)}"')
                add(f"      why: {_line(k.rationale)}")
    if e.reviews:
        add("\nopen review items:")
        for r in e.reviews:
            add(f"  {r.reason.value}  {_flat(r.detail)}")
    if e.summary:
        sm = e.summary
        score = "-" if sm.grounding_score is None else f"{sm.grounding_score:.3f}"
        add(f"\nsummary v{sm.version}  grounding {score}  template {sm.template_version}")
        for st in sm.statements:
            add(f"  {st.position}. [{st.section}] {st.text}")
            facts = ", ".join(st.claim_attributes) or "-"
            pages = ", ".join(f"{d} (tier {t})" for d, t in st.editorial) or "-"
            add(f"     cites facts: {facts}; pages: {pages}")
            add("     checks passed: citations, originality, numbers, grounding")
    if e.aspects:
        add("\nreview aspects (counts and source domains; no text):")
        for a in e.aspects:
            add(f"  {a.text}")
            add(f"     sources: {', '.join(a.domains)}")
    add(f"\nagent runs (total ${e.cost_usd:.4f}):")
    for r in e.runs:
        took = "-" if r.latency_ms is None else f"{r.latency_ms / 1000:.1f}s"
        error = f"  error: {r.error}" if r.error else ""
        add(
            f"  {r.agent_role.value:<8} {r.agent_version:<14} {r.model:<18} {r.status.value:<9}"
            f" ${r.cost_usd:.4f}  {took}{error}"
        )
    for url in e.trace_urls:
        add(f"trace {url}")
    return "\n".join(out)


def _line(text: str) -> str:
    return " ".join(text.split())


def _flat(values: dict[str, JsonValue]) -> str:
    return "  ".join(f"{k}={v}" for k, v in values.items())
