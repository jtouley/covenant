"""Cases that a limit's value has to get right (limits.py): ordinary changes that must pass, and
losses that must be held, as a few numbers each and never a row of data.

A project keeps them in limits_cases.yaml beside covenant.yaml, in Git and not beside the published
values: whoever publishes a value must not be able to change what tests it. A case is never taken
out to let a value through; it is marked `withdrawn`, in a change that somebody reviews.
"""

import datetime as dt
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationError, model_validator

from covenant.build import release
from covenant.lake.accept import lost_too_much
from covenant.project import Project, Strict, _said, read_yaml

FILE = "limits_cases.yaml"
# The numbers that a case of each of covenant's limits gives. One of a project's own gives `amount`.
NUMBERS = {
    "build.shrink_limit": ("rows", "gone", "changed"),
    "build.fill_limit": ("rows", "rows_after", "filled", "filled_after"),
    "build.fewest_missing": ("rows", "rows_after", "filled", "filled_after"),
    "build.time_limit_s": ("seconds",),
    "ingest.row_drop_refuse_fraction": ("rows", "rows_after"),
    "ingest.crawl.time_limit_s": ("seconds",),
    "ingest.crawl.resume_within_s": ("seconds",),
}


class Withdrawn(Strict):
    by: str = Field(min_length=1)
    at: dt.date
    reason: str = Field(min_length=10)


class Case(Strict):
    limit: str
    name: str = Field(pattern=r"^[\w-]+$")
    # `held`: the limit acts, so a build is held, or for build.fill_limit warned of.
    expect: Literal["held", "passes"]
    from_: str = Field(alias="from", min_length=3)
    rows: int | None = Field(default=None, ge=1)
    rows_after: int | None = Field(default=None, ge=0)
    gone: int | None = Field(default=None, ge=0)
    changed: int | None = Field(default=None, ge=0)
    filled: int | None = Field(default=None, ge=0)
    filled_after: int | None = Field(default=None, ge=0)
    seconds: float | None = Field(default=None, ge=0)
    amount: float | None = None
    withdrawn: Withdrawn | None = None

    @model_validator(mode="after")
    def its_numbers(self) -> "Case":
        asked = NUMBERS.get(self.limit, () if "." in self.limit else ("amount",))
        if not asked:
            raise ValueError(f"{self.name}: {self.limit} has no cases")
        every = {key for keys in NUMBERS.values() for key in keys} | {"amount"}
        given = {key for key in every if getattr(self, key) is not None}
        if given != set(asked):
            raise ValueError(f"{self.name}: a case of {self.limit} gives {', '.join(asked)}")
        return self


class Cases(Strict):
    schema_: Literal[1] = Field(alias="schema")
    cases: list[Case]

    @model_validator(mode="after")
    def each_once(self) -> "Cases":
        names = [f"{one.limit}/{one.name}" for one in self.cases]
        if twice := sorted({name for name in names if names.count(name) > 1}):
            raise ValueError(f"{', '.join(twice)} is given twice")
        return self


def parse(path: Path) -> list[Case]:
    try:
        return Cases.model_validate(read_yaml(path)).cases
    except ValidationError as exc:
        raise ValueError(f"{path.name}: {_said(exc)}") from None


def load(project: Project) -> list[Case]:
    """The project's cases that still judge; none without the file."""
    path = project.root / FILE
    if not path.is_file():
        return []
    cases = parse(path)
    known = {*NUMBERS, *project.config.limits}
    if strange := sorted({one.limit for one in cases} - known):
        raise ValueError(f"{FILE}: {', '.join(strange)} is no limit that covenant.yaml knows")
    return [one for one in cases if not one.withdrawn]


def _shrinks(case: Case, limit: float) -> bool:
    """As the guard judges a served table."""
    change = {
        "rows": {"old": case.rows, "new": (case.rows or 0) - (case.gone or 0)},
        "past": {"gone": case.gone, "changed": case.changed},
    }
    return bool(release.shrunk({"tables": {"t": change}}, limit, {"t": {}}))


def _empties(case: Case, limit: float, fewest: float) -> bool:
    """As the guard judges an optional column of a served table."""
    change: dict[str, Any] = {
        "rows": {"old": case.rows, "new": case.rows_after},
        "fell": {"c": {"old": case.filled, "new": case.filled_after}},
    }
    release.judge_emptied(change, limit, fewest, ["c"], {"c": None})
    return "emptied" in change or "empty" in change


def holds(case: Case, value: float, side: str, fewest: float) -> bool:
    """Whether `value` acts on the case. `side` is which side of it a project's own limit holds."""
    if case.limit == "build.shrink_limit":
        return _shrinks(case, value)
    if case.limit == "build.fill_limit":
        return _empties(case, value, fewest)
    if case.limit == "build.fewest_missing":
        return _empties(case, 0, value)  # at a share of 0, only how many lack decides
    if case.limit == "ingest.row_drop_refuse_fraction":
        return lost_too_much(case.rows_after or 0, case.rows or 0, value)
    if NUMBERS.get(case.limit) == ("seconds",):  # held: it takes, or is, longer than that
        return (case.seconds or 0) > value
    amount = case.amount or 0
    return amount > value if side == "above" else amount < value


def _amiss(project: Project, values: Mapping[str, float | None], case: Case) -> str:
    """What the value does to the case that it must not; empty if it does right."""
    value, opened = values[case.limit], project.config.limits.get(case.limit)
    side = opened.holds if opened else "above"
    fewest = values.get("build.fewest_missing") or project.config.build.fewest_missing
    held = value is not None and holds(case, value, side, fewest)
    if held == (case.expect == "held"):
        return ""
    said = "none" if value is None else f"{value:g}"
    done = "holds" if held else "lets through"
    meant = "be held" if case.expect == "held" else "pass"
    return f"{case.limit} {said} {done} {case.name}, which has to {meant} ({case.from_})"


def wrong(project: Project, values: Mapping[str, float | None], cases: list[Case]) -> list[str]:
    """Each case that these values get wrong. A limit with no value holds nothing."""
    judged = (_amiss(project, values, c) for c in cases if c.limit in values)
    return [said for said in judged if said]


def lacking(keys: list[str], cases: list[Case]) -> list[str]:
    """Of these limits, those that lack a case on one of the two sides."""
    sides = {(one.limit, one.expect) for one in cases}
    return [k for k in keys if not {(k, "held"), (k, "passes")} <= sides]
