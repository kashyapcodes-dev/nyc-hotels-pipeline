"""The role registry (domain/roles.py) agrees with the runners and the field catalogue."""

from __future__ import annotations

from nychotels.domain.fields import FIELDS, fields_gathered_by
from nychotels.domain.models import AgentRole
from nychotels.domain.roles import GATHERERS, OPTIONAL_PASS_ROLES, ROLE_ORDER
from nychotels.pipeline.worker import default_runners


def test_derived_lists_keep_their_values() -> None:
    assert ROLE_ORDER == (
        AgentRole.EXPLORER,
        AgentRole.SYSTEM,
        AgentRole.DETAILS,
        AgentRole.ROOM,
        AgentRole.PLACES,
        AgentRole.VERIFIER,
    )
    assert {AgentRole.ROOM, AgentRole.PLACES, AgentRole.VERIFIER} == OPTIONAL_PASS_ROLES
    assert GATHERERS == (AgentRole.EXPLORER, AgentRole.DETAILS)
    assert set(default_runners()) == set(ROLE_ORDER)


def test_field_predicates() -> None:
    assert all(f.gathered_by is AgentRole.SYSTEM for f in fields_gathered_by(AgentRole.SYSTEM))
    assert {f.attribute for f in FIELDS.values() if f.correctable} == {
        f.attribute for f in fields_gathered_by(AgentRole.EXPLORER)
    }
