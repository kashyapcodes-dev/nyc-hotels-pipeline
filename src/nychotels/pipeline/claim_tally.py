"""Counting what a runner writes: one place for the record-claim / count-rejected block.

`ClaimCount` records claims through the `Recorder` and keeps what was written and what was
rejected (and why). `ClaimTally` adds the run id, the verdicts of cross-checks and notes, for
the code roles (`system`, `places`) that write a run row. Numbers only, never page text.
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass, field

from pydantic import JsonValue

from nychotels.domain.models import NewClaim, Verdict
from nychotels.evidence.record import Recorder, Rejected


@dataclass
class ClaimCount:
    """Claims recorded so far: `written` new rows, `rejections` with their reasons."""

    recorder: Recorder
    written: int = 0
    rejections: list[Rejected] = field(default_factory=list[Rejected])

    def claim(self, claim: NewClaim) -> uuid.UUID | None:
        """Record one claim; its id, or None when it was rejected."""
        out = self.recorder.record_claim(claim)
        if isinstance(out, Rejected):
            self.rejections.append(out)
            return None
        self.written += out.created
        return out.id

    def rejected_reasons(self) -> str | None:
        """`reason=count,...` for a span attribute; None when nothing was rejected."""
        reasons = Counter(r.reason for r in self.rejections)
        return ",".join(f"{k}={v}" for k, v in sorted(reasons.items())) or None


@dataclass
class ClaimTally(ClaimCount):
    """What one code-role run wrote, for its run row and the task outcome."""

    run_id: uuid.UUID = field(kw_only=True)
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])  # run-row only
    verdicts: Counter[Verdict] = field(default_factory=Counter[Verdict])
    notes: list[str] = field(default_factory=list[str])

    def check(
        self,
        claim_id: uuid.UUID | None,
        observed: JsonValue | None,
        quote: str | None,
        snapshot_id: int | None,
        rationale: str,
    ) -> None:
        if claim_id is None:
            return  # the claim was rejected; nothing to verify
        verdict = self.recorder.record_check(
            claim_id, self.run_id, observed, quote, snapshot_id, rationale
        )
        self.verdicts[verdict] += 1

    def summary(self) -> dict[str, JsonValue]:
        return {
            "claims_written": self.written,
            "claims_rejected": len(self.rejections),
            "verdicts": {str(k): v for k, v in sorted(self.verdicts.items())},
            **self.extra,
        }
