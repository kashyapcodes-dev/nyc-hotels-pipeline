from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from nychotels import settings as settings_module
from nychotels.domain.base import StrictFrozenModel
from nychotels.settings import (
    DEFAULT_DATABASE_URL,
    FEATURE_SECTIONS,
    DbRole,
    MissingConfig,
    ModelRole,
    load_env_file,
    load_neighborhoods,
    load_places,
    load_settings,
    load_sources,
    read_env_file,
)


def test_defaults_load() -> None:
    s = load_settings(environ={})
    assert set(s.models) == set(ModelRole) - {ModelRole.CHAT}  # bound by the website
    assert s.models[ModelRole.JUDGE].model == "claude-sonnet-5-5"
    assert s.scoring.tier_confidence == {1: 0.92, 2: 0.85, 3: 0.75}
    assert s.budgets.run_usd == 10.0
    assert s.pricing["claude-sonnet-5-5"].output == 10.0
    assert s.runtime.db_url(DbRole.OWNER) == DEFAULT_DATABASE_URL
    with pytest.raises(ValidationError):
        s.budgets.run_usd = 1  # type: ignore[misc]  # frozen


def test_env_overrides() -> None:
    s = load_settings(
        environ={
            "NYCHOTELS__BUDGETS__RUN_USD": "2.5",
            "NYCHOTELS__MODELS__JUDGE__EFFORT": "low",
            "NYCHOTELS__MODELS__JUDGE__MODEL": "claude-sonnet-5-5",
            "DATABASE_URL": "postgresql+psycopg://u@h/db",
            "REVIEWER_ID": "kp",
        }
    )
    assert s.budgets.run_usd == 2.5
    assert s.models[ModelRole.JUDGE].effort == "low"
    assert s.models[ModelRole.JUDGE].model == "claude-sonnet-5-5"
    assert s.runtime.db_url(DbRole.OWNER) == "postgresql+psycopg://u@h/db"
    assert s.runtime.reviewer_id == "kp"


@pytest.mark.parametrize(
    ("key", "value", "match"),
    [
        ("NYCHOTELS__MODELS__JUDGE__MODEL", "claude-unpriced", "missing models"),
        ("NYCHOTELS__MODELS__JUDGE__EFFORT", "extreme", "effort"),
        ("NYCHOTELS__BUDGETS__RUN_USD", "-1", "run_usd"),
        ("NYCHOTELS__BUDGETS__TYPO", "1", "typo"),
    ],
)
def test_invalid_overrides_fail(key: str, value: str, match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        load_settings(environ={key: value})


def test_yaml_configs_load() -> None:
    hoods = load_neighborhoods()
    assert len([h for h in hoods if h.active]) == 11 and hoods[0].slug == "midtown"
    sources = load_sources()
    assert sources.domains["mta.info"].tier == 1
    assert sources.default_tier == 3


def test_env_file_fills_gaps_process_env_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = tmp_path / "dotenv"
    f.write_text(
        "# comment\n\nexport REVIEWER_ID='kp'\n"
        'DATABASE_URL="postgresql+psycopg://file@h/db"\nnot a line\n'
    )
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://proc@h/db")
    monkeypatch.delenv("REVIEWER_ID", raising=False)
    load_env_file(f)
    monkeypatch.setenv("REVIEWER_ID", os.environ["REVIEWER_ID"])  # undone after the test
    assert os.environ["REVIEWER_ID"] == "kp"  # every os.environ reader sees it
    s = load_settings()
    assert s.runtime.reviewer_id == "kp"
    assert s.runtime.db_url(DbRole.OWNER) == "postgresql+psycopg://proc@h/db"


def test_env_file_missing_or_off_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert read_env_file(tmp_path / "absent") == {}
    before = dict(os.environ)
    load_env_file()  # conftest set NYCHOTELS_ENV_FILE="": no-op
    assert dict(os.environ) == before


def test_review_id_alias() -> None:
    assert load_settings(environ={"REVIEW_ID": "kp"}).runtime.reviewer_id == "kp"
    both = load_settings(environ={"REVIEW_ID": "a", "REVIEWER_ID": "b"})
    assert both.runtime.reviewer_id == "b"


def test_haiku_profile_layers_over_the_defaults() -> None:
    base = load_settings(environ={})
    haiku = load_settings(environ={"NYCHOTELS_PROFILE": "haiku"})
    assert {m.model for m in haiku.models.values()} == {"claude-haiku-5-5"}
    assert not any(m.server_fallback for m in haiku.models.values())
    assert haiku.runtime.profile == "haiku" and base.runtime.profile is None
    # merged key by key: untouched values and the default models stay
    assert haiku.models[ModelRole.JUDGE].max_tokens == base.models[ModelRole.JUDGE].max_tokens
    assert haiku.fetch == base.fetch and base.models[ModelRole.JUDGE].server_fallback


def test_places_config_and_authority_domains_load() -> None:
    cfg = load_places()
    assert cfg.window_minutes == 10 and cfg.match_radius_m == 75
    assert {k: v.max for k, v in cfg.categories.items()} == {
        "restaurant": 5, "cafe": 3, "bar": 2, "attraction": 3, "grocery": 1,
    }  # fmt: skip
    s = load_settings(environ={})
    assert s.scoring.authority_domains == ("cityofnewyork.us",)
    assert s.scoring.scoring_version == "2026-12-02.1"
    assert (s.places.snapshot_max_age_days, s.places.snapshot_stale_days) == (80, 120)
    hosts = {h: r.max_bytes for h, r in load_sources().apis.items()}
    assert hosts["data.cityofnewyork.us"] == 40_000_000 and hosts["data.ny.gov"] == 40_000_000
    assert hosts["overpass-api.de"] == 60_000_000 and hosts["www.wikidata.org"] is None
    timeouts = {h: r.timeout_s for h, r in load_sources().apis.items()}
    assert timeouts["overpass-api.de"] == 180 and timeouts["data.cityofnewyork.us"] == 120


def test_db_urls_by_role() -> None:
    s = load_settings(environ={})
    assert s.runtime.db_urls == {DbRole.OWNER: DEFAULT_DATABASE_URL}
    with pytest.raises(MissingConfig, match="DATABASE_URL_WEB"):
        s.runtime.db_url(DbRole.WEB)
    s = load_settings(
        environ={"DATABASE_URL": "postgresql+psycopg://o@h/d", "DATABASE_URL_WEB": "w"}
    )
    assert s.runtime.db_url(DbRole.OWNER) == "postgresql+psycopg://o@h/d"
    assert s.runtime.db_url(DbRole.WEB) == "w"


def test_feature_model_role_may_be_unbound(monkeypatch: pytest.MonkeyPatch) -> None:
    """A model role of an optional feature needs no `[models.*]` row until it is used."""
    from nychotels.domain import roles

    monkeypatch.setitem(roles.FEATURE_MODEL_ROLES, "demo", frozenset({ModelRole.JUDGE}))
    base = load_settings(environ={})
    models = {r: m for r, m in base.models.items() if r is not ModelRole.JUDGE}
    s = type(base).model_validate({**base.model_dump(), "models": models})
    with pytest.raises(MissingConfig, match=r"models\.judge"):
        s.model_settings(ModelRole.JUDGE)
    assert s.model_settings(ModelRole.NOTE_READER).model == base.models[ModelRole.NOTE_READER].model
    monkeypatch.setitem(roles.FEATURE_MODEL_ROLES, "demo", frozenset())  # core again: required
    with pytest.raises(ValidationError, match="missing roles"):
        type(base).model_validate({**base.model_dump(), "models": models})


def test_optional_feature_section(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A registered section may be absent; it is validated only where used."""
    from nychotels import settings as st

    class Demo(st.StrictFrozenModel):
        limit: int

    monkeypatch.setitem(st.FEATURE_SECTIONS, "demo", Demo)
    assert "demo" not in load_settings(environ={}).features
    with pytest.raises(MissingConfig, match=r"\[demo\]"):
        load_settings(environ={}).section("demo", Demo)
    cfg = tmp_path / "config"
    cfg.mkdir()
    base = Path(__file__).resolve().parents[1] / "config" / "settings.toml"
    (cfg / "settings.toml").write_text(base.read_text() + "\n[demo]\nlimit = 3\n")
    assert load_settings(cfg, environ={}).section("demo", Demo).limit == 3
    (cfg / "settings.toml").write_text(base.read_text() + '\n[demo]\nlimit = "x"\n')
    s = load_settings(cfg, environ={})  # loads; the bad section only fails where used
    with pytest.raises(ValidationError):
        s.section("demo", Demo)


def test_a_project_overlays_its_own_sections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dependent project's files add to and override the package's, and its profile wins."""
    monkeypatch.delenv("NYCHOTELS_CONFIG_DIR", raising=False)
    (tmp_path / "settings.toml").write_text("[budgets]\nrun_usd = 1.5\n[demo]\nlimit = 3\n")
    (tmp_path / "settings.haiku.toml").write_text("[budgets]\nrun_usd = 0.5\n")
    monkeypatch.setattr(settings_module, "DEFAULT_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(
        settings_module, "FEATURE_SECTIONS", {**FEATURE_SECTIONS, "demo": StrictFrozenModel}
    )
    assert load_settings(environ={}).budgets.run_usd == 1.5
    haiku = load_settings(environ={"NYCHOTELS_PROFILE": "haiku"})
    assert haiku.budgets.run_usd == 0.5
    assert haiku.model_settings(ModelRole.JUDGE).model == "claude-haiku-5-5"
