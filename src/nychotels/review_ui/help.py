"""Spec 3 (AC-17, AC-20): plain-words help text for the admin pages' `title` tooltips."""

from __future__ import annotations

BEST_STATE_HELP = (
    "For each hotel and attribute, the single best status among its live claims, "
    "ranked accepted > verified > conflicted > insufficient > pending; "
    "none if it has no live claim"
)

HELP: dict[str, str] = {
    # dashboard headlines
    "headline.hotels": "All hotels in the database (or the chosen batch).",
    "headline.published": "Hotels with status published, and their share of all hotels.",
    "headline.needs_review": "Hotels with status needs_review: waiting for a human decision.",
    "headline.open_reviews": "Review items still open (not yet approved, rejected or corrected).",
    "headline.avg_accepted": (
        "Average number of hotel attributes with an accepted claim, per published hotel,"
        " out of the attributes the field policies define."
    ),
    "headline.no_rooms": "Published hotels that have no room types.",
    "headline.no_places": "Published hotels that have no nearby places.",
    "headline.no_summary": "Published hotels that have no published summary.",
    "headline.expired": "Accepted claims whose expiry date has passed, so they need a re-check.",
    "headline.cost": "Total agent cost in USD, summed over all agent runs of the hotels shown.",
    "headline.cost_per_published": "Total agent cost in USD divided by the number of published hotels.",
    "headline.summaries": "Hotels that have a published summary.",
    "headline.aspects": "Hotels that have review aspects (themes with sentiment counts).",
    # funnel
    "funnel.stage": "The step of the pipeline a hotel has reached; a hotel counts for every earlier step too.",
    "funnel.hotels": "How many hotels reached this stage.",
    "funnel.pct": "Share of all loaded hotels that reached this stage.",
    "funnel.drop": "How many hotels reached the previous stage but not this one.",
    "stage.loaded": "The hotel is in the database.",
    "stage.has claims": "The hotel has at least one live claim (a fact an agent found, with its source).",
    "stage.has verifications": "At least one of the hotel's claims was checked by a verifier.",
    "stage.gate decided": "The gate has made an onboarding decision for the hotel.",
    "stage.published": "The hotel has status published.",
    # hotel statuses
    "status.column": "The hotel's current status.",
    "status.hotels": "How many hotels have this status.",
    "status.discovered": "Found, nothing gathered yet.",
    "status.enriching": "Agents are gathering claims.",
    "status.verifying": "Claims are being checked by verifiers.",
    "status.needs_review": "Waiting for a human decision.",
    "status.published": "Passed the gate or was approved; shown to users.",
    "status.rejected": "Turned down; not published.",
    # attributes and best states
    "attribute.column": "The fact being tracked, such as name or address.",
    "attribute.row": "What '{name}' is: one fact tracked per hotel, room or place; the cells count by best state.",
    "attribute.required": "A required attribute must be accepted before a hotel can be published.",
    "state.accepted": "At least one live claim for it is accepted: the value is trusted and used.",
    "state.verified": "A verifier supports a live claim, but no claim is accepted yet.",
    "state.conflicted": "Live claims or verifications disagree, so a human must decide.",
    "state.insufficient": "The evidence found is not enough to support or reject a live claim.",
    "state.pending": "Live claims exist but none has been checked yet.",
    "state.none": "No live claim: nothing has been found for it.",
    "state.column": "The best status among the live claims for this attribute.",
    # dashboard misc
    "reason.column": "Why the item was queued for a human.",
    "reason.items": "How many open review items have this reason.",
    "reason.row": "Review reason '{name}'.",
    "entities.count": "How many of these there are, and how many hotels have at least one.",
    # hotel list
    "list.name": "The hotel's name; click to open its evidence page.",
    "list.batch": "The seed batch the hotel was loaded with.",
    "list.status": "The hotel's current status.",
    "list.accepted": "How many hotel attributes have an accepted claim, out of all hotel attributes.",
    "list.open": "Open review items for this hotel.",
    "list.updated": "When the hotel row last changed, in UTC.",
    # hotel page
    "hotel.stat.status": "The hotel's current status.",
    "hotel.stat.batch": "The seed batch the hotel was loaded with.",
    "hotel.stat.cost": "Total agent cost in USD of all runs for this hotel.",
    "hotel.attribute": "The fact being tracked.",
    "hotel.best_state": "The best status among the live claims for this attribute. "
    + BEST_STATE_HELP
    + ".",
    "hotel.accepted_value": "The value of the accepted claim, if any.",
    "hotel.gate.when": "When the gate decided, in UTC.",
    "hotel.gate.decision": "What the gate decided: publish, queue for review, or reject.",
    "hotel.gate.confidence": "How sure the gate was that this is a real hotel, from 0 to 1.",
    "hotel.gate.policy": "The gate policy version that made the decision.",
    "hotel.gate.by": "Who or what made the decision.",
    "hotel.gate.reasons": "Why the gate decided as it did.",
    "hotel.aspect.theme": "The review theme, such as noise or cleanliness.",
    "hotel.aspect.positive": "Number of positive mentions of the theme.",
    "hotel.aspect.negative": "Number of negative mentions of the theme.",
    "hotel.aspect.neutral": "Number of neutral mentions of the theme.",
    "hotel.aspect.sources": "Number of sources the mentions came from.",
    "hotel.aspect.flag": "Marks a theme where sources disagree.",
}


def tip(key: str, name: str = "", *, strict: bool = False) -> str:
    """The help text for `key`. `{name}` in the text is filled with `name`.

    An unknown key raises when `strict` (tests); at runtime it falls back to "" so a new
    attribute never breaks a page."""
    text = HELP.get(key)
    if text is None:
        if strict:
            raise KeyError(f"no help text for {key!r}")
        return ""
    return text.format(name=name)
