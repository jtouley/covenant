"""ODCS data contracts: the one place each table's shape and meaning is declared.

Any contract that passes the official ODCS v3.2.0 schema can be read, with one or many tables.
A table's customProperties (its own, else its contract's) say what the library builds:

any table
    dbtModel                the dbt model it stands for, where that has another name
    promises                {primaryKey: {severity: warning, reason: ...}}: this promise only
                            warns. `relationships` is for the foreign keys declared on the table
    exportOf                the model it is a copy of, written elsewhere. It holds that model's
                            columns, with their types, and those that say notInModel. Nothing is
                            generated for it
small lists in Git (no `layer`)
    seed                    the CSV in the folder of `seeds:` that holds its rows (seeds.py)
raw tables (no `layer`, or `layer: raw`)
    catalogSource, member   the catalog source and the part of its files the table reads
    latestBy                keep one row per primary key: the last by this column
model tables (`layer` names a layer of covenant.yaml)
    source                  the model it is built from; its SQL is then generated. Without a
                            source the SQL is hand-written, and the contract is enforced on it.
                            [{model, columns: {own: its column}, values: {own: value, null or
                            {expression: SQL}}, filter, matching}]: the rows of several, one below
                            the other (stacked.py). Or {served: table, mayBeGone: why}: that table
                            as the build in use has it
    filter                  which source rows are kept
    matching                [{model, on: {its column: own}, rows: keep | drop}]: and which by
                            whether that model has such a row
    elements                {of: a list, element: column, position: column}: a row for each element
    keep                    [column, not column]: which rows stay, by true or false columns of this
                            table (keep.py). An empty value holds for neither
    grain                   the source's columns that rows are rolled up to. []: one row for all
    latest                  {key: [columns], order: ["column desc", ...]}: one row per key. A part
                            of the order may be {column, ranking: [values, the best first]}
    history                 {from: snapshots, seen, per, tracks, mayEnd}: one row per key and
                            span of loads in which it stayed the same (history.py). `seen` is the
                            source's column that dates a load, `per` the part of the key whose load
                            it is, `tracks` the columns that make a new version (default: all but
                            the key and the date of the load), and `mayEnd: {limit, reason}` how
                            many of the rows a load may end (default: half)
    asofJoin                {model, equal: [columns], after | on_or_after | before | on_or_before:
                            column, key, unmatched: keep | drop}: `from` columns of that model come
                            from its nearest row after or before a source date (asof.py). equal and
                            key are that model's whole key, or have a column that is unique there
    joins                   {name: {model, on: {its key column: own column or {value: ...}}}}: a
                            row of another model that no declared foreign key reaches, by its whole
                            key, or with what asofJoin takes in place of `on`, its nearest row.
                            `from` names it as name.column (joins.py)
    pairs                   {name: {model, on}}: a row for each match with another model (pairs.py)
    leavesOut               [columns of the source that nothing here takes]: any other that is not
                            taken is then refused
    incremental             rows whose input is as it was are taken over from the build in use
                            (incremental.py). For SQL or Python you write: {from: the model that
                            holds everything a row is made from, key: [columns] (default: the
                            primary key), fingerprint: the column that takes the hash of that
                            input}. With latest: {fingerprint}. With history: true
    transform               {callable: name}: the function that covenant.yaml lists under
                            `transforms` by that name gives a row for each row of `source`, or of
                            the model that `incremental` names (transform.py).
                            beside: {name: {model, columns}} has it read whole tables too
    mayLose, mayChange      {limit, reason}: how many rows a new build may lose, or hold with other
                            values: 5%, a number of rows, or the words not judged
    takenOut                {list: model, on: {its column: this table's}, names, reason}: a row that
                            is gone because its name is in that list does not count as lost.
                            `names` is a number or a $setting (taken_out.py)
    keepNoCopy              why this served or incremental table never leaves the machine that
                            built it
    noKey                   why nothing says which row is which, of a table without a primary key
                            (untested.py)
    reportOnly              why this table, raw or not, tells of the build and never holds one back.
                            In dbt it has the tag that build.report_only names
    derivedOutput           {reason, reviewed, minimumRows}: every row pools at least minimumRows
                            rows. A figure is count(*); a count, sum or avg of one column or its sum
                            of squares, empty where fewer rows have a value; or the last of its days
                            or times, which is one row's. A column that a generated model works out
                            by comparing a key with a few fixed values is not pooled. One row far
                            larger than the rest, two tables that differ by a row, a joined column
                            or SQL of your own can still tell it: `reviewed` is the day a person
                            looked at that

Columns:
    A column that the table takes as it is needs only its name: its type, description, allowed
    values and classification are those of the column below (handed_on.py)
    sourceField             the publisher's field, or the source model's column (default: the
                            column's own name)
    dateFormat, booleanValues, missingCodes, mayBeAbsent, tolerateUnreadable   how text is read
    thousandsSeparator      ",", on a number column whose publisher writes 1,005: whole groups of
                            three are read without the commas, and any other use of one is refused
    reasonFor               the column, or the list of them, whose missing values this one explains
                            (reasons.py)
    from                    model.column, reached by a declared foreign key or the asofJoin, or
                            name.column of a join under `joins`
    via                     with from: the foreign key column to take, where several reach the model
    measure                 one figure of a group: {count: rows}, {sum: column} and so on, with
                            where: [columns that are true, not those that are false], or
                            where: {column: the one value it has}
    previous, next          {column, per: [columns], by: [columns], steps}: of the row before, after
    mapped                  {map: {value: value}, otherwise: value or null}
    capture                 {of: a text column, pattern, group}: what that pattern of covenant.yaml
                            finds first, as a whole or in the group, or empty
    found                   {of: a text column, pattern}: whether the pattern finds anything
    key                     {of: a column of JSON text, at: a name}: what it holds there, as text
    matching                {model, on: {its column: own}}: whether that model has such a row
    default                 what stands where there is no value: a value, {column: ...}, {from: ...}
                            or a list of these
    expression              SQL over the source's columns, for what no word above says (roads.py)
    rounded                 with how many decimals, 0 to 12, a DOUBLE is given that one of from,
                            measure, expression and so on works out. A half goes away from zero
    expectedToChange        why its value moves with every build, such as "one more each week". The
                            release gate leaves it out when it counts the rows that changed
    keyMayBeEmpty           why this part of the primary key may be empty. Empty then counts as a
                            value like any other, and no other part may be empty
    mayEmpty                why this column of a served table may come to hold nothing, or much less
                            than in the build before. The release gate holds or warns otherwise
    promises                as on a table, for required, unique and relationships
    notInModel              of an export: why it holds this column and its model does not

Any other customProperty must be listed under custom_properties in covenant.yaml, so a typo
cannot silently drop a rule.

Merged from QuantFlux's contracts.py (itself after health-data-registry), wine-registry's nested
types and hand-written marts, and coffee-data-tracker's contracts of several tables.
"""

import hashlib
import math
import re
from collections.abc import Hashable, Iterable, Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from functools import cached_property
from pathlib import Path
from typing import Any, Literal

from covenant import handed_on, promises, served, taken_out
from covenant.changes import flatten
from covenant.column_types import (
    compared_exactly,
    dbt_spelling,
    differences,
    duckdb_type,
    holds_json,
    is_nested,
    is_number,
)
from covenant.project import (
    EARLIER,
    EPHEMERAL,
    NAME,
    ModelLayer,
    Project,
    RawLayer,
    Seeds,
    read_yaml,
)
from covenant.sqltext import exact, number, plainly, quote
from covenant.standards import conform

OPERATORS = {
    "mustBe": "=",
    "mustNotBe": "<>",
    "mustBeGreaterThan": ">",
    "mustBeGreaterOrEqualTo": ">=",
    "mustBeLessThan": "<",
    "mustBeLessOrEqualTo": "<=",
    # Both ends are left out, as the standard defines it: quality.py writes these.
    "mustBeBetween": "",
    "mustNotBeBetween": "",
}
METRICS = ("nullValues", "missingValues", "invalidValues", "duplicateValues", "rowCount")
ARGUMENTS = {
    "missingValues": {"missingValues"},
    "invalidValues": {"validValues", "pattern"},
    "duplicateValues": {"properties"},
}
Severity = Literal["error", "warning"]
SEVERITY: dict[str, Severity] = {"error": "error", "warning": "warning", "warn": "warning"}

TABLES = ("table", "view")
NO_TABLES = frozenset(
    "api_response collection dashboard document event file index message object queue "
    "stream topic".split()
)
# What reads the files of a typed raw table, where the project names no macro of its own.
FILES_MACRO = "covenant_files"
RAW_ONLY = ("catalogSource", "member", "latestBy")
_FILE = re.compile(r"\w[\w.-]*\.csv")
# What a table may lose, or hold with other values, from one build to the next.
MOVES = ("mayLose", "mayChange")
# What only a generated model can say.
DERIVES = (
    "filter",
    "matching",
    "keep",
    "elements",
    "grain",
    "latest",
    "history",
    "asofJoin",
    "joins",
    "pairs",
)
# What decides how many rows there are: one of them for a table.
_ROWS = ("elements", "pairs", "latest", "grain")
# What says which value a column holds, where it does not take the source's: one of them (words.py).
WAYS = (
    "from",
    "expression",
    "measure",
    "previous",
    "next",
    "mapped",
    "matching",
    "capture",
    "found",
    "key",
)
# What may be done to that value then.
AFTER = ("default", "rounded")
MOST_PLACES = 12  # of `rounded`: 20 digits are left before the point
MODEL_ONLY = (
    "source",
    "filter",
    "matching",
    "keep",
    "elements",
    "grain",
    "latest",
    "history",
    "asofJoin",
    "joins",
    "pairs",
    "derivedOutput",
    "incremental",
    *MOVES,
    "takenOut",
    "keepNoCopy",
    "leavesOut",
    "transform",
)
TABLE_PROPERTIES = frozenset(
    ("layer", "dbtModel", "promises", "exportOf", "reportOnly", "seed", "noKey")
    + (*RAW_ONLY, *MODEL_ONLY)
)
READING = (
    *("dateFormat", "booleanValues", "missingCodes", "thousandsSeparator"),
    *("mayBeAbsent", "tolerateUnreadable"),
)
COLUMN_PROPERTIES = frozenset(
    ("sourceField", "via", *AFTER, *WAYS, "expectedToChange", "keyMayBeEmpty", "mayEmpty")
    + ("promises", "notInModel", "reasonFor", *READING)
)
# What a column of a seed can't say: how it is worked out, or how its publisher's file differs.
_NOT_IN_A_SEED = COLUMN_PROPERTIES - {"promises", "dateFormat", "booleanValues", "missingCodes"}
# What a column of an export may promise only where its model's column does: nothing checks a copy.
_COPIED = ("primaryKey", "required", "unique", "relationships", "enum", "logicalTypeOptions")
# strptime's year, month, day and time of day only, with plain separators between them.
# A fraction of a second stands behind its %S and a point: %f, %g or noughts.
_DATE_LAYOUT = re.compile(r"(%S[.](%f|%g|0+)|%[YmbdByHMSpI]|[-/., :T])+")
ORDER = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)( (asc|desc))?( nulls (first|last))?")
# The figures a derived output may give, each over the column it pools.
_ONE = r"((?:src[.])?(?:[A-Za-z_][A-Za-z0-9_]*|\"[^\"]+\"))"
_POOLED = re.compile(rf"(?:count|sum|avg)\({_ONE}\)", re.IGNORECASE)
_SQUARES = re.compile(rf"sum\({_ONE} ?\* ?\1\)", re.IGNORECASE)
_LAST = re.compile(rf"max\({_ONE}\)", re.IGNORECASE)
# What dbt runs in any text of a file it reads, a description and a comment too, and what it calls
# without any brackets where the text is all that a test is given (its _convert_function).
_TEMPLATE = re.compile(r"\{[{%#]")
_CALL = re.compile(r"\s*(env_var|ref|var|source|doc)\s*\(.+\)\s*")


class ContractError(ValueError):
    """A contract this library cannot carry out as written."""


@dataclass(frozen=True)
class Allowance:
    """How many of the rows a table had a new build may lose, or hold with other values: a share
    of them, a number, or, with neither, as many as it likes, as in a window that rolls on."""

    reason: str
    share: Decimal | None = None
    rows: int | None = None

    @classmethod
    def read(cls, name: str, given: Any) -> "Allowance":
        """`{limit: 5%, reason: ...}`; the limit is a percentage, a number of rows, or the words
        `not judged`."""
        limit = given.get("limit") if isinstance(given, dict) and len(given) == 2 else None
        reason = given.get("reason") if limit is not None else None
        if isinstance(reason, str) and reason.strip():
            if type(limit) is int and limit >= 0:
                return cls(reason.strip(), rows=limit)
            if limit == "not judged":
                return cls(reason.strip())
            share = re.fullmatch(r"([0-9]{1,3}(?:\.[0-9]{1,9})?)%", str(limit))
            if share and Decimal(share[1]) <= 100:
                return cls(reason.strip(), share=Decimal(share[1]) / 100)
        raise ContractError(
            f"{name} gives a limit and a reason: {{limit: 5%, reason: ...}}. The limit is a "
            "percentage of the rows, a number of rows, or the words not judged"
        )

    def covers(self, n: int, before: int) -> bool:
        if self.rows is not None:
            return n <= self.rows
        return self.share is None or n <= self.share * before

    def __str__(self) -> str:
        if self.rows is not None:
            return f"{self.rows:,} row{'' if self.rows == 1 else 's'}"
        return "any number of rows" if self.share is None else f"{plainly(self.share * 100)}%"

    def most_of(self, held: str) -> str:
        """The most of the rows that `held` counts, in SQL. A decimal times a whole number is
        exact there, as it is in `covers`."""
        return str(self.rows) if self.share is None else f"{plainly(self.share)} * {held}"


def refuse_templates(document: Any) -> None:
    """No text of a contract or a view is code to dbt, which would run it with the environment and
    the files of whoever builds."""
    # The names of fields are in the path of each value.
    for at, value in flatten(document).items():
        if _TEMPLATE.search(f"{at} {value}"):
            raise ContractError(
                f"{at}: {str(value)[:60]!r} holds {{{{, {{% or {{#, and dbt would run it as a "
                "template. In a pattern write [{] for a bracket that stands before another"
            )


def refuse_calls(names: Iterable[str]) -> None:
    """dbt calls a column's name that looks like a call, without any brackets."""
    if called := [name for name in names if _CALL.fullmatch(name)]:
        raise ContractError(f"dbt would call the column name {called[0]!r}; rename it")


def may_be_metadata(word: str) -> bool:
    """Whether a customProperty is the project's own, and one name and no pattern of several."""
    read = TABLE_PROPERTIES | COLUMN_PROPERTIES | {"listsBroken", "severity"}
    return word not in read and "*" not in word


def customs_of(holder: Mapping[str, Any]) -> dict[str, Any]:
    listed = holder.get("customProperties") or []
    found = {c["property"]: c.get("value") for c in listed}
    if len(found) != len(listed):
        raise ContractError("a custom property is given twice")
    return found


def _check_fields(what: str, holder: Mapping[str, Any], fields: Iterable[str]) -> None:
    """Each dotted field is there and says something."""
    for field in fields:
        value: Any = holder
        for step in field.split("."):
            value = value.get(step) if isinstance(value, Mapping) else None
        if value is None or not str(value).strip():
            raise ContractError(f"{what} has no {field}")


def _names_a_day(layout: str) -> bool:
    """Whether a layout has one year, one month and one day: what it lacks would be the first."""
    parts = re.findall("%.", layout)
    return all(sum(part in one for part in parts) == 1 for one in ("%Y %y", "%m %b %B", "%d"))


def _codes(given: Any) -> bool:
    """A list of words or whole numbers: text alone would be read letter by letter, true is a flag,
    and of 1.10 YAML keeps 1.1."""
    return (
        isinstance(given, list)
        and bool(given)
        and all(
            isinstance(code, str | int) and code is not True and code is not False for code in given
        )
    )


def _asks(promise: Any) -> Any:
    """A promise without the options that only describe the values, such as a time zone."""
    if isinstance(promise, dict):
        return {name: value for name, value in promise.items() if name not in promises.DESCRIBES}
    return promise


def _reason(given: Any) -> bool:
    return isinstance(given, str) and bool(given.strip())


def _severity(customs: Mapping[str, Any], promise: str) -> Severity:
    """How a promise that is broken is judged: an error, unless `promises` says that it warns."""
    return "warning" if promise in (customs.get("promises") or {}) else "error"


def _check_promises(where: str, customs: Mapping[str, Any], made: Mapping[str, Any]) -> None:
    """`made` holds each promise that may only warn, and what of it the contract makes."""
    given = customs.get("promises")
    if given is None:
        return
    if not isinstance(given, dict) or not given or not set(given) <= set(made):
        raise ContractError(f"{where}promises names one or more of {', '.join(made)}")
    for promise, how in given.items():
        if (
            not isinstance(how, dict)
            or set(how) != {"severity", "reason"}
            or how["severity"] != "warning"
            or not _reason(how["reason"])
        ):
            raise ContractError(
                f"{where}promises gives {promise} as {{severity: warning, reason: <why>}}; without "
                "it a broken promise is an error"
            )
        if not made[promise]:
            raise ContractError(f"{where}promises softens {promise}, which nothing here promises")


def _parent(to: str) -> str:
    """table.column of a reference: that, or <file>#/schema/<table>/properties/<column>."""
    path = to.partition("#")[2] or to
    parts = [p for p in path.replace(".", "/").split("/") if p not in ("", "schema", "properties")]
    return ".".join(parts)


@dataclass(frozen=True)
class Rule:
    """One ODCS quality rule as written."""

    doc: Mapping[str, Any]

    @property
    def name(self) -> str:
        return str(self.doc.get("name") or self.doc.get("id") or "")

    @property
    def kind(self) -> str:
        return str(self.doc.get("type") or "library")

    @property
    def runs_here(self) -> bool:
        """`custom` and `text` rules are another tool's, or a person's, to check."""
        return self.kind in ("library", "sql")

    @property
    def is_covenants(self) -> bool:
        """A `custom` rule that covenant runs itself (bands.py)."""
        return self.kind == "custom" and self.doc.get("engine") == "covenant"

    @property
    def metric(self) -> str | None:
        return self.doc.get("metric")

    @property
    def says_how_full(self) -> bool:
        """Whether it counts the rows without a value."""
        return self.kind == "library" and self.metric in ("nullValues", "missingValues")

    @property
    def arguments(self) -> dict[str, Any]:
        return dict(self.doc.get("arguments") or {})

    @property
    def lists_broken(self) -> bool:
        """Whether the query selects the key of each row that breaks the rule."""
        return "listsBroken" in customs_of(self.doc)

    @property
    def severity(self) -> Severity:
        return SEVERITY[self.doc.get("severity") or "error"]

    @property
    def operator(self) -> str:
        return next(op for op in OPERATORS if self.doc.get(op) is not None)

    @property
    def threshold(self) -> tuple[float | Decimal, ...]:
        """The number of the operator, or two. The standard's schema lets `mustBe` take a text."""
        bound = self.doc[self.operator]
        given = bound if isinstance(bound, list | tuple) else (bound,)
        try:
            found = tuple(map(exact, given))
            fits = not any(isinstance(one, bool) for one in given)
            fits = fits and all(map(math.isfinite, found))
        except (ArithmeticError, TypeError, ValueError):
            fits = False
        if not fits:
            raise ContractError(f"{self.name}: {self.operator} takes a number")
        try:
            for one in found:
                number(one)  # it refuses a limit that SQL would be off by a little
        except ValueError as exc:
            raise ContractError(f"{self.name}: {self.operator} {exc}") from None
        return found

    def check(self) -> None:
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,80}", self.name):
            raise ContractError(f"quality rule {self.name!r}: give a snake_case name or id")
        said = str(self.doc.get("engine"))
        if self.kind == "custom" and said != "covenant" and said.strip().lower() == "covenant":
            raise ContractError(f"{self.name}: engine is written covenant, not {said!r}")
        if not self.runs_here:
            return
        given = [op for op in OPERATORS if self.doc.get(op) is not None]
        if len(given) != 1:
            raise ContractError(f"{self.name}: give exactly one operator such as mustBe")
        if self.doc.get("severity") not in (None, *SEVERITY):
            raise ContractError(f"{self.name}: severity is error or warning")
        if self.doc.get("unit") not in (None, "rows", "percent"):
            raise ContractError(f"{self.name}: a unit is rows or percent")
        if self.kind == "sql" and "{object}" not in str(self.doc.get("query") or ""):
            raise ContractError(f"{self.name}: the query reads {{object}}")
        if self.lists_broken:
            self._check_list()
        if self.kind == "library":
            self._check_metric()
        if len(self.threshold) == 2 and self.threshold[0] >= self.threshold[1]:
            raise ContractError(f"{self.name}: between takes [low, high], low first")

    def _check_list(self) -> None:
        if self.doc.get("unit") == "percent":
            raise ContractError(
                f"{self.name}: listsBroken counts the rows that its query selects, so its unit is "
                "rows. For a share, have the query work it out, without listsBroken"
            )
        if self.kind != "sql" or customs_of(self.doc)["listsBroken"] is not True:
            raise ContractError(
                f"{self.name}: listsBroken is true, on a rule of type sql whose query selects the "
                "key of each row that breaks it. covenant's own checks list theirs anyway"
            )

    def _check_metric(self) -> None:
        if self.metric not in METRICS:
            raise ContractError(f"{self.name}: a library rule names one of {', '.join(METRICS)}")
        if self.metric == "missingValues" and "missingValues" not in self.arguments:
            raise ContractError(f"{self.name}: missingValues takes missingValues")
        if idle := sorted(set(self.arguments) - ARGUMENTS.get(self.metric or "", set())):
            raise ContractError(f"{self.name}: {self.metric} reads no {', '.join(idle)}")
        if self.metric == "rowCount" and self.doc.get("unit") == "percent":
            raise ContractError(f"{self.name}: a row count is in rows")

    def check_on(self, column: "Column") -> None:
        """A library rule, on the column that carries it."""
        if self.metric == "rowCount":
            raise ContractError(f"{self.name}: rowCount is a table rule")
        if "properties" in self.arguments:
            raise ContractError(f"{self.name}: a rule that lists properties is a table rule")
        reads = {"validValues", "pattern"} & set(self.arguments) or column.enum
        if self.metric == "invalidValues" and not reads:
            raise ContractError(
                f"{self.name}: invalidValues takes validValues or pattern, or reads the "
                "column's enum"
            )
        self._check_codes_on(column)

    def _check_codes_on(self, column: "Column") -> None:
        """To compare it, DuckDB reads the text as a number: '00' as 0, and 'abc' not at all."""
        listed = (
            (said, self.arguments.get(said) or ()) for said in ("missingValues", "validValues")
        )
        for said, values in listed:
            if said in self.arguments and not (isinstance(values, list) and values):
                raise ContractError(
                    f"{self.name}: {said} is a list of one value or more, such as [{values!r}]"
                )
            if said == "validValues":  # a code that the type can't hold is in no row of it
                given = [v for v in values if v is not None]
                _check_among(given, column, f"{self.name}: {said}")
                self._check_flags(given, column)
            wrong = [v for v in values if v is not None and not isinstance(v, str)]
            if wrong and column.kind == "VARCHAR":
                raise ContractError(
                    f"{self.name}: {column.name} holds text, and {said} lists {wrong[0]!r} without "
                    "quotes. Write it as the text it is in the data, in quotes"
                )

    def _check_flags(self, values: list[Any], column: "Column") -> None:
        """DuckDB has true for 1 and 1 for true."""
        flags = column.kind == "BOOLEAN"
        wrong = [v for v in values if isinstance(v, bool) != (flags and not isinstance(v, str))]
        if wrong and column.kind != "VARCHAR":
            raise ContractError(
                f"{self.name}: {column.name} is {column.kind}, and validValues lists {wrong[0]!r}"
            )


def _check_among(values: list[Any], column: "Column", what: str) -> None:
    try:
        promises.among(values, column.kind)
    except ValueError as exc:
        raise ContractError(f"{what}: {exc}") from None


def compares_no_json(what: str, *columns: "Column") -> None:
    """DuckDB compares two JSON values as the texts that they are."""
    for column in columns:
        if holds_json(column.kind):
            raise ContractError(
                f'{column.name}: {what} of a JSON would hold {{"a": 1}} and {{"a":1}} for two '
                "values. Take what tells them apart out into a column"
            )


@dataclass(frozen=True)
class EnumValue:
    value: Any
    label: str | None


def is_build_id(expression: object) -> bool:
    """Whether it says which build makes the row, and no more (buildid.py)."""
    return str(expression or "").strip() == "$build_id"


@dataclass(frozen=True)
class Column:
    doc: Mapping[str, Any]
    built_in_a_part: bool = False  # a part of a `source` of several fills it with $build_id
    # Of a publisher's text (reasons.py): the codes that are no value of it, and the column whose
    # cell this one reads for what is no value there.
    reasons: tuple[str, ...] = ()
    explains: "Column | None" = None

    @property
    def name(self) -> str:
        return str(self.doc["name"])

    @property
    def type(self) -> str:
        """The DuckDB type as the contract writes it, or as its Arrow type reads."""
        physical = str(self.doc.get("physicalType") or "")
        return physical if self._written else self.kind

    @cached_property
    def _written(self) -> bool:
        from covenant.column_types import ARROW, ARROW_TIMESTAMP

        physical = str(self.doc.get("physicalType") or "")
        arrow = physical in ARROW or ARROW_TIMESTAMP.fullmatch(physical)
        return not (arrow or physical.startswith(("list<", "large_list<", "struct<")))

    @cached_property
    def kind(self) -> str:
        """DuckDB's own spelling of the type, for comparing."""
        try:
            return duckdb_type(self.doc)
        except (ValueError, KeyError) as exc:
            raise ContractError(f"{self.name}: {exc}") from exc

    @property
    def dbt_type(self) -> str:
        return dbt_spelling(self.type)

    @property
    def logical(self) -> str:
        return promises.logical_type(self.doc, self.kind)

    @property
    def nested(self) -> bool:
        return is_nested(self.kind) or self.kind == "JSON"

    @property
    def required(self) -> bool:
        return bool(self.doc.get("required"))

    @property
    def unique(self) -> bool:
        return bool(self.doc.get("unique"))

    def severity(self, promise: str) -> Severity:
        """Of `required`, `unique` or `relationships`."""
        return _severity(self.customs, promise)

    @property
    def never_empty(self) -> bool:
        """Required, and no build is served where it is empty."""
        return self.required and self.severity("required") == "error"

    @property
    def may_be_empty(self) -> bool:
        """A part of the key that may be empty, by the contract."""
        return self.custom("keyMayBeEmpty") is not None

    @property
    def is_key(self) -> bool:
        return bool(self.doc.get("primaryKey"))

    @property
    def key_position(self) -> int:
        return int(self.doc.get("primaryKeyPosition") or 1)

    @property
    def description(self) -> str:
        return str(self.doc.get("description") or "")

    @cached_property
    def limits(self) -> tuple[promises.Limit, ...]:
        """What its logicalTypeOptions ask of a value."""
        try:
            value = promises.there(quote(self.name), self.kind)
            return promises.limits(self.doc, value, self.kind)
        except ValueError as exc:
            raise ContractError(f"{self.name}: {exc}") from None

    @cached_property
    def parts(self) -> tuple[promises.Part, ...]:
        """The fields and items inside it that its contract describes."""
        try:
            return tuple(promises.parts(self.doc, quote(self.name), self.kind))
        except ValueError as exc:
            raise ContractError(str(exc)) from None

    @cached_property
    def enum(self) -> tuple[EnumValue, ...]:
        return tuple(
            EnumValue(e["value"], e.get("label", e.get("description")))
            for e in self.doc.get("enum") or []
        )

    @property
    def parents(self) -> tuple[str, ...]:
        """table.column of each declared foreign key."""
        found = []
        for relation in self.doc.get("relationships") or []:
            to = relation["to"]
            if isinstance(to, list) and len(to) > 1:
                raise ContractError(
                    f"{self.name}: a foreign key of several columns is declared on the table, "
                    "with from and to"
                )
            found.append(_parent(to[0] if isinstance(to, list) else to))
        return tuple(found)

    @cached_property
    def rules(self) -> tuple[Rule, ...]:
        return tuple(Rule(r) for r in self.doc.get("quality") or [])

    @cached_property
    def customs(self) -> dict[str, Any]:
        return customs_of(self.doc)

    def custom(self, key: str) -> Any:
        return self.customs.get(key)

    @property
    def reason_for(self) -> tuple[str, ...]:
        """The columns whose missing values this one explains (reasons.py)."""
        given = self.custom("reasonFor")
        listed = given if isinstance(given, list) else [] if given is None else [given]
        return tuple(map(str, listed))

    @property
    def source_field(self) -> str:
        if self.explains is not None:
            return self.explains.source_field
        return str(self.custom("sourceField") or self.name)

    @property
    def missing_codes(self) -> tuple[str, ...]:
        """What the publisher writes where it gives no value."""
        return (*map(str, self.custom("missingCodes") or ()), *self.reasons)

    @property
    def may_be_absent(self) -> bool:
        """Whether a file may come without it."""
        return bool((self.explains or self).custom("mayBeAbsent"))

    @cached_property
    def flags(self) -> dict[str, list[Any]]:
        """The words that mean true and false. YAML may read those two keys as flags themselves."""
        given = self.custom("booleanValues") or {"true": ["true"], "false": ["false"]}
        if not isinstance(given, dict):
            return {}
        return {str(flag).lower(): words for flag, words in given.items()}

    def check(self) -> None:
        """Everything about one column that the official schema does not ask."""
        _ = self.kind
        if re.fullmatch(r"(DECIMAL|NUMERIC)", self.type.strip(), re.IGNORECASE):
            raise ContractError(
                f"{self.name}: DuckDB rounds a bare {self.type} to three decimals; say how many, "
                "such as DECIMAL(18, 2)"
            )
        _ = self.limits, self.parts, self.parents
        self._check_compared()
        self._check_enum()
        self._check_date_format()
        self._check_boolean_values()
        self._check_missing_codes()
        self._check_separator()
        self._check_leniency()
        self._check_ways()
        self._check_rounded()
        if (taken := self.custom("from")) and not re.fullmatch(r"\w+\.\w+", str(taken)):
            raise ContractError(f"{self.name}: from names model.column")
        if self.custom("via") and not taken:
            raise ContractError(f"{self.name}: via goes with from")
        self._check_expected()
        self._check_empty_part()
        self._check_may_empty()
        made = {"required": self.required, "unique": self.unique, "relationships": self.parents}
        _check_promises(f"{self.name}: ", self.customs, made)

    def _check_ways(self) -> None:
        ways = [way for way in WAYS if self.custom(way) is not None]
        if len(ways) > 1:
            raise ContractError(
                f"{self.name}: {' and '.join(ways)} each say what it holds; a column has one"
            )
        idle = {*ways} & {"measure", "previous", "next", "matching", "capture", "found", "key"}
        if idle and self.custom("sourceField") is not None:
            raise ContractError(f"{self.name}: {ways[0]} names what it reads, not sourceField")

    def _check_rounded(self) -> None:
        places = self.custom("rounded")
        if places is None:
            return
        if type(places) is not int or not 0 <= places <= MOST_PLACES:
            raise ContractError(
                f"{self.name}: rounded is a number of decimals from 0 to {MOST_PLACES}, not "
                f"{places!r}"
            )
        if self.kind != "DOUBLE":
            raise ContractError(
                f"{self.name}: rounded is for a DOUBLE, and this is {self.kind}. A DECIMAL column "
                "says its decimals in its type, and a measure there is rounded to them"
            )
        if self.is_handed_on:
            raise ContractError(
                f"{self.name}: rounded goes with the word that works the value out. For a column "
                f"of the source say {{property: expression, value: {self.source_field}}} beside it"
            )

    @property
    def is_of_the_build(self) -> bool:
        """Whether it holds the id of the build that makes the row (buildid.py)."""
        return self.built_in_a_part or is_build_id(self.custom("expression"))

    @property
    def says(self) -> bool:
        """Whether a property says what it holds, and it is not the source's column of its name."""
        return any(self.custom(way) is not None for way in (*WAYS, "default", "sourceField"))

    @property
    def is_handed_on(self) -> bool:
        """Whether it holds the source's column, with at most something else where that is empty."""
        return all(self.custom(way) is None for way in WAYS)

    def _check_empty_part(self) -> None:
        if not self.may_be_empty:
            return
        if not _reason(self.custom("keyMayBeEmpty")) or not self.is_key or self.required:
            raise ContractError(
                f"{self.name}: keyMayBeEmpty gives a written reason, on a column of the "
                "primary key that is not required"
            )

    def _check_may_empty(self) -> None:
        why = self.custom("mayEmpty")
        filled = self.never_empty or (self.is_key and not self.may_be_empty)
        if why is not None and (not _reason(why) or filled):
            raise ContractError(
                f"{self.name}: mayEmpty gives a written reason, on a column that is neither "
                "required nor a part of the primary key"
            )

    def _check_expected(self) -> None:
        why = self.custom("expectedToChange")
        if why is not None and (not _reason(why) or self.is_key):
            raise ContractError(
                f"{self.name}: expectedToChange gives a written reason, on a column outside the "
                "primary key, since the key says which row is which"
            )

    def _check_enum(self) -> None:
        listed = [e.value for e in self.enum]
        if len(set(map(repr, listed))) != len(listed):
            raise ContractError(f"{self.name}: enum repeats a value")
        try:
            promises.check_listed(listed, self.logical, "enum")
        except ValueError as exc:
            raise ContractError(f"{self.name}: {exc}") from None
        _check_among(listed, self, f"{self.name}: enum")
        if any(str(e.label).strip() == "" for e in self.enum):
            raise ContractError(f"{self.name}: an enum label is empty")

    def _check_compared(self) -> None:
        """What compares its values with each other, or with those a contract lists."""
        words = ("primaryKey", "unique", "relationships", "enum")
        asked = [said for said in words if self.doc.get(said)]
        for rule in self.rules:
            asked += [m for m in ("duplicateValues",) if rule.metric == m]
            asked += [a for a in ("validValues",) if a in rule.arguments]
        if asked:
            compares_no_json(asked[0], self)

    def _check_date_format(self) -> None:
        layout = self.custom("dateFormat")
        if layout is not None and (
            self.kind != "DATE"
            or not _DATE_LAYOUT.fullmatch(str(layout))
            or not _names_a_day(str(layout))
        ):
            raise ContractError(
                f"{self.name}: dateFormat applies to DATE columns: a year (%Y, %y), %m, %b or %B "
                "and %d, each once, with plain separators between them, and a time of day if one "
                "is sent, with a fraction as %S.%f, %S.%g or %S.000. %M are minutes"
            )

    def _check_boolean_values(self) -> None:
        if self.custom("booleanValues") is None:
            return
        flags = self.flags
        if (
            self.kind != "BOOLEAN"
            or set(flags) != {"true", "false"}
            or not all(map(_codes, flags.values()))
            or set(flags["true"]) & set(flags["false"])
        ):
            raise ContractError(
                f"{self.name}: booleanValues gives a BOOLEAN disjoint true and false lists of "
                "codes as the publisher writes them, in quotes where one is no plain whole number"
            )

    def _check_missing_codes(self) -> None:
        if (codes := self.custom("missingCodes")) is not None and not _codes(codes):
            raise ContractError(
                f"{self.name}: missingCodes is a list of codes as the publisher writes them, "
                'such as ["NA", "-999"], in quotes where it is no plain whole number'
            )

    def _check_separator(self) -> None:
        mark = self.custom("thousandsSeparator")
        if mark is not None and (mark != "," or not is_number(self.kind)):
            raise ContractError(
                f'{self.name}: thousandsSeparator is ",", on a number column whose publisher '
                "writes 1,005 for a thousand and five"
            )

    def _check_leniency(self) -> None:
        """A column that may be missing or unreadable says so, and is not required."""
        absent = self.custom("mayBeAbsent")
        if absent not in (None, True) or (absent and self.required):
            raise ContractError(
                f"{self.name}: mayBeAbsent is true, on a column that is not required"
            )
        reason = self.custom("tolerateUnreadable")
        if reason is not None and (self.required or not str(reason).strip() or reason is True):
            raise ContractError(
                f"{self.name}: tolerateUnreadable gives a written reason, on a column that is not "
                "required"
            )


@dataclass(frozen=True, eq=False)
class Table:
    """One table of a contract, with what covenant.yaml says about its layer."""

    doc: Mapping[str, Any]
    contract: Mapping[str, Any]
    path: Path
    relative_path: str
    project: Project

    @property
    def id(self) -> str:
        return str(self.doc["name"])

    @property
    def version(self) -> str:
        return str(self.contract["version"])

    @property
    def contract_id(self) -> str:
        return str(self.contract["id"])

    @property
    def description(self) -> str:
        purpose = (self.contract.get("description") or {}).get("purpose")
        return str(self.doc.get("description") or purpose or self.contract.get("name") or self.id)

    @cached_property
    def columns(self) -> tuple[Column, ...]:
        parts = [one.get("values") for one in self.stacked or [] if isinstance(one, dict)]
        built = {
            name
            for values in parts
            for name, value in (values.items() if isinstance(values, dict) else ())
            if isinstance(value, dict) and is_build_id(value.get("expression"))
        }
        listed = [Column(p, p["name"] in built) for p in self.doc.get("properties") or []]
        if self.reads_text and any(c.custom("reasonFor") is not None for c in listed):
            from covenant import reasons  # which reads this module

            listed = reasons.in_one_cell(listed)
        return tuple(listed)

    @property
    def asks_whole_key(self) -> bool:
        """Whether the check of the key asks each part for a value, as it does unless the part may
        be empty: where `required` asks it of all of them, that is enough."""
        return not all(c.required for c in self.key)

    @cached_property
    def _by_name(self) -> dict[str, Column]:
        return {c.name: c for c in self.columns}

    def column(self, name: str) -> Column:
        if name not in self._by_name:
            raise ContractError(f"{self.id} has no column {name}")
        return self._by_name[name]

    @cached_property
    def key(self) -> tuple[Column, ...]:
        return tuple(sorted((c for c in self.columns if c.is_key), key=lambda c: c.key_position))

    @cached_property
    def customs(self) -> dict[str, Any]:
        return customs_of(self.contract) | customs_of(self.doc)

    def custom(self, key: str) -> Any:
        return self.customs.get(key)

    @property
    def layer(self) -> str:
        if self.is_seed or self.is_earlier:
            return "seed" if self.is_seed else EARLIER.dir
        return str(self.custom("layer") or "raw")

    @property
    def is_seed(self) -> bool:
        """A small list that the project keeps in Git (seeds.py)."""
        return self.custom("seed") is not None

    @property
    def is_earlier(self) -> bool:
        """What was served when a build began, which covenant itself brings in (served.py)."""
        return self.custom(served.MARK) is not None

    @property
    def is_raw(self) -> bool:
        return self.layer == "raw" and not self.is_export

    @property
    def is_export(self) -> bool:
        """A copy of a model that other code writes. load_tables checks it and leaves it out."""
        return self.custom("exportOf") is not None

    def severity(self, promise: str) -> Severity:
        """Of `primaryKey`, or `relationships`, the foreign keys declared on the table."""
        return _severity(self.customs, promise)

    @property
    def source(self) -> str | None:
        """The one model it is built from."""
        source = self.custom("source")
        if (earlier := served.asked(source)) is not None:
            return served.model(earlier)
        return None if source is None or isinstance(source, list) else str(source)

    @property
    def reached(self) -> dict[str, Any]:
        """What the contract names a model by: its `joins`, and the other table of its `pairs`."""
        given = (self.custom("joins"), self.custom("pairs"))
        return {k: v for one in given if isinstance(one, dict) for k, v in one.items()}

    @property
    def stacked(self) -> list[Any] | None:
        """The models whose rows it holds one below the other (stacked.py)."""
        source = self.custom("source")
        return source if isinstance(source, list) else None

    @property
    def hand_written(self) -> bool:
        made = self.is_raw or self.is_seed or self.is_earlier
        return not made and self.custom("source") is None and not self.calls_python

    @property
    def calls_python(self) -> bool:
        """Whether a function of the project's gives its rows (transform.py)."""
        return self.custom("transform") is not None

    @cached_property
    def is_python(self) -> bool:
        """A model in Python, on which dbt enforces no contract."""
        by_hand = self.hand_written and self.model_name in self.project.python_models
        return self.calls_python or by_hand

    @property
    def model_name(self) -> str:
        if (named := self.custom("dbtModel")) is not None:
            return str(named)
        return f"{self.project.config.raw.prefix}{self.id}" if self.is_raw else self.id

    @property
    def _home(self) -> RawLayer | Seeds | ModelLayer:
        """The settings of the layer that it stands in."""
        config = self.project.config
        if self.is_seed or self.is_earlier:
            return config.seeds if self.is_seed else EARLIER
        return config.raw if self.is_raw else config.layers[self.layer]

    @property
    def folder(self) -> str | None:
        """The folder under models/, or None for a layer that dbt does not build."""
        return self._home.dir

    @property
    def named_schema(self) -> str | None:
        """The schema covenant.yaml names for the layer. None is the one dbt's target names."""
        return self._home.schema_

    @property
    def schema(self) -> str:
        return self.named_schema or "main"

    @property
    def materialized(self) -> str | None:
        return "table" if isinstance(self._home, Seeds) else self._home.materialized

    @property
    def is_ephemeral(self) -> bool:
        """Whether it is never stored: dbt writes its SQL into what reads it (ephemeral.py)."""
        return self.materialized == EPHEMERAL

    @property
    def one_test_per_rule(self) -> bool:
        """Whether each rule has a dbt test of its own. One that is never stored has: only dbt can
        say which of its rules broke."""
        return self.project.config.tests_per == "rule" or self.is_ephemeral

    @property
    def constraints(self) -> bool:
        """Whether required columns are constraints too, which only a contract dbt enforces has."""
        asked = not isinstance(self._home, Seeds) and self._home.constraints
        return asked and not self.is_python

    @property
    def is_served(self) -> bool:
        return self.layer in self.project.config.build.served_layers

    @property
    def reports_only(self) -> bool:
        """Whether no rule of its ever decides if a build passes."""
        return self.custom("reportOnly") is not None

    def weighed(self, severity: Severity) -> Severity:
        """How a rule of its counts that covenant asks beside dbt, which knows the tag of a table
        that only reports: such a table is told of, and decides nothing."""
        return "warning" if self.reports_only else severity

    @property
    def is_read_from_files(self) -> bool:
        """A raw table that dbt builds nothing for: a model reads its typed files itself."""
        return self.is_raw and self.folder is None and self.project.config.raw.read == "typed"

    @property
    def files_sql(self) -> str:
        """The rows of a raw table's typed files, by the project's own macro or by covenant's."""
        if own := self.project.config.raw.macro:
            return f"{{{{ {own}('{self.id}') }}}}"
        kinds = ", ".join(f"{c.name!r}: {c.type!r}" for c in self.columns)
        absent = [repr(c.name) for c in self.columns if c.custom("mayBeAbsent")]
        last = f", may_be_absent=[{', '.join(absent)}]" if absent else ""
        return f"{{{{ {FILES_MACRO}('{self.id}', {{{kinds}}}{last}) }}}}"

    @property
    def reads_text(self) -> bool:
        raw = self.project.config.raw
        return self.is_raw and raw.read == "text" and raw.dir is not None

    @cached_property
    def expected_to_change(self) -> tuple[str, ...]:
        """The columns whose values move with every build, by the contract, and the fingerprint of
        a row's input: that one says nothing of the row that its other columns do not."""
        return tuple(
            c.name
            for c in self.columns
            if c.custom("expectedToChange") is not None
            or c.name == self.fingerprint
            or c.is_of_the_build
        )

    @property
    def fingerprint(self) -> str | None:
        """The column of an incremental table that holds the hash of what a row is made from."""
        given = self.custom("incremental")
        return (
            str(given["fingerprint"])
            if isinstance(given, dict) and "fingerprint" in given
            else None
        )

    @cached_property
    def moves(self) -> dict[str, Allowance]:
        """What the contract allows a new build to lose and to change, where it says so."""
        given = {name: self.custom(name) for name in MOVES}
        return {n: Allowance.read(n, value) for n, value in given.items() if value is not None}

    @cached_property
    def table_rules(self) -> tuple[Rule, ...]:
        return tuple(Rule(r) for r in self.doc.get("quality") or [])

    @cached_property
    def foreign_keys(self) -> tuple[tuple[tuple[str, str], ...], ...]:
        """The foreign keys declared on the table: (own column, table.column) pairs of each."""
        found = []
        for relation in self.doc.get("relationships") or []:
            sides = [relation[side] for side in ("from", "to")]
            own, to = ([_parent(e) for e in ([s] if isinstance(s, str) else s)] for s in sides)
            tables = [{end.partition(".")[0] for end in side} for side in (own, to)]
            if len(own) != len(to) or tables[0] != {self.id} or len(tables[1]) != 1:
                raise ContractError(
                    f"a foreign key goes from columns of {self.id} to as many of one other table"
                )
            names = [end.partition(".")[2] for end in own]
            compares_no_json("a foreign key", *map(self.column, names))
            found.append(tuple(zip(names, to, strict=True)))
        return tuple(found)

    def rules(self) -> list[tuple[Column | None, Rule]]:
        found: list[tuple[Column | None, Rule]] = [(None, r) for r in self.table_rules]
        for column in self.columns:
            found += [(column, r) for r in column.rules]
        return found

    # ------------------------------------------------------------------ checks

    def _check_required(self) -> None:
        """What covenant.yaml's `required` asks of the contract, the table and each rule."""
        required = self.project.config.required
        _check_fields("the contract", self.contract, required.contract)
        _check_fields("the table", self.doc, required.table)
        for _, rule in self.rules():
            _check_fields(rule.name, rule.doc, required.rule)
        if silent := [c.name for c in self.columns if not c.description]:
            raise ContractError(
                f"no description: {', '.join(silent)}. Only a column that is taken as it is from "
                "the table below has that one's"
            )
        for column in self.columns if self.is_raw else ():
            for name in required.raw_column:
                if column.custom(name) is None and not column.doc.get(name):
                    raise ContractError(f"{column.name}: no {name}")

    def _check_texts(self) -> None:
        refuse_templates({**self.contract, "schema": [self.doc], "file": self.relative_path})
        refuse_calls(c.name for c in self.columns)

    def _check_one_table(self) -> None:
        names = {self.id, self.contract_id, self.path.name.removesuffix(".odcs.yaml")}
        if len(self.contract["schema"]) != 1 or len(names) != 1:
            raise ContractError(
                "a contract holds one table, and the file, the contract's id and the table "
                "share one name"
            )

    def check(self) -> None:
        """Everything the official schema does not ask that this library needs to hold."""
        config = self.project.config
        if not re.fullmatch(NAME, self.id):
            raise ContractError("a table name is snake_case")
        if self.id == "object":
            raise ContractError("in a quality rule {object} is the table itself: name it otherwise")
        self._check_texts()
        if not self.columns:
            raise ContractError("the table lists no properties")
        names = [c.name for c in self.columns]
        if len({n.lower() for n in names}) != len(names):
            raise ContractError("two columns share a name")
        self._check_name()
        self._check_required()
        if config.one_table_per_contract:
            self._check_one_table()
        self._check_customs(set(config.custom_properties))
        for column in self.columns:
            column.check()
        if any(c.custom("reasonFor") is not None for c in self.columns):
            from covenant import reasons  # which reads this module

            reasons.check_said(self)
        self._check_key()
        made = {"primaryKey": self.key, "relationships": self.foreign_keys}
        _check_promises("", self.customs, made)
        self._check_softened_key()
        self._check_rules()
        self._check_moves()
        self._check_no_copy()
        self._check_incremental()
        self._check_reports()
        if self.is_export:
            self._check_export()
            return
        if stray := [c.name for c in self.columns if c.custom("notInModel") is not None]:
            raise ContractError(f"{stray[0]}: notInModel belongs to a table with exportOf")
        if self.is_seed:
            self._check_seed()
        elif self.is_raw:
            self._check_raw()
        else:
            self._check_model(names)

    def _check_name(self) -> None:
        if self.is_export:
            return
        if self.custom("dbtModel") is not None and not re.fullmatch(NAME, self.model_name):
            raise ContractError("dbtModel is the snake_case name of a dbt model")
        if self.is_raw or self.is_seed:
            return
        layers = self.project.config.layers
        if self.layer not in layers:
            raise ContractError(f"covenant.yaml has no layer {self.layer}")
        if not self.model_name.startswith(prefix := layers[self.layer].prefix):
            raise ContractError(f"a {self.layer} table starts {prefix}")

    def _check_customs(self, declared: set[str]) -> None:
        unknown = set(self.customs) - TABLE_PROPERTIES - declared
        for column in self.columns:
            unknown |= set(column.customs) - COLUMN_PROPERTIES - declared
            # covenant reads none of its own inside a column.
            unknown |= {name for part in column.parts for name in part.customs} - declared
        for _, rule in self.rules():
            unknown |= set(customs_of(rule.doc)) - {"listsBroken"} - declared
        if unknown:
            raise ContractError(
                f"unknown customProperties {', '.join(sorted(unknown))}; list the ones your own "
                "code reads under custom_properties in covenant.yaml"
            )
        words = self.project.config.metadata_properties
        if taken := sorted(word for word in words if not may_be_metadata(word)):
            raise ContractError(
                f"metadata_properties in covenant.yaml names {', '.join(taken)}. A change to a "
                "word that covenant reads is no change of words alone; name your own, each in full"
            )
        both = declared & {*WAYS, *AFTER} if not self.is_raw else set()
        for column in self.columns:
            if clash := both & set(column.customs):
                raise ContractError(
                    f"{column.name}: {min(clash)} is covenant's word in a model, and "
                    "custom_properties in covenant.yaml declares it as your own; give yours "
                    "another name"
                )

    def _check_key(self) -> None:
        positions = [c.key_position for c in self.key]
        if positions != list(range(1, len(positions) + 1)):
            raise ContractError("primaryKeyPosition must run 1, 2, ...")
        why = self.custom("noKey")
        if why is not None and (self.key or self.custom("grain") is not None or not _reason(why)):
            raise ContractError(
                "noKey gives a written reason, on a table with neither a primaryKey nor a grain"
            )
        if not self.key and set(self.expected_to_change) == set(self._by_name):
            raise ContractError(
                "expectedToChange on every column of a table without a primary key leaves nothing "
                "to compare two builds by"
            )

    def _check_softened_key(self) -> None:
        """The key's own check holds a column that is all of it unique, whatever that one says."""
        if len(self.key) != 1 or self.severity("primaryKey") != "error":
            return
        (column,) = self.key
        if column.severity("unique") != "error":
            raise ContractError(
                f"{column.name}: promises softens unique, and the column is the whole primary "
                "key, whose check holds it unique all the same. Soften primaryKey, in the table's "
                "own promises"
            )

    def _check_no_copy(self) -> None:
        why = self.custom("keepNoCopy")
        copied = self.is_served or self.custom("incremental") is not None
        if why is not None and not (_reason(why) and copied):
            raise ContractError(
                "keepNoCopy gives a written reason, on a served or an incremental table: others "
                "are never copied"
            )

    def _check_incremental(self) -> None:
        if self.custom("incremental") is None or self.is_raw or self.is_export:
            return
        if self.reports_only:
            raise ContractError("a table that only reports is of its build, so it can't keep rows")
        if not self.key:
            raise ContractError("an incremental table has a primary key, to say which row is which")
        if self.fingerprint is None:
            return
        column = self.column(self.fingerprint)
        if column.kind != "VARCHAR" or not column.never_empty or column.is_key:
            raise ContractError(
                f"{column.name}: the fingerprint of an incremental table is a VARCHAR, required, "
                "and no part of the key"
            )
        if column.customs:
            raise ContractError(
                f"{column.name}: covenant fills the fingerprint, so no other property goes with it"
            )

    def _check_reports(self) -> None:
        if not self.reports_only:
            return
        if self.is_served or not _reason(self.custom("reportOnly")):
            raise ContractError(
                "reportOnly gives a written reason, on a table that is not served: what is served "
                "has to hold"
            )
        if self.project.config.build.report_only is None:
            raise ContractError(
                "reportOnly needs build.report_only in covenant.yaml, the dbt tag of what runs "
                "after the tests"
            )

    def _check_moves(self) -> None:
        emptied = [f"mayEmpty on {c.name}" for c in self.columns if c.custom("mayEmpty")]
        if (given := [*self.moves, *emptied]) and not self.is_served:
            raise ContractError(
                f"{', '.join(given)} is for a served table, since only those are compared "
                "with the build before (build.served_layers)"
            )

    def _check_rules(self) -> None:
        rules = self.rules()
        for _, rule in rules:
            rule.check()
        if len({rule.name for _, rule in rules}) != len(rules):
            raise ContractError("quality rule names repeat")
        for column, rule in rules:
            if column is not None and rule.is_covenants:
                raise ContractError(
                    f"{column.name}: {rule.name}: engine covenant runs a band of the table, and "
                    f"nothing would run it here: put it on the table, with `of: {column.name}`"
                )
            if rule.kind != "library":
                continue
            if column is None:
                self._check_table_metric(rule)
            else:
                rule.check_on(column)

    def _check_table_metric(self, rule: Rule) -> None:
        if rule.metric in ("nullValues", "missingValues", "invalidValues"):
            raise ContractError(f"{rule.name}: {rule.metric} is a column rule")
        listed = rule.arguments.get("properties") or []
        if rule.metric == "duplicateValues" and not (listed and set(listed) <= set(self._by_name)):
            raise ContractError(f"{rule.name}: a table duplicateValues lists properties")
        compares_no_json(f"{rule.name}: duplicateValues", *map(self.column, listed))

    def _check_export(self) -> None:
        """What only a model can say, or a build check, is said in its model's contract."""
        own = ("layer", "dbtModel", "promises", "reportOnly", "seed", "noKey")
        named = (*own, *RAW_ONLY, *MODEL_ONLY)
        idle = [name for name in named if self.custom(name) is not None]
        idle += ["relationships"] if self.foreign_keys else []
        for column in self.columns:
            idle += [f"{column.name}.{n}" for n in column.customs if n in COLUMN_PROPERTIES]
            if (why := column.custom("notInModel")) is not None:
                idle.remove(f"{column.name}.notInModel")
                if not _reason(why):
                    raise ContractError(f"{column.name}: notInModel gives a written reason")
        idle += [rule.name for _, rule in self.rules() if rule.runs_here or rule.is_covenants]
        if idle:
            raise ContractError(
                f"{', '.join(idle)}: nothing here builds or measures an export; say it in the "
                f"contract of {self.custom('exportOf')}"
            )

    def against(self, model: "Table") -> list[str]:
        """How an export differs from the model it says it is a copy of."""
        own = {c.name: c for c in self.columns if c.custom("notInModel") is None}
        there = {c.name: c for c in model.columns}
        found = [
            f"{c.name} says notInModel, and {model.id} has it"
            for c in self.columns
            if c.name not in own and c.name in there
        ]
        kinds = {name: c.kind for name, c in own.items()}
        found += differences(
            kinds, {name: c.kind for name, c in there.items()}, model.id, in_a_file=True
        )
        for name in (n for n in own if n in there):
            for promise in _COPIED:
                asked, given = (_asks(side[name].doc.get(promise)) for side in (own, there))
                if asked and asked != given:
                    found.append(
                        f"{name} promises {promise}, and {model.id} promises another or none"
                    )
        return found

    def _check_raw(self) -> None:
        for name in MODEL_ONLY:
            if self.custom(name) is not None:
                raise ContractError(f"{name} belongs to a model contract, with a layer")
        for column in self.columns:
            # A name that the project declared as its own says there what its own code reads.
            words = {*WAYS, "via", *AFTER} - set(self.project.config.custom_properties)
            if set(column.customs) & words:
                raise ContractError(f"{column.name}: raw columns are not derived")
        self._check_latest_by()
        if self.project.config.raw.read == "typed":
            self._check_typed()
        elif not self.reads_text:
            self._check_separates_text()
        if self.reads_text and not (self.custom("catalogSource") and self.custom("member")):
            raise ContractError("a raw contract names its catalogSource and member")

    def _check_separates_text(self) -> None:
        """Of a table that covenant types nothing of, nothing would take the commas out."""
        for column in self.columns:
            if column.custom("thousandsSeparator") is not None:
                raise ContractError(
                    f"{column.name}: thousandsSeparator reads a publisher's text, and with "
                    "raw.dir: null covenant reads none. Take it out"
                )

    def _check_seed(self) -> None:
        """A list in Git has no layer and no publisher, and nothing is worked out in it."""
        named = ("layer", "reportOnly", *RAW_ONLY, *MODEL_ONLY)
        idle = [name for name in named if self.custom(name) is not None]
        idle += [f"{c.name}.{n}" for c in self.columns for n in c.customs if n in _NOT_IN_A_SEED]
        if idle:
            raise ContractError(
                f"{', '.join(idle)}: a seed is a file of the project's own, read as it is. Work "
                "with its rows in a model that has it as its source"
            )
        if not _FILE.fullmatch(str(self.custom("seed"))):
            raise ContractError(
                f"seed names a CSV in the folder {self.project.config.seeds.files}, as in "
                f"{self.id}.csv"
            )

    def _check_latest_by(self) -> None:
        latest = self.custom("latestBy")
        if latest is None:
            return
        if not isinstance(latest, str):
            raise ContractError(f"latestBy names one column, not {latest!r}")
        self.column(latest)
        if not self.key:
            raise ContractError("latestBy keeps one row per primary key; declare the key")
        if empty := [c.name for c in self.key if not c.never_empty]:
            raise ContractError(
                f"latestBy would take all rows without {' or '.join(empty)} for one, and keep "
                "one: a key column is required"
            )

    def _check_typed(self) -> None:
        for column in self.columns:
            for name in ("sourceField", *READING):
                # What a list or an object holds is still judged, so leniency means something.
                kept = name == "tolerateUnreadable" and bool(column.parts)
                # covenant's own reader makes it empty, and a project's macro may not.
                kept = kept or (name == "mayBeAbsent" and self.project.config.raw.macro is None)
                if column.custom(name) is not None and not kept:
                    raise ContractError(
                        f"{column.name}: {name} reads a publisher's text, and with raw.read: typed "
                        "the files carry their own names and types"
                    )

    def _check_model(self, names: list[str]) -> None:
        self._check_reads_no_text()
        if self.calls_python:
            from covenant import transform  # which reads this module

            transform.check(self)
            return
        if self.hand_written:
            if derivations := self._derivations():
                raise ContractError(
                    f"{', '.join(derivations)}: only a contract with a source is generated"
                )
            return
        if self.stacked is not None:
            self._check_stacked()
            return
        source = self.custom("source")
        if isinstance(source, dict) and not served.is_sound(source):
            raise ContractError(
                "source is a model, a list of parts, or {served: <a served table>}, with "
                "mayBeGone: <why> where the build can do without its copy"
            )
        grain = self.custom("grain")
        if grain is not None and not (isinstance(grain, list) and {*map(str, grain)} <= {*names}):
            raise ContractError(
                "grain lists columns of this table that rows are rolled up to, or none, as [], "
                "for one row of the whole source"
            )
        compares_no_json("grain", *map(self.column, map(str, grain or ())))
        self._check_derived(grain)
        self._check_words(grain)
        left = self.custom("leavesOut")
        if left is not None and (
            not isinstance(left, list)
            or not all(isinstance(name, str) for name in left)
            or self.custom("history") is not None
        ):
            raise ContractError(
                "leavesOut lists the columns of the source that this table does without, or none, "
                "as []. A history takes all that it needs"
            )

    def _check_reads_no_text(self) -> None:
        for name in RAW_ONLY:
            if self.custom(name) is not None:
                raise ContractError(f"{name} belongs to a raw contract")
        for column in self.columns:
            for name in READING:
                if column.custom(name) is not None:
                    raise ContractError(f"{column.name}: {name} reads raw text, not a model")

    def _check_stacked(self) -> None:
        from covenant import buildid, stacked  # which read this module

        stacked.check(self)
        buildid.check(self)
        if idle := self._derivations() + [c.name for c in self.columns if c.says]:
            raise ContractError(
                f"{', '.join(dict.fromkeys(idle))}: a table of several sources only puts their "
                "rows one below the other; do the rest in a model that reads it"
            )

    def _derivations(self) -> list[str]:
        derived = [
            c.name for c in self.columns if not c.is_handed_on or c.custom("default") is not None
        ]
        return [n for n in DERIVES if self.custom(n) is not None] + derived

    def _check_words(self, grain: list[str] | None) -> None:
        """One model does one step, so what asks for two is two models."""
        from covenant import asof, buildid, joins, keep, latest, pairs  # which read this module

        for one in (latest, buildid, keep, pairs, joins, asof):
            one.check(self)
        rows = [name for name in _ROWS if self.custom(name) is not None]
        if len(rows) > 1:
            raise ContractError(f"{' and '.join(rows)} both decide the rows; use two models")
        rows += ["asofJoin"] if self.custom("asofJoin") is not None else []
        for column in self.columns:
            _check_step(column, rows, grain)

    def _check_derived(self, grain: list[str] | None) -> None:
        derived = self.custom("derivedOutput")
        if derived is None:
            return
        if (
            not isinstance(derived, dict)
            or set(derived) != {"reason", "reviewed", "minimumRows"}
            or not str(derived["reason"]).strip()
            or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", str(derived["reviewed"]))
            or type(derived["minimumRows"]) is not int
            or derived["minimumRows"] < 10
        ):
            raise ContractError(
                "derivedOutput gives a reason, a reviewed date (YYYY-MM-DD) and minimumRows of "
                "at least 10"
            )
        if not self.is_served or grain is None:
            raise ContractError("derived output is a served table with a grain")
        for column in self.columns:
            _check_figure(column, column.name in grain)


def _check_figure(column: Column, in_grain: bool) -> None:
    """Of a derived output."""
    if column.custom("from") is not None:
        raise ContractError(f"{column.name}: derived output takes nothing")
    if column.custom("default") is not None:
        raise ContractError(f"{column.name}: derived output leaves a small figure empty")
    if in_grain and column.logical == "number":
        raise ContractError(f"{column.name}: derived output is not grouped by a number")
    if not in_grain:
        pooled(column)


def one_row_per_key(target: Table) -> None:
    """Refuse a table in which a key may be there twice: its build only warns of that, and nothing
    in the way it is made rules it out."""
    if target.is_read_from_files:
        raise ContractError(
            f"{target.id} is read from its files and stands in no table, so nothing tests its key: "
            "two rows could share it. Read it in a model of its own first"
        )
    if target.key and not is_sure_of_its_key(target):
        raise ContractError(
            f"{target.id} promises its primary key as a warning, so a key may be there twice: a "
            "join to it would give a row twice, and two rows would tie in an order by it. Take the "
            "key's promise out of promises there, or join a model that keeps the latest row of each"
        )


def is_sure_of_its_key(table: Table) -> bool:
    """Whether a table has a primary key, and no build is served in which one is there twice."""
    if table.is_read_from_files:  # no table holds its rows, so no test asks for the key
        return False
    return bool(table.key) and (table.severity("primaryKey") == "error" or _made_unique(table))


def _made_unique(table: Table) -> bool:
    """Whether a `grain` or a `latest` gives one row for each value of the key, or of a part."""
    key = {c.name for c in table.key}
    if (grain := table.custom("grain")) is not None:
        return {*grain} <= key
    latest = table.custom("latest")
    if not isinstance(latest, dict):
        return False
    as_it_is = [c for c in table.key if c.is_handed_on and c.custom("default") is None]
    return {*latest["key"]} <= {c.source_field for c in as_it_is}


def pooled(column: Column) -> str | None:
    """The column whose values a figure of a derived output pools, or None where that says nothing:
    it counts rows, or gives the last of the days or times, one row's however many have one."""
    from covenant.words import text as worked_out  # which reads this module

    text = (worked_out(column) or "").strip()
    last = column.logical in ("date", "timestamp") and _LAST.fullmatch(text)
    if last or text.lower() == "count(*)":
        return None
    found = _POOLED.fullmatch(text) or _SQUARES.fullmatch(text)
    if found is None:
        raise ContractError(
            f"{column.name}: {text or 'a column taken as it is'} may be a single row's. A figure "
            "of derived output is count(*), a count, sum or avg of one column, its sum of squares "
            "sum(x * x), or the max of a day or a time"
        )
    return found[1]


def _check_step(column: Column, rows: list[str], grain: list[str] | None) -> None:
    """That a column is worked out in the same step as its table's rows. `rows` are the words that
    decide or change those."""
    beside = [n for n in ("previous", "next") if column.custom(n) is not None]
    if beside and rows:
        raise ContractError(
            f"{column.name}: {beside[0]} looks among the rows of the source, which {rows[0]} "
            "changes; use two models"
        )
    if column.custom("measure") is not None and (grain is None or column.name in grain):
        raise ContractError(
            f"{column.name}: measure is one figure of a group, on a table with a grain and outside "
            "it"
        )
    before = [n for n in ("mapped", "matching", "default") if column.custom(n) is not None]
    if before and grain is not None and (column.name in grain or before != ["default"]):
        raise ContractError(
            f"{column.name}: {before[0]} is worked out before rows are grouped, so it belongs in "
            "the model before"
        )


Tables = dict[str, Table]


def model_named(tables: Tables, name: str | None) -> Table:
    """The table of a dbt model, named by the model or by its contract. The model's name comes
    first: with dbtModel it may be another contract's."""
    found = next((t for t in tables.values() if t.model_name == name), None)
    if found is None and (found := tables.get(str(name))) is None:
        raise ContractError(f"No contract defines model {name}")
    return found


def read_contract(path: Path) -> dict[str, Any]:
    document: dict[str, Any] = read_yaml(path)
    if limited := handed_on.limits_without_type(document):
        raise ContractError(
            f"{path.name}: {', '.join(limited)}: a column with logicalTypeOptions says its type "
            "here, since ODCS reads the options by it"
        )
    conform("odcs", document, path.name)
    return document


def _physical(doc: Mapping[str, Any]) -> str:
    return str(doc.get("physicalType") or "table").lower()


def tables_in(document: Mapping[str, Any], path: Path, project: Project) -> list[Table]:
    """The tables a contract declares, not yet checked. A file or a topic is declared too, but is
    no table dbt reads. A type that is none of these may be a table misspelt."""
    listed = document.get("schema") or []
    if unknown := {_physical(doc) for doc in listed} - {*TABLES, *NO_TABLES}:
        raise ContractError(
            f"{project.relative(path)}: physicalType {', '.join(sorted(unknown))} is neither "
            f"{' nor '.join(TABLES)}, nor one of what is no table: {', '.join(sorted(NO_TABLES))}"
        )
    return [
        Table(doc, document, path, project.relative(path), project)
        for doc in listed
        if _physical(doc) in TABLES
    ]


def left_out(project: Project) -> list[str]:
    """What the contracts declare that is no table, so nothing here checks it."""
    return [
        f"{doc['name']} ({doc['physicalType']})"
        for path in project.contract_paths()
        for doc in read_yaml(path).get("schema") or []
        if _physical(doc) not in TABLES
    ]


def _unread(project: Project, paths: Iterable[Path]) -> list[str]:
    """Contract files in the contracts' folders that no pattern of covenant.yaml takes in, and the
    files it names that aren't there. A file named without a * says nothing of its folder: another
    project of this repository may hold the rest."""
    patterns = project.config.contracts
    folders = {p.partition("*")[0].rpartition("/")[0] for p in patterns if "*" in p}
    absent = [p for p in patterns if "*" not in p and not (project.root / p).is_file()]
    files = {
        path
        for folder in folders
        if folder
        for path in (project.root / folder).rglob("*.odcs.y*ml")
    }
    return [
        *(f"{name}: no such file, and covenant.yaml names it under contracts:" for name in absent),
        *(
            f"{project.relative(path)}: no pattern under contracts: takes this file in"
            for path in sorted(files - set(paths))
        ),
    ]


# What the tables of a few projects were made of, by all that decided them (_decides).
_Parts = list[tuple[Mapping[str, Any], Mapping[str, Any], Path, str]]
_KNOWN: dict[Hashable, _Parts] = {}
_MOST_KNOWN = 4


def load_tables(project: Project) -> Tables:
    """Every table of every contract by name, raw ones first. Every fault is named at once.

    Contracts that were read and held before in this process are not judged again while every byte
    that decides them is the same. Each caller has tables of its own, to change as it likes."""
    decides = _decides(project)
    if (parts := _KNOWN.get(decides)) is None:
        tables = _read_tables(project)
        parts = [(t.doc, t.contract, t.path, t.relative_path) for t in tables.values()]
        # Not if a file was saved between the two: what was read may be neither.
        if _decides(project) == decides:
            for oldest in list(_KNOWN)[: -(_MOST_KNOWN - 1)]:
                _KNOWN.pop(oldest, None)
            _KNOWN[decides] = deepcopy(parts)
        return tables
    made = (Table(*part, project) for part in deepcopy(parts))
    return {table.id: table for table in made}


def _decides(project: Project) -> Hashable:
    """All that the tables of a project follow from: covenant.yaml as it was read, each contract
    file by its content, those that no pattern takes in, and the macros of its rules."""
    paths = project.contract_paths()
    return (
        project.root,
        repr(project.config),
        tuple((p, project.relative(p), hashlib.sha256(p.read_bytes()).digest()) for p in paths),
        tuple(_unread(project, paths)),
        project.rules.macros() if project.config.rules else None,
    )


def _read_tables(project: Project) -> Tables:
    found: Tables = {}
    faults: list[str] = []
    paths = project.contract_paths()
    if not paths:
        raise ContractError(f"no contract matches {', '.join(project.config.contracts)}")
    faults += _unread(project, paths)
    declared = list(_declared(project, paths, faults))
    excluded = _excluded(project, declared, faults)
    copies: Tables = {}
    for table in declared:
        if table in excluded:
            continue
        held = copies if table.is_export else found
        try:
            table.check()
            if table.id in held:
                raise ContractError(
                    f"the table is in two contracts, this and {held[table.id].relative_path}. If "
                    "one is a copy, its contract says exportOf; if they are two models, rename one "
                    "table and name its model under dbtModel"
                )
        except ContractError as exc:
            faults.append(f"{table.relative_path}, {table.id}: {exc}")
        held[table.id] = table
    faults += _not_copies(copies, found) if not faults else []
    if not faults:
        faults = taken_out.faults(found)
        earlier, more = served.made(found)
        faults += more
        found |= earlier
    if faults:
        raise ContractError("\n".join(faults))
    _check_models(found.values())
    return dict(sorted(found.items(), key=lambda item: not item[1].is_raw))


def _excluded(project: Project, declared: list[Table], faults: list[str]) -> set[Table]:
    """The tables exclude_tables names, each by its name, or by its contract's id and its name."""
    found: set[Table] = set()
    for name in project.config.exclude_tables:
        fits = [t for t in declared if name in (t.id, f"{t.contract_id}.{t.id}")]
        if not fits:
            faults.append(f"exclude_tables names no table: {name}")
        if len(fits) > 1:
            named = " or ".join(f"{t.contract_id}.{t.id}" for t in fits)
            faults.append(
                f"exclude_tables: {name} is in {' and '.join(t.relative_path for t in fits)}. Say "
                f"which: {named}"
            )
        found |= {*fits}
    return found


def _not_copies(copies: Tables, tables: Tables) -> list[str]:
    """What is wrong with each export: its model has no contract, or it is no copy of it."""
    models = {**tables, **{t.model_name: t for t in tables.values()}}
    found = []
    for copy in copies.values():
        model = models.get(name := str(copy.custom("exportOf")))
        wrong = copy.against(model) if model else [f"exportOf: no contract describes {name}"]
        if model and model.is_ephemeral:
            wrong = [f"exportOf: {name} is never stored, so there is no file of it either"]
        found += [f"{copy.relative_path}, {copy.id}: {what}" for what in wrong]
    return found


def _filled(project: Project, documents: dict[str, dict[str, Any]]) -> handed_on.Full:
    return handed_on.full(documents, project.config.raw.prefix)


def every_table(project: Project) -> list[Table]:
    """Every table of every contract, those that exclude_tables names and exports too. load_tables
    has said by now what is wrong with a file."""
    paths = {project.relative(path): path for path in project.contract_paths()}
    held = _filled(project, {name: read_yaml(path) for name, path in paths.items()})
    return [
        table
        for name, document in held.documents.items()
        for table in tables_in(document, paths[name], project)
    ]


def _declared(project: Project, paths: Iterable[Path], faults: list[str]) -> Iterator[Table]:
    """Each table of each contract, its columns with what they take over from the table below. A
    contract that cannot be read is added to `faults`, and so is one with another's id, which is how
    a product and a person name it."""
    ids: dict[str, str] = {}
    read: dict[str, tuple[Path, dict[str, Any]]] = {}
    for path in paths:
        try:
            document = read_contract(path)
            other = ids.setdefault(str(document["id"]), project.relative(path))
            if other != project.relative(path):
                faults.append(f"{project.relative(path)}: {other} has the id {document['id']} too")
            read[project.relative(path)] = path, document
        except ValueError as exc:
            faults.append(str(exc))
    held = _filled(project, {name: document for name, (_, document) in read.items()})
    faults += [f"{name}, {why}" for name, listed in held.faults.items() for why in listed]
    for name in (
        name for name in read if name not in held.faults
    ):  # those would lack what they took over
        try:
            yield from tables_in(held.documents[name], read[name][0], project)
        except ValueError as exc:
            faults.append(str(exc))


def _check_models(tables: Iterable[Table]) -> None:
    names: dict[str, str] = {}
    for table in tables:
        other = names.setdefault(table.model_name, table.id)
        if other != table.id:
            raise ContractError(f"{table.id} and {other} are both the model {table.model_name}")


def stale(built: Mapping[str, str], needed: Iterable[Table]) -> list[str]:
    """Each table a build made under a contract version that no longer describes its rows.

    Only a change to metadata takes a patch bump (change_classes.yaml, held by `covenant
    versions`), so a build made under another major or minor version, or before the contract
    existed, has to be made again."""
    return [
        f"{t.id} {built.get(t.id, 'none')} is now {t.version}"
        for t in needed
        if built.get(t.id, "").split(".")[:2] != t.version.split(".")[:2]
    ]


def named_sources(tables: Tables) -> set[str]:
    """The catalog's sources that contracts name."""
    named = (table.custom("catalogSource") for table in tables.values())
    return {str(source) for source in named if source}


def raw_sources(tables: Tables) -> list[str]:
    return sorted({t.custom("catalogSource") for t in tables.values() if t.reads_text})


def not_run(tables: Iterable[Table]) -> list[str]:
    """Rules a contract holds that this library does not run (types custom and text)."""
    return [
        f"{table.id}.{rule.name}"
        for table in tables
        for _, rule in table.rules()
        if not (rule.runs_here or rule.is_covenants)
    ]


def unbuilt(tables: Iterable[Table]) -> list[str]:
    """Rules that would run, on a table that dbt builds nothing for (`dir: null`). Nothing asks
    them: a load is asked only the rules of tables that dbt builds."""
    return [
        f"{table.id}.{rule.name}"
        for table in tables
        if table.folder is None and not table.is_export
        for _, rule in table.rules()
        if rule.runs_here or rule.is_covenants
    ]


def same_kind(table: Table, own: str, parent: Table, theirs: str) -> None:
    """Refuse a foreign key whose two columns DuckDB would only compare after a cast, which makes
    2.4 the shelf 2."""
    one, other = table.column(own).kind, parent.column(theirs).kind
    if not compared_exactly(one, other):
        raise ContractError(
            f"{own} is {one}, and {parent.id}.{theirs}, which it names, is {other}. A "
            "key is compared as it is, and not after a cast: give both one type"
        )
