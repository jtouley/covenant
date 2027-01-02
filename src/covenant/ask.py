"""Ask a question with a build's own SQL, in an app.

    from covenant.ask import Query

    portrait = Query.served(lake, "wine_portrait")
    rows = portrait.ask({"int_portrait_subjects": [{"subject_id": "a", "grape": "riesling"}]})

`queries` in covenant.yaml names it, and each build writes it into builds/<id>/queries: the SQL that
dbt compiled for that build, the columns it takes and gives, and the served tables it reads. A
question reads one build from beginning to end. Open the query again to ask the next one: that costs
a small file, and finds the build that is in use by then.

An app that keeps its tables elsewhere names the Parquet file of each, and covenant asks on a
connection of its own, which reaches those files and nothing else:

    portrait.ask(rows, files={"marts.mart_reviews": "exports/mart_reviews.parquet"})

covenant holds those files open itself and allows the connection no path of this computer.

It can ask on a connection of the app instead, and name the relation of each:
`portrait.ask(rows, con=con, relations={"marts.mart_reviews": "reviews"})`. The query then reaches
what that connection does, so a query that came from elsewhere is asked with `files`.

However it is asked, a query is a SELECT that only reads its inputs, or it is refused before it
runs, and a question that takes longer than `time_limit_s` is stopped.

This module needs neither the project's contracts nor its dbt.
"""

import datetime as dt
import hashlib
import json
import os
import re
import struct
import sys
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Self

import duckdb

from covenant.column_types import is_type_alone
from covenant.heldfiles import HeldFiles
from covenant.limits import (
    MAX_TEMP_DIRECTORY_SIZE,
    MEMORY_LIMIT,
    TIME_LIMIT_S,
    OutOfTime,
    bound_room,
    full,
    time_limit,
)
from covenant.selects import why_not
from covenant.sqltext import IN_UTC, literal, quote

FOLDER = "queries"
_ALL_IN_UTC = "SET GLOBAL TimeZone = 'UTC'"
# What DuckDB reads back from a Parquet file as another type, or as other values than it wrote: an
# INTERVAL without its microseconds, a TIME WITH TIME ZONE without its zone, a UNION as a struct
# and a GEOMETRY as one with a coordinate system.
_NOT_IN_PARQUET = re.compile(
    r'(?<![\w"])(?:(U?HUGEINT|INTERVAL|TIME WITH TIME ZONE|TIMESTAMP_M?S|BIT|BIGNUM|GEOMETRY)'
    r"(?=$|[,)\[])|(UNION)(?=\())"
)
# The digests of the queries that the checks passed, so that each text is checked once.
_PASSED: set[str] = set()
GIVEN, EMPTY = "given", "empty"  # any other source is a served table
_FORMAT = 1
_AHEAD = "__"  # before a model's name in the query, where a name of its own SQL may be the same
_BUILD = "covenant_build"
Rows = Sequence[Mapping[str, Any]]


class AskError(ValueError):
    """A question that this build can't answer as it was asked."""


@dataclass(frozen=True)
class Input:
    source: str
    columns: Mapping[str, str]  # with their types
    required: Sequence[str] = ()


@dataclass(frozen=True)
class Query:
    name: str
    build_id: str
    steps: Mapping[str, str]  # the SQL of each model, after those it reads
    inputs: Mapping[str, Input]
    gives: Mapping[str, str]
    folder: Path | None = field(default=None, compare=False)

    # -------------------------------------------------------------- the file

    @classmethod
    def served(cls, lake: Path, name: str) -> Self:
        """The query of the build that is in use now."""
        from covenant.build.release import latest_id

        if (build_id := latest_id(lake / "builds")) is None:
            raise AskError(f"no build in {lake} was served yet")
        return cls.open(lake / "builds" / build_id, name)

    @classmethod
    def open(cls, folder: Path, name: str) -> Self:
        """The query of one build, once it is the one that this build wrote."""
        path = folder / FOLDER / f"{name}.json"
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise AskError(f"{folder.name} holds no query {name}; it needs a new build") from None
        manifest = folder / "manifest.json"
        if manifest.is_file():
            made = json.loads(manifest.read_text(encoding="utf-8"))
            said = ((made.get("outputs") or {}).get(FOLDER) or {}).get(name)
            if said != digest(text):
                raise AskError(f"{path} is not the query that {folder.name} wrote")
        found = json.loads(text)
        if found.pop("format") != _FORMAT:
            raise AskError(f"{path} was written by another version of covenant; build again")
        inputs = {model: Input(**one) for model, one in found.pop("inputs").items()}
        return cls(inputs=inputs, folder=folder, **found)

    def document(self) -> str:
        """What the file of it holds."""
        inputs = {
            name: {
                "source": one.source,
                "columns": dict(one.columns),
                "required": list(one.required),
            }
            for name, one in self.inputs.items()
        }
        held = {"name": self.name, "build_id": self.build_id, "steps": dict(self.steps)}
        return json.dumps(
            {"format": _FORMAT, **held, "inputs": inputs, "gives": dict(self.gives)}, indent=2
        )

    # -------------------------------------------------------------- the question

    @property
    def reads(self) -> list[str]:
        """The served tables that it reads, as schema.table."""
        return list(
            dict.fromkeys(i.source for i in self.inputs.values() if i.source not in (GIVEN, EMPTY))
        )

    def sql(self, relations: Mapping[str, str], rows: Mapping[str, str] | None = None) -> str:
        """The whole query. `relations` has what each served table is called where it is asked.
        `rows` names a relation for an input that has none, in place of a parameter of its name."""
        parts = {
            name: self._rows(name, one, relations, rows or {}) for name, one in self.inputs.items()
        } | dict(self.steps)
        listed = ",\n\n".join(f"{step(name)} as (\n{sql}\n)" for name, sql in parts.items())
        chosen = ", ".join(map(quote, self.gives))
        return f"with {listed}\n\nselect {chosen}\nfrom {step([*self.steps][-1])}"

    def _rows(
        self, name: str, one: Input, relations: Mapping[str, str], rows: Mapping[str, str]
    ) -> str:
        columns = ", ".join(map(quote, one.columns))
        if name in rows:
            return f"select {columns} from {rows[name]}"
        if one.source == EMPTY:
            typed = ", ".join(f"cast(null as {t}) as {quote(c)}" for c, t in one.columns.items())
            return f"select {typed} where false"
        if one.source != GIVEN:
            return f"select {columns} from {relations[one.source]}"
        fields = ", ".join(f"{quote(c)} {kind}" for c, kind in one.columns.items())
        taken = ", ".join(f"one.{quote(c)}" for c in one.columns)
        return f"select {taken} from (select unnest(cast(${name} as struct({fields})[])) as one)"

    def ask(
        self,
        given: Mapping[str, Rows],
        *,
        con: duckdb.DuckDBPyConnection | None = None,
        relations: Mapping[str, str] | None = None,
        files: Mapping[str, str | Path] | None = None,
        time_limit_s: float | None = TIME_LIMIT_S,
        memory_limit: str = MEMORY_LIMIT,
        max_temp_directory_size: str = MAX_TEMP_DIRECTORY_SIZE,
    ) -> list[dict[str, Any]]:
        """The rows of the query's model, for the rows that are given.

        `files` names the Parquet file of each served table that is read. covenant opens a
        connection for the question that reads those files and reaches nothing else. With neither
        `files` nor `con`, it reads the tables of the query's own build in the same way.

        `con` is a connection of the caller, and `relations` what each served table is called
        there. The query reaches what that connection does, its files and its addresses, so a
        query that came from elsewhere is asked with `files`.

        A question that takes longer than `time_limit_s` seconds is interrupted; None lets it run.
        On a connection of covenant's own it also keeps within `memory_limit` and, for what it
        puts on disk, `max_temp_directory_size`. With `con` those two are the connection's.
        """
        asked = self._checked(given)
        if con is not None and files is not None:
            raise AskError(f"{self.name}: give con or files, not both")
        with self._in_time(time_limit_s):
            if con is not None:
                with con.cursor() as apart:
                    self._check_once(apart)
                named = relations or {t: ".".join(map(quote, t.split(".", 1))) for t in self.reads}
                return self._answer(con, asked, named, time_limit_s)
            if relations is not None:
                raise AskError(f"{self.name}: given relations and no connection that has them")
            room = (memory_limit, max_temp_directory_size)
            with self._alone(files, room) as (own, named):
                return self._answer(own, asked, named, time_limit_s)

    @contextmanager
    def _in_time(self, seconds: float | None) -> Iterator[None]:
        try:
            yield
        except OutOfTime:
            raise AskError(
                f"{self.name}: took longer than time_limit_s, {seconds} seconds, and was "
                "stopped. Give ask a larger time_limit_s"
            ) from None

    @contextmanager
    def _alone(
        self, files: Mapping[str, str | Path] | None, room: tuple[str, str]
    ) -> Iterator[tuple[duckdb.DuckDBPyConnection, dict[str, str]]]:
        """A connection of covenant's own, locked, and what each served table is called on it.
        An error of DuckDB's while it is in use is said as the limit or the file that it is of."""
        with TemporaryDirectory(ignore_cleanup_errors=True) as spills, duckdb.connect() as own:
            own.execute(_ALL_IN_UTC)  # its cursors too, which can't be told once it is locked
            # What does not fit in memory goes with the question, not into a folder of the app's.
            own.execute(f"SET temp_directory = {literal(spills)}")
            bound_room(own, *room)
            self._check_once(own)
            held = self._hold(files) if files is not None else None
            named: dict[str, str] = {}
            try:
                if held is None:
                    named = self._attached(own)
                    _lock(own)
                else:
                    named = self._viewed(own, held)
                yield own, named
            except duckdb.Error as exc:
                if (limit := full(exc)) is None:
                    if held is not None:
                        self._check_readable(own, named)
                    raise
                given = dict(zip(("memory_limit", "max_temp_directory_size"), room, strict=True))
                raise AskError(
                    f"{self.name}: needed more than {limit}, {given[limit]}. "
                    f"Give ask a larger {limit}"
                ) from None
            finally:
                if held is not None:
                    held[1].close()

    def _check_once(self, con: duckdb.DuckDBPyConnection) -> None:
        """Check the text, unless this very text passed before. What passes depends on the text
        and on the DuckDB that is installed, and on nothing else."""
        text = digest(self.document())
        if text not in _PASSED:
            self._check_text(con)
            _PASSED.add(text)

    def _check_text(self, con: duckdb.DuckDBPyConnection) -> None:
        """Refuse a query in which something would be read as more than it stands for. All that it
        holds may have come from elsewhere, and its names and types are put into the SQL too."""
        self._check_names()
        self._check_types(con)
        known = [f"{_AHEAD}{name}" for name in self.inputs]
        for name, sql in self.steps.items():
            if said := why_not(con, sql, known):
                raise AskError(f"{self.name}: the step {name} {said}")
            known.append(f"{_AHEAD}{name}")
        if said := why_not(con, self.sql({table: quote(table) for table in self.reads})):
            last = [*self.steps][-1]
            raise AskError(f"{self.name}: with its steps up to {last} it {said}")

    def _check_names(self) -> None:
        if not self.steps:
            raise AskError(f"{self.name}: it has no step")
        for name in self.inputs:
            if not name.isidentifier():
                raise AskError(f"{self.name}: the input {name!r} is no name of a model")
        taken = {name.casefold() for name in self.inputs}
        for name in self.steps:
            if name.casefold() in taken:
                raise AskError(
                    f"{self.name}: the step {name} has the name of an input or of another step"
                )
            taken.add(name.casefold())

    def _check_types(self, con: duckdb.DuckDBPyConnection) -> None:
        said = {name: one.columns for name, one in self.inputs.items()} | {"gives": self.gives}
        places = {
            kind: f"{name}.{column}"
            for name, columns in said.items()
            for column, kind in columns.items()
        }
        for kind, place in places.items():  # each type is parsed once: many columns share one
            if not is_type_alone(con, kind):
                raise AskError(f"{self.name}: {place} is given a type that is none")

    def _hold(self, files: Mapping[str, str | Path]) -> tuple[list[str], HeldFiles]:
        """The file of each served table that is read, held open."""
        self._check_kept_by_parquet()
        paths = {}
        for table in sorted(self.reads):
            if table not in files:
                raise AskError(f"{self.name}: reads {table}, which no file was named for")
            if not os.path.isfile(files[table]):
                raise AskError(f"{self.name}: {table} is not there: {files[table]} is no file")
            paths[table] = os.fspath(files[table])
        try:
            return [*paths], HeldFiles([*paths.values()])
        except OSError as exc:
            raise AskError(f"{self.name}: a file of its tables could not be opened") from exc

    def _check_kept_by_parquet(self) -> None:
        for one in self.inputs.values():
            if one.source in (GIVEN, EMPTY):
                continue
            for column, kind in one.columns.items():
                if found := _NOT_IN_PARQUET.search(kind):
                    raise AskError(
                        f"{self.name}: {one.source}.{column} is {kind}, and a Parquet file does "
                        f"not keep {found[1] or found[2]} as it was. Ask with con"
                    )

    def _check_readable(self, own: duckdb.DuckDBPyConnection, relations: Mapping[str, str]) -> None:
        """After an error: read each file through, to name the table of one that can't be."""
        for table, view in relations.items():
            try:
                own.execute(f"select max(hash(t)) from {view} t").fetchall()
            except duckdb.Error:
                raise AskError(
                    f"{self.name}: {table} could not be read from its file: it is damaged, or "
                    "an array in it has another size than the query's column"
                ) from None

    def _viewed(
        self, own: duckdb.DuckDBPyConnection, held: tuple[list[str], HeldFiles]
    ) -> dict[str, str]:
        """A view of each held file, on a connection that is locked to those alone."""
        tables, filesystem = held
        own.register_filesystem(filesystem)
        _lock(own, filesystem.names)
        relations = {}
        for at, (table, path) in enumerate(zip(tables, filesystem.names, strict=True)):
            relations[table] = name = f"covenant_file_{at}"
            read = f"read_parquet({literal(path)}, hive_partitioning = false)"
            try:
                chosen = self._sized(table, described(own, f"from {read}"))
                own.execute(f"create view {name} as select {chosen} from {read}")
            except duckdb.Error as exc:
                raise AskError(f"{self.name}: {table} could not be read from its file") from exc
        return relations

    def _sized(self, table: str, found: Mapping[str, str]) -> str:
        """What to select from a table's file. Parquet keeps no size of an array, so a column that
        the query knows as one of a size is read as that again."""
        cast = [
            f"cast({quote(column)} as {kind}) as {quote(column)}"
            for one in self.inputs.values()
            if one.source == table
            for column, kind in one.columns.items()
            if found.get(column) not in (None, kind)
            and found[column] == re.sub(r"\[\d+\]", "[]", kind)
        ]
        return f"* replace ({', '.join(dict.fromkeys(cast))})" if cast else "*"

    def _checked(self, given: Mapping[str, Rows]) -> dict[str, list[dict[str, Any]]]:
        wanted = {name: one for name, one in self.inputs.items() if one.source == GIVEN}
        if wanted.keys() != given.keys():
            raise AskError(
                f"{self.name} takes the rows of {_listed(wanted)}, and was given {_listed(given)}"
            )
        for name, one in wanted.items():
            for row in given[name]:
                if row.keys() != one.columns.keys():
                    differ = _listed(row.keys() ^ one.columns.keys())
                    raise AskError(
                        f"{self.name}: a row of {name} has {_listed(one.columns)}, and one that "
                        f"was given differs in {differ}. The app and {self.build_id} don't fit"
                    )
                if empty := [column for column in one.required if row[column] is None]:
                    raise AskError(f"{self.name}: {name}.{empty[0]} is required, and is empty")
        return {name: [dict(row) for row in given[name]] for name in wanted}

    def _attached(self, con: duckdb.DuckDBPyConnection) -> dict[str, str]:
        """The served tables of the build that the query is of."""
        from covenant.build.kept import tables_file

        if not self.reads:
            return {}
        file = tables_file(self.folder) if self.folder else None
        if file is None or not file.is_file():
            raise AskError(
                f"the tables of {self.build_id} are not here; give a connection that has them, as "
                "con, and name their relations"
            )
        con.execute(f"ATTACH {literal(str(file))} AS {_BUILD} (READ_ONLY)")
        for table in self.reads:
            self._check_plain(con, table)
        return {t: ".".join([_BUILD, *map(quote, t.split(".", 1))]) for t in self.reads}

    def _check_plain(self, con: duckdb.DuckDBPyConnection, table: str) -> None:
        """Refuse what the build's file would work out while it is read: a view, or a column that is
        generated. Their SQL is in the file, where no check of the query's sees it."""
        schema, _, name = table.rpartition(".")
        there = "database_name = $1 and lower(schema_name) = lower($2) and lower({}) = lower($3)"
        worked = con.execute(
            f"select 1 from duckdb_views() where {there.format('view_name')} union all "
            f"select 1 from duckdb_columns() where {there.format('table_name')} and is_generated",
            [_BUILD, schema, name],
        ).fetchone()
        if worked:
            raise AskError(
                f"{self.name}: {table} is not a plain table in the file of {self.build_id}; ask "
                "with files"
            )

    def _answer(
        self,
        con: duckdb.DuckDBPyConnection,
        given: Mapping[str, Any],
        relations: Mapping[str, str],
        seconds: float | None,
    ) -> list[dict[str, Any]]:
        with con.cursor() as apart, time_limit(seconds, con, apart):
            self._check_tables(con, relations)
            # On a cursor, an error here ends no transaction of the app's.
            if apart.execute("select current_setting('TimeZone')").fetchone() != ("UTC",):
                apart.execute(IN_UTC)
            for name, rows in given.items():
                self._check_values(apart, name, rows)
            found = con.execute(self.sql(relations), dict(given)) if given else con
            return [dict(zip(self.gives, row, strict=True)) for row in found.fetchall()]

    def _check_values(self, con: duckdb.DuckDBPyConnection, name: str, rows: Rows) -> None:
        """Refuse a value that is another one, or none, in the type of its column. The message
        names its place alone, since a value can be private."""
        one = self.inputs[name]
        try:
            held = con.execute(self._rows(name, one, {}, {}), {name: rows}).fetchall()
        except (duckdb.InterruptException, duckdb.OutOfMemoryException):
            raise  # no value is to blame for these
        except duckdb.Error:
            held = [
                tuple(_cast(con, row[c], kind) for c, kind in one.columns.items()) for row in rows
            ]
        for at, (row, kept) in enumerate(zip(rows, held, strict=True), 1):
            for (column, kind), value in zip(one.columns.items(), kept, strict=True):
                if not _is_same(row[column], value):
                    raise AskError(
                        f"{self.name}: {name}.{column} is {kind}, which does not hold the value "
                        f"of row {at} as it was given. Round or convert it before you ask"
                    )

    def _check_tables(self, con: duckdb.DuckDBPyConnection, relations: Mapping[str, str]) -> None:
        """Refuse tables of another build, as far as their columns tell."""
        if lacking := set(self.reads) - relations.keys():
            raise AskError(f"{self.name} reads {_listed(lacking)}, which no relation was named for")
        for name, one in self.inputs.items():
            if one.source in (GIVEN, EMPTY):
                continue
            try:
                held = described(con, f"from {relations[one.source]}")
            except duckdb.CatalogException:
                raise AskError(f"{one.source} is not there, and {self.name} reads it") from None
            if wrong := [c for c, kind in one.columns.items() if held.get(c) != kind]:
                there = held.get(wrong[0], "not there")
                raise AskError(
                    f"{one.source}.{wrong[0]} is {there}, and {self.name} of {self.build_id} "
                    f"reads it for {name} as {one.columns[wrong[0]]}. They are of two builds"
                )


type _Held = tuple[
    tuple[Any, ...], AbstractContextManager[Any], duckdb.DuckDBPyConnection, dict[str, str]
]


class Kept:
    """A query that is asked of files again and again, on one locked connection that is kept.

    The connection is of one set of files and room. Another path, memory limit or disk limit makes
    a new one, and so does a question that fails. A file that is written over under the same path
    is not seen, as the one that was opened is held. Threads ask one after another.
    """

    def __init__(self, query: Query) -> None:
        self.query = query
        self._one_at_a_time = threading.Lock()
        self._kept: _Held | None = None

    def ask(
        self,
        given: Mapping[str, Rows],
        *,
        files: Mapping[str, str | Path],
        time_limit_s: float | None = TIME_LIMIT_S,
        memory_limit: str = MEMORY_LIMIT,
        max_temp_directory_size: str = MAX_TEMP_DIRECTORY_SIZE,
    ) -> list[dict[str, Any]]:
        """As `Query.ask` with `files`."""
        asked = self.query._checked(given)
        room = (memory_limit, max_temp_directory_size)
        of = (room, *(os.fspath(files.get(t, "")) for t in sorted(self.query.reads)))
        with self._one_at_a_time, self.query._in_time(time_limit_s):
            if (kept := self._kept) is None or kept[0] != of:
                self._close()
                opening = self.query._alone(files, room)
                own, named = opening.__enter__()
                kept = self._kept = (of, opening, own, named)
            try:
                return self.query._answer(kept[2], asked, kept[3], time_limit_s)
            except BaseException:
                self._close(*sys.exc_info())
                raise

    def close(self) -> None:
        with self._one_at_a_time:
            self._close()

    def _close(self, *error: Any) -> None:
        kept, self._kept = self._kept, None
        if kept is not None:
            kept[1].__exit__(*(error or (None, None, None)))


def _lock(con: duckdb.DuckDBPyConnection, paths: Sequence[str] = ()) -> None:
    """Leave the connection these files, and no way to be given more."""
    if paths:
        con.execute(f"SET allowed_paths = [{', '.join(map(literal, dict.fromkeys(paths)))}]")
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")


def _cast(con: duckdb.DuckDBPyConnection, value: Any, kind: str) -> Any:
    """The value in that type, or None where it can't be one."""
    try:
        return (con.execute(f"select cast($1 as {kind})", [value]).fetchone() or [None])[0]
    except (duckdb.InterruptException, duckdb.OutOfMemoryException):
        raise
    except duckdb.Error:
        return None


def _is_same(given: Any, held: Any) -> bool:
    """Whether what a column holds is still the value that was given for it."""
    if hasattr(given, "tolist"):
        given = given.tolist()  # of numpy
    if given is None or held is None:
        return given is held
    if isinstance(held, dict):
        return isinstance(given, Mapping) and _are_same(given, held)
    if isinstance(held, list | tuple):
        alike = isinstance(given, list | tuple) and len(given) == len(held)
        return alike and all(map(_is_same, given, held))
    if isinstance(held, str) or (isinstance(held, bool) and isinstance(given, str)):
        return True  # a text holds whatever it is made from
    try:
        return bool(given == held) or _reads_as(given, held)
    except (ValueError, TypeError, OverflowError, InvalidOperation):
        return False


def _are_same(given: Mapping[Any, Any], held: Mapping[Any, Any]) -> bool:
    """The fields of a struct, whose names have no case, or the pairs of a map."""
    if given.keys() == {"key", "value"} != held.keys():
        given = dict(zip(given["key"], given["value"], strict=True))
    if not given.keys() <= held.keys():
        given = {str(name).lower(): value for name, value in given.items()}
        held = {str(name).lower(): value for name, value in held.items()}
    return given.keys() <= held.keys() and all(
        _is_same(given.get(name), value) for name, value in held.items()
    )


def _reads_as(given: Any, held: Any) -> bool:
    """Whether two that Python calls unequal are one value, written another way."""
    if isinstance(held, dt.date):
        return _moment(given) == _moment(held)
    if isinstance(held, dt.time):
        return isinstance(given, str) and dt.time.fromisoformat(given) == held
    if isinstance(held, float) and not isinstance(given, int):
        # The nearest that a DOUBLE has, or a FLOAT, is what such a number means there.
        near = float(given)
        return near == held or struct.pack("f", near) == struct.pack("f", held)
    if isinstance(held, int | float | Decimal):
        return Decimal(str(given)) == Decimal(str(held))
    return str(given).lower() == str(held)


def _moment(value: Any) -> dt.datetime:
    """A day as its first moment, and a time with a zone as UTC says it."""
    if isinstance(value, str):
        value = dt.datetime.fromisoformat(value.strip())
    if not isinstance(value, dt.datetime):
        return dt.datetime.combine(value, dt.time())
    return value.astimezone(dt.UTC).replace(tzinfo=None) if value.tzinfo else value


def _listed(names: Iterable[str]) -> str:
    return ", ".join(sorted(names)) or "nothing"


def step(model: str) -> str:
    """What a model is called in the query."""
    return quote(f"{_AHEAD}{model}")


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def described(con: duckdb.DuckDBPyConnection, sql: str) -> dict[str, str]:
    """The columns of a query, with their types."""
    return {str(row[0]): str(row[1]) for row in con.execute(f"describe {sql}").fetchall()}
