"""What the generated Python model does with a function's rows (callables.py), without dbt."""

import re
from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import duckdb
import pyarrow as pa
import pytest

from covenant.callables import Transform, TransformFailed

SECRET = "a word that no log may show"  # noqa: S105
KEY, MARK = pa.field("k", pa.int64(), nullable=False), pa.field("mark", pa.string(), nullable=False)
SAID = pa.field("said", pa.string())


@pytest.fixture
def con() -> Iterator[duckdb.DuckDBPyConnection]:
    with duckdb.connect() as con:
        con.execute("SET TimeZone = 'UTC'")
        yield con


def given(con, count: int):
    """`count` rows, each with a fingerprint that tells whose it is."""
    return con.sql(f"select i as k, 'v' || i as v, 'm' || i as mark from range({count}) as t(i)")


def transform(*fields: pa.Field) -> Transform:
    """A table t of k, its columns and the fingerprint."""
    schema = pa.schema([KEY, *(fields or (SAID,)), MARK])
    return Transform("t", f"{__name__}:f", schema, ("k",), "mark")


def taken(con, reader: pa.RecordBatchReader) -> list[tuple]:
    """The rows as DuckDB reads them, by a cursor of its own, which is how dbt-duckdb does."""
    return con.cursor().register("made", reader).sql("select * from made").fetchall()


def said(row: dict[str, Any]) -> dict[str, Any]:
    assert "mark" not in row
    return {"said": row["v"] + "!"}


@pytest.mark.parametrize("rows", [1, 3, 7, 2048, 5000])
@pytest.mark.parametrize("count", [0, 1, 7, 20])
def test_every_size_of_batch_gives_the_same_rows(con, count, rows) -> None:
    made = transform().run(said, given(con, count), rows=rows)
    assert made.schema.names == ["k", "said", "mark"]
    assert sorted(taken(con, made)) == [(i, f"v{i}!", f"m{i}") for i in range(count)]


def test_a_function_is_never_called_for_no_rows(con) -> None:
    def never(_: Any) -> Any:
        raise AssertionError

    assert taken(con, transform().run(never, given(con, 0))) == []


def test_a_function_may_change_the_row_it_is_given(con) -> None:
    def f(row):
        row["k"], row["said"] = 99, row.pop("v")
        del row["k"]
        return row

    assert taken(con, transform().run(f, given(con, 2))) == [(0, "v0", "m0"), (1, "v1", "m1")]


def test_a_row_is_known_by_all_of_its_key(con) -> None:
    fields = [pa.field("a", pa.int32()), pa.field("b", pa.string()), SAID]
    made = Transform("t", "x:f", pa.schema(fields), ("a", "b"))
    rows = con.sql("select * from (values (1, 'x'), (1, null), (2, 'x')) as t(a, b)")
    assert taken(con, made.run(lambda row: {"said": row["b"], "b": row["b"]}, rows)) == [
        (1, "x", "x"), (1, None, None), (2, "x", "x"),
    ]  # fmt: skip
    with pytest.raises(TransformFailed, match="another key than its input has"):
        made.run(lambda _: {"said": None, "b": "x"}, rows).read_all()


# ----------------------------------------------------------------------- the types

WIDE = {
    "listed": (pa.list_(pa.string()), [["a", None], [], None, ("b",)]),
    "part": (pa.struct([("n", pa.int32())]), [{"n": 1}, {"n": None}, None, {"n": 2}]),
    "parts": (pa.list_(pa.struct([("n", pa.int32())])), [[{"n": 1}, None], [], None, []]),
    "price": (pa.decimal128(18, 2), [Decimal("1.10"), Decimal("2"), None, Decimal("-0.01")]),
    "day": (pa.date32(), [date(2026, 1, 1), None, None, date(1, 1, 1)]),
    "at": (pa.timestamp("us", tz="UTC"), [datetime(2026, 1, 1, 9, tzinfo=UTC), None, None, None]),
    "local": (pa.timestamp("us"), [datetime(2026, 1, 1, 9), None, None, None]),
    "ratio": (pa.float64(), [1.5, float("inf"), None, 2]),
    "yes": (pa.bool_(), [True, False, None, True]),
    "raw": (pa.binary(), [b"\x00", b"", None, b"x"]),
}


@pytest.mark.parametrize("name", WIDE)
def test_every_type_comes_through_as_it_was_given(con, name) -> None:
    kind, values = WIDE[name]
    made = transform(pa.field(name, kind)).run(
        lambda row: {name: values[row["k"]]}, given(con, 4), rows=3
    )
    held = [row[1] for row in taken(con, made)]
    assert held == [list(v) if isinstance(v, tuple) else v for v in values]


NESTED = pa.field(
    "at", pa.struct([pa.field("n", pa.int32(), nullable=False), pa.field("o", pa.int32())])
)
FULL = pa.field("words", pa.list_(pa.field("item", pa.string(), nullable=False)))


@pytest.mark.parametrize(
    ("field", "value", "told"),
    [
        (pa.field("n", pa.int32()), 1.5, "gives n a value that is no int32"),
        (pa.field("n", pa.int32()), 2**40, "gives n a value that is no int32"),
        (pa.field("n", pa.int32()), SECRET, "gives n a value that is no int32"),
        (pa.field("s", pa.string()), b"a", "gives s a value that is no string"),
        (pa.field("s", pa.string()), 7, "gives s a value that is no string"),
        (pa.field("d", pa.date32()), datetime(2026, 1, 1, 9), "gives d a value that is no date32"),
        (pa.field("p", pa.decimal128(4, 2)), Decimal("1.234"), "gives p a value that is no dec"),
        (pa.field("t", pa.timestamp("us")), datetime(2026, 1, 1, tzinfo=UTC), "gives t a value"),
        (pa.field("t", pa.timestamp("us", tz="UTC")), datetime(2026, 1, 1), "gives t a value"),
        (pa.field("l", pa.list_(pa.string())), "abc", "gives l a value that is no list"),
        (pa.field("l", pa.list_(pa.string())), {"a"}, "gives l a value that is no list"),
        (NESTED, {"n": 1, "o": 1, "p": 1}, "gives at a value that is no struct"),
        (NESTED, {"n": 1}, "gives at a value that is no struct"),
        (NESTED, {"n": None, "o": 1}, "leaves at.n empty, which its contract requires"),
        (FULL, ["a", None], r"leaves words\[\] empty, which its contract requires"),
        (pa.field("n", pa.int32(), nullable=False), None, "leaves n empty, which its contract"),
    ],
)  # fmt: skip
def test_a_value_that_its_column_does_not_hold_is_refused(con, field, value, told) -> None:
    """Arrow by itself would cut most of these short without a word."""
    made = transform(field).run(lambda _: {field.name: value}, given(con, 1))
    with pytest.raises(TransformFailed, match=told) as failed:
        made.read_all()
    assert SECRET not in str(failed.value)


# --------------------------------------------------------------------- what fails


def refused(con, function, told: str, source=None, **beside: Any) -> None:
    """With nothing of what went wrong in its text, or in an error that a traceback would add."""
    with pytest.raises(TransformFailed, match=f"^t: {re.escape(__name__)}:f {told}") as failed:
        transform().run(function, source or given(con, 5), beside, rows=2).read_all()
    assert SECRET not in str(failed.value)
    assert failed.value.__cause__ is None
    assert failed.value.__context__ is None


@pytest.mark.parametrize(
    ("made", "told"),
    [
        ({}, "gives no said"),
        ({"said": "a", SECRET: 1}, "gives more columns, 1 that its contract does not have"),
        ({"said": "a", "mark": "x"}, "gives more columns, 1 that its contract does not have"),
        ({"said": "a", "k": None}, "leaves k empty, which its contract requires"),
        ({"said": "a", "k": SECRET}, "gives k a value that is no int64"),
        ({"said": "a", "k": 77}, "gives a row another key than its input has"),
        (None, "gives a NoneType, and no row"),
        ([("said", SECRET)], "gives a list, and no row"),
    ],
)
def test_a_row_that_its_contract_does_not_have_is_refused(con, made, told) -> None:
    refused(con, lambda _: made, rf"{told}.* \(batch 1\)")


@pytest.mark.parametrize("error", [ValueError, SystemExit, KeyboardInterrupt, TransformFailed])
def test_what_a_function_raises_is_told_without_what_it_says(con, error) -> None:
    """The second batch, so that the first one was handed on when it went wrong."""

    def f(row):
        if row["k"] == 3:
            raise error(SECRET)
        return said(row)

    line = f.__code__.co_firstlineno + 2
    told = rf"raised {error.__name__} in {re.escape(__name__)}, line {line} \(batch 2\)$"
    refused(con, f, told)


class Telling(Mapping):
    """A row that says what it holds when it is read or compared."""

    def __getitem__(self, name):
        raise KeyError(SECRET)

    def __iter__(self):
        raise RuntimeError(SECRET)

    def __len__(self):
        return 1

    def __eq__(self, other):
        raise RuntimeError(SECRET)


def test_what_a_function_gives_may_raise_as_well(con) -> None:
    refused(con, lambda _: Telling(), r"raised RuntimeError in .*, line \d+ \(batch 1\)$")
    refused(
        con, lambda _: {"said": Telling()}, r"gives said a value that is no string \(batch 1\)$"
    )


def test_a_row_that_python_has_no_value_for_is_not_quoted(con) -> None:
    source = con.sql("select 1::bigint as k, date '20000-01-01' as v, 'm' as mark")
    refused(con, said, r"can't be given a row that Python has no value for \(batch 1\)$", source)


def test_a_key_that_comes_as_another_type_is_not_quoted(con) -> None:
    made = Transform("t", "x:f", pa.schema([pa.field("k", pa.int32()), SAID]), ("k",))
    with pytest.raises(TransformFailed, match=r"another key than its input has \(batch 1\)$"):
        made.run(lambda _: {"k": 1, "said": ""}, con.sql(f"select {2**40} as k")).read_all()


def test_duckdb_makes_no_table_of_what_failed_halfway(con) -> None:
    def f(row):
        return {"said": "a"} if row["k"] < 4000 else {"said": len(SECRET)}

    reader = transform().run(f, given(con, 10_000))
    with pytest.raises(duckdb.Error, match=r"gives said a value that is no string \(batch 2\)"):
        con.cursor().register("made", reader).execute("create table made as select * from made")
    assert con.sql("select count(*) from duckdb_tables()").fetchall() == [(0,)]


# --------------------------------------------------------------------------- whole tables


def test_a_whole_table_is_handed_over_once_and_in_the_same_order(con) -> None:
    seen = []

    def f(words):
        seen.append(words.to_pylist())
        return lambda row: {"said": words["w"][row["k"]].as_py()}

    words = con.sql("select * from (values ('b', 2), (null, 3), ('a', 1)) as t(w, n)").project("w")
    made = transform().run(f, given(con, 3), beside={"words": words}, rows=1)
    assert [row[1] for row in taken(con, made)] == [None, "a", "b"]
    assert seen == [[{"w": None}, {"w": "a"}, {"w": "b"}]]


def test_one_that_reads_a_whole_table_may_raise_before_any_row(con) -> None:
    def f(words):
        raise LookupError(SECRET)

    refused(con, f, r"raised LookupError in .*, line \d+$", words=given(con, 1))
    refused(con, lambda words: SECRET, "gives a str, and no function$", words=given(con, 1))
    refused(con, lambda rows: said, "raised TypeError$", words=given(con, 1))
