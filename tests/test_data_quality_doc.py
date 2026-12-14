"""Spec 23: every number row of `docs/data-quality.md` names its source (the narrative is not checked)."""

from __future__ import annotations

from nychotels.paths import REPO_ROOT

DOC = REPO_ROOT / "docs" / "data-quality.md"
SOURCE_HINTS = ("ops.v_", "hotels audit report", "hotels retro", "agent_runs")


def table_rows(text: str) -> list[list[str]]:
    """Body rows of every pipe table (header and separator rows dropped)."""
    out: list[list[str]] = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if not line.startswith("|") or set(line) <= set("|-: "):
            continue
        if i + 1 < len(lines) and set(lines[i + 1]) <= set("|-: ") and lines[i + 1].startswith("|"):
            continue  # a header row
        out.append([c.strip() for c in line.strip("|").split("|")])
    return out


def unsourced(text: str) -> list[list[str]]:
    return [r for r in table_rows(text) if not any(h in r[-1] for h in SOURCE_HINTS)]


def test_every_row_has_a_source_reference() -> None:
    assert unsourced(DOC.read_text()) == []


def test_checker_catches_a_row_without_source() -> None:
    good = "| a | source |\n|---|---|\n| 1 | `ops.v_dash_cost` |\n"
    bad = "| a | source |\n|---|---|\n| 1 | trust me |\n"
    assert unsourced(good) == [] and unsourced(bad) == [["1", "trust me"]]
