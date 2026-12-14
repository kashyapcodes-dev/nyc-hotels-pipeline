"""The task-role registry: the roles a hotel's tasks run, in order, in one table.

Also here: `ModelRole` (a model binding in `[models.*]`), `FEATURE_MODEL_ROLES` (model roles that
belong to an optional feature and so are required only where that feature runs) and `DbRole`
(a database login, one URL each).

Per role: whether an optional-field pass on a published hotel works it, and whether refresh
may re-gather with it. Row order is the order a hotel's tasks run. `pipeline/scheduler.py`,
`pipeline/worker.py` and `pipeline/refresh.py` derive their lists from `ROLES`, so a new task
role is one row here plus its runner. Model bindings live with the agents, not here.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from nychotels.domain.models import AgentRole


@dataclass(frozen=True)
class RoleSpec:
    role: AgentRole
    optional_pass: bool = False  # worked by an optional-field pass on a published hotel
    gatherer: bool = False  # refresh re-gathers unsupported fields with it


ROLES: tuple[RoleSpec, ...] = (
    RoleSpec(AgentRole.EXPLORER, gatherer=True),
    RoleSpec(AgentRole.SYSTEM),
    RoleSpec(AgentRole.DETAILS, gatherer=True),
    RoleSpec(AgentRole.ROOM, optional_pass=True),
    RoleSpec(AgentRole.PLACES, optional_pass=True),
    RoleSpec(AgentRole.VERIFIER, optional_pass=True),
)

ROLE_ORDER: tuple[AgentRole, ...] = tuple(s.role for s in ROLES)
# Roles an optional-field pass on a published hotel works (spec 14/15): its own task and
# the verifier for its claims; other enrichment waits for the main loop.
OPTIONAL_PASS_ROLES = frozenset(s.role for s in ROLES if s.optional_pass)
GATHERERS: tuple[AgentRole, ...] = tuple(s.role for s in ROLES if s.gatherer)


class ModelRole(StrEnum):
    EXPLORER_SCOUT = "explorer_scout"
    EXPLORER_EXTRACT = "explorer_extract"
    VERIFIER_SCOUT = "verifier_scout"
    VERIFIER_EXTRACT = "verifier_extract"
    SUMMARIZER_SCOUT = "summarizer_scout"
    SUMMARIZER_EXTRACT = "summarizer_extract"
    SUMMARIZER = "summarizer"
    JUDGE = "judge"
    NOTE_READER = "note_reader"
    DETAILS_SCOUT = "details_scout"
    DETAILS_EXTRACT = "details_extract"
    ROOM_SCOUT = "room_scout"
    ROOM_EXTRACT = "room_extract"
    CHAT = "chat"  # spec 19: the chat advisor (optional feature)
    RETRO = "retro"  # spec 22: the retro agent (optional feature)


# Model roles of an optional feature (feature name -> roles). `settings.toml` need not bind them;
# `Settings.model_settings(role)` fails with a clear message where one is used unbound. Every
# role not listed here is core: `[models.*]` must bind it. A feature's own `[section]` is
# registered in `settings.FEATURE_SECTIONS`.
FEATURE_MODEL_ROLES: dict[str, frozenset[ModelRole]] = {
    "chat": frozenset({ModelRole.CHAT}),
    "retro": frozenset({ModelRole.RETRO}),
}


def required_model_roles() -> frozenset[ModelRole]:
    """The model roles `[models.*]` must always bind: all but those of optional features."""
    optional: frozenset[ModelRole] = frozenset()
    for roles in FEATURE_MODEL_ROLES.values():
        optional |= roles
    return frozenset(ModelRole) - optional


class DbRole(StrEnum):
    """A database login. The env var holding each role's URL is in `settings._DB_ENV`."""

    OWNER = "owner"  # DATABASE_URL: the pipeline, CLI and migrations
    WEB = "web"  # DATABASE_URL_WEB: the static site build (read-only grants)
    CHAT = "chat"  # DATABASE_URL_CHAT: the chat API (spec 19; role app_chat)
