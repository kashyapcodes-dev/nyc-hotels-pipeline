"""Quote validation for claims and verification evidence (architecture §6).

`QuoteValidator.problem` is the one place that decides whether a quote supports a parsed
value: long enough, literally in the snapshot text (whitespace-normalized), and containing the
value's key token (the field's `quote_check`, `domain/quotes.py`). It reads snapshot text only
through the injected callable and holds no connection; the caller resolves the entity's
`QuoteContext` (place name and kind, brand labels). Used by `evidence/record.py`.
"""

from __future__ import annotations

from typing import Any, Literal

from nychotels.domain.fields import FieldSpec
from nychotels.domain.quotes import QuoteContext
from nychotels.domain.text import excerpt_in_text, normalize_whitespace
from nychotels.store.evidence_repo import SnapshotText

MIN_QUOTE_CHARS = 8  # whitespace-normalized; shorter quotes prove nothing

type RejectReason = Literal[
    "unknown_field",
    "invalid_value",
    "wrong_author",
    "quote_too_short",
    "quote_not_in_snapshot",
    "quote_missing_value",
    "unknown_brand",
    "unsupported_fee_shape",
]


class QuoteValidator:
    def __init__(self, snapshot_text: SnapshotText) -> None:
        self.snapshot_text = snapshot_text

    def problem(
        self,
        spec: FieldSpec,
        value: Any,
        quote: str,
        snapshot_id: int,
        ctx: QuoteContext,
        *,
        human: bool = False,
    ) -> RejectReason | None:
        """Why `quote` does not back the parsed `value` of `spec`, or None when it does."""
        if len(normalize_whitespace(quote)) < MIN_QUOTE_CHARS:
            return "quote_too_short"
        try:
            text = self.snapshot_text(snapshot_id)
        except LookupError:
            return "quote_not_in_snapshot"
        if not excerpt_in_text(spec.attribute, quote, text):
            return "quote_not_in_snapshot"
        if not spec.check_quote(value, quote, ctx, human=human):
            return "quote_missing_value"
        return None
