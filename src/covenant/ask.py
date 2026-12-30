"""Ask a question with a build's own SQL, in an app.

    from covenant.ask import Query

    portrait = Query.served(lake, "wine_portrait")
    rows = portrait.ask({"int_portrait_subjects": [{"subject_id": "a", "grape": "riesling"}]})

`queries` in covenant.yaml names it, and each build writes it into builds/<id>/queries: the SQL that
dbt compiled for that build, the columns it takes and gives, and the served tables it reads. A
question reads one build from beginning to end. Open the query again to ask the next one: that costs
a small file, and finds the build that is in use by then.

An app that keeps its tables elsewhere names the relation of each, and may ask on a connection of
its own: `portrait.ask(rows, con=con, relations={"marts.mart_reviews": "reviews"})`. The query then
reaches what that connection does.

This module needs neither the project's contracts nor its dbt.
"""

import datetime as dt
import hashlib
import json
import struct
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Self

import duckdb

from covenant.sqltext import literal, quote

FOLDER = "queries"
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
    ) -> list[dict[str, Any]]:
        """The answer to one question, a row for each that the model has. `given` holds the rows of
        each input that the app gives, every column by its name."""
        asked = self._checked(given)
        if con is not None:
            named = relations or {t: ".".join(map(quote, t.split(".", 1))) for t in self.reads}
            return self._answer(con, asked, named)
        if relations:
            raise AskError(
                f"{self.name} was given relations and no connection that has them. Give that too: "
                "ask(rows, con=con, relations=relations)"
            )
        with duckdb.connect() as own:
            own.execute("SET TimeZone = 'UTC'")
            named = self._attached(own)
            # The query may have come from a dataset, and reads nothing but what stands here now.
            # DuckDB takes this back for nobody.
            own.execute("SET enable_external_access = false")
            return self._answer(own, asked, named)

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
        return {t: ".".join([_BUILD, *map(quote, t.split(".", 1))]) for t in self.reads}

    def _answer(
        self,
        con: duckdb.DuckDBPyConnection,
        given: Mapping[str, Any],
        relations: Mapping[str, str],
    ) -> list[dict[str, Any]]:
        self._check_tables(con, relations)
        with con.cursor() as apart:  # an error here ends no transaction of the app's
            apart.execute("SET TimeZone = 'UTC'")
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


def _cast(con: duckdb.DuckDBPyConnection, value: Any, kind: str) -> Any:
    """The value in that type, or None where it can't be one."""
    try:
        return (con.execute(f"select cast($1 as {kind})", [value]).fetchone() or [None])[0]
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
