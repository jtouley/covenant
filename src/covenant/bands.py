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
    share: 10%      a share of the median. With mads, whichever is wider. Of 0% alone, a value has
                    to be the median itself
    least: 0.02     an amount. With mads, whichever is wider

A value on the edge of its band is in it. Whole numbers and decimals are compared exactly, and so
are their medians: no step of it goes through a DOUBLE. Where a DECIMAL(38) can't hold them times
the factor, the check fails and says so, and nothing is rounded. A DOUBLE column holds 0.3 as the
nearest it can, and its sum depends on the order of the rows, so there a value is off only where it
passes the edge by more than one part in a million million. Over builds, what counts is the numbers
that this one is held against: what a series held before them changes nothing.

`asOf`, with builds, names a column whose newest value says which run a build is of: of several
builds of one run, as after a change of the code, the last one counts, and a build is not held
against the others of its own run. `side: below` or `side: above` judges one side only, and
`filter` takes some of the rows. The newest step of a series has to have a number, or it is off on
either side.

Over a column the rule is a dbt test like any other (quality.py). Over builds only covenant can ask
it, as no SQL of a build reads the ones before. The numbers of each build stand in
builds/runs.jsonl, which every machine has, and those of the builds that were in use are the past.
Where the owner accepted what a band held, the past of that band begins again with that build, so
one real change is accepted once. Of every other band it goes on. A rollback gives a build the past
back that it had when it came into use, without the builds that were left. An error holds the build
as a table that lost its rows does (build/run.py), and in a table that says `reportOnly` it is told.
"""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from functools import cached_property
from pathlib import Path
from typing import Annotated, Any, Literal

import duckdb
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from covenant.build import release
from covenant.contracts import ContractError, Rule, Severity, Table, Tables
from covenant.files import read_records
from covenant.placed import relation
from covenant.sqltext import (
    DIGITS,
    IN_UTC,
    UnsupportedPrecision,
    check_digits,
    literal,
    plainly,
    quote,
    shown,
)

BUILDS = "builds"
ROWS = "rows"
# A standard deviation of evenly spread values is this many median absolute deviations.
SIGMA = Decimal("1.4826")
# How far past an edge a DOUBLE may be and still be on it, as a share of the numbers compared.
NOISE = "1e-12"
# The digits of a DuckDB decimal, and those that go to the middle of two numbers, to the middle of
# the distances from it (behind the point), and to the distance of two numbers (before it).
_MIDDLES, _APART = 2, 1
_MOST = DIGITS // 2  # of a factor
TOO_LONG = "too long to compare exactly with the factor of the band"
# The middle of the two numbers that stand there, which are one and the same of an odd count.
_MIDDLE = "try(low * 0.5 + high * 0.5)"
# Decimals, as a float holds no 0.1 and no whole number past 2^53.
_Positive = Annotated[Decimal, Field(gt=0)]


class Band(BaseModel):
    """What a contract says of one, under `implementation: band`."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    of: str
    over: str
    per: tuple[str, ...] = ()
    last: int | None = Field(default=None, gt=0)
    at_least: int = Field(default=1, gt=0, alias="atLeast")
    times: Annotated[Decimal, Field(gt=1)] | None = None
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
        # As they were written, before any arithmetic: Python's rounds what is longer than 28.
        written = max(sum(_digits(said)) for said in self._said.values())
        if (digits := written if written > _MOST else self.digits) > _MOST:
            raise ValueError(f"a factor of {digits} digits is more than a band can say")
        return self

    @cached_property
    def _said(self) -> dict[str, Decimal]:
        """Each number that the contract says of how far, a share in percent."""
        percent = None if self.share is None else Decimal(self.share.rstrip("%"))
        said = {"times": self.times, "mads": self.mads, "share": percent, "least": self.least}
        return {word: number for word, number in said.items() if number is not None}

    @cached_property
    def _factors(self) -> dict[str, Decimal]:
        """Each of them as what it is a factor of, in the SQL of a step."""
        of = {
            "times": ("times", Decimal(1)),
            "mads": ("spread", SIGMA),
            "share": ("abs(middle)", Decimal("0.01")),
            "least": ("least", Decimal(1)),
        }
        return {of[word][0]: number * of[word][1] for word, number in self._said.items()}

    @property
    def digits(self) -> int:
        """The most digits that one of the factors has."""
        return max(sum(_places(plainly(factor))) for factor in self._factors.values())

    def needs(self, whole: int, scale: int) -> int:
        """The digits that a decimal has to have, to compare numbers of so many before the point
        and behind it. `least` is an amount: no number is multiplied by what it has before it."""
        needed = []
        for of, factor in self._factors.items():
            before, behind = _places(plainly(factor))
            apart = whole + _APART
            wide = max(apart, before) if of == "least" else apart + before
            needed.append(wide + scale + _MIDDLES + behind)
        return max(needed)

    @property
    def _out(self) -> str:
        """The condition of a step that is off, over `value`, `middle` and `spread`."""
        if self.times is not None:
            times, one = _factor(self._factors["times"])
            nearer, farther = f"value * {times}", f"middle * {times}"
            value, middle = f"value * {one}", f"middle * {one}"
            below = (
                f"case when middle < 0 then {_exceeds(farther, value)} "
                f"else {_exceeds(middle, nearer)} end"
            )
            above = (
                f"case when middle < 0 then {_exceeds(nearer, middle)} "
                f"else {_exceeds(value, farther)} end"
            )
        else:
            below, above = self._beyond("middle - value"), self._beyond("value - middle")
        return {"below": below, "above": above, "both": f"({below} or {above})"}[self.side]

    def _beyond(self, far: str) -> str:
        """Whether a value is so far from the middle that it passes each width: so, the widest."""
        passed = []
        for of, said in self._factors.items():
            factor, one = _factor(said)
            width = factor if of == "least" else f"{factor} * {of}"
            passed.append(_exceeds(f"({far}) * {one}", width, "value", "middle"))
        return f"({' and '.join(passed)})"

    def points(self) -> str:
        """The number of each step, as `series` (a list), `step` and `value`, which keeps the type
        that DuckDB sums it to: a DOUBLE holds no 0.3, and no whole number past 2^53."""
        names = ", ".join(f"cast({quote(name)} as varchar)" for name in self.per)
        step = "null" if self.over == BUILDS else quote(self.over)
        value = "count(*)" if self.of == ROWS else f"sum({quote(self.of)})"
        where = f" where ({self.filter})" if self.filter else ""
        series = f"[{names}]" if names else "cast([] as varchar[])"
        return (
            f"select {series} as series, {step} as step, {value} as value "
            f"from {{object}}{where} group by all"
        )

    def judged(self, points: str) -> str:
        """Each step of `points` that has enough of a past, with `off` where it is out of its
        band. One without a number is off if it is the newest of its series, and else left out.

        DuckDB's own `median` and `mad` go through a DOUBLE where they take the middle of two, and
        cut it off at the decimals of the column (duckdb/duckdb#30602, jtouley/covenant#90), so
        both are worked out here from the two numbers that stand there. Times 0.5 a decimal gets a
        digit more, and all three that are compared end up with two more than the column. What
        overflows is null and then told in words of our own: DuckDB's name the value, which a
        private project may not show."""
        frame = "unbounded preceding and unbounded following"
        if self.last is not None:
            frame = f"{self.last} preceding and 1 preceding"
        by_mads = self.mads is not None
        held = "list(value) filter (where value is not null) over past as held, " if by_mads else ""
        steps = (
            "select series, step, value as given, "
            f"count(value) over past as n, {_two('value', 'past')}, {held}"
            "step is not null and lead(step) over "
            f"(partition by series order by step) is null as newest from ({_finite(points)}) "
            "window past as "
            f"(partition by series order by step rows between {frame})"
        )
        middles = f"select * exclude (low, high), {_MIDDLE} as half from ({steps})"
        if by_mads and self.last is None:  # one middle for all steps, so no list for each of them
            far = "try(abs(given * 1.0 - half))"
            far = f"select *, {_two(far, '(partition by series)')} from ({middles})"
            middles = f"select *, {_MIDDLE} as spread from ({far})"
        elif by_mads:
            far = "list_sort(try([abs(one * 1.0 - half) for one in held]))"
            far = f"select *, {far} as far from ({middles})"
            low, high = "far[(n + 1) // 2]", "far[n // 2 + 1]"
            middles = f"select *, try({low} * 0.5 + {high} * 0.5) as spread from ({far})"
        ready = (
            "select * exclude (given, half), given is null as empty, "
            f"try(given * 1.00) as value, try(half * 1.0) as middle from ({middles}) "
            f"where (given is not null or newest) and n >= {self.at_least}"
        )
        told = f"error({literal(f'a number is {TOO_LONG}')})"
        off = f"case when empty then true else coalesce(try({self._out}), {told}) end"
        return f"select series, step, value, middle, {off} as off from ({ready})"


def _finite(points: str) -> str:
    """The steps with what is no number, such as a share of nothing, as one without a value."""
    return (
        "select series, step, case when isfinite(value) then value end as value "
        f"from ({points}) as given"
    )


def _two(value: str, over: str) -> str:
    """The two numbers in the middle of a window, counted from either end."""
    return (
        f"quantile_disc({value}, 0.5) over {over} as low, "
        f"quantile_disc({value}, -0.5) over {over} as high"
    )


def _digits(said: Decimal) -> tuple[int, int]:
    """How many digits a number of the contract has before the point, and behind it without the
    zeros at its end."""
    _, digits, power = said.as_tuple()
    text = "".join(map(str, digits))
    kept = text.rstrip("0")
    power = int(power) + len(text) - len(kept)
    return max(len(kept) + power, 1), max(-power, 0)


def _places(number: object) -> tuple[int, int]:
    """How many digits a number has before the point, and behind it."""
    whole, _, behind = str(number).lstrip("-").partition(".")
    return len(whole), len(behind)


def _factor(said: Decimal) -> tuple[str, str]:
    """A number of the contract as SQL's decimal, and a 1 with as many digits behind the point.
    What is multiplied by the one and by the other has the same scale, and DuckDB compares two
    wide decimals of one scale without rounding either."""
    whole, scale = _places(plainly(said))
    return (
        f"{plainly(said)}::decimal({whole + scale}, {scale})",
        f"1::decimal({scale + 1}, {scale})",
    )


def _exceeds(greater: str, less: str, *sizes: str) -> str:
    """Whether the one is more than the other: of DOUBLEs, by more than the noise in the largest
    of the numbers that were compared."""
    largest = ", ".join(f"abs(cast({one} as double))" for one in (greater, less, *sizes))
    by = f"cast({greater} as double) - cast({less} as double)"
    return (
        f"({greater} > {less} and (typeof(value) <> 'DOUBLE' or not isfinite({by}) "
        f"or {by} > {NOISE} * greatest({largest})))"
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
    from covenant.quality import hiding  # which writes the checks of a band over a column

    asked = every(tables, over_builds=True)
    hides = hiding(tables) if asked else None
    for one in asked:
        if one.table.is_ephemeral:
            raise ContractError(f"{one.name}: a model that is never stored has nothing to measure")
        shown = one.band.of == ROWS and not one.band.per and one.band.as_of is None
        if not shown and hides and hides(one.table.model_name):
            raise ContractError(
                f"{one.name}: no value of a row of {one.table.id} is shown, and its log would hold "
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
    for word, said in ((ROWS, band.of), (BUILDS, band.over)):
        if word == said and word in {name.lower() for name in columns}:
            raise ContractError(
                f"{rule.name}: band: {word} are the {word} themselves, and {table.id} has a column "
                "of that name, so it isn't said which is meant. Give the column another name"
            )
    named = {*band.per, band.of, band.over, band.as_of} - {ROWS, BUILDS, None}
    if absent := sorted(str(name) for name in named - columns):
        raise ContractError(f"{rule.name}: band names {', '.join(absent)}, which is no column")
    scale = max(
        (_scale(column.kind) for column in table.columns if column.name == band.of), default=0
    )
    beside = f"{band.of} has {scale} digits behind the point, which beside a factor's {band.digits}"
    try:
        check_digits(band.needs(0, scale), beside)
    except UnsupportedPrecision as exc:
        raise ContractError(f"{rule.name}: band: {exc}. Take fewer of either") from None
    return Banded(table, rule, band)


def _scale(kind: str) -> int:
    found = re.fullmatch(r"DECIMAL\(\d+,\s*(\d+)\)", kind)
    return int(found[1]) if found else 0


# Over builds ---------------------------------------------------------------------


def measured(tables: Tables, warehouse: Path) -> dict[str, dict[str, Any]]:
    """The numbers of this build for each band over builds, by the series' names as JSON."""
    asked = every(tables, over_builds=True)
    if not asked or not warehouse.exists():
        return {}
    found: dict[str, dict[str, Any]] = {}
    with duckdb.connect(str(warehouse), read_only=True) as con:
        con.execute(IN_UTC)
        for one in asked:
            at = relation(one.table)
            try:
                rows = con.execute(one.band.points().replace("{object}", at)).fetchall()
            except duckdb.CatalogException:
                if one.table.reports_only:  # it was not made, which holds no build
                    continue
                raise
            values = {json.dumps(series): _kept(v) for series, _, v in rows}
            found[one.name] = {"values": values}
            if one.band.as_of is not None:
                newest = f"select cast(max({quote(one.band.as_of)}) as varchar) from {at}"
                found[one.name]["as_of"] = con.execute(newest).fetchall()[0][0]
    return found


# A build that was in use, and what was in use before it.
_Used = tuple[str, "_Used | None"]


def _past(
    one: Banded, runs: list[dict[str, Any]], log: list[dict[str, Any]], build_id: str
) -> list[Mapping[str, Any]]:
    """What the builds that were in use measured, oldest first, from the last one on that the owner
    accepted though this band held it. A build that was gone back to has the past that it had, in
    use or when it was held."""
    measured_by = {
        run["build_id"]: run.get("bands", {})
        for run in runs
        if run.get("outcome") == "passed" and not run.get("rebuild")
    }
    last = _in_use(one, log)
    served: dict[str, None] = {}  # newest first, and one that was served twice as of its last time
    while last is not None:
        build, last = last
        served.setdefault(build)
    return [measured_by[b] for b in reversed(served) if b != build_id and b in measured_by]


def _in_use(one: Banded, log: list[dict[str, Any]]) -> _Used | None:
    """The build in use with the one before it, and so on, so that going back is to take up an
    older end."""
    last: _Used | None = None
    when_in_use: dict[str, _Used | None] = {}
    when_held: dict[str, _Used | None] = {}
    for entry in log:
        action = entry["action"]
        anew = one.name in entry.get("bands", ())
        before = None if anew else last
        if action == "adopt":  # it was in use, before this log began
            when_in_use.setdefault(entry["build_id"])
        if action == "hold":
            when_held[entry["build_id"]] = before
        if action in release.MOVES:
            now, last = entry["to"], (entry["to"], before)
            if action == "rollback" and now in when_in_use:
                last = when_in_use[now]
            elif action == "rollback" and not anew:
                last = (now, when_held.get(now, before))
            when_in_use[now] = last
    return last


# One number of a build, as its log keeps it: a whole number as it is, a decimal as its text and a
# DOUBLE as a float. None where a series has rows and no number in any of them.
_Number = int | str | float
_Numbers = Mapping[str, _Number | None]


def _kept(value: Decimal | float | None) -> _Number | None:
    """JSON has no decimal, and read back as a float 0.90 is another number."""
    return format(value, "f") if isinstance(value, Decimal) else value


def _steps(
    one: Banded, past: list[Mapping[str, Any]], run_now: str | None
) -> tuple[list[_Numbers], _Numbers]:
    """The numbers of one rule in each build before, or in the last one of each other run, and
    those of the last build, whichever run it is of."""
    found: dict[Any, _Numbers] = {}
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
    of_this = [r for r in runs if r["build_id"] == build_id and r.get("outcome") == "passed"]
    now = of_this[-1].get("bands", {}) if of_this else {}
    found = []
    for one in asked:
        here = now.get(one.name, {})
        steps, last = _steps(one, _past(one, runs, log, build_id), here.get("as_of"))
        found += _judge(one, steps, last, here.get("values", {}))
    return found


def _judge(one: Banded, past: list[_Numbers], last: _Numbers, now: _Numbers) -> list[Off]:
    severity = one.table.weighed(one.severity)
    if not _numbered(now):
        return [Off(one.name, severity, f"{one.name} found no number to judge", asked=False)]
    alike: dict[str, dict[str, list[_Number | None]]] = {}
    lines, told = [], set()
    for series, value in now.items():
        before = _held_against(one.band, past, series)
        numbers = [*before, value]
        if (kind := _type(one.band, numbers)) is not None:
            alike.setdefault(kind, {})[series] = numbers
        elif sum(earlier is not None for earlier in before) >= one.band.at_least:
            told.add(series)
            line = f"{one.name}: {_called(series, ' has ')}a number {TOO_LONG}"
            lines.append(Off(one.name, severity, line, asked=False))
    said = [row for kind, numbers in alike.items() for row in _asked(one.band, kind, numbers)]
    lines += [
        Off(
            one.name,
            severity,
            f"{one.name}: {_found(series, value)}, where {shown(middle)} is usual",
        )
        for series, value, middle, off in sorted(said)
        if off
    ]
    told |= {series for series, value, *_ in said if value is None}
    if gone := sorted(_numbered(last) - _numbered(now) - told):
        named = ", ".join(_called(series, "") for series in gone)
        lost = f"{one.name}: no number any more for {named}"
        lines.append(Off(one.name, "warning", lost, asked=False))
    if not said and not told:
        steps_are = "builds" if one.band.as_of is None else "other runs"
        needs = f"{one.name}: {len(past)} {steps_are} came before, and it needs {one.band.at_least}"
        lines.append(Off(one.name, "warning", needs, asked=False))
    return lines


def _held_against(band: Band, past: list[_Numbers], series: str) -> list[_Number | None]:
    """The numbers of a series that its band looks back on. A build without the series is no step
    of it, so it does not count as one of the last."""
    return [run[series] for run in past if series in run][-(band.last or 0) :]


def _asked(
    band: Band, kind: str, numbers: Mapping[str, list[_Number | None]]
) -> list[tuple[str, Any, Any, bool]]:
    """What the band says of the newest number of each series, all of one type. Step 0 is this
    build."""
    rows = ", ".join(
        f"({literal(series)}, {step}, {'null' if value is None else f"'{value}'::{kind}"})"
        for series, steps in numbers.items()
        for step, value in enumerate(steps, start=1 - len(steps))
    )
    points = f"from (values {rows}) as given(series, step, value)"
    with duckdb.connect() as con:
        return con.execute(
            f"select series, value, middle, off from ({band.judged(points)}) where step = 0"
        ).fetchall()


def _type(band: Band, numbers: list[_Number | None]) -> str | None:
    """The type that holds these numbers as they were, and still does times the factor: a decimal,
    unless the column was a DOUBLE when one of them was measured. None if no decimal is so long."""
    given = [value for value in numbers if value is not None]
    if any(isinstance(value, float) for value in given):
        return "double"
    places = [_places(value) for value in given]
    whole, scale = (max((one[at] for one in places), default=0) for at in (0, 1))
    if band.needs(whole, scale) > DIGITS:
        return None
    return f"decimal({DIGITS}, {scale})"


def _numbered(values: _Numbers) -> set[str]:
    return {series for series, value in values.items() if value is not None}


def _found(series: str, value: Decimal | float | None) -> str:
    if value is None:
        return f"{_called(series, ' has ')}no number"
    return f"{_called(series)}{shown(value)}"


def _called(series: str, end: str = " is ") -> str:
    names = ["(none)" if name is None else name for name in json.loads(series)]
    return f"{', '.join(names)}{end}" if names else ""
