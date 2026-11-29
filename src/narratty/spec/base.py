"""Building blocks shared by the spec models: the base model, durations, common patterns."""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from pydantic import BaseModel, BeforeValidator, ConfigDict, WithJsonSchema

SCENE_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]*$"
HOST_PORT_PATTERN = r"^[A-Za-z0-9.-]+:[0-9]{1,5}$"

DURATION_PATTERN = r"^[0-9]+(\.[0-9]+)?(ms|s|m)$"
_DURATION = re.compile(DURATION_PATTERN)
_UNIT_MS = {"ms": 1, "s": 1000, "m": 60_000}


def to_ms(value: Any) -> Any:
    """``"1.5s"``, ``"800ms"`` or ``"2m"`` as milliseconds; anything else is passed on."""
    if isinstance(value, str) and (match := _DURATION.match(value.strip())):
        number = value.strip()[: match.start(2)]
        return round(float(number) * _UNIT_MS[match.group(2)])
    return value


# Milliseconds, written as a number or as a duration string ("1.5s", "800ms", "2m").
Duration = Annotated[
    int,
    BeforeValidator(to_ms),
    WithJsonSchema(
        {
            "anyOf": [
                {"type": "integer", "minimum": 0, "description": "Milliseconds"},
                {"type": "string", "pattern": DURATION_PATTERN, "description": "e.g. 1.5s, 800ms, 2m"},
            ]
        }
    ),
]


def parse_requirement(value: str) -> SpecifierSet:
    """A version requirement such as ``>=0.3`` or ``>=0.3,<1``."""
    try:
        return SpecifierSet(value)
    except InvalidSpecifier as error:
        raise ValueError(f"not a version requirement like '>=0.3': {value!r}") from error


class SpecModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


ExpectExit = Literal["success", "failure", "any"]
