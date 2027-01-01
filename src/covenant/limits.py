"""covenant's defaults for the limits that decide what is served or taken (limits.yaml)."""

from pathlib import Path
from typing import Literal

from pydantic import Field, ValidationError, model_validator

from covenant.project import Strict, _said, read_yaml

SHIPPED = Path(__file__).with_name("limits.yaml")


class Limit(Strict):
    key: str
    # None: there is no limit until a repository sets one.
    value: float | None
    unit: str
    from_: float = Field(alias="from")
    to: float
    # What the value rests on, or "not measured".
    evidence: str = Field(min_length=3)

    @model_validator(mode="after")
    def within(self) -> "Limit":
        if self.value is not None and not self.from_ <= self.value <= self.to:
            raise ValueError(f"{self.key}: {self.value} is outside {self.from_} to {self.to}")
        return self


class Defaults(Strict):
    schema_: Literal[1] = Field(alias="schema")
    limits: list[Limit]

    @model_validator(mode="after")
    def each_once(self) -> "Defaults":
        keys = [one.key for one in self.limits]
        if twice := sorted({key for key in keys if keys.count(key) > 1}):
            raise ValueError(f"{', '.join(twice)} is given twice")
        return self


def read_defaults(path: Path) -> dict[str, Limit]:
    try:
        held = Defaults.model_validate(read_yaml(path))
    except ValidationError as exc:
        raise ValueError(f"{path.name}: {_said(exc)}") from None
    return {one.key: one for one in held.limits}


def default(key: str) -> float | None:
    return read_defaults(SHIPPED)[key].value
