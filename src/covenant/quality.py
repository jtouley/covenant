"""Compile a contract's quality rules, and the promises its columns make, into SQL checks.

Each check is one query that returns one number (the measured value) and a condition on that
number. generate.py writes every check into the model's schema as an `odcs_check` dbt test, so
`dbt build` runs it: a failed error rule fails the build and the served build stays the last
good one; a failed warning passes and is recorded. build/run.py then measures every check again
on the finished warehouse, so each build says which warnings its tables carry.

Three outcomes other than a pass are kept apart:

- fail, or warn: the rule ran and the data is outside its bound.
- error: the rule could not run, or returned no number.
- not_evaluated: a value rule found no value in its column to judge.

The last two hold the build whatever the rule's severity. With `tests_per: table` one dbt test
runs all of a table's checks, those of its columns' promises too; where it does not pass, each
check's outcome is told from its measured value.

Beside the contract's own rules, some checks are generated. Every raw table read from the lake
gets has_rows, rows_raw_to_staging, columns_have_values and values_are_read (staging.py), and a
history (history.py) rows_ended_at_once and, over files, loads_are_read. A
column with an `enum` gets a check that it holds only the listed values, and each limit of its
logicalTypeOptions, each part of a list or an object that promises something (promises.py), and
each foreign key of the table a check of its own. A model in Python, on which dbt enforces no
contract, gets columns_and_types.

{object} in a query is the model; {property} its column; {<name>} a reference of covenant.yaml;
and another table of the project may be read by its bare name after FROM or JOIN.

From QuantFlux's quality.py (after health-data-registry's); the pattern and array checks and
rules over other tables are wine-registry's.
"""

import hashlib
import json
import math
import operator
import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, get_args

from pydantic import BaseModel, BeforeValidator, ConfigDict

from covenant import bands, latency, words
from covenant.build.manifest import node_name
from covenant.column_types import differences, hashed, is_number
from covenant.contracts import (
    AFTER,
    OPERATORS,
    Column,
    ContractError,
    Rule,
    Severity,
    Table,
    Tables,
    model_named,
    same_kind,
)
from covenant.history import history_of
from covenant.history_steps import ended_at_once
from covenant.incremental import incremental_of
from covenant.latest import may_tie
from covenant.placed import places, relation, where_built
from covenant.promises import among, fault_of, there
from covenant.sqltext import APART, IN_UTC, NO_VALUE, exact, literal, number, quote, recorded, shown
from covenant.staging import problem_select, raw_relation, typed
from covenant.written import pattern
from covenant.yaml_json import register

if TYPE_CHECKING:
    import duckdb

TABLE = "{object}"
# no_data: it held on a table without a row, or whose source has no file, or no step of its band has
# enough of a past yet, so it judged nothing.
Status = Literal["pass", "warn", "fail", "error", "not_evaluated", "skipped", "not_run", "no_data"]
STATUS: dict[str, Status] = {status: status for status in get_args(Status)}
HELD = ("fail", "error", "not_evaluated")
# Outcomes of one dbt test that hold for every check in it.
TOLD_AS_ONE = ("pass", "skipped", "not_run")
# Outcomes that hold no build. Of a table with no file behind it they say nothing.
SERVED = ("pass", "warn")
# What each check measured, by the name of its test.
Measured = dict[str, float | Decimal | None]
COMPARE: dict[str, Callable[[Any, Any], bool]] = {
    "mustBe": operator.eq,
    "mustNotBe": operator.ne,
    "mustBeGreaterThan": operator.gt,
    "mustBeGreaterOrEqualTo": operator.ge,
    "mustBeLessThan": operator.lt,
    "mustBeLessOrEqualTo": operator.le,
}
EXAMPLES = 3
SHAPE = "columns_and_types"
NO_NAME = re.compile(r"[^\w.:-]+")
# A file this small says nothing by a column it leaves empty.
EMPTY_COLUMN_ROWS = 20

# Every kind of check covenant writes, and `rule` for one that a contract writes itself. A band
# over builds is no check of a build (bands.judged).
Kind = Literal[
    "has_rows", "rows_raw_to_staging", "columns_have_values", "values_are_read", "shape", "latest",
    "rows_ended_at_once", "loads_are_read", "one_row", "one_row_per_grain", "latency", "band",
    "not_null", "unique_key", "unique", "between", "reference", "enum", "limit", "inside",
    "either", "rule", "texts_are_read",
]  # fmt: skip


class Single(float):
    """A number of a FLOAT column."""


def _limit_beside(value: float | Decimal, limit: float | Decimal) -> Any:
    """A limit as DuckDB compares it with that value: a DOUBLE and a FLOAT as such, and any other
    number digit by digit. Beside a FLOAT it makes a limit one too, and is asked for that one:
    Python would round twice, and can end at the FLOAT beside it."""
    if not isinstance(value, float):
        return Decimal(str(limit))
    if not isinstance(value, Single):
        return float(limit)
    return _single(number(limit))


@cache
def _single(written: str) -> float:
    import duckdb

    with duckdb.connect() as con:
        ((near,),) = con.execute(f"SELECT CAST({written} AS FLOAT)").fetchall()
    return float(near)


@dataclass(frozen=True)
class Check:
    table: str
    kind: Kind
    name: str
    column: str | None
    query: str
    operator: str
    threshold: tuple[float | Decimal, ...]
    severity: Severity
    dimension: str
    description: str
    # A value rule: a missing number means its column holds nothing to judge.
    judges_values: bool = False
    # Rows without a value to judge are what it warns of, so they hold no build.
    warns_without: bool = False
    # It asks something of each row and of nothing else, so a table without one says nothing.
    of_each_row: bool = False
    # A rule's own SQL gives the number, so it can be a row's value: a private project hides it.
    measures: bool = False
    # Gives a row where there is anything to judge, of a check that can hold for want of it.
    asks: str | None = None
    # The rows that break the check, for a dbt test that lists them.
    listing: str | None = None
    # The key of each row that breaks it (broken_rows.py).
    rows: str | None = None
    # The dbt test that asks it instead, of the table that the column is taken from as it is.
    judged_by: str | None = None
    # Placeholder in the query -> the dbt model it stands for, beside {object}.
    reads: Mapping[str, str] = field(default_factory=dict)

    @property
    def condition(self) -> str:
        if len(self.threshold) == 2:
            low, high = map(number, self.threshold)
            inside = f"value > {low} AND value < {high}"
            return inside if self.operator == "mustBeBetween" else f"NOT ({inside})"
        return f"value {OPERATORS[self.operator]} {number(self.threshold[0])}"

    @property
    def test_name(self) -> str:
        """The dbt test's name. dbt takes no space in one, and a rule can bear a column's name."""
        name = NO_NAME.sub("_", self.name)
        if name != self.name:  # `visit type` and `visit_type` are two columns
            name += f"_{hashlib.sha256(self.name.encode()).hexdigest()[:8]}"
        if self.name.startswith("values_are_read"):
            return f"{self.table}_{name}"
        return f"odcs__{self.table}__{name}"

    def judged(self, value: float | Decimal | None) -> Status:
        """The outcome of one measured value, as the odcs_check macro decides it."""
        if value is None or not math.isfinite(value):
            if self.warns_without:
                return "warn"
            return "not_evaluated" if self.judges_values else "error"
        limits = [_limit_beside(value, limit) for limit in self.threshold]
        if len(self.threshold) == 2:
            low, high = limits
            holds = (low < value < high) == (self.operator == "mustBeBetween")
        else:
            holds = COMPARE[self.operator](value, limits[0])
        return "pass" if holds else "fail" if self.severity == "error" else "warn"

    def told(self, said: Status | None) -> float | Decimal | None:
        """The value that dbt's outcome gives by itself, if it does: a check that asks for one
        number has it where it passed. Not of an error rule, which the warehouse is asked too."""
        exact = self.operator == "mustBe" and self.severity == "warning"
        return self.threshold[0] if exact and said == "pass" else None

    def broken_sql(self) -> str:
        """The check's name and value where it is broken, as the odcs_check macro asks one."""
        missing = NO_VALUE if self.judges_values else "no number"
        stop = f"error({literal(f'{missing} ({self.name})')})"
        stop = "true" if self.warns_without else stop
        return (
            f"select {literal(self.name)} as rule, cast(value as double) as value\n"
            f"from (select ({self.query})) as measured(value)\n"
            f"where case when value is null or not isfinite(value) then {stop} "
            f"else not ({self.condition}) end"
        )

    def sql(self, relations: Mapping[str, str]) -> str:
        """The measured value as one row; `relations` gives each model's relation."""
        return f"select ({self._with(self.query, relations)}) as value"

    def rows_sql(self, relations: Mapping[str, str]) -> str:
        return self._with(str(self.rows), relations)

    def _with(self, query: str, relations: Mapping[str, str]) -> str:
        query = query.replace(TABLE, relations[TABLE])
        for placeholder, model in self.reads.items():
            query = query.replace(placeholder, relations[model])
        return query


def relations(tables: Tables) -> dict[str, str]:
    """Every dbt model a check may read, and its relation in the warehouse."""
    found = {t.model_name: relation(t) for t in tables.values()}
    for table in list(tables.values())[:1]:
        for ref in table.project.config.references.values():
            found[ref.model] = f"{ref.schema_}.{quote(ref.model)}"
    return found


# ------------------------------------------------------------- a rule as a query

# The name of a table that a query reads. What stands in quotes and comments is matched first, and
# so is a `from` that no table follows.
_NO_TABLE = (
    r"\bdistinct\s+from\b|"
    r"\b(?:extract|substring|trim|overlay)\s*\([^()]*?\bfrom\b"
)
_READS = re.compile(
    rf"(?:{APART.pattern}|{_NO_TABLE})|(\b(?:from|join)\s+)([a-z_][a-z0-9_]*)\b",
    re.IGNORECASE | re.DOTALL,
)


def _is_invalid(args: dict[str, Any], column: Column) -> str:
    """The condition of a value that is none of those that are allowed."""
    bad, col = [], quote(column.name)
    if "pattern" in args:
        bad.append(f"NOT regexp_full_match(CAST({col} AS VARCHAR), {literal(args['pattern'])})")
    if "validValues" in args or not args:
        valid = args.get("validValues") or [one.value for one in column.enum]
        listed = among([one for one in valid if one is not None], column.kind)
        bad.append(f"{col} NOT IN ({', '.join(listed)})" if listed else "true")
    return f"{col} IS NOT NULL AND {bad[0] if len(bad) == 1 else f'({" OR ".join(bad)})'}"


def _invalid(args: dict[str, Any], column: Column) -> str:
    count = f"count(*) FILTER (WHERE {_is_invalid(args, column)})"
    if not args:  # the enum's own list: an empty column is not its question
        return count
    return f"CASE WHEN count(*) = 0 OR count({quote(column.name)}) > 0 THEN {count} END"


def _may_be(code: Any, kind: str) -> bool:
    """Whether a column of the type can hold a code. DuckDB reads 'no' as false, 'epoch' as 1970,
    and stops at a backslash in a BLOB."""
    if kind == "BOOLEAN":
        return isinstance(code, bool) or code in ("true", "false")
    if isinstance(code, str) and (said := pattern(kind)) and not is_number(kind):
        return re.fullmatch(said, code) is not None
    return kind != "BLOB" or "\\" not in str(code)


def _is_missing(args: dict[str, Any], column: Column | None) -> str:
    """A code that the column's type can't hold, such as '' for a number, is in no row of it."""
    col, kind = (quote(column.name), column.kind) if column else ("None", "VARCHAR")
    given = [v for v in args.get("missingValues") or () if v is not None and _may_be(v, kind)]
    values = [
        f"TRY_CAST({said} AS {kind})" if said.startswith("'") and kind != "VARCHAR" else said
        for said in among(given, kind)
    ]
    if kind == "JSON":  # without the blanks between its parts, as { } is {}
        col, values = f"json({col})", [f"json({value})" for value in values]
    listed = f" OR {col} IN ({', '.join(values)})" if values else ""
    return f"{there(col, kind)} IS NULL{listed}"


def _count(rule: Rule, column: Column | None) -> str:
    """The number of offending rows (or the row count) as an aggregate over {object}."""
    args = rule.arguments
    col = quote(column.name) if column else None
    if rule.metric == "rowCount":
        return "count(*)"
    if rule.metric == "duplicateValues":
        if col:
            return f"count({col}) - count(DISTINCT {col})"
        cols = ", ".join(quote(c) for c in args["properties"])
        distinct = f"select DISTINCT {cols} from {TABLE}"
        return f"count(*) - (select count(*) from ({distinct}))"
    if rule.metric in ("nullValues", "missingValues"):
        return f"count(*) FILTER (WHERE {_is_missing(args, column)})"
    if column is None:
        raise ContractError(f"{rule.name}: {rule.metric} is of a column")
    return _invalid(args, column)


def _written(rule: Rule, column: Column | None) -> str:
    """The query of a rule of type sql, over the column that it stands on."""
    text = str(rule.doc["query"]).strip().rstrip(";")
    if "{property}" not in text:
        return text
    if column is None:
        raise ContractError(f"{rule.name}: {{property}} in a table rule")
    return text.replace("{property}", quote(column.name))


def rule_query(rule: Rule, column: Column | None) -> str:
    if rule.kind == "sql":
        text = _written(rule, column)
        return f"select count(*) from ({text})" if rule.lists_broken else text
    count = _count(rule, column)
    if rule.doc.get("unit") == "percent":
        # A missing count stays missing: no share is made of it.
        share = f"CASE WHEN count(*) = 0 THEN 0 ELSE 100.0 * ({count}) / count(*) END"
        return f"select {share} from {TABLE}"
    return f"select {count} from {TABLE}"


def _keys(table: Table, broken: str) -> str | None:
    """The key of each row for which that is true, where the rows of a table have one."""
    key = ", ".join(quote(column.name) for column in table.key)
    return f"select {key} from {TABLE} where {broken}" if key else None


def _twice(table: Table, columns: Iterable[str], where: str = "true") -> str | None:
    """The key of each row that shares its values of those columns with another."""
    listed, given = ", ".join(map(quote, columns)), _keys(table, where)
    return given and f"{given} qualify count(*) over (partition by {listed}) > 1"


def _shared(table: Table, name: str) -> str | None:
    """The key of each row that shares its value of one column, where it has any."""
    return _twice(table, [name], f"{quote(name)} is not null")


def _rows_of(rule: Rule, column: Column | None, table: Table) -> str | None:
    """The key of each row that breaks a rule, where covenant can tell."""
    args = rule.arguments
    if rule.kind == "sql" and rule.lists_broken:
        return _written(rule, column)
    if rule.metric == "duplicateValues":
        # Of several columns the count takes two rows without a value as alike.
        return _shared(table, column.name) if column else _twice(table, args["properties"])
    if column is None or rule.metric not in ("nullValues", "missingValues", "invalidValues"):
        return None
    if rule.metric == "invalidValues":
        return _keys(table, _is_invalid(args, column))
    return _keys(table, _is_missing(args, column))


def _other_tables(query: str, table: Table, tables: Tables) -> tuple[str, dict[str, str]]:
    """The query with each other table it reads as a placeholder, and what those stand for."""
    reads: dict[str, str] = {}
    for name, ref in table.project.config.references.items():
        if f"{{{name}}}" in query:
            reads[f"{{{name}}}"] = ref.model

    def named(match: re.Match[str]) -> str:
        # What stands in quotes is a value or a column, also where it says `from orders`.
        other = tables.get(match[2] or "")
        if other is None:
            return match[0]
        reads[f"{{{other.id}}}"] = other.model_name
        return f"{match[1]}{{{other.id}}}"

    return _READS.sub(named, query), reads


def own_checks(table: Table, tables: Tables) -> list[Check]:
    """The rules the contract writes itself; `custom` and `text` ones are not run here."""
    found = []
    for column, rule in table.rules():
        if not rule.runs_here:
            continue
        query, reads = rule_query(rule, column), dict[str, str]()
        rows = _rows_of(rule, column, table)
        _check_values(table, rule, column)
        if rule.kind == "sql":
            query, reads = _other_tables(query, table, tables)
            rows = rows and _other_tables(rows, table, tables)[0]
        found.append(
            Check(
                table=table.id,
                kind="rule",
                name=rule.name,
                column=column.name if column else None,
                query=query,
                operator=rule.operator,
                threshold=rule.threshold,
                severity=rule.severity,
                dimension=str(rule.doc.get("dimension") or "conformity"),
                description=str(rule.doc.get("description") or rule.name),
                judges_values=rule.metric == "invalidValues",
                of_each_row=not reads
                and (rule.lists_broken if rule.kind == "sql" else rule.metric != "rowCount"),
                measures=rule.kind == "sql" and not rule.lists_broken,
                reads=reads,
                rows=rows,
            )
        )
    return found


def _check_values(table: Table, rule: Rule, column: Column | None) -> None:
    """Refuse a list of values that DuckDB can't look for in the column."""
    if column and rule.metric == "invalidValues":
        _check_asked(table, rule.name, _is_invalid(rule.arguments, column), column)
    elif column and rule.metric in ("nullValues", "missingValues"):
        _check_asked(table, rule.name, _is_missing(rule.arguments, column), column)


# -------------------------------------------------------------- generated checks


def _none(
    table: Table,
    name: str,
    query: str,
    dimension: str,
    description: str,
    *,
    kind: Kind,
    column: str | None = None,
    severity: Severity = "error",
    listing: str | None = None,
    rows: str | None = None,
) -> Check:
    """A generated check that counts what breaks it, and passes at zero."""
    return Check(
        table=table.id,
        kind=kind,
        name=name,
        query=query,
        operator="mustBe",
        threshold=(0.0,),
        dimension=dimension,
        description=description,
        column=column,
        severity=severity,
        listing=listing,
        rows=rows,
    )


def _empty_columns(table: Table, lacking: Collection[str] = ()) -> Check | None:
    """A column a file sends wholly empty: its other rules pass on no values, and a mart that
    keeps rows by it silently loses the file."""
    optional = [
        f"count({quote(c.name)})"
        for c in table.columns
        # That no value is missing is no fault.
        if not (c.required or c.may_be_absent or c.explains or c.name in lacking)
    ]
    if not optional:
        return None
    files = f"select count(*) as n, [{', '.join(optional)}] as filled from {TABLE} group by _period"
    columns = (
        f"select n, unnest(filled) as filled, generate_subscripts(filled, 1) as col from ({files})"
    )
    usual = "sum(filled) over (partition by col) / sum(n) over (partition by col)"
    return _none(
        table,
        "columns_have_values",
        f"select count(*) from (select n, filled, {usual} as usual from ({columns})) "
        f"where filled = 0 and n >= {EMPTY_COLUMN_ROWS} "
        "and (usual = 0 or usual * n >= 10)",
        "completeness",
        "No file leaves a column wholly empty that other files fill often enough for ten values "
        "to be expected, and no column is empty in every file.",
        kind="columns_have_values",
    )


def _load_checks(table: Table) -> list[Check]:
    """What every table read from the lake is asked: rows arrived, all were kept and read."""
    source = literal(table.custom("catalogSource"))
    found = [
        _none(
            table,
            "has_rows",
            "select CASE WHEN count(*) > 0 THEN 0 ELSE (select files from "
            f"raw.pinned_files where source = {source}) END from {TABLE}",
            "completeness",
            "A source with files in the build's pin gives rows. Counts the pinned files that "
            "gave none.",
            kind="has_rows",
        )
    ]
    if table.custom("latestBy") is None:
        found.append(
            _none(
                table,
                "rows_raw_to_staging",
                f"select abs(count(*) - (select count(*) from {raw_relation(table)})) from {TABLE}",
                "consistency",
                "Staging has exactly as many rows as the publisher's files it types.",
                kind="rows_raw_to_staging",
            )
        )
    empty = _empty_columns(table)
    found += [empty] if empty else []
    said = (
        "Staging could read every value as its contract's type. Lists each one it could not: "
        "column, reason, value as sent and file."
    )
    listings = [problem_select(table, tolerated) for tolerated in (False, True)]
    return found + _read_checks(table, "values_are_read", said, listings)


def _read_checks(table: Table, name: Kind, said: str, listings: list[str | None]) -> list[Check]:
    """That every value was read: an error, and a warning where the contract tolerates it."""
    severities: tuple[Severity, ...] = ("error", "warning")
    return [
        _none(
            table,
            name if severity == "error" else f"{name}_tolerated",
            f"select count(*) from ({listing}) as unread",
            "conformity",
            said,
            severity=severity,
            listing=listing,
            kind=name,
        )
        for listing, severity in zip(listings, severities, strict=True)
        if listing is not None
    ]


def _check_asked(table: Table, name: str, broken: str, column: Column) -> None:
    """Refuse by its name what DuckDB could ask of no value, and would stop every build at."""
    if why := fault_of(broken, quote(column.name), column.kind):
        raise ContractError(
            f"{table.id}, {name}: DuckDB can't ask that of {column.name}, a {column.kind}: {why}"
        )


def _none_where(
    table: Table,
    kind: Kind,
    name: str,
    broken: str,
    said: str,
    column: Column,
    severity: Severity = "error",
) -> Check:
    """The check that no row holds what breaks a promise of a column."""
    _check_asked(table, name, broken, column)
    query = f"select count(*) FILTER (WHERE {broken}) from {TABLE}"
    return replace(
        _none(
            table, name, query, "conformity", said, kind=kind, column=column.name, severity=severity
        ),
        rows=_keys(table, broken),
        of_each_row=True,
    )


def _column_checks(table: Table, column: Column) -> list[Check]:
    """The checks a column's own declarations ask for."""
    found = []

    def ask(kind: Kind, name: str, broken: str, said: str, severity: Severity = "error") -> None:
        found.append(_none_where(table, kind, name, broken, said, column, severity))

    own = [r for r in column.rules if r.metric == "invalidValues"]
    # A rule without a list of its own reads the enum, and says how it is judged.
    if column.enum and all(r.arguments for r in own):
        other = _is_invalid({}, column)
        said, severity = f"Every {column.name} is {_LISTED}", table.project.config.enum_severity
        ask("enum", _is_listed(column), other, said, severity)
    for limit in column.limits:
        if limit.option in _asked_as_bounds(column):
            continue
        name = f"{re.sub('([A-Z])', r'_\1', limit.option).lower()}_{column.name}"
        ask("limit", name, limit.broken, f"Every {column.name} {limit.said}.")
    for name, broken, said, at in _asked_inside(table, column):
        ask("inside", name, broken, said, at)
    return found


def _is_listed(column: Column) -> str:
    return f"enum_{column.name}"


def _asked_once(table: Table, column: Column, tables: Tables, asked: list[Check]) -> list[Check]:
    """These checks, less the question of a view whether the contract lists a value that it takes as
    it is from a table that asks the same. To ask it again is to work the view out again."""
    own = next((c for c in asked if c.name == _is_listed(column)), None)
    if not _is_view(table) or own is None or _is_named(table, own):
        return asked
    other = _judges_list(table, column, tables)
    if other is None:
        return asked
    beside = f"Judged on {other.table}, which it is taken from as it is, row for row."
    return [
        replace(c, judged_by=other.test_name, description=f"{c.description} {beside}")
        if c.name == _is_listed(column)
        else c
        for c in asked
    ]


def _is_view(table: Table) -> bool:
    """Whether covenant.yaml makes it a view and generate.py leaves it one: a model in Python and an
    incremental one are stored."""
    stored = table.is_python or table.custom("incremental") is not None
    return table.materialized == "view" and not stored


def _is_named(table: Table, check: Check) -> bool:
    """Whether a setting of the build names a dbt test that this check may be asked by."""
    build = table.project.config.build
    return not {check.test_name, _bundle(check)}.isdisjoint((*build.servable_if, *build.may_skip))


# What may leave a row of the source out, or give one more than once.
_OTHER_ROWS = ("filter", "matching", "keep", "latest", "grain", "elements", "pairs", "history")


def _has_every_row(table: Table) -> bool:
    """Whether it holds each row of its source once, so that a count over either is a count over
    both. A join that a contract declares gives a row one match at most."""
    if any(table.custom(way) is not None for way in _OTHER_ROWS):
        return False
    joins = [table.custom("asofJoin"), *(table.custom("joins") or {}).values()]
    return not any(one and one.get("unmatched") == "drop" for one in joins)


def _judges_list(
    table: Table, column: Column, tables: Tables, passed: frozenset[str] = frozenset()
) -> Check | None:
    """The check of another table, which a build asks, that every value of the column is one of the
    same list; None where the two could differ in a value or a row, or where unsure."""
    if table.source is None or table.hand_written or table.is_python or table.is_raw:
        return None
    # Views that name each other as source, which dbt is the one to refuse.
    if table.id in passed:
        return None
    if not _has_every_row(table):
        return None
    if not column.is_handed_on or any(column.custom(way) is not None for way in AFTER):
        return None
    source = model_named(tables, table.source)
    near = column.source_field.lower()
    of = next((c for c in source.columns if c.name.lower() == near), None)
    if of is None or (of.kind, _values(of)) != (column.kind, _values(column)):
        return None
    if source.folder is None or source.is_earlier or source.reports_only:
        return None
    passed |= {table.id}
    if _is_view(source) and (further := _judges_list(source, of, tables, passed)):
        return further
    return next((c for c in _column_checks(source, of) if c.name == _is_listed(of)), None)


def _values(column: Column) -> set[str]:
    return {f"{type(one.value).__name__} {one.value}" for one in column.enum}


_LISTED = "one the contract lists; another is new, to review."


def _reason_checks(table: Table, column: Column) -> list[Check]:
    """That no row has a value and a reason for its missing (reasons.py). Where both are read from
    one cell nothing is asked: it holds one of them."""
    if column.explains is not None or table.is_earlier:
        return []
    return [_no_row_has_both(table, column, of) for of in column.reason_for]


def _no_row_has_both(table: Table, column: Column, of: str) -> Check:
    both = f"{quote(of)} IS NOT NULL AND {quote(column.name)} IS NOT NULL"
    query = f"select count(*) FILTER (WHERE {both}) from {TABLE}"
    said = f"No row has a {of} and, in {column.name}, a reason why it has none."
    name = f"either_{of}_or_{column.name}"
    asked = _none(table, name, query, "consistency", said, kind="either", column=column.name)
    # `measures`: a table that hides its values does not say how many rows have one and a reason.
    return replace(asked, rows=_keys(table, both), of_each_row=True, measures=True)


def _asked_inside(table: Table, column: Column) -> Iterator[tuple[str, str, str, Severity]]:
    """What each part of a column promises: a name, what breaks it, how it is said, and how it is
    judged."""
    may_break = column.custom("tolerateUnreadable")
    inside: Severity = "warning" if may_break else "error"
    listed: Severity = "warning" if may_break else table.project.config.enum_severity
    taken = set[str]()
    for part in column.parts:
        name = "__".join(re.findall(r"\w+", part.path))
        broken = part.broken(" OR ".join(f"({x.broken})" for x in part.limits))
        promised = " and ".join(limit.said for limit in part.limits)
        if part.path == column.name:  # the JSON itself
            yield f"type_{name}", broken, f"Every {part.path} {promised}.", inside
            continue
        while name in taken:  # the items of a list of lists have the same words in their path
            name += "__inside"
        if part.listed:
            yield (
                f"enum_{name}",
                part.broken(part.listed),
                f"Every {part.path} is {_LISTED}",
                listed,
            )
        if part.limits:
            yield f"inside_{name}", broken, f"Every {part.path} {promised}.", inside
        taken |= {name} if part.listed or part.limits else set()


def _asked_as_bounds(column: Column) -> tuple[str, ...]:
    """The limits of a number that one check, or one of dbt's tests, asks together."""
    return ("minimum", "maximum") if column.logical in ("integer", "number") else ()


def _key_check(table: Table, tables: Tables) -> Check:
    """One row per key. Where a part of it may be empty, no other part may."""
    key = ", ".join(quote(c.name) for c in table.key)
    broken, said = "count(*) > 1", f"One row per {key}."
    empty = [c.name for c in table.key if c.may_be_empty]
    if table.asks_whole_key:
        broken += "".join(f" or {quote(c.name)} is null" for c in table.key if not c.may_be_empty)
        only = f"Only {' and '.join(empty)} may be empty, which counts as a value."
        said += f" {only}" if empty else " No part of it is empty."
    if table.custom("latest") and may_tie(table, model_named(tables, table.source)):
        said += " More of one key are rows that tie in the order of latest, and differ."
    query = f"select count(*) from (select 1 from {TABLE} group by {key} having {broken})"
    severity = table.severity("primaryKey")
    rows = f"select {key} from {TABLE} group by {key} having {broken}"
    asked = _none(
        table,
        "unique_key",
        query,
        "conformity",
        said,
        kind="unique_key",
        severity=severity,
        rows=rows,
    )
    return replace(asked, of_each_row=True)


def _grain_check(table: Table) -> list[Check]:
    """That the rows are those its `grain` says. A key that is all of it, or a part, asks more."""
    grain = table.custom("grain")
    if grain is None or (table.key and {c.name for c in table.key} <= {*grain}):
        return []
    if not grain:
        # `keep` may take the one row out.
        off, most = "abs(count(*) - 1)", "One row holds the figures of the whole source."
        if table.custom("keep") is not None:
            off, most = "greatest(count(*) - 1, 0)", "At most one row, as keep may take it out."
        one = f"select {off} from {TABLE}"
        return [_none(table, "one_row", one, "conformity", most, kind="one_row")]
    by = ", ".join(map(quote, grain))
    query = f"select count(*) from (select 1 from {TABLE} group by {by} having count(*) > 1)"
    said = f"One row per {', '.join(grain)}, which its rows are rolled up to."
    asked = _none(table, "one_row_per_grain", query, "conformity", said, kind="one_row_per_grain")
    return [replace(asked, of_each_row=True)]


def _latency_checks(table: Table) -> list[Check]:
    """The age that slaProperties allows a column's newest value. Rows without one up to now are
    not fresh: that is told as the severity says. A table without a row says nothing."""
    return [
        Check(
            table=table.id,
            kind="latency",
            name=f"latency_{one.column.name}",
            column=one.column.name,
            query=one.query,
            operator="mustBeLessOrEqualTo",
            threshold=(one.limit,),
            severity=one.severity,
            dimension="timeliness",
            description=one.said,
            judges_values=True,
            warns_without=one.severity == "warning",
            of_each_row=True,
            measures=True,
        )
        for one in latency.of(table)
    ]


def _band_checks(table: Table) -> list[Check]:
    """The rules that hold a number against the steps before it in its own table. What it was in
    earlier builds only covenant can ask (bands.judged)."""
    return [
        replace(
            _none(
                table,
                one.rule.name,
                one.query,
                "accuracy",
                one.said,
                kind="band",
                severity=one.severity,
            ),
            dimension=str(one.rule.doc.get("dimension") or "accuracy"),
            asks=one.any_judged,
        )
        for one in bands.of(table)
        if one.band.over != bands.BUILDS
    ]


def late(
    warehouse: Path, tables: Tables, record: Iterable["QualityResult"] = ()
) -> list[tuple[Severity, str]]:
    """What is older by now than a contract allows, in tables that were built before, and how much
    each counts. `record` is what the build of that warehouse wrote of its rules: an age that it
    did not show stays so, whatever the contracts say now."""
    tables = where_built(tables, warehouse)
    asked = [(table, check) for table in built(tables) for check in _latency_checks(table)]
    values, hides = _measured(warehouse, tables, asked), hiding(tables)
    once = {(r.contract, r.rule) for r in record if r.value_hidden}
    return [
        (
            table.weighed(check.severity),
            f"{table.id}: {check.description} It is "
            + (
                "older."
                if (table.id, check.name) in once or hides(table.model_name)
                else f"{shown(value)} by now."
            ),
        )
        for table, check in asked
        if (value := values.get(check.test_name)) is not None and check.judged(value) != "pass"
    ]


def _promises(table: Table, tables: Tables) -> list[Check]:
    """The key, and each column's nulls, bounds and references: what dbt's generic tests ask."""
    found = []
    if table.key:
        found.append(_key_check(table, tables))
    for column in table.columns:
        name, col = column.name, quote(column.name)
        if column.required:
            said, severity = f"Every row has a {name}.", column.severity("required")
            broken = f"{col} is null"
            not_null = f"not_null_{name}"
            found.append(_none_where(table, "not_null", not_null, broken, said, column, severity))
        if column.unique and list(table.key) != [column]:
            query = f"select count({col}) - count(distinct {col}) from {TABLE}"
            said, severity = f"No two rows share a {name}.", column.severity("unique")
            shared = _none(
                table,
                f"unique_{name}",
                query,
                "conformity",
                said,
                kind="unique",
                column=name,
                severity=severity,
            )
            found.append(replace(shared, rows=_shared(table, name), of_each_row=True))
        if bounds := [x for x in column.limits if x.option in _asked_as_bounds(column)]:
            broken = " or ".join(x.broken for x in bounds)
            said = " and ".join(limit.said for limit in bounds).replace("and is", "and")
            said = f"Every {name} {said}."
            found.append(_none_where(table, "between", f"between_{name}", broken, said, column))
        asked = [
            _reference(table, ((name, to),), tables, column.severity("relationships"))
            for to in column.parents
        ]
        parents = [to.partition(".")[0] for to in column.parents]
        for (parent, _, to), held in zip(
            (to.partition(".") for to in column.parents), asked, strict=True
        ):
            twice = parents.count(parent) > 1  # it names two columns of one parent
            found += [replace(one, name=f"{one.name}_as_{to}") if twice else one for one in held]
    return found


def _reference(
    table: Table, pairs: tuple[tuple[str, str], ...], tables: Tables, severity: Severity
) -> list[Check]:
    """That each row's foreign key is a row of its parent, unless a part of it is missing."""
    parent = pairs[0][1].partition(".")[0]
    if parent not in tables:
        raise ContractError(f"{table.id} names an unknown contract {parent}")
    if tables[parent].folder is None:
        return []
    named = [(own, to.partition(".")[2]) for own, to in pairs]
    for own, column in named:
        same_kind(table, own, tables[parent], column)
    given = " and ".join(f"child.{quote(own)} is not null" for own, _ in named)
    same = " and ".join(f"parent.{quote(to)} = child.{quote(own)}" for own, to in named)
    orphans = (
        f"from {TABLE} as child where {given} "
        f"and not exists (select 1 from {{{parent}}} as parent where {same})"
    )
    key = ", ".join(f"child.{quote(column.name)}" for column in table.key)
    own, to = (", ".join(side) for side in zip(*named, strict=True))
    check = _none(
        table,
        f"{'_'.join(name for name, _ in named)}_in_{parent}",
        f"select count(*) {orphans}",
        "consistency",
        f"Every {own} is a {to} of {parent}.",
        kind="reference",
        column=own if len(named) == 1 else None,
        severity=severity,
        rows=f"select {key} {orphans}" if key else None,
    )
    reads = {f"{{{parent}}}": tables[parent].model_name}
    return [replace(check, reads=reads, of_each_row=True)]


def _latest_check(table: Table) -> list[Check]:
    """That the order of `latestBy` decides, among rows of a file, which have no key to say so.
    `latest` is refused where its order could tie (words.ordered). The rows of a file that carries
    types are read by the project's own macro, which no check can name, so those are not asked."""
    if not table.custom("latestBy") or not table.reads_text:
        return []
    order = f"{quote(table.custom('latestBy'))} desc"
    every = ", ".join(hashed(c.name, c.kind) for c in table.columns)
    by = ", ".join(quote(c.name) for c in table.key)
    listed = ", ".join(f"{typed(c)} as {quote(c.name)}" for c in table.columns)
    first = (
        f"select {by}, hash({every}) as held from (select {listed} from {raw_relation(table)}) "
        f"as src qualify rank() over (partition by {by} order by {order}) = 1"
    )
    return [
        _none(
            table,
            "latest_is_one_row",
            f"select count(*) from (select 1 from ({first}) group by {by} "
            "having count(distinct held) > 1)",
            "consistency",
            f"No two rows of one {', '.join(c.name for c in table.key)} are equally late by "
            f"{order} and differ. Order by one more column where they are.",
            kind="latest",
        )
    ]


def _shape_check(table: Table) -> Check:
    """What dbt's enforced contract asks of a model in SQL, and refuses to ask of one in Python."""
    listed = ", ".join(f"({literal(c.name)}, {literal(c.kind)})" for c in table.columns)
    query = (
        f"select count(*) from (values {listed}) as asked(name, kind) "
        f"full join (select column_name, column_type from (describe {TABLE})) as held "
        "on held.column_name = asked.name where held.column_type is distinct from asked.kind"
    )
    said = "It has the contract's columns and no other, each with its type."
    return _none(table, SHAPE, query, "conformity", said, kind="shape")


def _history_check(table: Table, tables: Tables) -> list[Check]:
    history = history_of(table, tables)
    if history is None:
        return []
    source, one = history.source, incremental_of(table, tables)
    query, reads = (ended_at_once(one, history), {}) if one else history.lost()
    whose = ", ".join(history.per) or ("period" if source.reads_text else "")
    ended = _none(
        table,
        "rows_ended_at_once",
        query,
        "consistency",
        f"No load of {source.id} lacks more than {history.may_end} of the rows that the one before "
        f"it held{f', each {whose} by itself' if whose else ''}. A load that holds a part of the "
        "table would end the rest of its rows. Set it aside, or raise history.mayEnd with a "
        "reason.",
        kind="rows_ended_at_once",
    )
    found = [replace(ended, reads=reads)]
    if source.reads_text:
        said = (
            f"Every load of {source.id} could be read as its contract's types. Lists each value "
            "that could not: column, reason, value as sent, file and load. Set that load aside "
            "with covenant ingest --reject, or mend how the contract reads it."
        )
        listings = [
            problem_select(source, tolerated, history.read, history.raw_loads)
            for tolerated in (False, True)
        ]
        found += _read_checks(table, "loads_are_read", said, listings)
    return found


def _text_checks(table: Table, tables: Tables) -> list[Check]:
    """A text that `read: json` or `yaml` cannot read gives no row, so each one is counted."""
    given = table.custom("elements")
    if not isinstance(given, dict) or given.get("read") not in ("json", "yaml"):
        return []
    reason = given.get(words.TOLERATE)
    if reason is not None and (not isinstance(reason, str) or len(reason.strip()) < 10):
        raise ContractError(f"{table.id}: {words.TOLERATE} is the reason, in words")
    source = model_named(tables, str(table.source))
    of = source.column(str(given["of"]))
    held = f"src.{quote(of.name)}"
    kept = words.texts_kept(table, source)
    taken = f" and ({kept}\n)" if kept else ""
    check = _none(
        table,
        "texts_are_read",
        f"select count(*) from {{texts}} as src where {held} is not null and "
        f"({words.document(held, str(given['read']))}) is null{taken}",
        "conformity",
        f"Every text of {of.name} is {str(given['read']).upper()} that can be read. Counts those "
        "that are not, which give no row.",
        kind="texts_are_read",
        severity="warning" if reason else "error",
    )
    return [replace(check, reads={"{texts}": str(table.source)})]


def checks(table: Table, tables: Tables, promises: bool | None = None) -> list[Check]:
    """The generated checks and the contract's own rules, names unique. The promises of the
    columns are among them unless dbt's own tests ask for them (tests_per: rule). One that only
    warns is always among them: the gate knows a warning by its name."""
    found = _load_checks(table) if table.reads_text else []
    found += [_shape_check(table)] if table.is_python else []
    found += _latest_check(table)
    found += _history_check(table, tables)
    found += _grain_check(table)
    found += _text_checks(table, tables)
    found += _latency_checks(table)
    found += _band_checks(table)
    every = not table.one_test_per_rule if promises is None else promises
    found += [c for c in _promises(table, tables) if every or c.severity == "warning"]
    found += own_checks(table, tables)
    for column in table.columns:
        found += _asked_once(table, column, tables, _column_checks(table, column)) + _reason_checks(
            table, column
        )
    for pairs in table.foreign_keys:
        found += _reference(table, pairs, tables, table.severity("relationships"))
    filled = {TABLE, *(one for check in found for one in check.reads)}
    for check in found:
        _refuse_filled(table, check, filled)
    names = [check.name for check in found]
    if twice := sorted({name for name in names if names.count(name) > 1}):
        raise ContractError(
            f"{table.id}: covenant writes the check {', '.join(twice)} itself, and a rule here has "
            "that name. Take the rule out if it asks the same, or give it another name"
        )
    return found


def of_each_load(table: Table, tables: Tables, lacking: Collection[str] = ()) -> list[Check]:
    """The rules that hold a build and that a load that a history takes in is asked
    (build/past_loads.py): all that the newest file of a source is asked, but its age. A band over
    builds looks at builds and is no check. Of a column that the load's file does not have,
    `lacking`, only that it is required is asked."""
    found = []
    for check in checks(table, tables, promises=True):
        if check.severity != "error" or check.kind == "latency":
            continue
        if check.kind == "columns_have_values" and lacking:
            if others := _empty_columns(table, lacking):
                found.append(others)
        elif check.column not in lacking or check.kind == "not_null":
            found.append(check)
    return found


def told_of_a_load(check: Check, value: float | Decimal | None, hidden: bool) -> str:
    """What one load breaks, without the number where that may be a value of a row."""
    if value is None or (hidden and check.measures):
        return check.description
    return _broken(check, value)


def _refuse_filled(table: Table, check: Check, filled: Iterable[str]) -> None:
    """dbt fills in a placeholder wherever it stands, so in quotes it would change a value. One test
    may ask all checks of a table, and fill in what any of them reads."""
    for quoted in APART.findall(f"{check.query}\n{check.rows or ''}"):
        if held := next((one for one in sorted(filled) if one in quoted), None):
            raise ContractError(
                f"{table.id}, {check.name}: {quoted} holds {held}, which stands for a table, also "
                "in quotes and comments. Write that value in two parts: '{' || '...'"
            )


def names_twice(tables: Tables) -> None:
    """Refuse two checks of two tables with one name: rule b__c of x, and rule c of x__b. dbt and
    the build's record know a check by it, so one would be told as the other."""
    near = [t for t in tables.values() if any(f"{t.id}__" in f"{o}__" for o in tables if o != t.id)]
    near += [t for t in tables.values() if any(f"{t.id}__".startswith(f"{o.id}__") for o in near)]
    named: dict[str, tuple[str, str]] = {}
    for table in {t.id: t for t in near}.values():
        for check in checks(table, tables, promises=True):
            other = named.setdefault(check.test_name, (table.id, check.name))
            if other != (table.id, check.name):
                raise ContractError(
                    f"rule {check.name} of {table.id} and rule {other[1]} of {other[0]} are both "
                    f"the test {check.test_name}. Give one of them another name"
                )


def _unseen(table: Table, tables: Tables) -> Callable[[Check], bool]:
    """Whether a check reads a model that is never stored (ephemeral.py). Nothing of it is in the
    finished warehouse, so what dbt says of its test is all there is."""
    never = {t.model_name for t in tables.values() if t.is_ephemeral}
    return lambda check: table.is_ephemeral or not never.isdisjoint(check.reads.values())


def dbt_tests(table: Table, tables: Tables) -> dict[str, list[Check]]:
    """The dbt tests that run a table's checks, by name: one each, or one for those that fail a
    build and one for those that only warn. With the latter, a check that the warehouse can't be
    asked again has a test of its own too. What another table's test asks has none."""
    found = [check for check in checks(table, tables) if check.judged_by is None]
    if table.one_test_per_rule:
        return {check.test_name: [check] for check in found}
    bundles: dict[str, list[Check]] = {}
    unseen = _unseen(table, tables)
    for check in found:
        if unseen(check):
            bundles[check.test_name] = [check]
            continue
        bundles.setdefault(_bundle(check), []).append(check)
    return bundles


def _bundle(check: Check) -> str:
    """The one test of a table that asks this check, where the table has one for each severity."""
    return f"odcs__{check.table}" + ("" if check.severity == "error" else "__warnings")


def expected_tests(tables: Tables) -> dict[str, str]:
    """Every dbt test a build must have run for its contracts, and its severity. A table that only
    reports asks for none."""
    return {
        name: "error" if bundle[0].severity == "error" else "warn"
        for table in built(tables)
        if not table.reports_only
        for name, bundle in dbt_tests(table, tables).items()
    }


# ------------------------------------------------------------- after a dbt build


def _every_digit(value: Any) -> Any:
    """A number that a record keeps as text, which a float would round when it is read again."""
    return Decimal(value) if isinstance(value, str) else value


class QualityResult(BaseModel):
    """One rule's outcome in one build, as dbt decided it, with its measured value."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    contract: str
    rule: str
    column: str | None
    dimension: str
    severity: Severity
    condition: str
    status: Status
    # A whole number stays one. A decimal that no float says is written as text, with its digits.
    value: Annotated[int | float | Decimal | None, BeforeValidator(_every_digit)]
    # Of a table that says reportOnly: it was written down, and decided nothing.
    reported: bool = False
    # It has a value that is not written down, since it can be a row's own (hides_values).
    value_hidden: bool = False

    @property
    def shown(self) -> str:
        return "a number that is not shown" if self.value_hidden else str(self.value)

    @property
    def broken(self) -> bool:
        """Whether it did not hold, or could not be asked. One that judged nothing is neither."""
        return self.status not in ("pass", "no_data")


def _status(result: dict[str, Any]) -> Status:
    # The odcs_check macro raises this text when a value rule had nothing to judge.
    if result["status"] == "error" and "Not evaluated:" in str(result.get("message")):
        return "not_evaluated"
    # A status this library does not know is a rule that did not run.
    return STATUS.get(str(result["status"]), "error")


def read_run_results(path: Path) -> dict[str, Status]:
    """dbt's status for each test and model node, by node name."""
    if not path.exists():
        return {}
    results = json.loads(path.read_text())["results"]
    return {node_name(r["unique_id"]): _status(r) for r in results}


def built(tables: Tables) -> list[Table]:
    """The tables dbt builds: the others are contract only."""
    return [t for t in tables.values() if t.folder is not None]


def unmeasurable(
    warehouse: Path, tables: Tables, statuses: Mapping[str, Status], values: Measured
) -> list[tuple[Table, str]]:
    """Each table of which dbt's tests passed and the warehouse can't be asked: why, in words that
    hold no value of a row. No rule of it was measured, or not every one."""
    dbt = places(warehouse)
    if not dbt or not warehouse.exists():
        return []
    import duckdb

    tables = where_built(tables, warehouse)
    found, known = [], relations(tables)
    with duckdb.connect(str(warehouse), read_only=True) as connection:
        connection.execute(IN_UTC)
        for table in built(tables):
            passed = _passed(table, tables, statuses)
            if not passed:
                continue
            if table.model_name not in dbt:
                found.append((table, "dbt names no relation for it"))
                continue
            try:
                connection.execute(f"select * from {relation(table)} limit 0")
            except duckdb.Error:
                found.append((table, f"{relation(table)} {_why_unread(connection, table)}"))
                continue
            unread = [c for c in passed if values.get(c.test_name) is None]
            found += [(table, why) for why in _unasked(connection, table, unread, known)]
    return found


def _passed(table: Table, tables: Tables, statuses: Mapping[str, Status]) -> list[Check]:
    """The checks of a table that dbt asked and found to hold, but those the warehouse never is
    asked, as they read a model that is never stored."""
    if table.is_ephemeral:
        return []
    unseen = _unseen(table, tables)
    return [
        check
        for name, bundle in dbt_tests(table, tables).items()
        if statuses.get(name) in SERVED
        for check in bundle
        if not unseen(check)
    ]


def _unasked(
    connection: "duckdb.DuckDBPyConnection",
    table: Table,
    checks: Iterable[Check],
    known: Mapping[str, str],
) -> Iterator[str]:
    """Why each of these checks, which gave no number, can't be asked, of those that can't."""
    import duckdb

    for check in checks:
        try:
            answered(connection, check.sql({**known, TABLE: relation(table)}))
        except duckdb.Error as exc:
            why = f"its rule {check.name} can't be asked of {relation(table)}"
            yield f"{why} ({type(exc).__name__})"


def _why_unread(connection: "duckdb.DuckDBPyConnection", table: Table) -> str:
    if table.built_at and table.built_at[0]:
        return "is in another database, which can't be read"
    held = connection.execute(
        "select 1 from information_schema.tables where table_catalog = current_database() "
        "and lower(table_schema) = lower($1) and lower(table_name) = lower($2)",
        [table.schema, table.relation_name],
    ).fetchall()
    return "can't be read" if held else "isn't there after the build"


def measure(warehouse: Path, tables: Tables, statuses: Mapping[str, Status]) -> Measured:
    """Each check's value on a built warehouse, None where its model is missing. What dbt's
    `statuses` tell of a check that only warns is not asked again."""
    told, asked = {}, []
    for table in built(tables):
        for name, bundle in dbt_tests(table, tables).items():
            for check in bundle:
                if (value := check.told(statuses.get(name))) is not None:
                    told[check.test_name] = value
                elif not _unseen(table, tables)(check):
                    asked.append((table, check))
    return told | _measured(warehouse, tables, asked)


def _measured(warehouse: Path, tables: Tables, asked: Iterable[tuple[Table, Check]]) -> Measured:
    import duckdb

    values: Measured = {}
    if not warehouse.exists():
        return values
    known = relations(tables)
    with duckdb.connect(str(warehouse), read_only=True) as connection:
        connection.execute(IN_UTC)
        register(connection)  # a check of `read: yaml` calls it
        for table, check in asked:
            try:
                sql = check.sql({**known, TABLE: relation(table)})
                values[check.test_name] = answered(connection, sql)
            except duckdb.Error:
                values[check.test_name] = None
    return values


def answered(connection: "duckdb.DuckDBPyConnection", sql: str) -> float | Decimal | None:
    """The one number that a check's query gives, as the kind of number that DuckDB compares."""
    asked = connection.execute(sql)
    kind, row = str(asked.description[0][1]), asked.fetchone()
    if row is None or row[0] is None:
        return None
    return Single(row[0]) if kind == "FLOAT" else exact(row[0])


def without_rows(warehouse: Path, tables: Tables) -> set[str]:
    """The built tables that hold no row. One that is missing or can't be read is none of them."""
    import duckdb

    found: set[str] = set()
    if not warehouse.exists():
        return found
    with duckdb.connect(str(warehouse), read_only=True) as connection:
        connection.execute(IN_UTC)
        for table in built(tables):
            try:
                if not connection.execute(f"select 1 from {relation(table)} limit 1").fetchall():
                    found.add(table.id)
            except duckdb.Error:
                continue
    return found


def without_a_past(warehouse: Path, tables: Tables) -> set[str]:
    """The tests of the bands in which no step has enough steps before it to be judged."""
    found: set[str] = set()
    banded = [(table, check) for table in built(tables) for check in _band_checks(table)]
    if not banded or not warehouse.exists():
        return found
    import duckdb

    with duckdb.connect(str(warehouse), read_only=True) as connection:
        connection.execute(IN_UTC)
        for table, check in banded:
            asked = str(check.asks).replace(TABLE, relation(table))
            with suppress(duckdb.Error):
                if not connection.execute(f"{asked} limit 1").fetchall():
                    found.add(check.test_name)
    return found


def _outcome(alone: bool, check: Check, said: Status, value: float | Decimal | None) -> Status:
    """One check's outcome: what dbt said of its test, or what its value says where that test held
    all the table's checks. An error rule the warehouse breaks has failed, whatever dbt said."""
    measured = check.judged(value) if value is not None else "pass"
    if check.severity == "error" and measured in HELD and said in SERVED:
        return measured
    return said if alone or said in TOLD_AS_ONE else check.judged(value)


def _recorded(check: Check, value: float | Decimal | None, private: bool) -> dict[str, Any]:
    """The value as a record may hold it, `private` where it may be a value of a row that is not
    shown."""
    hidden = private and check.measures and value is not None
    shown = None if hidden or value is None else recorded(value)
    return {"value": shown, "value_hidden": hidden}


def _from_below(tables: Tables, known: Sequence[QualityResult]) -> Iterator[QualityResult]:
    """Of each check that the table below asks, how it ended there."""
    ended = {(r.contract, r.rule): r for r in known}
    every = [(table, check) for table in built(tables) for check in checks(table, tables)]
    by_test = {c.test_name: ended.get((t.id, c.name)) for t, c in every if c.judged_by is None}
    for table, check in every:
        if check.judged_by is not None and (there := by_test.get(check.judged_by)) is not None:
            own: dict[str, Any] = {"contract": table.id, "rule": check.name}
            own["column"] = check.column
            own["condition"] = f"{there.condition}, asked of {there.contract}"
            own["reported"] = table.reports_only
            yield there.model_copy(update=own)


def _judged_nothing(table: Table, check: Check, empty: Collection[str]) -> bool:
    return (table.id in empty and check.of_each_row) or check.test_name in empty


def results(
    tables: Tables,
    statuses: Mapping[str, Status],
    values: Measured,
    without: Collection[str] = (),
    empty: Collection[str] = (),
) -> list[QualityResult]:
    """Every rule's outcome. `without` names the sources the build had no file of, and `empty` the
    tables that hold no row and the tests of the bands without a past."""
    out, hides = [], hiding(tables)
    for table in built(tables):
        # Files that the repository stages itself go by their table's name.
        given = table.custom("catalogSource") if table.reads_text else table.is_raw and table.id
        unread = given in without
        for name, bundle in dbt_tests(table, tables).items():
            said = statuses.get(name, "not_run")
            for check in bundle:
                value = values.get(check.test_name)
                status = _outcome(name == check.test_name, check, said, value)
                idle = unread and status in SERVED
                idle |= status == "pass" and _judged_nothing(table, check, empty)
                out.append(
                    QualityResult(
                        contract=table.id,
                        rule=check.name,
                        column=check.column,
                        dimension=check.dimension,
                        severity=check.severity,
                        condition=check.condition,
                        status="no_data" if idle else status,
                        reported=table.reports_only,
                        **_recorded(check, value, hides(table.model_name, *check.reads.values())),
                    )
                )
    return [*out, *_from_below(tables, out)]


def _is_private(table: Table) -> bool:
    """Whether the catalog says the publisher's text is not for everyone's eyes."""
    from covenant.lake.sources import load_catalog

    source = load_catalog(table.project).get(str(table.custom("catalogSource")))
    return source is not None and source.access == "private"


def hides_values(tables: Tables, *models: str) -> bool:
    """Whether no value of a row of these models may be printed or written into a record. Without a
    name it is asked of the whole project: so for what cannot be said of one table, such as what
    dbt says."""
    return hiding(tables)(*models)


def hiding(tables: Tables) -> Callable[..., bool]:
    """`hides_values` for who asks of many models. The project being `private`, a table that is
    never copied and a model that is never stored hide every table: what a model says of its rows
    it may say of those of the tables that it reads. A private source hides the tables that it
    reaches (reach.py)."""
    from covenant import reach  # which reads this module

    project = next(iter(tables.values())).project
    if project.config.build.private or any(
        t.custom("keepNoCopy") is not None or t.is_ephemeral for t in tables.values()
    ):
        return lambda *models: True
    return reach.hiding(tables)


def unreadable(
    warehouse: Path, table: Table, listing: str | None = None, hidden: bool = False
) -> list[str]:
    """Per column, how many values staging could not read, why, and a few of them; or those of
    another `listing` of the same source. A private source's values are only counted, and so are
    those that are `hidden`: what this says is printed, and kept in a CI log."""
    import duckdb

    private = hidden or _is_private(table)
    listing = listing or problem_select(table, tolerated=False)
    with duckdb.connect(str(warehouse), read_only=True) as connection:
        connection.execute(IN_UTC)
        rows = connection.execute(
            "select column_name, reason, count(*), "
            "(list(DISTINCT coalesce(value_as_sent, '') order by "
            f"coalesce(value_as_sent, '')))[1:{EXAMPLES}], min(_period) "
            f"from ({listing}) group by all order by all"
        ).fetchall()
    return [
        f"{column}: {count:,} value(s)"
        # The publisher's text is data: quoted, escaped and cut short.
        + ("" if private else f", such as {', '.join(repr(v[:40]) for v in examples)}")
        + f", first in {period} ({reason})"
        for column, reason, count, examples, period in rows
    ]


def _shape(warehouse: Path, table: Table) -> str:
    """How a table's columns differ from its contract's."""
    import duckdb

    with duckdb.connect(str(warehouse), read_only=True) as connection:
        connection.execute(IN_UTC)
        held = connection.execute(f"describe {relation(table)}").fetchall()
    asked = {c.name: c.kind for c in table.columns}
    return "; ".join(differences(asked, {row[0]: row[1] for row in held}, "the model"))


def broken_promises(tables: Tables, warehouse: Path) -> list[tuple[Table, Check, float | Decimal]]:
    """The columns' promises a refused build breaks. dbt's own generic tests ask them, and name
    them in dbt's words; these are the contract's."""
    asked = []
    for table in (t for t in built(tables) if not (t.reports_only or t.is_ephemeral)):
        told = {check.name for check in checks(table, tables)}
        every = checks(table, tables, promises=True)
        asked += [(table, check) for check in every if check.name not in told]
    values = _measured(warehouse, tables, asked)
    return [(table, c, value) for table, c in asked if (value := values.get(c.test_name))]


def broken_checks(quality: list[QualityResult], tables: Tables) -> list[tuple[Table, Check]]:
    """The checks that did not hold, those that only warn too."""
    asked = {
        (table.id, c.name): (table, c) for table in built(tables) for c in checks(table, tables)
    }
    broken = [r for r in quality if r.status in ("fail", "warn") and not r.reported]
    found = [asked[r.contract, r.rule] for r in broken]
    # Its rows are listed once, for the table that asks it.
    return [(table, check) for table, check in found if check.judged_by is None]


def _broken(check: Check, value: float | Decimal) -> str:
    """What was promised, in the contract's words, and what was found instead."""
    said = shown(value)
    if check.operator == "mustBe" and check.threshold == (0,):
        return f"{check.description} {said} {'breaks' if value == 1 else 'break'} this."
    return f"{check.description} Measured {said}; needs {check.condition}."


def _why(
    r: QualityResult, check: Check, tables: Tables, warehouse: Path, hides: Callable[..., bool]
) -> str:
    """Why one rule held a build."""
    if r.status == "error":
        return "could not run or returned no number, so nothing was judged"
    if r.status == "not_evaluated":
        up_to_now = " up to now" if check.name.startswith("latency_") else ""
        return f"no row has a value in {r.column}{up_to_now}, so nothing was judged"
    if r.rule == SHAPE:
        return _shape(warehouse, tables[r.contract])
    if check.listing is not None:
        sent = tables[r.contract]
        sent = sent if sent.is_raw else model_named(tables, sent.source)
        hidden = hides(tables[r.contract].model_name, sent.model_name)
        return "; ".join(unreadable(warehouse, sent, check.listing, hidden))
    if r.value_hidden:
        return f"{check.description} Measured {r.shown}; needs {check.condition}."
    return check.description if r.value is None else _broken(check, r.value)


def failures(
    quality: list[QualityResult],
    tables: Tables,
    warehouse: Path,
    promises: Iterable[tuple[Table, Check, float | Decimal]],
) -> list[str]:
    """The rules that held a build, one line each. release.judge names every node. No line repeats
    a value where those are not to be shown (hides_values)."""
    hides = hiding(tables)
    lines = [f"{table.id}.{c.name}: {_broken(c, value)}" for table, c, value in promises]
    asked = {(table.id, c.name): c for table in built(tables) for c in checks(table, tables)}
    for r in quality:
        if r.reported or r.status not in HELD:
            continue
        why = _why(r, asked[r.contract, r.rule], tables, warehouse, hides)
        lines.append(f"{r.contract}.{r.rule}: {why}")
    return lines
