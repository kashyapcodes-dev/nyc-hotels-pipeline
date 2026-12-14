"""`_git_sha` reads HEAD from `.git` files (no subprocess) and matches `git rev-parse`."""

from __future__ import annotations

import subprocess
from pathlib import Path

from nychotels.paths import REPO_ROOT
from nychotels.pipeline.composition import git_sha as _git_sha

SHA = "a" * 40


def test_matches_git_rev_parse() -> None:
    want = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()
    assert _git_sha() == want


def test_loose_ref(tmp_path: Path) -> None:
    (tmp_path / ".git/refs/heads").mkdir(parents=True)
    (tmp_path / ".git/HEAD").write_text("ref: refs/heads/main\n")
    (tmp_path / ".git/refs/heads/main").write_text(SHA + "\n")
    assert _git_sha(tmp_path) == SHA


def test_packed_ref(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/HEAD").write_text("ref: refs/heads/main\n")
    (tmp_path / ".git/packed-refs").write_text(f"# pack-refs\n{SHA} refs/heads/main\n")
    assert _git_sha(tmp_path) == SHA


def test_detached(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/HEAD").write_text(SHA + "\n")
    assert _git_sha(tmp_path) == SHA


def test_worktree(tmp_path: Path) -> None:
    main = tmp_path / "main/.git"
    wt = main / "worktrees/wt"
    wt.mkdir(parents=True)
    (wt / "HEAD").write_text("ref: refs/heads/feat\n")
    (wt / "commondir").write_text("../..\n")
    (main / "refs/heads").mkdir(parents=True)
    (main / "refs/heads/feat").write_text(SHA + "\n")
    checkout = tmp_path / "wt"
    checkout.mkdir()
    (checkout / ".git").write_text(f"gitdir: {wt}\n")
    assert _git_sha(checkout) == SHA


def test_no_repo(tmp_path: Path) -> None:
    assert _git_sha(tmp_path) is None
