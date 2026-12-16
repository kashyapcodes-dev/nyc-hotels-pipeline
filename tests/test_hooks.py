"""The local gate (spec 08): a committed pre-commit hook that `make hooks` installs."""

from __future__ import annotations

import os
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_pre_commit_hook_is_committed_and_executable() -> None:
    hook = REPO / "scripts" / "hooks" / "pre-commit"
    assert os.access(hook, os.X_OK)
    text = hook.read_text()
    assert "make check" in text and "hotels eval run" in text and "docker info" in text
    assert "hooks:" in (REPO / "Makefile").read_text()
