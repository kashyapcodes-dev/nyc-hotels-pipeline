"""Retro validation (code): the model's findings are kept only if every claim they make about
their evidence is checkable. A finding is dropped (final, no repair round) when it cites no
signal (`no_signal`), cites any id not in the computed set (`unknown_signal_id`), or carries a
skeleton that is not fictional, too long, or on a category other than `eval_case`
(`bad_skeleton`). Survivors get `trace_ids` = the union of their cited signals' traces; trace ids
the model might have supplied are not part of the output schema and so never read."""

from __future__ import annotations

import re
from collections import Counter

from nychotels.agents.retro.schemas import Category, EvalCaseSkeleton, RawFinding, Signal
from nychotels.domain.base import FrozenModel
from nychotels.retro.models import Finding, RejectReason

MAX_SKELETON_CHARS = 500
_URL = re.compile(r"(?:[a-z][a-z0-9+.-]*://|www\.)", re.IGNORECASE)
_HOST = re.compile(
    r"\b[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9-]+)*\.([a-z]{2,})\b", re.IGNORECASE
)
# a dotted token that is a file name, not a host (settings.toml, sources.yaml)
_FILE_EXT = frozenset(
    [
        "py",
        "toml",
        "yaml",
        "yml",
        "md",
        "json",
        "sql",
        "txt",
        "html",
        "csv",
        "sh",
        "cfg",
        "ini",
        "lock",
        "js",
        "ts",
        "css",
        "xml",
        "log",
    ]
)


class Validated(FrozenModel):
    findings: list[Finding]
    rejected: dict[RejectReason, int]


def skeleton_ok(skeleton: EvalCaseSkeleton) -> bool:
    """Fictional only: no URL, no hostname outside `.example`, at most 500 characters."""
    text = " ".join((skeleton.suite, skeleton.name, skeleton.pattern))
    if len(text) > MAX_SKELETON_CHARS:
        return False
    if _URL.search(text):
        return False
    for m in _HOST.finditer(text):
        host = m.group(0).lower()
        if m.group(1).lower() in _FILE_EXT and not host.endswith(".example"):
            continue
        if not host.endswith(".example"):
            return False
    return True


def validate(raw: list[RawFinding], signals: list[Signal]) -> Validated:
    by_id = {s.id: s for s in signals}
    kept: list[Finding] = []
    rejected: Counter[RejectReason] = Counter()
    for f in raw:
        reason = _reject_reason(f, by_id)
        if reason is not None:
            rejected[reason] += 1
            continue
        traces = list(dict.fromkeys(t for sid in f.signal_ids for t in by_id[sid].trace_ids))
        kept.append(
            Finding(
                category=f.category,
                title=f.title,
                recommendation=f.recommendation,
                signal_ids=list(dict.fromkeys(f.signal_ids)),
                trace_ids=traces,
                eval_case_skeleton=f.eval_case_skeleton,
            )
        )
    return Validated(findings=kept, rejected=dict(rejected))


def _reject_reason(f: RawFinding, by_id: dict[str, Signal]) -> RejectReason | None:
    if not f.signal_ids:
        return "no_signal"
    if any(sid not in by_id for sid in f.signal_ids):
        return "unknown_signal_id"
    if f.eval_case_skeleton is not None and (
        f.category is not Category.EVAL_CASE or not skeleton_ok(f.eval_case_skeleton)
    ):
        return "bad_skeleton"
    return None
