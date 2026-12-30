"""Numbers held against their own past: a rule of a contract that no fixed limit can say.

    quality:
    - name: events_in_band
      description: A week has about as many events as the eight before it.
      type: custom
      engine: covenant
      implementation:
        band: {of: events, over: week, last: 8, atLeast: 4, times: 3}
      severity: warning

`type: custom` with an `engine` is ODCS's own place for a check that one tool runs, so this is no
word of covenant's own beside the standard.

`of` is a numeric column, or `rows`. It is summed for each value of `per` (columns that name one
series, such as a shop) and each step of `over`: a column that orders the rows, such as a week or
`_period`, or `builds`. Each step is held against the median of the `last` steps before it, or of
all steps where `last` is left out, once there are `atLeast` of them. How far it may be off:

    times: 3        up to three times the median, and down to a third of it. Of a median below 0
                    it goes by size: from -10, down to -30 and up to -3.3
    mads: 3         3 x 1.4826 x the median absolute deviation, which is 3 standard deviations of
                    values that spread evenly around their middle
    share: 10%      a share of the median. With mads, whichever is wider
    least: 0.02     an amount. With mads, whichever is wider

`asOf`, with builds, names a column whose newest value says which run a build is of: of several
builds of one run, as after a change of the code, the last one counts, and a build is not held
against the others of its own run. `side: below` or `side: above` judges one side only, and
`filter` takes some of the rows. The newest step of a series has to have a number, or it is off on
either side.

Over a column the rule is a dbt test like any other (quality.py). Over builds only covenant can ask
it, as no SQL of a build reads the ones before. The numbers of each build stand in
builds/runs.jsonl, which every machine has, and those of the builds that were in use are the past.
Where the owner accepted what a band held, the past of that band begins again with that build, so
one real change is accepted once. Of every other band it goes on. An error holds the build as a
table that lost its rows does (build/run.py), and in a table that says `reportOnly` it is told.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Annotated, Any, Literal

import duckdb
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from covenant.build import release
from covenant.contracts import ContractError, Rule, Severity, Table, Tables
from covenant.files import read_records
from covenant.sqltext import literal, quote

BUILDS = "builds"
ROWS = "rows"
# A standard deviation of evenly spread values is this many median absolute deviations.
SIGMA = 1.4826
_Positive = Annotated[float, Field(gt=0)]


class Band(BaseModel):
    """What a contract says of one, under `implementation: band`."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    of: str
    over: str
    per: tuple[str, ...] = ()
    last: int | None = Field(default=None, gt=0)
    at_least: int = Field(default=1, gt=0, alias="atLeast")
    times: Annotated[float, Field(gt=1)] | None = None
    mads: _Positive | None = None
    share: str | None = Field(default=None, pattern=r"^\d+(\.\d+)?%$")
    least: _Positive | None = None
    as_of: str | None = Field(default=None, alias="asOf")
    side: Literal["both", "below", "above"] = "both"
    filter: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def says_how_far(self) -> "Band":
        room = (self.mads, self.share, self.least)
        if (self.times is None) == (room == (None, None, None)):
            raise ValueError("say how far a value may be off: times, or some of mads, share, least")
        if self.last is not None and self.last < self.at_least:
            raise ValueError("atLeast asks for more steps than last takes")
        if self.as_of is not None and self.over != BUILDS:
            raise ValueError("asOf goes with builds")
        return self

    @property
    def _out(self) -> str:
        """The condition of a step that is off, over `value`, `middle` and `spread`."""
        if self.times is not None:
            nearer, farther = f"value * {self.times}", f"middle * {self.times}"
            below = f"case when middle < 0 then value < {farther} else {nearer} < middle end"
            above = f"case when middle < 0 then {nearer} > middle else value > {farther} end"
        else:
            share = float(self.share.rstrip("%")) / 100 if self.share else None
            room = [
                f"{factor} * {of}"
                for factor, of in (
                    (self.mads and self.mads * SIGMA, "spread"),
                    (share, "abs(middle)"),
                    (self.least, "1"),
                )
                if factor
            ]
            wide = f"greatest({', '.join(room)})"
            below, above = f"value < middle - {wide}", f"value > middle + {wide}"
        return {"below": below, "above": above, "both": f"({below} or {above})"}[self.side]

    def points(self) -> str:
        """The number of each step, as `series` (a list), `step` and `value`."""
        names = ", ".join(f"cast({quote(name)} as varchar)" for name in self.per)
        step = "null" if self.over == BUILDS else quote(self.over)
        value = "count(*)" if self.of == ROWS else f"sum({quote(self.of)})"
        where = f" where {self.filter}" if self.filter else ""
        series = f"[{names}]" if names else "cast([] as varchar[])"
        return (
            f"select {series} as series, {step} as step, cast({value} as double) as value "
            f"from {{object}}{where} group by all"
        )

    def judged(self, points: str) -> str:
        """Each step of `points` that has enough of a past, with `off` where it is out of its
        band. One without a number is off if it is the newest of its series, and else left out."""
        frame = "unbounded preceding and unbounded following"
        if self.last is not None:
            frame = f"{self.last} preceding and 1 preceding"
        return (
            f"select series, step, value, middle, value is null or {self._out} as off from ("
            "select *, count(value) over past as n, median(value) over past as middle, "
            "mad(value) over past as spread, step is not null and lead(step) over "
            f"(partition by series order by step) is null as newest from ({points}) window past as "
            f"(partition by series order by step rows between {frame})) "
            f"where (value is not null or newest) and n >= {self.at_least}"
        )


@dataclass(frozen=True)
class Banded:
    """A rule of a table that is a band."""

    table: Table
    rule: Rule
    band: Band

    @property
    def name(self) -> str:
        return f"{self.table.id}.{self.rule.name}"

    @property
    def said(self) -> str:
        return str(self.rule.doc.get("description") or self.rule.name)

    @property
    def severity(self) -> Severity:
        return self.rule.severity

    @cached_property
    def query(self) -> str:
        """How many steps are out of their band, for one that stands over a column."""
        return f"select count(*) from ({self.band.judged(self.band.points())}) where off"

    @property
    def any_judged(self) -> str:
        """A row for each step that has enough of a past to be judged."""
        return f"select 1 from ({self.band.judged(self.band.points())})"


def of(table: Table) -> list[Banded]:
    return [_read(table, rule) for rule in table.table_rules if rule.is_covenants]


def every(tables: Tables, *, over_builds: bool) -> list[Banded]:
    found = [one for table in tables.values() for one in of(table)]
    return [one for one in found if (one.band.over == BUILDS) == over_builds]


def check(tables: Tables) -> None:
    """Refuse what a project may not write down: the builds' log holds the numbers."""
    from covenant.quality import hides_values  # which writes the checks of a band over a column

    for one in every(tables, over_builds=True):
        if one.table.is_ephemeral:
            raise ContractError(f"{one.name}: a model that is never stored has nothing to measure")
        shown = one.band.of == ROWS and not one.band.per and one.band.as_of is None
        if not shown and hides_values(tables):
            raise ContractError(
                f"{one.name}: this project hides every value of a row, and its log would hold "
                "those of a band over builds. Only `of: rows` without per and asOf may stand there"
            )


def _read(table: Table, rule: Rule) -> Banded:
    given = rule.doc.get("implementation")
    if not isinstance(given, Mapping) or given.keys() != {"band"}:
        raise ContractError(f"{rule.name}: engine covenant runs `implementation: {{band: ...}}`")
    try:
        band = Band.model_validate(given["band"])
    except ValidationError as exc:
        said = "; ".join(f"{'.'.join(map(str, e['loc']))} {e['msg']}".strip() for e in exc.errors())
        raise ContractError(f"{rule.name}: band: {said}") from None
    if band.over == BUILDS and band.last is None:
        raise ContractError(f"{rule.name}: over builds, say how many of them under last")
    columns = {column.name for column in table.columns}
    columns |= {"_period", "_dataset_version"} if table.reads_text else set()
    named = {*band.per, band.of, band.over, band.as_of} - {ROWS, BUILDS, None}
    if absent := sorted(str(name) for name in named - columns):
        raise ContractError(f"{rule.name}: band names {', '.join(absent)}, which is no column")
    return Banded(table, rule, band)


# Over builds ---------------------------------------------------------------------


def measured(tables: Tables, warehouse: Path) -> dict[str, dict[str, Any]]:
    """The numbers of this build for each band over builds, by the series' names as JSON."""
    asked = every(tables, over_builds=True)
    if not asked or not warehouse.exists():
        return {}
    found: dict[str, dict[str, Any]] = {}
    with duckdb.connect(str(warehouse), read_only=True) as con:
        for one in asked:
            at = f"{one.table.schema}.{quote(one.table.model_name)}"
            try:
                rows = con.execute(one.band.points().replace("{object}", at)).fetchall()
            except duckdb.CatalogException:
                if one.table.reports_only:  # it was not made, which holds no build
                    continue
                raise
            values = {json.dumps(series): v for series, _, v in rows}
            found[one.name] = {"values": values}
            if one.band.as_of is not None:
                newest = f"select cast(max({quote(one.band.as_of)}) as varchar) from {at}"
                found[one.name]["as_of"] = con.execute(newest).fetchall()[0][0]
    return found


def _past(
    one: Banded, runs: list[dict[str, Any]], log: list[dict[str, Any]], build_id: str
) -> list[Mapping[str, Any]]:
    """What the builds that were in use measured, oldest first, from the last one on that the owner
    accepted though this band held it."""
    measured_by = {
        run["build_id"]: run.get("bands", {})
        for run in runs
        if run.get("outcome") == "passed" and not run.get("rebuild")
    }
    served: dict[str, None] = {}
    for entry in log:
        if entry["action"] not in ("serve", "serve_draft", "accept_shrink"):
            continue
        if one.name in entry.get("bands", ()):
            served.clear()
        served.pop(entry["to"], None)
        served[entry["to"]] = None
    return [measured_by[b] for b in served if b != build_id and b in measured_by]


# None where a series has rows and no number in any of them.
_Numbers = Mapping[str, float | None]


def _steps(
    one: Banded, past: list[Mapping[str, Any]], run_now: str | None
) -> tuple[list[_Numbers], _Numbers]:
    """The numbers of one rule in each build before, or in the last one of each other run, and
    those of the last build, whichever run it is of."""
    found: dict[Any, Mapping[str, float]] = {}
    for place, bands in enumerate(past):
        if (given := bands.get(one.name)) is not None:
            run = given.get("as_of", place)
            found.pop(run, None)
            found[run] = given["values"]
    last = next(reversed(found.values()), {})
    if run_now is not None:
        found.pop(run_now, None)
    return [*found.values()], last


@dataclass(frozen=True)
class Off:
    """What a band over builds says of this one."""

    band: str
    severity: Severity
    line: str
    # Whether it could judge anything at all.
    asked: bool = True


def judged(tables: Tables, builds: Path, build_id: str) -> list[Off]:
    """Every number of a build that is out of its band, and every band that had nothing to compare
    with, or lacks a number that it had before."""
    if not (asked := every(tables, over_builds=True)):
        return []
    runs, log = read_records(builds / release.RUNS), release.serving_log(builds)
    of_this = [run for run in runs if run["build_id"] == build_id]
    now = of_this[-1].get("bands", {}) if of_this else {}
    found = []
    for one in asked:
        here = now.get(one.name, {})
        steps, last = _steps(one, _past(one, runs, log, build_id), here.get("as_of"))
        found += _judge(one, steps, last, here.get("values", {}))
    return found


def _judge(one: Banded, past: list[_Numbers], last: _Numbers, now: _Numbers) -> list[Off]:
    severity = one.table.weighed(one.severity)
    steps = [*past, now]
    rows = ", ".join(
        f"({literal(series)}, {step}, {_double(value)})"
        for step, run in enumerate(steps)
        for series, value in run.items()
    )
    if not _numbered(now):
        return [Off(one.name, severity, f"{one.name} found no number to judge", asked=False)]
    with duckdb.connect() as con:
        points = f"from (values {rows}) as given(series, step, value)"
        said = con.execute(
            f"select series, value, middle, off from ({one.band.judged(points)}) "
            f"where step = {len(past)} order by series"
        ).fetchall()
    lines = [
        Off(
            one.name,
            severity,
            f"{one.name}: {_found(series, value)}, where {middle:.6g} is usual",
        )
        for series, value, middle, off in said
        if off
    ]
    told = {series for series, value, *_ in said if value is None}
    if gone := sorted(_numbered(last) - _numbered(now) - told):
        named = ", ".join(_called(series, "") for series in gone)
        lost = f"{one.name}: no number any more for {named}"
        lines.append(Off(one.name, "warning", lost, asked=False))
    if not said:
        steps_are = "builds" if one.band.as_of is None else "other runs"
        needs = f"{one.name}: {len(past)} {steps_are} came before, and it needs {one.band.at_least}"
        lines.append(Off(one.name, "warning", needs, asked=False))
    return lines


def _double(value: float | None) -> str:
    return "null" if value is None else f"'{float(value)!r}'::double"


def _numbered(values: _Numbers) -> set[str]:
    return {series for series, value in values.items() if value is not None}


def _found(series: str, value: float | None) -> str:
    if value is None:
        return f"{_called(series, ' has ')}no number"
    return f"{_called(series)}{value:.6g}"


def _called(series: str, end: str = " is ") -> str:
    names = ["(none)" if name is None else name for name in json.loads(series)]
    return f"{', '.join(names)}{end}" if names else ""
