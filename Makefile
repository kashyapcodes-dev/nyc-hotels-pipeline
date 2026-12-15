.PHONY: bootstrap db-up lint typecheck test check gate hooks e2e-live e2e-record routing-build routing-up

bootstrap:
	uv sync
	uv run python -I data/reference/vendor.py

db-up:
	docker compose up -d --wait db

lint:
	uv run ruff check .
	uv run ruff format --check .

typecheck:
	uv run pyright

test:
	uv run pytest

check: lint typecheck test

# Agent-facing gate: check + replay evals, condensed output (one line per passing stage). FAST=1 skips evals.
gate:
	uv run python scripts/gate.py $(if $(FAST),--fast)

# Live end-to-end scenarios (tests/e2e, marker `live`). Paid steps replay their recordings:
# offline, $0. PROFILE=haiku (default) or sonnet picks which model's recording. Report:
# var/e2e/report.md.
PROFILE ?= haiku
e2e-live:
	NYCHOTELS_E2E_PROFILE=$(PROFILE) uv run pytest -m live tests/e2e

# Paid, occasional: re-record the live scenarios (one with SCENARIO=13) with PROFILE's model,
# from the frozen base (REBASE=1 rebuilds it from current data and drops every model's
# recording); capped per invocation ($25, NYCHOTELS_E2E_CAP_USD).
e2e-record:
	NYCHOTELS_E2E_RECORD=1 NYCHOTELS_E2E_PROFILE=$(PROFILE) NYCHOTELS_E2E_REBASE=$(REBASE) uv run pytest -m live $(if $(SCENARIO),tests/e2e/scenarios/$(SCENARIO)_*_live.py,tests/e2e)

# Local gate (CI deferred): the pre-commit hook runs `make check` and the replay evals.
hooks:
	git config core.hooksPath scripts/hooks

# Spec 16: local routing engines for airport access (not part of `make check`; several GB under
# var/routing/). routing-build downloads feeds and OSM and builds both graphs (idempotent);
# routing-up starts OTP and OSRM on 127.0.0.1 (compose profile `routing`).
routing-build:
	uv run python scripts/routing_build.py

routing-up:
	docker compose --profile routing up -d --wait otp osrm
