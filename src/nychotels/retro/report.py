"""Retro report: `var/retro/<batch>.md`. Signals, the findings kept (with the short ids `retro
accept|dismiss` take), rejected counts, run cost and trace. Aggregates and model-written
recommendations only; `var/` is gitignored."""

from __future__ import annotations

from pathlib import Path

from nychotels.agents.retro.schemas import Signal
from nychotels.paths import REPO_ROOT
from nychotels.retro.models import RejectReason, StoredFinding

RETRO_DIR = REPO_ROOT / "var" / "retro"


def render(
    batch: str,
    signals: list[Signal],
    findings: list[StoredFinding],
    rejected: dict[RejectReason, int],
    cost_usd: float,
    trace_id: str | None,
) -> str:
    out = [f"# Retro: batch {batch}", ""]
    if not signals:
        out += ["No signals: nothing to review and no model call made.", ""]
    else:
        out += ["## Signals", "", "| id | metric | value | detail |", "|---|---|---|---|"]
        out += [f"| {s.id} | {s.metric} | {s.value} | {s.detail} |" for s in signals]
        out += ["", "## Findings (open, for the owner to accept or dismiss)", ""]
        if not findings:
            out.append("None.")
        for f in findings:
            out += [
                f"### {str(f.id)[:8]} [{f.category.value}] {f.title}",
                "",
                f.recommendation,
                "",
                f"- cites: {', '.join(f.signal_ids)}",
                f"- traces: {', '.join(f.trace_ids) or 'none'}",
            ]
            if f.eval_case_skeleton:
                sk = f.eval_case_skeleton
                out.append(f"- eval case: {sk.suite} / {sk.name}: {sk.pattern}")
            out.append("")
        total = sum(rejected.values())
        detail = ", ".join(f"{k}: {v}" for k, v in sorted(rejected.items())) or "none"
        out += ["## Rejected", "", f"{total} ({detail})", ""]
    out += ["## Run", "", f"- cost: ${cost_usd:.4f}", f"- trace: {trace_id or 'none'}", ""]
    return "\n".join(out)


def write(batch: str, content: str, directory: Path = RETRO_DIR) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{batch}.md"
    path.write_text(content, encoding="utf-8")
    return path
