"""Auto-class of a human claim (spec 12): how the agents fell short, decided by code.

Pure: compares the human value with every non-human claim on the field using the field's
comparator. This is KPI ground truth; the reviewer's reason tag adds the why.
"""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import JsonValue

from nychotels.domain.audit import AutoClass
from nychotels.domain.fields import FieldSpec


def classify_human_value(
    spec: FieldSpec, human_value: JsonValue, agent_values: Sequence[JsonValue]
) -> AutoClass:
    if not agent_values:
        return AutoClass.AGENT_MISSING
    for value in agent_values:
        try:
            if spec.matches(human_value, value):
                return AutoClass.AGENT_HAD_IT
        except ValueError:  # an agent value the field model no longer parses: not a match
            continue
    return AutoClass.AGENT_WRONG
