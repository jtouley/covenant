"""What a model that covenant writes for `transform` does while dbt runs it (transform.py).

It hands a function of the project's own package its input row by row, {column: value} to
{column: value}, and gives dbt-duckdb a reader that DuckDB asks for one batch of the answer after
the other. So neither side is ever whole in Python's memory. The function may leave the key out: it
is the row's own.

One that reads whole tables beside its input is called with those first, each a pyarrow.Table by
the name that the contract gives it, and gives the function that is given the rows.

What comes back is held to the contract before DuckDB sees it: its columns, its types with no value
changed on the way, what may be empty, and the key of the row it was made from. The fingerprint of
a row's input is never shown to the function, and is put beside the row of its key.

An error names the table, the function, the batch and a line of code, and never a value: what a
function raised, or what Arrow says of it, may quote a row.
"""

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from types import TracebackType
from typing import Any

import pyarrow as pa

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
    schema: pa.Schema
    key: tuple[str, ...]
    fingerprint: str | None = None

    def run(
        self,
        function: Function,
        source: Any,
        beside: Mapping[str, Any] | None = None,
        rows: int = ROWS,
    ) -> pa.RecordBatchReader:
        """The table's rows, worked out as they are read. `source` and `beside` are relations of
        dbt's."""
        if beside:
            whole = {name: _in_order(table) for name, table in beside.items()}
            function = self._asked(function, "", **whole)
            if not callable(function):
                raise self._failed(f"gives a {type(function).__name__}, and no function", "")
        batches = self._batches(function, source, rows)
        return pa.RecordBatchReader.from_batches(_loose_schema(self.schema), batches)

    def _batches(self, function: Function, source: Any, rows: int) -> Iterator[pa.RecordBatch]:
        for number, batch in enumerate(source.to_arrow_reader(rows), 1):
            if not batch.num_rows:
                continue
            at = f"batch {number:,}"
            given = batch.drop_columns([self.fingerprint]) if self.fingerprint else batch
            listed = _listed(given)
            if listed is None:
                raise self._failed("can't be given a row that Python has no value for", at)
            made = self._held([self._row(function, row, at) for row in listed], at)
            if not all(_alike(given[name], made[name]) for name in self.key):
                raise self._failed("gives a row another key than its input has", at)
            if self.fingerprint:
                made[self.fingerprint] = batch[self.fingerprint].cast(pa.string())
            schema = _loose_schema(self.schema)
            yield pa.RecordBatch.from_arrays([made[name] for name in schema.names], schema=schema)

    def _row(self, function: Function, given: dict[str, Any], at: str) -> Row:
        own = {name: given[name] for name in self.key}  # first, as a function may change its row
        made = self._asked(function, at, given)
        if not isinstance(made, Mapping):
            raise self._failed(f"gives a {type(made).__name__}, and no row", at)
        return {**own, **self._asked(dict, at, made)}  # a mapping of its own kind may raise too

    # ------------------------------------------------------------- held to the contract

    def _held(self, rows: Sequence[Row], at: str) -> dict[str, pa.Array]:
        """The columns that the function gives, by name."""
        asked = [field for field in self.schema if field.name != self.fingerprint]
        for names in {tuple(row) for row in rows}:
            self._check_names(names, [field.name for field in asked], at)
        arrays = {}
        for field in asked:
            array = _array([row[field.name] for row in rows], _loose(field.type))
            if array is None:
                raise self._failed(f"gives {field.name} a value that is no {field.type}", at)
            self._check_filled(array, field, field.name, at)
            arrays[field.name] = array
        return arrays

    def _check_names(self, held: Iterable[str], asked: Sequence[str], at: str) -> None:
        held = [*held]
        if lacking := [name for name in asked if name not in held]:
            raise self._failed(f"gives no {', '.join(lacking)}", at)
        if len(held) != len(asked):
            # Not named: a name that a function works out may be a value.
            more = f"{len(held) - len(asked)} that its contract does not have"
            raise self._failed(f"gives more columns, {more}: that has {', '.join(asked)}", at)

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

    # -------------------------------------------------------------------- what goes wrong

    def _asked(self, function: Function, at: str, *given: Any, **named: Any) -> Any:
        try:
            return function(*given, **named)
        except BaseException as exc:  # sys.exit(row) says as much of a row as any other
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


def _listed(batch: pa.RecordBatch) -> list[dict[str, Any]] | None:
    """Its rows, or none where Python has no such value, as for a day after the year 9999."""
    with suppress(Exception):
        return [*batch.to_pylist()]
    return None


def _alike(given: pa.Array, made: pa.Array) -> bool:
    with suppress(pa.ArrowException):  # which quotes what it can't cast
        return bool(made.equals(given.cast(made.type)))
    return False


def _array(values: list[Any], kind: pa.DataType) -> pa.Array | None:
    """The values as a column, or none where one of them is not of its type. Arrow drops a
    fraction, a field and an hour that the type has no room for, so they are read back."""
    with suppress(Exception):  # which may quote a value, or come from one that compares itself
        array = pa.array(values, kind)
        if _same(values, array.to_pylist()):
            return array
    return None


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
