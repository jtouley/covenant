"""Tables that keep the rows whose input did not change (`incremental` in a contract).

A build is worked out from its inputs alone, so nothing it keeps may depend on the build before. A
row can be kept all the same where one row of input decides it, and that one is as it was. So
changes decide what is worked out, and never dates: a filter for the newest rows misses an answer
that another table gives later for an older one.

    incremental: {from: <model>, key: [...], fingerprint: <column>}    SQL or Python you write
    incremental: {fingerprint: <column>}                               with `latest`
    incremental: true                                                  with `history`

`from` holds everything a row is made from, one row for each key. covenant writes two models beside
the table, and for a history a third:

    <table>__pending    the input that has to be worked out, with its fingerprint. The table's model
                        reads this and nothing else, and gives the fingerprint back as it is
    <table>__changes    the table's own rows that this build added, changed or removed, in the form
                        of DuckLake's and Delta's change feeds. For models that only report
    <table>__loads      the loads that a history was made from, with a sum over the rows of each

With `latest` the input of a row is every row of the source with its key. A history reads the loads
it has not read, and goes on from the versions that hold.

build/carry.py puts the rows of the build in use into a new warehouse before dbt starts, once
nothing but the data can have changed them. The macros (macros/incremental.sql) then take out those
whose input is gone or another one, dbt's own `incremental` materialization adds the new ones, and
`covenant build --rebuild` works everything out in full and compares.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from covenant import joined, transform
from covenant.build import moved
from covenant.build.rows import LOOSE
from covenant.contracts import WAYS, Column, ContractError, Table, Tables, model_named
from covenant.history import FROM, NEW_LOADS, TO, History, fetched_at, history_of
from covenant.latest import may_tie, own_names
from covenant.latest import names as order_names
from covenant.sqltext import quote
from covenant.staging import META
from covenant.words import reads_elsewhere

PENDING, CHANGES, LOADS = "__pending", "__changes", "__loads"
# What only the build that carries rows holds: the rows it took out, and the loads read before.
BEFORE, KNOWN = "__before", "__known"
BESIDE = (PENDING, CHANGES, LOADS, BEFORE, KNOWN, NEW_LOADS)
# In a build's folder: the loads that each carried history was made from, for the dbt plugin.
KNOWN_LOADS = "known_loads.json"
_ALL = re.compile(r"(?<!count)\(\s*\*|[,.]\s*\*|\bcolumns\s*\(|\bsrc\b(?!\s*\.)")  # every column


@dataclass(frozen=True)
class Incremental:
    """How one table keeps its rows. `key` pairs each part of the input's key with the table's own
    name for it."""

    table: Table
    kind: str  # rows, groups, latest or history
    source: str
    key: tuple[tuple[str, str], ...] = ()
    fingerprint: str | None = None
    history: History | None = None
    # The whole tables that every row depends on too, each a model and the columns read of it.
    beside_it: tuple[tuple[str, tuple[str, ...]], ...] = ()

    @property
    def name(self) -> str:
        return self.table.model_name

    @property
    def own_key(self) -> list[str]:
        return [own for _, own in self.key]

    @property
    def scope(self) -> list[str]:
        """What, beside its date, says which load it is."""
        if self.history is None:
            return []
        return ["_period"] if self.from_files else list(self.history.per)

    @property
    def from_files(self) -> bool:
        """Whether it is a history of files that covenant ingested, whose loads the pin names."""
        return self.history is not None and self.history.source.reads_text

    @property
    def may_call_a_plugin(self) -> bool:
        """Whether its SQL can call a function that a plugin of dbt-duckdb gave DuckDB. SQL that
        covenant writes calls only what the project named under `sql_functions`."""
        named = self.table.hand_written or bool(self.table.project.config.sql_functions)
        return named and not self.table.is_python

    def beside(self, part: str) -> str:
        """One of the relations beside it, as the warehouse names it."""
        return f"{self.table.schema}.{self.name}{part}"

    @property
    def kept(self) -> list[str]:
        """The tables a later build goes on from."""
        return [self.beside(""), *([self.beside(LOADS)] if self.history else [])]

    @property
    def hidden(self) -> list[str]:
        """The tables that differ by what was carried, though the inputs are the same."""
        raw = [f"raw.{self.name}{NEW_LOADS}"] if self.from_files else []
        return [*map(self.beside, (PENDING, BEFORE, KNOWN)), *raw]

    @property
    def everywhere(self) -> list[str]:
        """The table and each relation beside it, all of which may hold its rows or their input."""
        return [*map(self.beside, ("", CHANGES, LOADS)), *self.hidden]


def incremental_of(table: Table, tables: Tables) -> Incremental | None:
    """What the contract's `incremental` asks for, once it can be carried out."""
    given = table.custom("incremental")
    if given is None:
        return None
    if table.calls_python:
        return _of_function(table, tables, given)
    if table.hand_written:
        return _of_rows(table, tables, given)
    if table.custom("latest"):
        return _of_latest(table, tables, given)
    if table.custom("history"):
        return _of_history(table, tables, given)
    raise ContractError(
        "incremental is for a table with history or latest, or one whose SQL or Python you write; "
        "covenant works this one out in one pass over its source, so take it out"
    )


def every(tables: Tables) -> list[Incremental]:
    found = (incremental_of(table, tables) for table in tables.values())
    return [one for one in found if one is not None]


def _of_rows(table: Table, tables: Tables, given: object) -> Incremental:
    if not isinstance(given, dict) or not {"from", "fingerprint"} <= set(given) <= {
        "from",
        "key",
        "fingerprint",
    }:
        raise ContractError(
            "incremental is {from: <the model that holds everything a row is made from>, "
            "fingerprint: <a column of this table>}, with key: [columns] where one row of it is "
            "not one key of this table"
        )
    key = given.get("key") or [c.name for c in table.key]
    if not isinstance(key, list) or not key or not all(isinstance(c, str) for c in key):
        raise ContractError("incremental: key is a list of columns")
    if stray := [c for c in key if c not in [own.name for own in table.columns]]:
        raise ContractError(f"incremental: this table has no column {', '.join(stray)} to be a key")
    found = {t.model_name: t for t in tables.values()}
    source = found.get(str(given["from"])) or tables.get(str(given["from"]))
    if source is not None:
        _check_same_types(table, source, [(c, c) for c in key], "key")
        if given["fingerprint"] in [c.name for c in source.columns]:
            raise ContractError(
                f"incremental: {source.id} has a column {given['fingerprint']} of its own; give "
                "the fingerprint another name"
            )
    name = source.model_name if source else str(given["from"])
    pairs = tuple((c, c) for c in key)
    return Incremental(table, "rows", name, pairs, str(given["fingerprint"]))


def _of_function(table: Table, tables: Tables, given: object) -> Incremental:
    """A row of its input for each key, or all rows of the input that share a group."""
    one = transform.of(table)
    whole = tuple(
        (model_named(tables, m).model_name, columns) for m, columns in one.beside.values()
    )
    if not one.by:
        return replace(_of_rows(table, tables, given), beside_it=whole)
    source, pairs = model_named(tables, one.input), tuple((name, name) for name in one.by)
    return Incremental(
        table, "groups", source.model_name, pairs, table.fingerprint, beside_it=whole
    )


def _of_latest(table: Table, tables: Tables, given: object) -> Incremental:
    if not isinstance(given, dict) or set(given) != {"fingerprint"}:
        raise ContractError("with latest, incremental is {fingerprint: <a column of this table>}")
    words = ["matching"] if table.custom("matching") else []
    words += ["filter"] if joined.refs(table, table.custom("filter")) else []
    if taken := [*words, *_from_elsewhere(table)]:
        raise ContractError(
            f"incremental: {', '.join(taken)} reads another model than the source, so a "
            "row could change while its source stays; join it in a model that reads this one"
        )
    _check_one_row_each(table)
    source = model_named(tables, table.source)
    if may_tie(table, source):
        raise ContractError(
            f"incremental: {source.id} has no primary key that a build enforces, so nothing says "
            "that a new row wins. Give it one, or take incremental out"
        )
    if made := own_names(table, source):
        raise ContractError(
            f"incremental: latest goes by {made[0]}, which this table joins or works out, so a row "
            "could win while its source stays. Order by columns of the source"
        )
    pairs = []
    for theirs in table.custom("latest")["key"]:
        same = [c.name for c in table.columns if c.source_field == theirs and _as_is(c)]
        if not same:
            raise ContractError(f"incremental: this table has no column that is {theirs} as it is")
        pairs.append((theirs, same[0]))
    _check_same_types(table, source, pairs, "key")
    return Incremental(table, "latest", source.model_name, tuple(pairs), str(given["fingerprint"]))


def _of_history(table: Table, tables: Tables, given: object) -> Incremental:
    if given is not True:
        raise ContractError("with history, incremental is true: its loads say what is new")
    history = history_of(table, tables)
    assert history is not None  # noqa: S101 - the caller looked
    key = tuple((c.name, c.name) for c in table.key)
    return Incremental(table, "history", history.source.model_name, key, history=history)


def _as_is(column: Column) -> bool:
    return column.is_handed_on and column.custom("default") is None


def _from_elsewhere(table: Table) -> list[str]:
    """The columns that read another model, in part or as a whole."""
    return [
        c.name
        for c in table.columns
        if c.custom("from") or reads_elsewhere(c) or joined.read_by(table, c)
    ]


def _check_one_row_each(table: Table) -> None:
    """Refuse SQL that looks beyond its own row: a build that keeps rows reads the source's rows of
    a few keys alone. The words can't, for `latest` goes with none that does."""
    from covenant.sqlrowwise import several_rows  # which loads what reads SQL

    asked = [(c.name, c.custom("expression")) for c in table.columns]
    for name, text in [*asked, ("filter", table.custom("filter"))]:
        # With the text of each rule of covenant.yaml, which may be a figure of a group.
        if text and (over := several_rows(table.project.rules.expanded(str(text)))):
            raise ContractError(
                f"incremental: {name} has {over}, which looks at several rows, and a build that "
                "keeps rows reads only those of the keys it works out again. Work it out in the "
                "model before, or in one that reads this table"
            )


def _check_same_types(
    table: Table, source: Table, pairs: Iterable[tuple[str, str]], what: str
) -> None:
    for theirs, own in pairs:
        here, there = table.column(own).kind, source.column(theirs).kind
        if here != there:
            raise ContractError(
                f"incremental: {own} is {here} here and {there} in {source.id}, so a {what} could "
                "be compared as another value; give both one type"
            )


# ---------------------------------------------------------- the models beside it


def files(one: Incremental, header: str) -> dict[str, str]:
    """The name of each model beside an incremental table, and its SQL."""
    made = {PENDING: _pending(one), CHANGES: _changes(one)}
    if one.history:
        made[LOADS] = _loads(one, one.history)
    return {f"{one.name}{part}": f"{header}\n{sql}\n" for part, sql in made.items()}


def _one_row_each(columns: Iterable[str], sure: bool = True) -> list[dict[str, Any]]:
    test: dict[str, Any] = {"arguments": {"columns": list(columns)}}
    if not sure:
        test["config"] = {"severity": "warn"}
    return [{"unique_key": test}]


def described(one: Incremental) -> list[dict[str, Any]]:
    """What the schema file says of each of them, and the test that one row stands for one thing."""
    load = [*one.scope, "_load"]
    key = [c.name for c in one.table.key]
    tests = {
        PENDING: _one_row_each(load if one.history else one.own_key),
        # A key that is there twice in the table is there twice here: it is judged alike.
        CHANGES: _one_row_each([moved.CHANGE, *key], one.table.severity("primaryKey") == "error"),
        LOADS: _one_row_each(load),
    }
    said = {
        PENDING: f"What {one.name} has to work out in this build. For that model alone.",
        CHANGES: f"The rows of {one.name} that this build added, changed or removed, named in "
        f"{moved.CHANGE} as change feeds do. For models that only report.",
        LOADS: f"The loads that {one.name} is made from.",
    }
    return [
        {"name": f"{one.name}{part}", "description": text, "data_tests": tests[part]}
        for part, text in said.items()
        if part != LOADS or one.history
    ]


def _config(one: Incremental, materialized: str, hook: str | None = None) -> str:
    schema = f"schema={one.table.schema!r}, " if one.table.materialized else ""
    after = f', post_hook="{hook}"' if hook else ""
    return f"{{{{ config({schema}materialized={materialized}{after}) }}}}"


def _pending(one: Incremental) -> str:
    name = repr(one.name)
    if one.history:
        given = f"ref('{one.name}{LOADS}'), {name}, {one.scope!r}"
        hook = f"{{{{ covenant_make_room_for_loads({given}) }}}}"
        return "\n".join(
            [
                f"-- The loads that {one.name} has yet to read.",
                _config(one, "'table'", hook),
                f"{{{{ covenant_loads_pending({given}) }}}}",
            ]
        )
    source = f"ref('{one.source}')"
    pairs = repr([list(pair) for pair in one.key])
    rows = one.kind == "rows"
    asked = [source, name, str(one.own_key) if rows else pairs, repr(one.fingerprint)]
    asked += [] if rows else [str(_unread(one.table) if one.kind == "latest" else [])]
    if one.beside_it:
        listed = (f"[ref('{model}'), {[*columns]}]" for model, columns in one.beside_it)
        asked.append(f"beside=[{', '.join(listed)}]")
    macro = f"covenant_{'rows' if rows else 'keys'}_pending"
    hook = f"{{{{ covenant_make_room({source}, {name}, {pairs}, {str(rows).lower()}) }}}}"
    what = f"rows of {one.source}" if rows else f"keys of {one.source}"
    return "\n".join(
        [
            f"-- The {what} that {one.name} has to work out, each with its fingerprint.",
            # In full it is all of them, which need no second copy.
            _config(one, f"'table' if covenant_is_carried({name}) else 'view'", hook),
            f"{{{{ {macro}({', '.join(asked)}) }}}}",
        ]
    )


def _unread(table: Table) -> list[str]:
    """What staging says of the file a row came with, as far as this table does not ask for it. A
    file that is sent again would otherwise have each of its rows worked out again."""
    said = [c.custom(way) for c in table.columns for way in (*WAYS, "default")]
    asked = " ".join(str(one) for one in [table.custom("filter"), *said] if one).lower()
    latest = table.custom("latest")
    taken = {c.source_field for c in table.columns} | {*latest["key"], *order_names(latest)}
    if _ALL.search(asked):
        return []
    return [name for name in META if name not in asked and name not in taken]


def _changes(one: Incremental) -> str:
    """The table's own rows that are not as the build in use had them. With nothing carried every
    row is new."""
    own, pending = f"{{{{ ref('{one.name}') }}}}", f"{{{{ ref('{one.name}{PENDING}') }}}}"
    names = [c.name for c in one.table.columns]
    inserted = _shown(moved.INSERT, names, own)
    if one.history:
        listed = _changed_versions(one, own, pending)
    else:
        apart = {*one.table.expected_to_change, *(c.name for c in one.table.key)}
        rest = [c for c in one.table.columns if c.name not in apart]
        worked_out = (
            f"\n  where\n    exists (\n      select 1 from {pending} as given\n"
            f"      where {{{{ covenant_same('held', 'given', {one.own_key!r}) }}}}\n    )"
        )
        listed = moved.listed(
            moved.Side(f"{{{{ covenant_beside('{one.name}{BEFORE}') }}}}", names),
            moved.Side(own, names, worked_out),
            [c.name for c in one.table.key],
            [c.name for c in rest if c.kind not in LOOSE],
            [c.name for c in rest if c.kind in LOOSE],
        )
    return "\n".join(
        [
            f"-- What this build changed in {one.name}. Without a build to go on from, all is new.",
            f"-- depends_on: {pending}",
            _config(one, "'view'"),
            f"{{% if covenant_is_carried({one.name!r}) %}}",
            listed,
            "{% else %}",
            inserted,
            "{% endif %}",
        ]
    )


def _shown(change: str, names: Iterable[str], own: str, given: Mapping[str, str] = {}) -> str:
    """The table's rows as one kind of change, with another value where one is `given`."""
    shown = [f"{given[n]} as {quote(n)}" if n in given else f"held.{quote(n)}" for n in names]
    listed = "".join(f",\n  {each}" for each in shown)
    return f"select\n  '{change}' as {moved.CHANGE}{listed}\nfrom {own} as held"


def _changed_versions(one: Incremental, own: str, pending: str) -> str:
    """Of a history: the versions that began in the new loads, and those that ended there."""

    def dated(column: str) -> str:
        # The moment a file was fetched is of one period, whose name the table does not hold.
        scope = [] if one.from_files else one.scope
        same = [f"held.{quote(c)} is not distinct from given.{quote(c)}" for c in scope]
        on = " and ".join([*same, f"given._load = held.{column}"])
        return f"exists (\n    select 1 from {pending} as given\n    where {on}\n  )"

    names = [c.name for c in one.table.columns]
    was = {TO: "null", "ending": "null", "is_current": "true"}
    ended = f"\nwhere\n  {dated(TO)}\n  and not {dated(FROM)}"
    return "\nunion all by name\n".join(
        [
            f"{_shown(moved.INSERT, names, own)}\nwhere\n  {dated(FROM)}",
            f"{_shown(moved.AFTER, names, own)}{ended}",
            f"{_shown(moved.BEFORE, names, own, was)}{ended}",
        ]
    )


def _loads(one: Incremental, history: History) -> str:
    """Every load of the history's source, with how many rows it has and a sum over them, which
    tells a load that was changed since."""
    if one.from_files:
        relation = f"source('raw', '{one.name}{NEW_LOADS}')"
        given = {"_period": "_period", "_load": fetched_at("_snapshot_id")}
    else:
        relation = f"ref('{one.source}')"
        per = [one.table.column(name) for name in history.per]
        given = {quote(c.name): f"cast({quote(c.source_field)} as {c.type})" for c in per}
        given["_load"] = quote(str(history.seen))
    lines = [
        f"-- The loads that {one.name} is made from.",
        _config(one, "'table'"),
        f"{{%- set columns = adapter.get_columns_in_relation({relation}) if execute else [] %}}",
        "select",
        *(
            f"  {value}," if value == name else f"  {value} as {name},"
            for name, value in given.items()
        ),
        "  count(*) as _rows,",
        "  cast(sum({{ covenant_row_hash(columns) }}) as varchar) as _sum",
        f"from {{{{ {relation} }}}}",
        "group by",
        ",\n".join(f"  {value}" for value in given.values()),
    ]
    if one.from_files:
        lines += [
            f"{{% if covenant_is_carried({one.name!r}) %}}",
            "union all by name",
            "select",
            *(f"  {name}," for name in [*given, "_rows"]),
            "  _sum",
            f"from {{{{ covenant_beside('{one.name}{KNOWN}') }}}}",
            "{% endif %}",
        ]
    return "\n".join(lines)
