"""`hotels` command line (architecture §11): the app and its command groups.

Each group is a module with its own Typer app; `render.py` holds the printed blocks and
`common.py` the tracing, async-close and credential helpers. `nychotels.cli:app` is the
console entry point.

Commands: `env check`, `db init|backup|restore|roles [--verify]`, `seed load|convert-kaggle`, `run`, `refresh`, `gather`,
`verify`, `explain`, `backfill-stations`, `review serve|backfill-notes|accept-station`, `harness smoke`,
`sources fetch|locate|refresh-places`, `eval run [--suite NAME]|compare`,
`airports compute`, `audit report|backfill`,
`retro run|list|accept|dismiss`.
"""

from __future__ import annotations

import typer

from evals.cli import app as eval_app
from nychotels.cli import (
    airports,
    audit,
    db,
    env,
    harness,
    pipeline,
    retro,
    review,
    seed,
    sources,
)
from nychotels.settings import load_env_file

app = typer.Typer(no_args_is_help=True, add_completion=False, help="NYC Hotels pipeline.")
for name, sub in [
    ("db", db.app),
    ("env", env.app),
    ("seed", seed.app),
    ("review", review.app),
    ("eval", eval_app),
    ("harness", harness.app),
    ("sources", sources.app),
    ("audit", audit.app),
    ("airports", airports.app),
    ("retro", retro.app),
]:
    app.add_typer(sub, name=name)
app.command("gather")(pipeline.gather_cmd)
app.command("verify")(pipeline.verify_cmd)
app.command("run")(pipeline.run)
app.command("refresh")(pipeline.refresh_cmd)
app.command("explain")(pipeline.explain_cmd)
app.command("backfill-stations")(pipeline.backfill_stations_cmd)


@app.callback()
def _startup() -> None:
    """Runs before every command."""
    load_env_file()
