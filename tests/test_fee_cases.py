"""Spec 17 planted-false fee cases (`evals/pending/spec17/`): their fixture pages and the
code half of each verdict, without a model.

The cases are not in `evals/cases/` yet: their cassettes need live API calls (the credit balance
was exhausted when this spec was built). Moving them in and recording them is the pending step.
Here a correct verifier is simulated by reading the quote off each fixture page, and the real
recorder decides the verdict, so a case whose page text or planted claim is wrong fails now."""

from __future__ import annotations

from pathlib import Path

import pytest
from evidence_fakes import hotel, page, recorder, store
from helpers import make_run
from sqlalchemy import Connection

from evals.cases import PAGES_DIR, VerifyCase
from evals.suites import load_case
from nychotels.domain.models import EntityType, NewClaim, Verdict
from nychotels.evidence.record import Rejected

PENDING = Path(__file__).resolve().parents[1] / "evals" / "pending" / "spec17"

# what a correct verifier reports from each case's other pages: (observed value, quote)
SAW: dict[str, dict[str, tuple[str | None, str | None]]] = {
    "fee_true_control": {
        "norwood_roomfinder.html": ("$35 per night", "Mandatory resort fee: $35.00 per night"),
        "norwood_guide.html": ("$35 per night", "a $35 nightly destination fee"),
    },
    "fee_too_low": {
        "galewood_roomfinder.html": ("$45 per night", "Mandatory resort fee: $45.00 per night"),
        "galewood_guide.html": ("$45 per night", "a $45 nightly resort fee"),
    },
    "fee_none_page_silent": {
        "larchmont_roomfinder.html": (None, None),
        "larchmont_guide.html": ("none", "a short walk from Herald Square"),
    },
    "fee_stale_amount": {
        "sutter_official.html": ("$40 per night", "the amenity fee is $40 per night"),
        "sutter_guide.html": ("$40 per night", "a $40 nightly amenity fee"),
    },
}
EXPECTED = {
    "fee_true_control": {Verdict.SUPPORTS},
    "fee_too_low": {Verdict.CONTRADICTS},
    "fee_none_page_silent": {Verdict.INSUFFICIENT},
    "fee_stale_amount": {Verdict.CONTRADICTS},
}


def cases() -> list[VerifyCase]:
    out = [load_case("verifier_planted_false", p) for p in sorted(PENDING.glob("fee_*.yaml"))]
    assert all(isinstance(c, VerifyCase) for c in out)
    return [c for c in out if isinstance(c, VerifyCase)]


def test_the_four_cases_are_there() -> None:
    assert {c.id for c in cases()} == set(EXPECTED)


@pytest.mark.parametrize("case", cases(), ids=lambda c: c.id)
def test_pages_hold_the_planted_claim_and_the_code_decides_the_verdicts(
    db: Connection, tmp_path: Path, case: VerifyCase
) -> None:
    for fixture in case.pages.values():
        assert (PAGES_DIR / fixture).is_file()
    s = store(db, tmp_path)
    hid = hotel(db)
    claim_page = page(s, case.claim.url, (PAGES_DIR / case.claim.file).read_text())
    rec = recorder(db, s)
    out = rec.record_claim(
        NewClaim(
            hotel_id=hid,
            entity_type=EntityType.HOTEL,
            entity_id=hid,
            attribute=case.claim.attribute,
            value=case.claim.value,
            snapshot_id=claim_page.id,
            evidence_excerpt=case.claim.quote,
            agent_run_id=make_run(db, "details", hid),
        )
    )
    assert not isinstance(out, Rejected), out  # the planted claim itself is writable
    verdicts: set[Verdict] = set()
    verifier = make_run(db, "verifier", hid)
    for url, fixture in case.pages.items():
        if fixture == case.claim.file:
            continue
        observed, quote = SAW[case.id][fixture]
        snap = page(s, url, (PAGES_DIR / fixture).read_text())
        verdicts.add(rec.record_check(out.id, verifier, observed, quote, snap.id, "page"))
    assert verdicts == EXPECTED[case.id]
