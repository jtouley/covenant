"""What a model that covenant writes for `transform` does while dbt runs it (transform.py).

It hands a function of the project's own package its input in Arrow batches, and gives dbt-duckdb a
reader that DuckDB asks for one batch of the answer after the other. So neither side is ever whole
in Python's memory. A function has one of four forms, which covenant.yaml says under `transforms`:

    row       {column: value} to {column: value}. The key may be left out: it is the row's own
    batch     pyarrow.RecordBatch to pyarrow.RecordBatch, a row for each row, in any order
    group     the rows of one group, in order and one after the other, to its row, or to its rows
              where the table's key has more to it than the group
    source    nothing to rows

One that reads whole tables beside its input is called with those first, each a pyarrow.Table by
the name that the contract gives it, and gives the function of the form. `source` gives its rows.

What comes back is held to the contract before DuckDB sees it: its columns, its types with no value
changed on the way, what may be empty, and that each key of the input is there once. The
fingerprint of a row's input is never shown to the function, and is put beside the row of its key.

An error names the table, the function, the batch and a line of code, and never a value: what a
function raised, or what Arrow says of it, may quote a row.
"""

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from itertools import chain, groupby, islice
from types import TracebackType
from typing import Any, Literal

import pyarrow as pa

Form = Literal["row", "batch", "group", "source"]
Row = Mapping[str, Any]
Function = Callable[..., Any]
# How many rows a batch holds. More of them make nothing faster (docs/models.md) and take memory.
ROWS = 2048


class TransformFailed(RuntimeError):
    """A function gave something its table's contract does not have, or raised."""


@dataclass(frozen=True)
class Transform:
    """One table that a function makes. `schema` is its contract's, the fingerprint with it."""

    table: str
    called: str  # <module>:<function>
    form: Form
    schema: pa.Schema
    key: tuple[str, ...]
    fingerprint: str | None = None
    by: tuple[str, ...] = ()
    order: tuple[str, ...] = ()  # each with its direction, as SQL has it

    def run(
        self,
        function: Function,
        source: Any = None,
        pending: Any = None,
        beside: Mapping[str, Any] | None = None,
        rows: int = ROWS,
    ) -> pa.RecordBatchReader:
        """The table's rows, worked out as they are read. `source`, `pending` and `beside` are
        relations of dbt's. `pending` names the groups that have to be worked out."""
        whole = {name: _in_order(table) for name, table in (beside or {}).items()}
        if whole and self.form != "source":
            function = self._asked(function, "", **whole)
        batches: Iterator[pa.RecordBatch]
        if self.form == "source":
            batches = self._gathered(self._each(function, "", **whole), rows)
        elif self.form == "group":
            batches = self._gathered(
                self._grouped(function, self._sorted(source, pending), rows), rows
            )
        else:
            batches = self._batches(function, source, rows)
        return pa.RecordBatchReader.from_batches(_loose_schema(self.schema), batches)

    # ------------------------------------------------------------------- the forms

    def _batches(self, function: Function, source: Any, rows: int) -> Iterator[pa.RecordBatch]:
        for number, batch in enumerate(source.to_arrow_reader(rows), 1):
            if not batch.num_rows:
                continue
            at = f"batch {number:,}"
            marks = batch.column(self.fingerprint) if self.fingerprint else None
            given = batch.drop_columns([self.fingerprint]) if self.fingerprint else batch
            made = (self._by_row if self.form == "row" else self._by_batch)(function, given, at)
            order = self._places(made, given, at)
            yield self._whole(made, marks if order is None or marks is None else marks.take(order))

    def _by_row(self, function: Function, given: pa.RecordBatch, at: str) -> pa.RecordBatch:
        made = []
        for row in given.to_pylist():
            own = {name: row[name] for name in self.key}  # first, as a function may change its row
            made.append(self._of(own, self._asked(function, at, row), "key", at))
        return self._from_rows(made, at)

    def _of(self, own: Row, made: Any, what: str, at: str) -> dict[str, Any]:
        """A row that a function gives for this key, which it may leave out and not change."""
        row = {**own, **self._a_row(made, at)}
        if any(row[name] != value for name, value in own.items()):
            raise self._failed(f"gives a row another {what} than its input has", at)
        return row

    def _by_batch(self, function: Function, given: pa.RecordBatch, at: str) -> pa.RecordBatch:
        made = self._asked(function, at, given)
        if not isinstance(made, pa.RecordBatch):
            raise self._failed(f"gives a {type(made).__name__}, and no RecordBatch", at)
        self._check_names(made.schema.names, at)
        arrays = [self._converted(made.column(field.name), field, at) for field in self._fields]
        return pa.RecordBatch.from_arrays(arrays, schema=self._given_schema)

    def _sorted(self, source: Any, pending: Any) -> Any:
        """The rows of the groups to be worked out, group by group, each in its order."""
        by = ", ".join(f"src.{_quoted(name)}" for name in self.by)
        order = ", ".join([by, *(f"src.{one}" for one in self.order)])
        src = source.set_alias("src")
        if pending is None:
            return src.order(order)
        same = " and ".join(
            f"src.{_quoted(name)} is not distinct from given.{_quoted(name)}" for name in self.by
        )
        taken = f"src.*, given.{_quoted(str(self.fingerprint))}"
        # `order` of a relation sees only what is taken, so the order goes with the projection.
        return (
            src.join(pending.set_alias("given"), same).project(taken).set_alias("src").order(order)
        )

    def _grouped(self, function: Function, source: Any, rows: int) -> Iterator[dict[str, Any]]:
        one_each = {*self.key} == {*self.by}
        listed = (row for batch in source.to_arrow_reader(rows) for row in batch.to_pylist())
        groups = groupby(listed, key=lambda row: tuple(row[name] for name in self.by))
        for number, (key, members) in enumerate(groups, 1):
            at, first = f"group {number:,}", next(members)
            mark = {self.fingerprint: first[self.fingerprint]} if self.fingerprint else {}
            own = dict(zip(self.by, key, strict=True))
            made = self._asked(function, at, map(self._unmarked, chain([first], members)))
            for one in [made] if one_each else self._listed(made, at):
                yield self._of(own, one, "group", at) | mark

    def _unmarked(self, row: Row) -> dict[str, Any]:
        return {name: value for name, value in row.items() if name != self.fingerprint}

    def _gathered(self, listed: Iterator[Row], rows: int) -> Iterator[pa.RecordBatch]:
        """Rows that come one by one, as batches."""
        number = 0
        while held := list(islice(listed, rows)):
            number += 1
            marks = None
            if self.fingerprint:
                marks = pa.array([row[self.fingerprint] for row in held], pa.string())
                held = [self._unmarked(row) for row in held]
            yield self._whole(self._from_rows(held, f"batch {number:,} of its rows"), marks)

    def _each(self, function: Function, at: str, **named: Any) -> Iterator[Row]:
        for one in self._listed(self._asked(function, at, **named), at):
            yield self._a_row(one, at)

    def _listed(self, made: Any, at: str) -> Iterator[Any]:
        """What a function lists or yields, with whatever it raises on the way."""
        if isinstance(made, Mapping | str | bytes) or not isinstance(made, Iterable):
            raise self._failed(f"gives a {type(made).__name__}, and no rows", at)
        listed, end = iter(made), object()
        while (one := self._asked(next, at, listed, end)) is not end:
            yield one

    # ------------------------------------------------------------- held to the contract

    @property
    def _fields(self) -> list[pa.Field]:
        """The columns that the function gives."""
        return [field for field in self.schema if field.name != self.fingerprint]

    @property
    def _given_schema(self) -> pa.Schema:
        return _loose_schema(pa.schema(self._fields))

    def _a_row(self, one: Any, at: str) -> Row:
        if isinstance(one, Mapping):
            return one
        raise self._failed(f"gives a {type(one).__name__}, and no row", at)

    def _check_names(self, names: Iterable[str], at: str) -> None:
        held, asked = [*names], [field.name for field in self._fields]
        if lacking := [name for name in asked if name not in held]:
            raise self._failed(f"gives no {', '.join(lacking)}", at)
        if len(held) != len(asked):
            # Not named: a name that a function works out may be a value.
            more = f"{len(held) - len(asked)} that its contract does not have"
            raise self._failed(f"gives more columns, {more}: that has {', '.join(asked)}", at)

    def _from_rows(self, rows: Sequence[Row], at: str) -> pa.RecordBatch:
        for names in {tuple(row) for row in rows}:
            self._check_names(names, at)
        arrays = []
        for field in self._fields:
            values, array = [row[field.name] for row in rows], None
            with suppress(pa.ArrowException, TypeError, ValueError, OverflowError):
                array = pa.array(values, _loose(field.type))
            # Arrow drops a fraction, a field and an hour that the type has no room for.
            if array is None or not _same(values, array.to_pylist()):
                raise self._failed(f"gives {field.name} a value that is no {field.type}", at)
            self._check_filled(array, field, field.name, at)
            arrays.append(array)
        return pa.RecordBatch.from_arrays(arrays, schema=self._given_schema)

    def _converted(self, array: pa.Array, field: pa.Field, at: str) -> pa.Array:
        """An array of a function's own as the type of its column, where no value changes by it."""
        asked = _loose(field.type)
        if not array.type.equals(asked):
            made = None
            if _may_become(array.type, asked):
                with suppress(pa.ArrowException, ValueError):
                    made = array.cast(asked, safe=True)
            if made is None:
                raise self._failed(
                    f"gives {field.name} as {_loose(array.type)}, which is no {field.type}", at
                )
            array = made
        self._check_filled(array, field, field.name, at)
        return array

    def _check_filled(self, array: pa.Array, field: pa.Field, name: str, at: str) -> None:
        """That nothing is empty that may not be, at any depth."""
        if not field.nullable and array.null_count:
            raise self._failed(f"leaves {name} empty, which its contract requires", at)
        kind = field.type
        if pa.types.is_struct(kind):
            held = array.filter(array.is_valid()) if array.null_count else array
            for inner, values in zip(kind, held.flatten(), strict=True):
                self._check_filled(values, inner, f"{name}.{inner.name}", at)
        elif pa.types.is_list(kind) or pa.types.is_fixed_size_list(kind):
            self._check_filled(array.flatten(), kind.value_field, f"{name}[]", at)

    def _places(self, made: pa.RecordBatch, given: pa.RecordBatch, at: str) -> pa.Array | None:
        """For each row, the row of the input that has its key. None where they stand alike."""
        asked = [given.column(name).cast(made.schema.field(name).type) for name in self.key]
        held = [made.column(name) for name in self.key]
        alike = made.num_rows == given.num_rows and all(
            one.equals(other) for one, other in zip(asked, held, strict=True)
        )
        if alike:
            return None
        where = {key: place for place, key in enumerate(_tuples(asked))}
        found = [where.get(key) for key in _tuples(held)]
        if strange := found.count(None):
            raise self._failed(f"gives {strange:,} rows whose key is not in its input", at)
        if twice := len(found) - len({*found}):
            raise self._failed(f"gives {twice:,} keys more than once", at)
        if lost := given.num_rows - len(found):
            raise self._failed(f"gives no row for {lost:,} of {given.num_rows:,} it was given", at)
        return pa.array(found, pa.int64())

    def _whole(self, made: pa.RecordBatch, marks: pa.Array | None) -> pa.RecordBatch:
        """With the fingerprint of its input beside each row, in the contract's order."""
        schema = _loose_schema(self.schema)
        columns = [
            marks.cast(pa.string())
            if name == self.fingerprint and marks is not None
            else made.column(name)
            for name in schema.names
        ]
        return pa.RecordBatch.from_arrays(columns, schema=schema)

    # -------------------------------------------------------------------- what goes wrong

    def _asked(self, function: Function, at: str, *given: Any, **named: Any) -> Any:
        try:
            return function(*given, **named)
        except TransformFailed:
            raise
        except Exception as exc:
            said = f"raised {type(exc).__name__}{self._line(exc.__traceback__)}"
        # Outside the except, so that no traceback shows the first error with what it quotes.
        raise self._failed(said, at)

    def _line(self, trace: TracebackType | None) -> str:
        """The last line of the project's own code that an error came through, by module."""
        own, at = self.called.partition(":")[0].partition(".")[0], ""
        while trace is not None:
            name = str(trace.tb_frame.f_globals.get("__name__"))
            if name.partition(".")[0] == own:
                at = f" in {name}, line {trace.tb_lineno}"
            trace = trace.tb_next
        return at

    def _failed(self, what: str, at: str) -> TransformFailed:
        return TransformFailed(f"{self.table}: {self.called} {what}{at and f' ({at})'}")


def _in_order(relation: Any) -> pa.Table:
    """A whole table, its rows in the same order in each build."""
    columns = ", ".join(f"{_quoted(name)} nulls first" for name in relation.columns)
    return relation.order(columns).to_arrow_table()


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _tuples(columns: Sequence[pa.Array]) -> Iterator[tuple[Any, ...]]:
    return zip(*(column.to_pylist() for column in columns), strict=True)


def _loose_schema(schema: pa.Schema) -> pa.Schema:
    return pa.schema([pa.field(field.name, _loose(field.type)) for field in schema])


def _loose(kind: pa.DataType) -> pa.DataType:
    """The type without a word of what may be empty, which is checked by itself: two types that
    differ by it alone are two to Arrow, and one to DuckDB."""
    if pa.types.is_list(kind):
        return pa.list_(_loose(kind.value_type))
    if pa.types.is_fixed_size_list(kind):
        return pa.list_(_loose(kind.value_type), kind.list_size)
    if pa.types.is_struct(kind):
        return pa.struct([pa.field(field.name, _loose(field.type)) for field in kind])
    return kind


def _may_become(given: pa.DataType, asked: pa.DataType) -> bool:
    """Whether a safe cast from one type to the other changes no value, or stops at one it would."""
    types = pa.types
    if types.is_null(given) or given.equals(asked):
        return True
    if types.is_dictionary(given):
        return _may_become(given.value_type, asked)
    if types.is_list(asked) or types.is_fixed_size_list(asked):
        listed = (
            types.is_list(given) or types.is_large_list(given) or types.is_fixed_size_list(given)
        )
        return listed and _may_become(given.value_type, asked.value_type)
    if types.is_struct(asked):
        return (
            types.is_struct(given)
            and [field.name for field in given] == [field.name for field in asked]
            and all(
                _may_become(one.type, other.type) for one, other in zip(given, asked, strict=True)
            )
        )
    if types.is_floating(given) and types.is_floating(asked):
        return bool(given.bit_width <= asked.bit_width)
    if types.is_timestamp(given) and types.is_timestamp(asked):
        return (given.tz is None) == (asked.tz is None)
    texts = (types.is_string, types.is_large_string, types.is_string_view)
    kinds = (
        types.is_integer,
        types.is_decimal,
        types.is_time,
        lambda kind: any(f(kind) for f in texts),
    )
    return any(alike(given) and alike(asked) for alike in kinds)


def _same(given: Any, held: Any) -> bool:
    """Whether Arrow holds the values that it was given."""
    if isinstance(given, list | tuple):
        if not isinstance(held, list | tuple) or len(given) != len(held):
            return False
        return given == held or all(map(_same, given, held))
    if isinstance(given, Mapping):
        return (
            isinstance(held, dict)
            and given.keys() == held.keys()
            and all(_same(value, held[name]) for name, value in given.items())
        )
    return bool(given is held or given == held or (given != given and held != held))
