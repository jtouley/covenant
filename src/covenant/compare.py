"""Each table that covenant writes, held against the rows it was made from.

A check that the same code wrote as the model repeats its mistake, so this module writes its own
queries from the contract's words and imports no part of what writes a model (a test holds it to
that). It asks only what the words leave unchanged: which rows there are, each as often as it was,
and the columns that are taken as they are. It says nothing of a value that is worked out.

It compares the number of rows and a sum of their hashes, and only where those differ, the rows
themselves, both ways and with how often each stands. No value of a row leaves it: what it says is
table names, column names and numbers.

The declaration is shared with the model, so a contract that says the wrong thing passes.
"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb

from covenant.contracts import Column, Table, Tables, model_named
from covenant.sqltext import quote

FILE = "compare.json"

# The words by which a table holds other rows than those of its one source, with why none of them
# can be compared yet.
_OTHER_ROWS = {
    "history": "history: a row is a version, and no one load holds them all",
    "transform": "transform: a function of the project gives the rows",
    "pairs": "pairs: a row is a match of two models",
}


@dataclass(frozen=True)
class Result:
    """Differences and errors hold the build. Skipped checks are reported separately."""

    table: str
    differs: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    judged: bool = True
    error: str | None = None


@dataclass(frozen=True)
class _Rows:
    """The rows of one source, as a query over it, and the SQL of each plainly copied column.

    An incremental table is held like any other: the finished table, the rows it carried over with
    those this build worked out, against the whole of its sources. A carried row that the sources
    no longer give is found, and so is one that should have been worked out again and differs in a
    column that is copied. The values that are worked out are not compared."""

    relation: str
    copied: Mapping[str, str]
    kept: str = "true"
    # False where a word leaves rows out that this check cannot tell: then none may be invented
    # or doubled, and one that is lost is not seen.
    all_of_them: bool = True


def compare(tables: Tables, warehouse: Path) -> list[Result]:
    """Every generated table of the warehouse, in the order of the contracts."""
    with duckdb.connect(str(warehouse), read_only=True) as con:
        con.execute("set TimeZone = 'UTC'")
        return [
            _table(con, table, tables)
            for table in tables.values()
            if _is_written(table) and not table.reports_only
        ]


def differences(results: list[Result]) -> list[str]:
    return [
        f"{r.table} differs from its source: {'; '.join(r.differs)}" for r in results if r.differs
    ] + [f"{r.table}: the comparison could not run ({r.error})" for r in results if r.error]


def told(results: list[Result]) -> list[str]:
    """What to say of a build, each table that was not judged in full by name."""
    full = sum(r.judged and not r.skipped for r in results)
    part = sum(r.judged and bool(r.skipped) for r in results)
    lines = [
        f"compared with their sources: {full} table(s) in full, {part} in part, "
        f"{len(results) - full - part} not ({FILE})"
    ]
    reasons: dict[str, list[str]] = {}
    for result in results:
        for why in result.skipped:
            reasons.setdefault(why, []).append(result.table)
    return lines + [f"  not compared, {why}: {', '.join(names)}" for why, names in reasons.items()]


def _is_written(table: Table) -> bool:
    return table.source is not None or table.stacked is not None or table.calls_python


def _relation(table: Table) -> str:
    return f"{quote(table.schema)}.{quote(table.relation_name)}"


def _count(con: duckdb.DuckDBPyConnection, sql: str) -> int:
    ((found,),) = con.execute(f"select count(*) from ({sql})").fetchall()
    return int(found)


def _binds(con: duckdb.DuckDBPyConnection, sql: str) -> bool:
    try:
        con.execute(f"explain {sql}")
    except (duckdb.BinderException, duckdb.CatalogException):
        return False
    return True


def _table(con: duckdb.DuckDBPyConnection, table: Table, tables: Tables) -> Result:
    try:
        return _check_table(con, table, tables)
    except duckdb.Error as exc:
        # Planning can fail too. DuckDB messages can contain private values and paths.
        return Result(table.id, judged=False, error=type(exc).__name__)


def _check_table(con: duckdb.DuckDBPyConnection, table: Table, tables: Tables) -> Result:
    name = table.id
    if why := next((why for word, why in _OTHER_ROWS.items() if table.custom(word)), None):
        return Result(name, skipped=(why,), judged=False)
    if table.calls_python:
        return Result(name, skipped=(_OTHER_ROWS["transform"],), judged=False)
    if not _binds(con, f"select * from {_relation(table)}"):
        return Result(name, skipped=("it is not stored in the warehouse",), judged=False)
    skipped: list[str] = []
    parts = table.stacked
    rows: list[_Rows] = []
    for part in parts if parts is not None else [None]:
        source = model_named(tables, str(part["model"]) if part else table.source)
        if source.is_read_from_files or not _binds(con, f"select * from {_relation(source)}"):
            why = f"its source {source.id} is not stored in the warehouse"
            return Result(name, skipped=(why,), judged=False)
        rows.append(_rows(con, table, source, tables, part, skipped))
    # A column is compared where every part takes it as it is.
    copied = [c for c in table.columns if all(c.name in one.copied for one in rows)]
    if table.custom("latest") is not None or table.custom("grain") is not None:
        differs = _per_key(con, table, rows[0], copied, skipped)
    else:
        differs = _per_row(con, table, rows, copied, skipped)
    return Result(name, tuple(differs), tuple(dict.fromkeys(skipped)))


def _rows(
    con: duckdb.DuckDBPyConnection,
    table: Table,
    source: Table,
    tables: Tables,
    part: Mapping[str, Any] | None,
    skipped: list[str],
) -> _Rows:
    """The rows of `source` that the table is made from, as far as the words alone tell them."""
    said: Mapping[str, Any] = part if part is not None else table.customs
    elements = None if part else table.custom("elements")
    relation = f"{_relation(source)} as src"
    if elements:
        relation += f", range(len(src.{quote(str(elements['of']))}))"
    asked = [*_filtered(said), *_matched(said, tables)]
    kept, unjudged = [], _left_out(table)
    for test, why in asked:
        if test and _binds(con, f"select 1 from {relation} where {test}"):
            kept.append(test)
        else:
            unjudged.append(why)
    skipped += [f"rows left out: {why}" for why in unjudged]
    copied = _copied(table, source, part)
    return _Rows(relation, copied, " and ".join(kept) or "true", not unjudged)


def _filtered(said: Mapping[str, Any]) -> Iterator[tuple[str, str]]:
    """The contract's own condition, asked of the source alone, and why it can't be where one
    names a rule, a setting, a join or a column of this table, which does not bind there."""
    if text := said.get("filter"):
        yield f"coalesce(({text}\n), false)", "its filter reads more than its source"


def _matched(said: Mapping[str, Any], tables: Tables) -> Iterator[tuple[str, str]]:
    for at, one in enumerate(said.get("matching") or []):
        if "where" in one:
            yield "", "a matching has a where"
            continue
        other = model_named(tables, str(one["model"]))
        same = " and ".join(
            f"m{at}.{quote(theirs)} "
            f"{'is not distinct from' if other.column(theirs).may_be_empty else '='} "
            f"src.{quote(str(own))}"
            for theirs, own in one["on"].items()
        )
        found = f"exists (select 1 from {_relation(other)} as m{at} where {same})"
        test = found if one["rows"] == "keep" else f"not {found}"
        yield test, "a matching reads more than its source"


def _left_out(table: Table) -> list[str]:
    """The other words that leave rows out, which only what is worked out can tell."""
    found = [
        f"{word} reads what the table works out"
        for word in ("keep", "derivedOutput")
        if table.custom(word) is not None
    ]
    nearest = [table.custom("asofJoin"), *(table.custom("joins") or {}).values()]
    if any(one and one.get("unmatched") == "drop" for one in nearest):
        found.append("a join with unmatched: drop")
    return found


def _copied(table: Table, source: Table, part: Mapping[str, Any] | None) -> dict[str, str]:
    """The columns that the contract takes from the source as they are, each with its SQL."""
    theirs = {c.name for c in source.columns}
    other_names = (part or {}).get("columns") or {}
    given = (part or {}).get("values") or {}
    filled = (table.custom("elements") or {}).values()
    found = {}
    for column in table.columns:
        name = str(other_names.get(column.name, column.source_field))
        changed = (
            not column.is_handed_on
            or column.custom("default") is not None
            or column.custom("rounded") is not None
        )
        if changed or column.name in given or column.name in filled or name not in theirs:
            continue
        if column.name != table.fingerprint:
            found[column.name] = f"cast(src.{quote(name)} as {column.type})"
    return found


def _target(table: Table, columns: list[Column]) -> str:
    taken = ", ".join(f"cast({quote(c.name)} as {c.type}) as {quote(c.name)}" for c in columns)
    return f"select {taken or '1 as one'} from {_relation(table)}"


def _source(rows: list[_Rows], columns: list[Column]) -> str:
    found = []
    for one in rows:
        taken = ", ".join(f"{one.copied[c.name]} as {quote(c.name)}" for c in columns)
        found.append(f"select {taken or '1 as one'} from {one.relation} where {one.kept}")
    return "\nunion all\n".join(found)


def _per_row(
    con: duckdb.DuckDBPyConnection,
    table: Table,
    rows: list[_Rows],
    columns: list[Column],
    skipped: list[str],
) -> list[str]:
    """One row here for each row of the sources."""
    target, source = _target(table, columns), _source(rows, columns)
    named = ", ".join(c.name for c in columns)
    if not columns:
        skipped.append("values: no column is taken as it is, so only the number of rows is held")
    if not all(one.all_of_them for one in rows):
        # A hash sum says nothing of a part, so the rows that are too many are asked outright.
        more = _count(con, f"({target}) except all ({source})")
        return [f"{more} row(s) that its source does not give ({named})"] if more else []
    if _sum(con, target, columns) == _sum(con, source, columns):
        return []
    lost = _count(con, f"({source}) except all ({target})")
    more = _count(con, f"({target}) except all ({source})")
    said = f"{lost} row(s) of the source are not here, {more} here are not of the source"
    return [f"{said} ({named or 'by their number'})"]


def _sum(con: duckdb.DuckDBPyConnection, sql: str, columns: list[Column]) -> tuple[Any, ...]:
    """How many rows, and the sum of their hashes: the same rows give the same in any order."""
    hashed = f"hash({', '.join(quote(c.name) for c in columns)})" if columns else "0"
    return con.execute(f"select count(*), sum({hashed}::hugeint) from ({sql})").fetchone() or ()


def _per_key(
    con: duckdb.DuckDBPyConnection,
    table: Table,
    rows: _Rows,
    columns: list[Column],
    skipped: list[str],
) -> list[str]:
    """One row here for each value of `latest`'s key, or of the grain, in the source."""
    latest, grain = table.custom("latest"), table.custom("grain")
    if latest is None:
        key = [c for c in columns if c.name in grain]
        complete = len(key) == len(grain)
    else:
        # The key is named by the source's columns; these are the ones here that hold them.
        held = {table.column(c.name).source_field: c for c in columns}
        key = [held[str(k)] for k in latest["key"] if str(k) in held]
        complete = len(key) == len(latest["key"])
    found = []
    if not complete:
        skipped.append("rows per key: a part of the key is worked out")
    elif grain is None or grain:
        target = _target(table, key)
        source = f"select distinct * from ({_source([rows], key)})"
        lost = _count(con, f"({source}) except all ({target})") if rows.all_of_them else 0
        more = _count(con, f"({target}) except all ({source})")
        if lost or more:
            found.append(f"{lost} key(s) of the source are not here, {more} row(s) too many")
    elif (here := _count(con, _target(table, []))) != 1:
        found.append(f"grain: [] gives one row, and it holds {here}")
    if latest is not None and columns:
        # Each row here is a row of the source, whole as far as it is copied.
        strange = _count(con, f"({_target(table, columns)}) except ({_source([rows], columns)})")
        if strange:
            found.append(f"{strange} row(s) are no row of the source")
    return found
