"""Layering rule (architecture §3): a module imports only strictly lower layers or itself."""

from __future__ import annotations

import ast
from pathlib import Path

import nychotels

ROOT = Path(nychotels.__file__).parent

# Packages sharing a number may not import each other. A new top-level package
# must be added here, so its place is a deliberate choice.
LAYERS = {
    "domain": 0,
    "paths": 0,  # PROJECT_ROOT / REPO_ROOT; imports nothing from the package
    "settings": 1,
    "store": 2,
    "harness": 2,
    "sources": 3,
    "routing": 3,  # spec 16: local engine clients and feed rules; imports domain only
    "audit": 3,
    "evidence": 3,
    "agents": 4,
    "obs": 4,
    # Slots reserved for specs 19, 22 and 24 (no modules yet); revisit when each spec starts.
    "env_check": 2,  # spec 24: classifies DB/Langfuse hosts from settings; no store imports
    "db_roles": 2,  # spec 24: role/grant setup next to the store
    "pipeline": 5,
    "retro": 5,  # spec 22: reads audit/ops views, runs agents/retro; only cli imports it
    "cli": 6,
    "review_ui": 6,
}


def _top(module: str) -> str | None:
    parts = module.split(".")
    return parts[1] if parts[0] == "nychotels" and len(parts) > 1 else None


def _imported(path: Path) -> set[str]:
    package = ["nychotels", *path.relative_to(ROOT).parent.parts]
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            module = ".".join([*base, *([node.module] if node.module else [])])
            found.update(f"{module}.{alias.name}" for alias in node.names)
    return found


def test_only_the_gate_imports_the_publication_writes() -> None:
    importers = {
        path.relative_to(ROOT).as_posix()
        for path in ROOT.rglob("*.py")
        if any(m.startswith("nychotels.store.publication") for m in _imported(path))
    }
    assert importers == {"pipeline/gate.py"}


# columns only the gate may set on core.hotels, core.nearby_places and evidence.claims
GUARDED = {
    "neighborhood_id",
    "address_line1",
    "postal_code",
    "lat",
    "lng",
    "official_url",
    "confidence",
    "published_at",
    "walk_minutes",
    "lines",
    # spec 13 optional facts
    "brand_id",
    "room_count",
    "check_in_time",
    "check_out_time",
    "pets_allowed",
}


def test_write_guard() -> None:
    """Outside store/publication.py nothing updates a projected column, or names claim
    status `accepted` / hotel status `published` in a write."""
    problems: list[str] = []
    for path in ROOT.rglob("*.py"):
        name = path.relative_to(ROOT).as_posix()
        if name == "store/publication.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            source = ast.unparse(node)
            if node.func.attr != "values" or "update(" not in source:
                continue
            if any(k.arg in GUARDED for k in node.keywords) or any(
                word in source for word in ("ACCEPTED", "PUBLISHED", "VERIFIED")
            ):
                problems.append(f"{name}:{node.lineno}")
    assert not problems, problems


def test_imports_respect_layers() -> None:
    problems: list[str] = []
    for path in sorted(ROOT.rglob("*.py")):
        parts = path.relative_to(ROOT).with_suffix("").parts
        source = parts[0]
        if source == "__init__":
            continue
        if source not in LAYERS:
            problems.append(f"{source}: no layer assigned")
            continue
        for module in _imported(path):
            target = _top(module)
            if target is None or target == source:
                continue
            if target not in LAYERS or LAYERS[target] >= LAYERS[source]:
                problems.append(f"{'/'.join(parts)} imports {target}")
    assert not problems, "\n".join(sorted(set(problems)))


def test_only_the_cli_package_imports_evals() -> None:
    """`evals/` is repo tooling outside the package; the one edge in is `cli/__init__.py`
    mounting `evals.cli` as `hotels eval`."""
    importers = {
        path.relative_to(ROOT).as_posix()
        for path in ROOT.rglob("*.py")
        if any(m == "evals" or m.startswith("evals.") for m in _imported_raw(path))
    }
    assert importers == {"cli/__init__.py"}


def _imported_raw(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module)
    return found
