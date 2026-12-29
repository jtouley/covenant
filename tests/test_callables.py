"""What the generated Python model does with a function's rows (callables.py), without dbt."""

import re
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.compute as pc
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


def transform(form="row", *more: pa.Field, fields=(SAID,), **said) -> Transform:
    said = {"key": ("k",), "fingerprint": "mark"} | said
    marks = [MARK] if said["fingerprint"] else []
    return Transform("t", f"{__name__}:f", form, pa.schema([KEY, *fields, *more, *marks]), **said)


def taken(con, reader: pa.RecordBatchReader) -> list[tuple]:
    """The rows as DuckDB reads them, by a cursor of its own, which is how dbt-duckdb does."""
    return con.cursor().register("made", reader).sql("select * from made").fetchall()


def said(row: dict[str, Any]) -> dict[str, Any]:
    assert "mark" not in row
    return {"said": row["v"] + "!"}


def said_by_batch(batch: pa.RecordBatch) -> pa.RecordBatch:
    words = pc.binary_join_element_wise(batch["v"], "!", "")
    return pa.record_batch({"said": words, "k": batch["k"]})


@pytest.mark.parametrize("rows", [1, 3, 7, 2048, 5000])
@pytest.mark.parametrize("count", [0, 1, 7, 20])
@pytest.mark.parametrize(("form", "function"), [("row", said), ("batch", said_by_batch)])
def test_every_size_of_batch_gives_the_same_rows(con, form, function, count, rows) -> None:
    made = transform(form).run(function, given(con, count), rows=rows)
    assert made.schema.names == ["k", "said", "mark"]
    assert sorted(taken(con, made)) == [(i, f"v{i}!", f"m{i}") for i in range(count)]


def test_a_function_is_never_called_for_no_rows(con) -> None:
    def never(_: Any) -> Any:
        raise AssertionError

    for form in ("row", "batch", "group"):
        how = {"by": ("k",), "order": ('"v" asc',)} if form == "group" else {}
        assert taken(con, transform(form, **how).run(never, given(con, 0))) == []


def test_a_fingerprint_follows_its_key_where_a_function_turns_the_rows_round(con) -> None:
    def turned(batch):
        return said_by_batch(batch.take(pa.array(range(batch.num_rows))[::-1]))

    made = taken(con, transform("batch").run(turned, given(con, 10), rows=4))
    assert sorted(made) == [(i, f"v{i}!", f"m{i}") for i in range(10)]
    assert [row[0] for row in made[:4]] == [3, 2, 1, 0]


def test_a_row_is_known_by_all_of_its_key(con) -> None:
    fields = [pa.field("a", pa.int32()), pa.field("b", pa.string()), SAID]
    made = Transform("t", "x:f", "batch", pa.schema(fields), ("a", "b"))
    rows = con.sql("select * from (values (1, 'x'), (1, 'y'), (2, 'x')) as t(a, b)")

    def turned(batch):
        batch = batch.take(pa.array([2, 0, 1]))
        return batch.append_column("said", batch["b"])

    assert taken(con, made.run(turned, rows)) == [(2, "x", "x"), (1, "x", "x"), (1, "y", "y")]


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
    made = transform(fields=[pa.field(name, kind)]).run(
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
    made = transform(fields=[field]).run(lambda _: {field.name: value}, given(con, 1))
    with pytest.raises(TransformFailed, match=told) as failed:
        made.read_all()
    assert SECRET not in str(failed.value)


@pytest.mark.parametrize(
    ("asked", "held", "fits"),
    [
        (pa.int64(), pa.array([1], pa.int8()), True),
        (pa.int8(), pa.array([1], pa.int64()), True),
        (pa.int8(), pa.array([1000], pa.int64()), False),
        (pa.string(), pa.array(["a"], pa.large_string()), True),
        (pa.string(), pa.array(["a"]).dictionary_encode(), True),
        (pa.string(), pa.nulls(1), True),
        (pa.string(), pa.array([1]), False),
        (pa.float64(), pa.array([1.5], pa.float32()), True),
        (pa.float32(), pa.array([1.1], pa.float64()), False),
        (pa.int32(), pa.array([1.0]), False),
        (pa.bool_(), pa.array([1]), False),
        (pa.decimal128(18, 2), pa.array([Decimal("1.5")]), True),
        (pa.decimal128(18, 2), pa.array([Decimal("1.555")]), False),
        (pa.date32(), pa.array([datetime(2026, 1, 1, 9)]), False),
        (pa.timestamp("us", tz="UTC"), pa.array([datetime(2026, 1, 1)]), False),
        (pa.list_(pa.int64()), pa.array([[1]], pa.list_(pa.int32())), True),
        (pa.list_(pa.int64()), pa.array([["a"]]), False),
        (pa.struct([("n", pa.int64())]), pa.array([{"n": 1}], pa.struct([("n", pa.int8())])), True),
        (pa.struct([("n", pa.int64())]), pa.array([{"m": 1}]), False),
    ],
)  # fmt: skip
def test_an_array_of_another_type_is_taken_where_no_value_changes(con, asked, held, fits) -> None:
    made = transform("batch", fields=[pa.field("c", asked)]).run(
        lambda batch: pa.record_batch({"k": batch["k"], "c": held}), given(con, 1)
    )
    if fits:
        assert made.read_all().column("c").to_pylist() == held.to_pylist()
    else:
        with pytest.raises(TransformFailed, match=r"gives c as .*, which is no "):
            made.read_all()


# --------------------------------------------------------------------- what fails


def refused(con, form, function, told: str, count: int = 5, rows: int = 2, **how) -> str:
    with pytest.raises(TransformFailed, match=told) as failed:
        transform(form, **how).run(function, given(con, count), rows=rows).read_all()
    text = str(failed.value)
    assert SECRET not in text
    assert f"t: {__name__}:f " in text
    return text


@pytest.mark.parametrize(
    ("made", "told"),
    [
        ({}, "gives no said"),
        ({"said": "a", SECRET: 1}, "gives more columns, 1 that its contract does not have"),
        ({"said": "a", "mark": "x"}, "gives more columns, 1 that its contract does not have"),
        ({"said": "a", "k": 77}, "gives a row another key than its input has"),
        (None, "gives a NoneType, and no row"),
        ([("said", SECRET)], "gives a list, and no row"),
    ],
)
def test_a_row_that_its_contract_does_not_have_is_refused(con, made, told) -> None:
    refused(con, "row", lambda _: made, rf"{told}.* \(batch 1\)")


@pytest.mark.parametrize(
    ("change", "told"),
    [
        (lambda b: b.drop_columns(["said"]), "gives no said"),
        (lambda b: b.append_column(SECRET, b["k"]), "gives more columns, 1 that its contract"),
        (lambda b: b.append_column("k", b["k"]), "gives more columns, 1 that its contract"),
        (lambda b: b.slice(1), "gives no row for 1 of 2 it was given"),
        (lambda b: b.take(pa.array([0, 0])), "gives 1 keys more than once"),
        (lambda b: b.take(pa.array([0, 1, 1])), "gives 1 keys more than once"),
        (lambda b: b.set_column(0, "k", pc.add(b["k"], 50)), "gives 2 rows whose key is not in"),
        (lambda b: b.set_column(0, "k", pa.nulls(2, pa.int64())), "leaves k empty, which its"),
        (lambda b: b.to_pylist(), "gives a list, and no RecordBatch"),
    ],
)
def test_a_batch_that_its_contract_does_not_have_is_refused(con, change, told) -> None:
    def made(batch):
        kept = pa.record_batch({"k": batch["k"], "said": batch["v"]})
        return change(kept)

    refused(con, "batch", made, told)


@pytest.mark.parametrize("form", ["row", "batch", "group"])
def test_what_a_function_raises_is_told_without_what_it_says(con, form) -> None:
    """The second batch, so that the first one was handed on when it went wrong."""

    def f(some):
        rows = {"row": lambda: [some], "batch": lambda: some.to_pylist(), "group": lambda: some}
        if [row for row in rows[form]() if row["k"] == 3]:
            raise ValueError(SECRET)
        return (
            said(some)
            if form == "row"
            else said_by_batch(some)
            if form == "batch"
            else {"said": "a"}
        )

    how = {"by": ("k",), "order": ('"v" asc',)} if form == "group" else {}
    at = r"group 4" if form == "group" else "batch 2"
    line = f.__code__.co_firstlineno + 3
    told = rf"raised ValueError in {re.escape(__name__)}, line {line} \({at}\)"
    refused(con, form, f, told, **how)


def test_duckdb_makes_no_table_of_what_failed_halfway(con) -> None:
    def f(row):
        return {"said": "a"} if row["k"] < 4000 else {"said": len(SECRET)}

    reader = transform().run(f, given(con, 10_000))
    with pytest.raises(duckdb.Error, match=r"gives said a value that is no string \(batch 2\)"):
        con.cursor().register("made", reader).execute("create table made as select * from made")
    assert con.sql("select count(*) from duckdb_tables()").fetchall() == [(0,)]


# ------------------------------------------------------------- whole tables, groups, source


def test_a_whole_table_is_handed_over_once_and_in_the_same_order(con) -> None:
    seen = []

    def f(words):
        seen.append(words.to_pylist())
        return lambda row: {"said": words["w"][row["k"]].as_py()}

    words = con.sql("select * from (values ('b', 2), (null, 3), ('a', 1)) as t(w, n)").project("w")
    made = transform().run(f, given(con, 3), beside={"words": words}, rows=1)
    assert [row[1] for row in taken(con, made)] == [None, "a", "b"]
    assert seen == [[{"w": None}, {"w": "a"}, {"w": "b"}]]


VISITS = "select i // 7 as k, i, 'm' || i // 7 as mark from range(20) as t(i) order by hash(i)"


def visits(rows) -> dict[str, Any]:
    return {"said": " ".join(str(row["i"]) for row in rows)}


@pytest.mark.parametrize("rows", [1, 3, 7, 20, 2048])
def test_a_group_goes_on_over_the_end_of_a_batch(con, rows) -> None:
    how = transform("group", by=("k",), order=('"i" desc',), fingerprint=None)
    source = con.sql(VISITS).project("k, i")
    assert taken(con, how.run(visits, source, rows=rows)) == [
        *((0, "6 5 4 3 2 1 0"), (1, "13 12 11 10 9 8 7"), (2, "19 18 17 16 15 14")),
    ]


def test_only_the_groups_that_are_asked_for_are_read(con) -> None:
    how = transform("group", by=("k",), order=('"i" desc',))
    source = con.sql(VISITS).project("k, i")
    asked = con.sql("select 2::bigint as k, 'new' as mark")
    assert taken(con, how.run(visits, source, asked)) == [(2, "19 18 17 16 15 14", "new")]


def test_a_function_may_leave_the_rest_of_a_group_unread(con) -> None:
    how = transform("group", by=("k",), order=('"i" asc',), fingerprint=None)
    source = con.sql(VISITS).project("k, i")
    made = how.run(lambda rows: {"said": str(next(rows)["i"])}, source, rows=2)
    assert taken(con, made) == [(0, "0"), (1, "7"), (2, "14")]


def test_a_group_may_have_several_rows_where_the_key_does(con) -> None:
    place = pa.field("place", pa.int64(), nullable=False)
    how = transform("group", place, by=("k",), order=('"i" asc',), key=("k", "place"))
    source = con.sql(VISITS).project("k, i")

    def f(rows):
        for place, row in enumerate(rows):
            if row["i"] % 5 == 0:
                yield {"place": place, "said": str(row["i"])}

    asked = con.sql("select distinct k, mark from (" + VISITS + ")")
    made = taken(con, how.run(f, source, asked, rows=3))
    assert made == [(0, "0", 0, "m0"), (0, "5", 5, "m0"), (1, "10", 3, "m1"), (2, "15", 1, "m2")]


def test_a_group_can_not_name_another(con) -> None:
    how = {"by": ("k",), "order": ('"v" asc',)}
    told = "gives a row another group than its input has"
    refused(con, "group", lambda _: {"k": 99, "said": "a"}, told, **how)


def test_a_source_has_no_input(con) -> None:
    how = transform("source", fingerprint=None)
    rows = [{"k": 1, "said": "a"}, {"said": None, "k": 2}]
    assert taken(con, how.run(lambda: rows)) == [(1, "a"), (2, None)]
    assert taken(con, how.run(lambda: iter(()))) == []
    with pytest.raises(TransformFailed, match=r"gives a str, and no rows$"):
        how.run(lambda: SECRET).read_all()

    def f(words):
        yield {"k": 1, "said": words["w"][0].as_py()}
        raise KeyError(SECRET)

    beside = {"words": con.sql("select 'x' as w")}
    with pytest.raises(TransformFailed, match=r"raised KeyError in .*, line \d+$") as failed:
        how.run(f, beside=beside).read_all()
    assert SECRET not in str(failed.value)


def test_one_that_reads_a_whole_table_may_raise_before_any_row(con) -> None:
    def f(words):
        raise LookupError(SECRET)

    with pytest.raises(TransformFailed, match=r"raised LookupError in .*, line \d+$") as failed:
        transform().run(f, given(con, 1), beside={"words": given(con, 1)})
    assert SECRET not in str(failed.value)
    assert failed.value.__cause__ is None
    assert failed.value.__context__ is None
