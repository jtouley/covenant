"""Whether a test that passed had looked at anything.

dbt says that a test passed when its query gave no row. A query that can give none, whatever the
tables hold, passes too: `select 1 where false`, written for the case that a variable is empty, or
a comparison with a setting that is null. So every test that passed is asked once more, on the
finished warehouse and without running it:

    not_evaluated       DuckDB's own plan of its query is an empty result, or the test says itself
                        that what it needs was missing (macros/not_evaluated.sql)
    skipped_on_purpose  the same, of a test that `build.may_skip` lets a build do without, or one
                        that says itself when it has nothing to do
    no_rows             every table that the test reads is empty, so no row was judged
    could_not_be_told   DuckDB has no plan of its query any more: it calls a macro that the project
                        made there, or reads files that lay there only while dbt ran. It counts as
                        passed, as dbt said

Only a test by hand says something of itself, with one of those macros. A contract's rule calls
none, so the same words in it, or in a model that dbt writes into a test, are a text like any other.

The plan is made over empty tables with the columns of the real ones, and nothing else of them.
Over the real ones DuckDB also plans an empty result where it knows that the highest price is under
the limit, or that a view's column is never null, and those are checks that were made.
"""

import json
import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import duckdb

from covenant.build.lineage import called, tokens
from covenant.sqltext import quote

Outcome = Literal["not_evaluated", "skipped_on_purpose", "no_rows", "could_not_be_told"]
SAID: dict[str, str] = {
    "not_evaluated": "was not evaluated",
    "skipped_on_purpose": "was skipped on purpose",
    "no_rows": "judged no row",
    "could_not_be_told": "whether it looked at anything could not be told",
}
GIVES_NOTHING = "its query can give no row, whatever the tables hold"
_NOT_OF_A_CONTRACT = ("no_rows", "could_not_be_told")
# The ends of a plan that are read elsewhere in it.
_READ_ELSEWHERE = {"CTE_SCAN", "REC_CTE_SCAN", "DELIM_SCAN"}
# The macros of macros/not_evaluated.sql, and the comment that each leaves.
_MACRO = re.compile(r"covenant_(not_evaluated|judges_if|skips_if)")
_MARKED = re.compile(rf"/\* {_MACRO.pattern} (\{{.*\}}) \*/", re.DOTALL)


@dataclass(frozen=True)
class Unjudged:
    """A test that dbt passed and that had nothing to judge, or of which nobody can tell."""

    test: str
    outcome: Outcome
    why: str


@dataclass(frozen=True)
class Asking:
    """What the tests of one dbt run are asked on. Without a `warehouse` only the plan of a query
    that names no table can be told."""

    warehouse: Path | None
    # The tests a build may do without, and why.
    may_skip: Mapping[str, str] = field(default_factory=dict)


class _Tables:
    """The finished tables, read-only, and beside them empty ones with the same columns."""

    def __init__(
        self, connection: duckdb.DuckDBPyConnection, made: Mapping[str, Any], *, there: bool
    ) -> None:
        self.connection = connection
        self.there = there
        self.nodes, self.macros = made["nodes"], made.get("macros") or {}
        self._empty: dict[str, bool] = {}
        self.bare = duckdb.connect()
        self.bare.execute("SET disabled_optimizers = 'statistics_propagation'")
        self._copy_columns()

    def _copy_columns(self) -> None:
        held = self.connection.execute(
            "SELECT database_name, schema_name, table_name, column_name, data_type "
            "FROM duckdb_columns() WHERE NOT internal ORDER BY ALL"
        ).fetchall()
        found: dict[tuple[str, str, str], list[str]] = {}
        for database, schema, table, column, kind in held:
            found.setdefault((database, schema, table), []).append(f"{quote(column)} {kind}")
        for database in {names[0] for names in found}:
            self.bare.execute(f"ATTACH ':memory:' AS {quote(database)}")
        for database, schema, table in found:
            into = f"{quote(database)}.{quote(schema)}"
            self.bare.execute(f"CREATE SCHEMA IF NOT EXISTS {into}")
            columns = ", ".join(found[database, schema, table])
            # A query over a table that can't be copied has no plan, so it is no finding.
            with suppress(duckdb.Error):
                self.bare.execute(f"CREATE TABLE {into}.{quote(table)} ({columns})")

    def planned(self, sql: str) -> tuple[Outcome, str] | None:
        """What the plan of a query says against it, or that there is none. Without a database no
        query that names a table has one."""
        try:
            row = self.bare.execute(f"EXPLAIN (FORMAT json) {sql}").fetchone()
        except duckdb.Error as exc:
            if not self.there:
                return None
            why = f"its query could not be planned after the run ({type(exc).__name__})"
            return "could_not_be_told", why
        ends = {*_ends(json.loads(row[1]))} - _READ_ELSEWHERE if row else set()
        return ("not_evaluated", GIVES_NOTHING) if ends == {"EMPTY_RESULT"} else None

    def marked(self, kind: str, given: Mapping[str, str]) -> tuple[Outcome, str] | None:
        """What a test says of itself, once its condition is asked. One that can't be asked is as
        good as missing."""
        if kind == "not_evaluated":
            return "not_evaluated", given["why"]
        asked = f"SELECT ({given['condition']})"
        try:
            if len(duckdb.extract_statements(asked)) != 1:
                raise duckdb.ParserException("a condition is one expression")
            # It may read a view of files, as the test itself does.
            row = self.connection.execute(asked).fetchone()
        except duckdb.Error as exc:
            why = f"what it needs could not be asked ({type(exc).__name__}): {given['why']}"
            return "not_evaluated", why
        holds = bool(row and row[0] is True)
        if kind == "skips_if":
            return ("skipped_on_purpose", given["why"]) if holds else None
        return None if holds else ("not_evaluated", given["why"])

    def said(self, uid: str, sql: str) -> Iterator[tuple[str, dict[str, str]]]:
        """What a test says of itself with covenant's macros, less the models that dbt wrote into
        it."""
        node = self.nodes.get(uid) or {}
        if not any(_MACRO.fullmatch(name.split(".")[-1]) for name in called(node, self.macros)):
            return
        for written in node.get("extra_ctes") or []:
            sql = sql.replace(str(written["sql"]).strip(), "")
        for kind, text in tokens(sql):
            if kind == duckdb.token_type.comment and (found := _MARKED.fullmatch(text)):
                yield found[1], json.loads(found[2])

    def of(self, uid: str) -> set[str]:
        """The tables under a node, through the models that dbt writes into what reads them."""
        found: set[str] = set()
        todo, seen = [uid], {uid}
        while todo:
            needs = self.nodes.get(todo.pop(), {}).get("depends_on") or {}
            for other in {*(needs.get("nodes") or [])} - seen:
                seen.add(other)
                node = self.nodes.get(other) or {}
                if (node.get("config") or {}).get("materialized") == "ephemeral":
                    todo.append(other)
                else:
                    # A source is what the build reads, and no table of the warehouse.
                    found.add(str(node.get("relation_name") or ""))
        return found

    def empty(self, relation: str) -> bool:
        if relation not in self._empty:
            try:
                row = self.connection.execute(f"SELECT 1 FROM {relation} LIMIT 1").fetchone()
                self._empty[relation] = row is None
            except duckdb.Error:
                self._empty[relation] = False
        return self._empty[relation]


def _ends(plan: list[dict[str, Any]]) -> Iterator[str]:
    for part in plan:
        if below := part.get("children"):
            yield from _ends(below)
        else:
            yield str(part.get("name", "")).strip()


def _why(uid: str, sql: str, tables: _Tables) -> tuple[Outcome, str] | None:
    """What kept a test from judging anything, if something did."""
    for kind, given in tables.said(uid, sql):
        if said := tables.marked(kind, given):
            return said
    planned = tables.planned(sql)
    if planned and planned[0] == "not_evaluated":
        return planned
    read = tables.of(uid)
    if read and all(map(tables.empty, read)):
        named = ", ".join(sorted(name.replace('"', "") for name in read))
        return "no_rows", f"no row stands in {named}"
    return planned


def at_nothing(
    target: Path,
    asking: Asking,
    contracted: Callable[[str, Mapping[str, Any]], bool] = lambda uid, node: False,
) -> dict[str, Unjudged]:
    """The tests of one dbt run that passed and had nothing to judge, by dbt's id. `contracted`
    says whether one is a contract's: quality.py tells whether its table has a row, and covenant
    wrote its query."""
    try:
        results = json.loads((target / "run_results.json").read_text(encoding="utf-8"))["results"]
        made = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
        nodes = made["nodes"]
    except (OSError, ValueError, KeyError):
        return {}  # the gate refuses such a run
    there = asking.warehouse if asking.warehouse and asking.warehouse.is_file() else None
    found: dict[str, Unjudged] = {}
    with duckdb.connect(str(there or ":memory:"), read_only=there is not None) as connection:
        tables = _Tables(connection, made, there=there is not None)
        for row in results:
            uid, sql = str(row.get("unique_id", "")), row.get("compiled_code")
            if not (uid.startswith("test.") and row.get("status") == "pass" and sql):
                continue
            name = str((nodes.get(uid) or {}).get("name") or uid.split(".")[2])
            why = _why(uid, str(sql), tables)
            if why is None or (
                why[0] in _NOT_OF_A_CONTRACT and contracted(uid, nodes.get(uid) or {})
            ):
                continue
            found[uid] = _told(name, *why, asking)
    return found


def _written_in(target: Path) -> Iterator[dict[str, str]]:
    """The SQL of the models that dbt wrote into each node of a run, by name. One that reads another
    stands after it."""
    try:
        nodes = json.loads((target / "manifest.json").read_text(encoding="utf-8"))["nodes"]
    except (OSError, ValueError, KeyError):
        return
    for node in nodes.values():
        yield {str(c["id"]).split(".")[-1]: str(c["sql"]) for c in node.get("extra_ctes") or []}


def without_rows(
    targets: Iterable[Path], warehouse: Path, models: Collection[str], memory_limit: str
) -> set[str]:
    """Those of the `models`, which are never stored, that give no row. Their SQL alone tells: a
    filter may take out every row of a table that has some. dbt wrote it into each test that reads
    one. It may read files that are there only while dbt runs, so ask before they are taken away.
    One that can't be asked is none of them."""
    asked = {
        name: f"with {', '.join(written.values())} "
        f"select 1 from {quote(f'__dbt__cte__{name}')} limit 1"
        for target in (targets if models else ())
        for written in _written_in(target)
        for name in written.keys() & {*models}
    }
    if not asked or not warehouse.is_file():
        return set()
    found: set[str] = set()
    config: dict[str, str | bool | int | float | list[str]] = {"memory_limit": memory_limit}
    with duckdb.connect(str(warehouse), read_only=True, config=config) as connection:
        for name, sql in asked.items():
            with suppress(duckdb.Error):  # whose words may hold a value
                if connection.execute(sql).fetchone() is None:
                    found.add(name)
    return found


def _told(name: str, outcome: Outcome, why: str, asking: Asking) -> Unjudged:
    if outcome == "not_evaluated" and name in asking.may_skip:
        return Unjudged(name, "skipped_on_purpose", f"{asking.may_skip[name]} ({why})")
    return Unjudged(name, outcome, why)


def told(not_judged: Mapping[str, Mapping[str, str]]) -> list[str]:
    """What a person reads of a build's tests that had nothing to judge. One that could not be
    evaluated is a warning, since nobody has said that a build may do without it."""
    return [
        f"{'WARN ' if said['outcome'] == 'not_evaluated' else ''}{name} passed, and "
        f"{SAID[said['outcome']]}: {said['why']}"
        for name, said in sorted(not_judged.items())
    ]


def outcomes(not_judged: Mapping[str, Mapping[str, str]]) -> dict[str, str]:
    """Names alone, for a log that every machine reads."""
    return {name: said["outcome"] for name, said in sorted(not_judged.items())}
