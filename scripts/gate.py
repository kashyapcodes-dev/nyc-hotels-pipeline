"""Quiet local gate: `make check` plus the replay evals, condensed for agent context.

Runs ruff, ruff format, pyright, pytest and the replay evals (with the API key unset, so it never
spends) and prints one line per stage. Passing stages print only a count. Failing stages print
only what a fixer needs: rule or error lines, failing test ids with a short traceback each, eval
rows below threshold. Exit code is non-zero if any stage failed. `--fast` skips the evals.

Usage: `make gate` or `make gate FAST=1`. Same checks as the pre-commit hook, condensed output.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time

MAX_LINES = 25  # per failing stage
TB_LINES = 15  # per failing test


def run(cmd: list[str], env: dict[str, str] | None = None) -> tuple[int, str, float]:
    t = time.monotonic()
    p = subprocess.run(cmd, capture_output=True, text=True, env=env)
    return p.returncode, p.stdout + p.stderr, time.monotonic() - t


def cap(lines: list[str], n: int = MAX_LINES) -> list[str]:
    return lines[:n] + ([f"  … {len(lines) - n} more lines"] if len(lines) > n else [])


def ruff() -> tuple[bool, str, list[str]]:
    code, out, _ = run(["uv", "run", "ruff", "check", ".", "--output-format", "concise", "-q"])
    fcode, fout, _ = run(["uv", "run", "ruff", "format", "--check", "-q", "."])
    detail = [ln for ln in out.splitlines() if ln.strip()]
    unformatted = sorted(
        {
            m.group(1)
            for m in re.finditer(r"(?:-->|Would reformat:)\s*(\S+?)(?::\d+){0,2}$", fout, re.M)
        }
    )
    detail += [f"format: {f} (run `uv run ruff format {f}`)" for f in unformatted]
    ok = code == 0 and fcode == 0
    return ok, "clean" if ok else f"{len(detail)} problem(s)", cap(detail)


def pyright() -> tuple[bool, str, list[str]]:
    code, out, _ = run(["uv", "run", "pyright"])
    errors = [
        ln.strip().replace(os.getcwd() + "/", "") for ln in out.splitlines() if " - error" in ln
    ]
    summary = next((ln.strip() for ln in out.splitlines() if re.search(r"\d+ errors?,", ln)), "")
    return code == 0, summary or ("clean" if code == 0 else "failed"), cap(errors)


def pytest() -> tuple[bool, str, list[str]]:
    code, out, secs = run(
        ["uv", "run", "pytest", "-q", "--no-header", "-p", "no:cacheprovider", "--tb=short"]
    )
    lines = out.splitlines()
    summary = next(
        (ln.strip("= ") for ln in reversed(lines) if re.search(r"\d+ (passed|failed|error)", ln)),
        "",
    )
    if code == 0:
        return True, summary or f"passed in {secs:.0f}s", []
    detail: list[str] = []
    blocks = re.split(
        r"\n_{3,} (.+?) _{3,}\n", out.split("= FAILURES =", 1)[-1].split("short test summary")[0]
    )
    for name, body in zip(blocks[1::2], blocks[2::2], strict=False):
        body_lines = [
            ln for ln in body.splitlines() if ln.strip() and not re.fullmatch(r"[=_ ]+", ln)
        ]
        detail += [f"FAILED {name}", *[f"  {ln}" for ln in body_lines[-TB_LINES:]]]
    detail += [ln for ln in lines if ln.startswith("ERROR ")]
    return False, summary or "failed", cap(detail, MAX_LINES * 2)


def evals() -> tuple[bool, str, list[str]]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
    }
    env["NYCHOTELS_ENV_FILE"] = ""
    code, out, _ = run(["uv", "run", "hotels", "eval", "run"], env=env)
    rows = [
        ln
        for ln in out.splitlines()
        if ln.startswith("| ") and ln.rstrip().endswith(("ok |", "FAIL |"))
    ]
    ok_rows = sum(ln.rstrip().endswith("ok |") for ln in rows)
    pending = sum(ln.startswith("- ") and "pending" in ln for ln in out.splitlines())
    summary = f"{ok_rows}/{len(rows)} suites at threshold" + (
        f", {pending} suite(s) with pending cases" if pending else ""
    )
    if code == 0:
        return True, summary, []
    detail, keep = [], False
    for ln in out.splitlines():
        if ln.startswith("## ") and "failing cases" in ln:
            keep = True
        elif ln.startswith("Coverage not fully recorded"):
            keep = False
        if (
            ln.rstrip().endswith("FAIL |")
            or keep
            or ln.startswith(("ABORTED", "Traceback", "Error"))
        ):
            detail.append(ln)
    if not detail:  # crashed before the report: show the tail
        detail = out.splitlines()[-MAX_LINES:]
    return False, summary if rows else "crashed", cap(detail)


def main() -> None:
    ap = argparse.ArgumentParser(description="Quiet local gate.")
    ap.add_argument("--fast", action="store_true", help="skip the replay evals")
    fast = ap.parse_args().fast
    stages = [("ruff", ruff), ("pyright", pyright), ("pytest", pytest)] + (
        [] if fast else [("evals", evals)]
    )
    failed = []
    for name, fn in stages:
        ok, summary, detail = fn()
        print(f"{'PASS' if ok else 'FAIL'} {name}: {summary}", flush=True)
        if not ok:
            failed.append(name)
            print("\n".join(f"  {ln}" for ln in detail), flush=True)
    print(
        f"GATE {'RED: ' + ', '.join(failed) if failed else 'GREEN'}"
        + (" (evals skipped)" if fast else "")
    )
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
