"""Where things live on disk: one definition for everything that reads or writes `config/`,
`data/`, `db/`, `var/` or `tests/cassettes/`. Imports nothing from the package, so any layer may
use it (a Docker layout only has to change this file).

`PACKAGE_ROOT` is this repository: the schema (`db/`), reference data (`data/reference/`) and
reference YAML. `PROJECT_ROOT` is the home of the project that is running: its dotenv file,
settings, `var/`, `dist/`, cassettes and eval results. They are the same directory unless a
project that depends on this package sets `NYCHOTELS_HOME` before importing it.
"""

from __future__ import annotations

import os
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[2]
PROJECT_ROOT = Path(os.environ.get("NYCHOTELS_HOME") or PACKAGE_ROOT).resolve()
REPO_ROOT = PROJECT_ROOT  # same directory; both names are in use
