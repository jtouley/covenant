"""What a column works out has to be there for what stands below it: an `expression` or `keep`.

DuckDB reads such a name as the SQL of the column, once more. That goes for most of it, and it is
worked out once. It refuses the name of what may stop the build (`mapped` without `otherwise`) and
of what looks into another model (`matching`), and works the latter out twice where it is written
twice. So those two are worked out beside the row, and read from there, in a model that reads them:

    mapped      cross join (select case ... end as __made_status) as made
    matching    left join (select distinct ..., true as __j1_there from ...) as j1 on ...

What still can't be read, as a figure of a figure, is found by DuckDB on empty tables before
anything is written (`check`).
"""

import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import cache
from typing import Any

import duckdb

from covenant import latest, words
from covenant.contracts import Column, ContractError, Table, Tables, model_named
from covenant.incremental import PENDING, incremental_of
from covenant.settings import asked_of_dbt
from covenant.sqlread import cursor, parsed
from covenant.sqltext import quote
from covenant.sqltree import columns, function, walk
from covenant.staging import META

_REF = re.compile(r"\{\{ ref\('(\w+)'\) \}\}")
_PLACE = re.compile(r"^LINE \d+:.*", re.DOTALL | re.MULTILINE)


@dataclass(frozen=True)
class Query:
    """A model in its parts: the SQL of each column, and what stands behind them. With `distinct`,
    rows that are the same are one. `beside` is what a column has worked out next to the row, and
    `made` the SQL of each such column, by this table's name for it."""

    selects: Mapping[str, str]
    behind: list[str]
    distinct: bool = False
    beside: tuple[str, ...] = ()
    made: Mapping[str, str] = field(default_factory=dict)

    def sql(self, columns: Iterable[str]) -> str:
        made = selected({name: self.selects[name] for name in columns})
        return "\n".join(["select distinct" if self.distinct else "select", made, *self.behind])


def selected(columns: Mapping[str, str]) -> str:
    """Each column under its name, unless it has that name where it stands."""
    return ",\n".join(
        f"  {made}" if made == f"given.{quote(name)}" else f"  {made} AS {quote(name)}"
        for name, made in columns.items()
    )


@cache
def _aggregates() -> frozenset[str]:
    """What DuckDB works out of several rows."""
    asked = "select function_name from duckdb_functions() where function_type = 'aggregate'"
    with cursor() as connection:
        return frozenset(name for (name,) in connection.execute(asked).fetchall())


def _bare(tree: Any, inside: bool, hidden: frozenset[str]) -> Iterator[str]:
    """The names that stand without a table, but those of a lambda and, where `inside` says that no
    other column could stand there, those inside an aggregate."""
    if isinstance(tree, list):
        for part in tree:
            yield from _bare(part, inside, hidden)
        return
    if not isinstance(tree, dict) or (inside and function(tree) in _aggregates()):
        return
    if tree.get("class") == "LAMBDA":
        hidden |= {name for c in columns(tree["lhs"]) for name in c["column_names"]}
    if (first := str((tree.get("column_names") or [""])[0])) and first not in hidden:
        yield first.lower()
    for part in tree.values():
        yield from _bare(part, inside, hidden)


def check_one_row(table: Table) -> None:
    """Refuse `grain: []` where no column is a figure: DuckDB would then give a row for each row."""
    if table.custom("grain") != []:
        return
    said = (words.text(column) for column in table.columns)
    texts = [table.project.rules.expanded(text) for text in said if text]
    figures = (part for text in texts for part in walk(parsed(f"select {text}")))
    if not any(p.get("class") == "FUNCTION" and function(p) in _aggregates() for p in figures):
        raise ContractError(
            "grain: [] is one row for the whole table, so at least one column is a figure over all "
            "rows, by a measure or an aggregate, and the others are figures or fixed values"
        )


def check_names(table: Table, source: Table) -> None:
    """Refuse a name that is the source's column and another value of this table: DuckDB takes the
    source's, and the reader may take the one above."""
    theirs = {c.name.lower() for c in source.columns}
    anew = {c.name.lower(): c.name for c in table.columns if c.name.lower() in theirs}
    anew = {name: own for name, own in anew.items() if not _is_the_same(table.column(own))}
    built = {c.name.lower(): c.name for c in (*source.columns, *table.columns) if c.is_of_the_build}
    for column in table.columns:
        text = column.custom("expression")
        if not text or not (anew or built):
            continue
        if named := set(_bare(parsed(f"select {text}"), False, frozenset())) & {*built}:
            raise ContractError(
                f"{column.name} reads {built[min(named)]}, the id of the build, which is another "
                "in each: nothing is worked out of it"
            )
        grouped = table.custom("grain") is not None
        read = set(_bare(parsed(f"select {text}"), grouped, frozenset()))
        if both := [own for name, own in anew.items() if name in read and own != column.name]:
            raise ContractError(
                f"{column.name} reads {both[0]}, which is a column of {source.id} and another "
                f"value in this table. Write src.{both[0]} for the one of {source.id}, or give "
                "this table's another name to read that"
            )


def _is_the_same(column: Column) -> bool:
    alike = column.source_field.lower() == column.name.lower()
    return alike and column.is_handed_on and column.custom("default") is None


def read_by(column: Column, table: Table, source: Table) -> list[str]:
    """The columns of its own table that an expression or `mapped` reads: a name is the source's
    first."""
    theirs = {c.name.lower() for c in source.columns}
    if column.custom("mapped") is not None:
        of = column.source_field.lower()
        return [c.name for c in table.columns if c.name.lower() == of and of not in theirs]
    text = column.custom("expression")
    if not text:
        return []
    own = {c.name.lower(): c.name for c in table.columns if c.name.lower() not in theirs}
    named = (part.get("column_names") or [] for part in walk(parsed(f"select {text}")))
    found = {own.get(str(names[0]).lower()) for names in named if len(names) == 1}
    return [c.name for c in table.columns if c.name in found]


def read_again(table: Table, source: Table) -> set[str]:
    """The columns that something in their own table reads."""
    kept = {name for _, name in words.rules({"where": table.custom("keep") or []})}
    kept |= {*latest.own_names(table, source)}
    return kept.union(*(read_by(column, table, source) for column in table.columns))


class Beside:
    """What is worked out from the row, beside it, for each column that is read again."""

    def __init__(self, read: set[str]) -> None:
        self.read = read
        self.made: dict[str, str] = {}
        self.of: dict[str, str] = {}  # the same, by the name of the column

    def take(self, column: Column, sql: str) -> str:
        name = quote(f"__made_{column.name}")
        self.made[name] = self.of[column.name] = sql
        return f"made.{name}"

    def sql(self) -> list[str]:
        if not self.made:
            return []
        listed = ",\n".join(f"    {sql} AS {name}" for name, sql in self.made.items())
        return [f"cross join (\n  select\n{listed}\n) AS made"]


_ASKS_IF_THERE = ("OPERATOR_IS_NULL", "OPERATOR_IS_NOT_NULL")


def columns_read(table: Table, source: Table, sql: str, *, values: bool = False) -> set[str]:
    """The columns of `source` that a model's SQL reads, in small letters. What takes the whole row,
    as `src` by itself and a star do, reads each. With `values`, less those of which it only asks
    whether they have one."""
    text = table.project.rules.rendered(asked_of_dbt(sql, table.project.config.settings))
    theirs, tree = {column.name.lower() for column in source.columns}, parsed(f"select {text}")
    found, idle = set[str](), set[int]()
    for part in walk(tree):
        if values and part.get("type") in _ASKS_IF_THERE:
            idle |= {id(one) for one in part.get("children") or ()}
        if part.get("class") == "STAR":
            return theirs
        named = [str(one).lower() for one in part.get("column_names") or ()]
        if named == ["src"] and "src" not in theirs:
            return theirs
        if named and id(part) not in idle:
            found.add(_column_named(named))
    return found & theirs


def _column_named(named: list[str]) -> str:
    """The column of a name in parts: its table stands before it, a field of an object behind."""
    return named[1] if named[0] == "src" and len(named) > 1 else named[0]


def check_left_out(table: Table, source: Table, query: Query) -> None:
    """With `leavesOut`, each column of the source is one that a column here is made from, or one
    that the contract names: so a column that comes in later is a decision and no surprise."""
    given = table.custom("leavesOut")
    if given is None:
        return
    taken = set[str]().union(
        *(columns_read(table, source, sql) for sql in (*query.selects.values(), *query.beside))
    )
    held = {column.name for column in source.columns}
    given = [name for name in given if name in held or "." not in name]  # of a join: reasons.py
    theirs = {column.name: column.name.lower() in taken for column in source.columns}
    if strange := [name for name in given if name not in theirs]:
        raise ContractError(f"leavesOut: {source.id} has no column {', '.join(strange)}")
    if both := [name for name in given if theirs[name]]:
        raise ContractError(f"leavesOut names {', '.join(both)}, which a column here is made from")
    if missing := [name for name, is_taken in theirs.items() if not is_taken and name not in given]:
        raise ContractError(
            f"no column here is made from {', '.join(missing)} of {source.id}. Take it, or name it "
            "under leavesOut"
        )


def may_stop(column: Column) -> bool:
    """Whether a value of the source may stop the build in it."""
    given = column.custom("mapped")
    return isinstance(given, dict) and "otherwise" not in given


# --------------------------------------------------------------------- the check


def _columns(tables: Tables, table: Table) -> dict[str, dict[str, str]]:
    """The columns of each model there is, by its name."""
    found = {
        t.model_name: {c.name: c.type for c in t.columns} | (META if t.reads_text else {})
        for t in tables.values()
    }
    found |= {ref.model: ref.columns for ref in table.project.config.references.values()}
    if one := incremental_of(table, tables):  # and the keys that are to be worked out
        known = [own for _, own in one.key] + [str(table.fingerprint)]
        found[f"{one.name}{PENDING}"] = {name: table.column(name).type for name in known}
    return found


def check(table: Table, tables: Tables, query: Query, unkept: Query) -> None:
    """Refuse a model that DuckDB would refuse in a build. `unkept` is the same without `keep`."""
    held = _columns(tables, table)
    files = {t.files_sql: t.model_name for t in tables.values() if t.is_read_from_files}
    whole = query.sql(query.selects)
    read = [*_REF.findall(whole), *(name for call, name in files.items() if call in whole)]
    with cursor() as connection:
        for name in dict.fromkeys(read):
            listed = ", ".join(f"{quote(c)} {kind}" for c, kind in held[name].items())
            connection.execute(f"create temp table {quote(name)} ({listed})")

        def refused(asked: Query, columns: Iterable[str]) -> str:
            text = asked_of_dbt(asked.sql(columns), table.project.config.settings)
            for call, name in files.items():
                text = text.replace(call, quote(name))
            try:
                connection.execute(f"describe {table.project.rules.rendered(text)}")
            except duckdb.Error as exc:
                return " ".join(_PLACE.sub("", str(exc)).split())
            return ""

        if not (why := refused(query, query.selects)):
            return
        said, whose = f"DuckDB takes no such SQL in one model ({why})", ""
        for at, name in enumerate(query.selects, 1):
            if refused(unkept, [*query.selects][:at]):
                whose = name
                break
    if not whose:
        raise ContractError(f"keep: {said}. Keep the rows in a model after this one")
    above = read_by(table.column(whose), table, model_named(tables, table.source))
    instead = f"Read {' and '.join(above)} in a model after this one"
    raise ContractError(
        f"{whose}: {said}. {instead if above else 'Work part of it out in a model before'}"
    )
