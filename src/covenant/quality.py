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
gets has_rows, rows_raw_to_staging, columns_have_values and values_are_read (staging.py). A
column with an `enum` (or an array whose items have one) gets a check that it holds only the
listed values, and one with a `pattern` a check that its values match it.

{object} in a query is the model; {property} its column; {<name>} a reference of covenant.yaml;
and another table of the project may be read by its bare name after FROM or JOIN.

From QuantFlux's quality.py (after health-data-registry's); the pattern and array checks and
rules over other tables are wine-registry's.
"""

import json
import operator
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict

from covenant.contracts import OPERATORS, Column, ContractError, Rule, Severity, Table, Tables
from covenant.sqltext import literal, quote
from covenant.staging import problem_select, raw_relation

TABLE = "{object}"
Status = Literal["pass", "warn", "fail", "error", "not_evaluated", "skipped", "not_run"]
STATUS: dict[str, Status] = {status: status for status in get_args(Status)}
HELD = ("fail", "error", "not_evaluated")
# Outcomes of one dbt test that hold for every check in it.
TOLD_AS_ONE = ("pass", "skipped", "not_run")
COMPARE: dict[str, Callable[[float, float], bool]] = {
    "mustBe": operator.eq,
    "mustNotBe": operator.ne,
    "mustBeGreaterThan": operator.gt,
    "mustBeGreaterOrEqualTo": operator.ge,
    "mustBeLessThan": operator.lt,
    "mustBeLessOrEqualTo": operator.le,
}
EXAMPLES = 3
# A file this small says nothing by a column it leaves empty.
EMPTY_COLUMN_ROWS = 20


@dataclass(frozen=True)
class Check:
    table: str
    name: str
    column: str | None
    query: str
    operator: str
    threshold: tuple[float, ...]
    severity: Severity
    dimension: str
    description: str
    # A value rule: a missing number means its column holds nothing to judge.
    judges_values: bool = False
    # The rows that break the check, for a dbt test that lists them.
    listing: str | None = None
    # Placeholder in the query -> the dbt model it stands for, beside {object}.
    reads: Mapping[str, str] = field(default_factory=dict)

    @property
    def condition(self) -> str:
        if len(self.threshold) == 2:
            low, high = self.threshold
            inside = f"value > {low!r} AND value < {high!r}"
            return inside if self.operator == "mustBeBetween" else f"NOT ({inside})"
        return f"value {OPERATORS[self.operator]} {self.threshold[0]!r}"

    @property
    def test_name(self) -> str:
        if self.name.startswith("values_are_read"):
            return f"{self.table}_{self.name}"
        return f"odcs__{self.table}__{self.name}"

    def judged(self, value: float | None) -> Status:
        """The outcome of one measured value, as the odcs_check macro decides it."""
        if value is None:
            return "not_evaluated" if self.judges_values else "error"
        if len(self.threshold) == 2:
            low, high = self.threshold
            holds = (low < value < high) == (self.operator == "mustBeBetween")
        else:
            holds = COMPARE[self.operator](value, self.threshold[0])
        return "pass" if holds else "fail" if self.severity == "error" else "warn"

    def broken_sql(self) -> str:
        """The check's name and value where it is broken, as the odcs_check macro asks one."""
        missing = "Not evaluated: no row has a value" if self.judges_values else "no number"
        return (
            f"select {literal(self.name)} as rule, cast(value as double) as value\n"
            f"from ({self.query}) as measured(value)\n"
            f"where case when value is null then error({literal(f'{missing} ({self.name})')}) "
            f"else not ({self.condition}) end"
        )

    def sql(self, relations: Mapping[str, str]) -> str:
        """The measured value as one row; `relations` gives each model's relation."""
        query = self.query.replace(TABLE, relations[TABLE])
        for placeholder, model in self.reads.items():
            query = query.replace(placeholder, relations[model])
        return f"select ({query}) as value"


def relation(table: Table) -> str:
    return f"{table.schema}.{quote(table.model_name)}"


def relations(tables: Tables) -> dict[str, str]:
    """Every dbt model a check may read, and its relation in the warehouse."""
    found = {t.model_name: relation(t) for t in tables.values()}
    for table in list(tables.values())[:1]:
        for ref in table.project.config.references.values():
            found[ref.model] = f"{ref.schema_}.{quote(ref.model)}"
    return found


# ------------------------------------------------------------- a rule as a query


def _invalid(args: dict[str, Any], col: str, values: tuple[Any, ...]) -> str:
    if "pattern" in args:
        bad = f"NOT regexp_full_match(CAST({col} AS VARCHAR), {literal(args['pattern'])})"
    else:
        valid = ", ".join(map(literal, args.get("validValues") or values))
        bad = f"{col} NOT IN ({valid})"
    count = f"count(*) FILTER (WHERE {col} IS NOT NULL AND {bad})"
    if not args:  # the enum's own list: an empty column is not its question
        return count
    return f"CASE WHEN count(*) = 0 OR count({col}) > 0 THEN {count} END"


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
    if rule.metric == "nullValues":
        return f"count(*) FILTER (WHERE {col} IS NULL)"
    if rule.metric == "missingValues":
        values = [v for v in args["missingValues"] if v is not None]
        listed = f" OR {col} IN ({', '.join(map(literal, values))})" if values else ""
        return f"count(*) FILTER (WHERE {col} IS NULL{listed})"
    return _invalid(args, str(col), tuple(e.value for e in column.enum) if column else ())


def rule_query(rule: Rule, column: Column | None) -> str:
    if rule.kind == "sql":
        text = str(rule.doc["query"]).strip().rstrip(";")
        if "{property}" in text:
            if column is None:
                raise ContractError(f"{rule.name}: {{property}} in a table rule")
            text = text.replace("{property}", quote(column.name))
        return text
    count = _count(rule, column)
    if rule.doc.get("unit") == "percent":
        # A missing count stays missing: no share is made of it.
        share = f"CASE WHEN count(*) = 0 THEN 0 ELSE 100.0 * ({count}) / count(*) END"
        return f"select {share} from {TABLE}"
    return f"select {count} from {TABLE}"


def _other_tables(query: str, table: Table, tables: Tables) -> tuple[str, dict[str, str]]:
    """The query with each other table it reads as a placeholder, and what those stand for."""
    reads: dict[str, str] = {}
    for name, ref in table.project.config.references.items():
        if f"{{{name}}}" in query:
            reads[f"{{{name}}}"] = ref.model

    def named(match: re.Match[str]) -> str:
        other = tables.get(match[2])
        if other is None:
            return match[0]
        reads[f"{{{other.id}}}"] = other.model_name
        return f"{match[1]}{{{other.id}}}"

    return re.sub(r"(\b(?:from|join)\s+)([a-z_][a-z0-9_]*)\b", named, query, flags=re.I), reads


def own_checks(table: Table, tables: Tables) -> list[Check]:
    """The rules the contract writes itself; `custom` and `text` ones are not run here."""
    found = []
    for column, rule in table.rules():
        if not rule.runs_here:
            continue
        query, reads = rule_query(rule, column), dict[str, str]()
        if rule.kind == "sql":
            query, reads = _other_tables(query, table, tables)
        found.append(
            Check(
                table=table.id,
                name=rule.name,
                column=column.name if column else None,
                query=query,
                operator=rule.operator,
                threshold=rule.threshold,
                severity=rule.severity,
                dimension=str(rule.doc.get("dimension") or "conformity"),
                description=str(rule.doc.get("description") or rule.name),
                judges_values=rule.metric == "invalidValues",
                reads=reads,
            )
        )
    return found


# -------------------------------------------------------------- generated checks


def _none(
    table: Table,
    name: str,
    query: str,
    dimension: str,
    description: str,
    *,
    column: str | None = None,
    severity: Severity = "error",
    listing: str | None = None,
) -> Check:
    """A generated check that counts what breaks it, and passes at zero."""
    return Check(
        table=table.id,
        name=name,
        query=query,
        operator="mustBe",
        threshold=(0.0,),
        dimension=dimension,
        description=description,
        column=column,
        severity=severity,
        listing=listing,
    )


def _empty_columns(table: Table) -> Check | None:
    """A column a file sends wholly empty: its other rules pass on no values, and a mart that
    keeps rows by it silently loses the file."""
    optional = [
        f"count({quote(c.name)})"
        for c in table.columns
        if not c.required and not c.custom("mayBeAbsent")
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
            )
        )
    empty = _empty_columns(table)
    found += [empty] if empty else []
    readings: tuple[tuple[bool, str, Severity], ...] = (
        (False, "values_are_read", "error"),
        (True, "values_are_read_tolerated", "warning"),
    )
    for tolerated, name, severity in readings:
        listing = problem_select(table, tolerated)
        if listing is not None:
            found.append(
                _none(
                    table,
                    name,
                    f"select count(*) from ({listing}) as unread",
                    "conformity",
                    "Staging could read every value as its contract's type. Lists each one it "
                    "could not: column, reason, value as sent and file.",
                    severity=severity,
                    listing=listing,
                )
            )
    return found


def _column_checks(table: Table, column: Column) -> list[Check]:
    """The checks a column's own declarations ask for."""
    col = quote(column.name)
    severity = table.project.config.enum_severity
    said = f"Every {column.name} is one the contract lists; another is new, to review."
    listed: list[str] = []  # the count of each value the contract does not list
    own = [r for r in column.rules if r.metric == "invalidValues"]
    if column.enum and all("pattern" in r.arguments for r in own):
        listed.append(_invalid({}, col, tuple(e.value for e in column.enum)))
    if column.item_enum:
        allowed = ", ".join(map(literal, column.item_enum))
        listed.append(f"count(*) FILTER (WHERE NOT list_has_all([{allowed}], {col}))")
    found = [
        _none(
            table,
            f"enum_{column.name}",
            f"select {count} from {TABLE}",
            "conformity",
            said,
            column=column.name,
            severity=severity,
        )
        for count in listed
    ]
    if pattern := column.options.get("pattern"):
        count = f"count(*) FILTER (WHERE NOT regexp_matches({col}, {literal(pattern)}))"
        found.append(
            _none(
                table,
                f"pattern_{column.name}",
                f"select {count} from {TABLE}",
                "conformity",
                f"Every {column.name} matches {pattern}.",
                column=column.name,
            )
        )
    return found


def _promises(table: Table, tables: Tables) -> list[Check]:
    """The key, and each column's nulls, bounds and references: what dbt's generic tests ask."""
    found = []

    def ask(name: str, query: str, description: str, column: str | None = None) -> None:
        found.append(_none(table, name, query, "conformity", description, column=column))

    if table.key:
        key = ", ".join(quote(c.name) for c in table.key)
        repeated = f"select 1 from {TABLE} group by {key} having count(*) > 1"
        ask("unique_key", f"select count(*) from ({repeated})", f"One row per {key}.")
    for column in table.columns:
        name, col = column.name, quote(column.name)
        if column.required:
            query = f"select count(*) from {TABLE} where {col} is null"
            ask(f"not_null_{name}", query, f"Every row has a {name}.", name)
        if column.unique and list(table.key) != [column]:
            query = f"select count({col}) - count(distinct {col}) from {TABLE}"
            ask(f"unique_{name}", query, f"No two rows share a {name}.", name)
        low, high = (column.options.get(k) for k in ("minimum", "maximum"))
        outside = [
            f"{col} {sign} {float(at)!r}"
            for sign, at in (("<", low), (">", high))
            if at is not None
        ]
        if column.logical in ("integer", "number") and outside:
            query = f"select count(*) from {TABLE} where {' or '.join(outside)}"
            bounds = (("at least", low), ("at most", high))
            said = " and ".join(f"{word} {at}" for word, at in bounds if at is not None)
            ask(f"between_{name}", query, f"Every {name} is {said}.", name)
        found += _references(table, column, tables)
    return found


def _references(table: Table, column: Column, tables: Tables) -> list[Check]:
    found = []
    for to in column.parents:
        parent, _, named = to.partition(".")
        other = tables[parent]
        if other.folder is None:
            continue
        query = (
            f"select count(*) from {TABLE} as child where child.{quote(column.name)} is not null "
            f"and not exists (select 1 from {{{parent}}} as parent "
            f"where parent.{quote(named)} = child.{quote(column.name)})"
        )
        said = f"Every {column.name} is a {named} of {parent}."
        check = _none(
            table, f"{column.name}_in_{parent}", query, "consistency", said, column=column.name
        )
        found.append(replace(check, reads={f"{{{parent}}}": other.model_name}))
    return found


def checks(table: Table, tables: Tables, promises: bool | None = None) -> list[Check]:
    """The generated checks and the contract's own rules, names unique. The promises of the
    columns are among them unless dbt's own tests ask for them (tests_per: rule)."""
    found = _load_checks(table) if table.reads_text else []
    if table.project.config.tests_per == "table" if promises is None else promises:
        found += _promises(table, tables)
    found += own_checks(table, tables)
    for column in table.columns:
        found += _column_checks(table, column)
    names = [check.name for check in found]
    if len(set(names)) != len(names):
        raise ContractError(f"{table.id}: a rule takes a generated check's name")
    return found


def dbt_tests(table: Table, tables: Tables) -> dict[str, list[Check]]:
    """The dbt tests that run a table's checks, by name: one each, or one for those that fail a
    build and one for those that only warn."""
    found = checks(table, tables)
    if table.project.config.tests_per == "rule":
        return {check.test_name: [check] for check in found}
    bundles: dict[str, list[Check]] = {}
    for check in found:
        name = f"odcs__{table.id}" + ("" if check.severity == "error" else "__warnings")
        bundles.setdefault(name, []).append(check)
    return bundles


def expected_tests(tables: Tables) -> set[str]:
    """Every dbt test a build must have run for its contracts."""
    return {name for table in built(tables) for name in dbt_tests(table, tables)}


# ------------------------------------------------------------- after a dbt build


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
    value: float | None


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
    # unique_id is <type>.<package>.<name>, and a test adds .<hash>.
    return {r["unique_id"].split(".")[2]: _status(r) for r in results}


def built(tables: Tables) -> list[Table]:
    """The tables dbt builds: the others are contract only."""
    return [t for t in tables.values() if t.folder is not None]


def measure(
    warehouse: Path, tables: Tables, promises: bool | None = None
) -> dict[str, float | None]:
    """Each check's value on a built warehouse, None where its model is missing."""
    import duckdb

    values: dict[str, float | None] = {}
    if not warehouse.exists():
        return values
    known = relations(tables)
    with duckdb.connect(str(warehouse), read_only=True) as connection:
        for table in built(tables):
            for check in checks(table, tables, promises):
                try:
                    sql = check.sql({**known, TABLE: relation(table)})
                    row = connection.execute(sql).fetchone()
                except duckdb.Error:
                    values[check.test_name] = None
                    continue
                value = row[0] if row else None
                values[check.test_name] = None if value is None else float(value)
    return values


def results(
    tables: Tables, statuses: Mapping[str, Status], values: dict[str, float | None]
) -> list[QualityResult]:
    out = []
    for table in built(tables):
        for name, bundle in dbt_tests(table, tables).items():
            said = statuses.get(name, "not_run")
            alone = table.project.config.tests_per == "rule" or said in TOLD_AS_ONE
            for check in bundle:
                value = values.get(check.test_name)
                out.append(
                    QualityResult(
                        contract=table.id,
                        rule=check.name,
                        column=check.column,
                        dimension=check.dimension,
                        severity=check.severity,
                        condition=check.condition,
                        status=said if alone else check.judged(value),
                        value=value,
                    )
                )
    return out


def unreadable(warehouse: Path, table: Table) -> list[str]:
    """Per column, how many values staging could not read, why, and a few of them."""
    import duckdb

    listing = problem_select(table, tolerated=False)
    with duckdb.connect(str(warehouse), read_only=True) as connection:
        rows = connection.execute(
            "select column_name, reason, count(*), "
            "(list(DISTINCT coalesce(value_as_sent, '') order by "
            f"coalesce(value_as_sent, '')))[1:{EXAMPLES}], min(_period) "
            f"from ({listing}) group by all order by all"
        ).fetchall()
    return [
        f"{column}: {count:,} value(s), such as "
        # The publisher's text is data: quoted, escaped and cut short.
        f"{', '.join(repr(v[:40]) for v in examples)}, first in {period} ({reason})"
        for column, reason, count, examples, period in rows
    ]


def _broken_promises(tables: Tables, warehouse: Path) -> list[str]:
    """The columns' promises a refused build breaks. dbt's own generic tests ask them, and name
    them in dbt's words; these are the contract's."""
    values = measure(warehouse, tables, promises=True)
    lines = []
    for table in built(tables):
        told = {check.name for check in checks(table, tables)}
        for check in checks(table, tables, promises=True):
            value = values.get(check.test_name)
            if check.name not in told and value:
                broken = f"{value:g} {'breaks' if value == 1 else 'break'} this."
                lines.append(f"{table.id}.{check.name}: {check.description} {broken}")
    return lines


def failures(quality: list[QualityResult], tables: Tables, warehouse: Path) -> list[str]:
    """The rules that held a build, one line each. release.judge names every node."""
    lines = _broken_promises(tables, warehouse)
    for r in quality:
        if r.status not in HELD:
            continue
        said = {
            "fail": f"{r.value:g}, needs {r.condition}" if r.value is not None else "broken",
            "error": "could not run or returned no number, so nothing was judged",
            "not_evaluated": f"no row has a value in {r.column}, so nothing was judged",
        }[r.status]
        if r.rule == "values_are_read" and r.status == "fail":
            said = "; ".join(unreadable(warehouse, tables[r.contract]))
        lines.append(f"{r.contract}.{r.rule} ({r.dimension}): {said}")
    return lines
