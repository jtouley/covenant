"""What a contract's fields promise of its values, asked of values made by hand."""

import json
from contextlib import nullcontext

import duckdb
import pytest

from covenant.promises import Part, among, in_test, limits, parts
from covenant.sqltext import number


def broken_by(doc: dict, kind: str, value) -> list[str]:
    """The options a value of this type breaks."""
    con = duckdb.connect()
    con.execute(f"create table t as select cast($v as {kind}) as c", {"v": value})
    return [
        limit.option
        for limit in limits(doc, "c", kind)
        if con.execute(f"select {limit.broken} from t").fetchone()[0]
    ]


@pytest.mark.parametrize(
    ("logical", "kind", "options", "kept", "breaks"),
    [
        ("number", "DOUBLE", {"minimum": 0}, 0, -0.1),
        ("integer", "INTEGER", {"maximum": 5}, 5, 6),
        ("number", "DECIMAL(9, 2)", {"exclusiveMinimum": 0}, "0.01", 0),
        ("number", "DOUBLE", {"exclusiveMaximum": 1}, 0.99, 1),
        ("integer", "BIGINT", {"multipleOf": 5}, -15, 7),
        ("integer", "BIGINT", {"multipleOf": 5}, 100000000000000000, 100000000000000001),
        ("integer", "UHUGEINT", {"multipleOf": 5}, 10**38, 10**38 + 1),
        ("integer", "INTEGER", {"multipleOf": 2.5}, 5, 2),
        ("number", "DECIMAL(18, 2)", {"multipleOf": 0.01}, "1000000.19", None),
        ("number", "DECIMAL(18, 2)", {"multipleOf": 0.05}, "1000000.15", "1000000.19"),
        ("number", "DECIMAL(18, 2)", {"multipleOf": 0.125}, "-0.50", "0.10"),
        ("number", "DECIMAL(38, 2)", {"multipleOf": 0.004}, f"{'9' * 36}.98", f"{'9' * 36}.99"),
        ("number", "DECIMAL(4, 1)", {"multipleOf": 100000}, 0, "1.5"),
        ("string", "VARCHAR", {"minLength": 2}, "ab", "a"),
        ("string", "VARCHAR", {"maxLength": 2}, "é!", "abc"),
        ("string", "VARCHAR", {"pattern": "^[a-z]+$"}, "ab", "aB"),
        ("date", "DATE", {"maximum": "2026-01-31"}, "2026-01-31", "2026-02-01"),
        (
            "timestamp",
            "TIMESTAMP",
            {"exclusiveMinimum": "2026-01-01T00:00"},
            "2026-01-02",
            "2026-01-01",
        ),
        (
            "timestamp",
            "TIMESTAMPTZ",
            {"minimum": "2026-01-01T02:00+02:00"},
            "2026-01-01 00:00Z",
            "2025-12-31 23:59Z",
        ),
        ("time", "TIME", {"minimum": "09:30:00"}, "09:30:00", "09:29:59"),
        ("array", "VARCHAR[]", {"minItems": 1}, ["a"], []),
        ("array", "JSON", {"maxItems": 1}, "[1]", "[1, 2]"),
        ("array", "INTEGER[]", {"uniqueItems": True}, [1, 2, None, None], [1, 1]),
        ("vector", "FLOAT[]", {"dimensions": 2}, [1, 2], [1, 2, 3]),
        ("object", "JSON", {"required": ["a"]}, '{"a": 0}', '{"a": null}'),
        ("object", "STRUCT(b INTEGER)", {"required": ["b"]}, {"b": 2}, {"b": None}),
        ("object", "JSON", {"minProperties": 2}, '{"a": 1, "b": 1}', '{"a": 1}'),
        ("object", "MAP(VARCHAR, INTEGER)", {"maxProperties": 1}, {"a": 1}, {"a": 1, "b": 2}),
    ],
)
def test_each_limit_of_the_standard_is_asked_of_a_value(
    logical, kind, options, kept, breaks
) -> None:
    doc = {"logicalType": logical, "logicalTypeOptions": options}
    assert broken_by(doc, kind, kept) == []
    assert breaks is None or broken_by(doc, kind, breaks) == list(options)
    assert broken_by(doc, kind, None) == [], "a missing value is for `required` to judge"


def test_the_items_of_a_json_are_told_apart_where_they_are_texts() -> None:
    """1 and 1.0 are one number, and {"a": 1, "b": 2} is {"b": 2, "a": 1}: as texts they are not."""
    doc = {"logicalType": "array", "logicalTypeOptions": {"uniqueItems": True}}
    texts = doc | {"items": {"logicalType": "string"}}
    assert broken_by(texts, "JSON", '["a", "b"]') == []
    assert broken_by(texts, "JSON", r'["a", "\u0061"]') == ["uniqueItems"]
    for items in ({}, {"items": {"logicalType": "number"}}):
        with pytest.raises(ValueError, match="uniqueItems in a JSON is asked of texts"):
            broken_by(doc | items, "JSON", "[1, 1.0]")


@pytest.mark.parametrize("kind", ["BIGINT", "HUGEINT", "DECIMAL(18, 2)", "DECIMAL(38, 0)"])
@pytest.mark.parametrize("bound", [2**53 + 1, 2**53 + 3, -(2**53) - 1, 1e15, 400, 0])
def test_a_bound_is_exact_where_its_column_is(kind, bound) -> None:
    """Above 2**53 a float skips whole numbers, so a limit written as one was off by a little."""
    around = {name: int(bound) + step for name, step in (("below", -1), ("on", 0), ("above", 1))}
    for option, breaks in (
        ("minimum", {"below"}),
        ("maximum", {"above"}),
        ("exclusiveMinimum", {"below", "on"}),
        ("exclusiveMaximum", {"on", "above"}),
    ):
        doc = {"logicalType": "integer", "logicalTypeOptions": {option: bound}}
        assert {name for name, value in around.items() if broken_by(doc, kind, value)} == breaks


def test_a_bound_keeps_its_words_where_a_float_says_the_same() -> None:
    doc = {"logicalType": "number", "logicalTypeOptions": {"maximum": 400}}
    assert limits(doc, "c", "BIGINT")[0].broken == "c > 400.0"
    assert number(1e17) == "100000000000000000"
    for endless in ("inf", "nan"):
        with pytest.raises(ValueError, match="is no number to compare with"):
            number(float(endless))


def test_a_bound_of_37_decimals_is_told_from_the_one_beside_it() -> None:
    bound = f"0.1{'1':0>36}"
    doc = {"logicalType": "number", "logicalTypeOptions": {"minimum": bound}}
    assert broken_by(doc, "DECIMAL(38, 38)", bound) == []
    assert broken_by(doc, "DECIMAL(38, 38)", "0.1") == ["minimum"]


@pytest.mark.parametrize(
    ("bound", "kind"), [(1e36, "DECIMAL(38, 2)"), (1, "DECIMAL(38, 38)"), (1e-38, "DECIMAL(9, 2)")]
)
def test_a_bound_that_could_only_be_compared_as_a_double_is_refused(bound, kind) -> None:
    """A value a cent below 1e36 is that same DOUBLE."""
    with pytest.raises(ValueError, match="a DECIMAL of DuckDB has at most 38 digits"):
        limits({"logicalType": "number", "logicalTypeOptions": {"maximum": bound}}, "c", kind)


@pytest.mark.parametrize(
    ("kind", "step"),
    [("DECIMAL(38, 30)", 1), ("DECIMAL(9, 2)", 10**19), ("DECIMAL(38, 38)", 0.05)],
)
def test_a_multiple_that_duckdb_would_work_out_as_a_double_is_refused(kind, step) -> None:
    """1.000000000000000000000000000001 was a multiple of 1."""
    doc = {"logicalType": "number", "logicalTypeOptions": {"multipleOf": step}}
    with pytest.raises(ValueError, match=f"a multiple of {step} in a DECIMAL.* takes more than"):
        limits(doc, "c", kind)


@pytest.mark.parametrize(
    ("kind", "said"),
    [
        ("DOUBLE", "a number of type DOUBLE is near"),
        ("FLOAT", "a number of type FLOAT is near"),
        ("JSON", "a number inside a JSON is read as a DOUBLE"),
    ],
)
def test_only_an_exact_number_has_multiples(kind, said) -> None:
    """999999999999998 was a multiple of 3 inside a JSON, as a third of it is near a whole one."""
    asked = {"logicalType": "integer", "logicalTypeOptions": {"multipleOf": 3}}
    said = (
        f"multipleOf 3 is asked of whole numbers and decimals, and {said}. Give it a DECIMAL or a "
        "whole type, or write a rule$"
    )
    with pytest.raises(ValueError, match=said):
        if kind == "JSON":
            doc = {"name": "c", "logicalType": "object", "properties": [{"name": "n", **asked}]}
            list(parts(doc, "c", kind))
        limits({**asked, "logicalType": "number"}, "c", kind)


@pytest.mark.parametrize(
    ("kind", "values", "is_in", "is_out"),
    [
        ("DECIMAL(19, 2)", [1e16], ["10000000000000000.00"], ["10000000000000000.01"]),
        ("DECIMAL(19, 2)", [1e16, 0.5], ["10000000000000000", "0.5"], ["10000000000000000.01"]),
        ("DECIMAL(9, 2)", [1e-05, 0, 7], ["0", "7"], ["0.01", "6.99"]),
        ("DECIMAL(9, 2)", ["1.005", "2.5"], ["2.50"], ["1.00", "1.01"]),
        ("INTEGER", ["0.5", "3"], ["3"], ["0", "1"]),
        ("BIGINT", [1e16, 2**53], [10**16, 2**53], [10**16 + 1, 2**53 + 1]),
        ("UHUGEINT", [1e22, 3], [10**22, 3], [10**22 + 1]),
        ("DECIMAL(38, 0)", [5.0, 1e37], ["5", "1" + "0" * 37], ["9" * 38, "1" + "0" * 36 + "1"]),
        ("FLOAT", [0.00001, 0.1], ["0.00001", "0.1"], ["0.1000001"]),
        ("DOUBLE", [1e-50, 0.1, 1e300], ["1e-50", "0.1", "1e300"], ["1.0000000000000002e-50"]),
        ("DECIMAL(9, 2)", ["1.01", 3, 0.5], ["1.01", "3", "0.50"], ["1.00"]),
        ("VARCHAR", ["1.005", "a"], ["1.005", "a"], ["1.01", "b"]),
        ("BOOLEAN", [True], ["true"], ["false"]),
    ],
)
def test_a_listed_value_is_found_by_every_digit(kind, values, is_in, is_out) -> None:
    listed = ", ".join(among(values, kind))
    for given, found in [*((v, True) for v in is_in), *((v, False) for v in is_out)]:
        asked = f"select '{given}'::{kind} in ({listed})"
        assert duckdb.sql(asked).fetchall() == [(found,)], (given, listed)


@pytest.mark.parametrize(
    ("kind", "values", "said"),
    [
        ("DECIMAL(38, 2)", [0.125], "takes 39 digits"),
        ("DECIMAL(20, 2)", [1e30, 1e-10], "takes 41 digits"),
        ("DECIMAL(38, 2)", ["0.125"], "takes 39 digits"),
        ("INTEGER", ["9" * 36 + ".1", "0.125"], "takes 39 digits"),
        ("INTEGER", [float("inf")], "inf is no number to compare with"),
        ("DOUBLE", [float("nan")], "nan is no number to compare with"),
        ("DOUBLE", [2**53 + 1], "9007199254740993: a DOUBLE holds 9007199254740992 in its place$"),
        ("UHUGEINT", [3, -1], "^-1 is no UHUGEINT, and DuckDB compares the two as DOUBLE$"),
    ],
)
def test_a_list_that_can_only_be_compared_nearly_is_refused(kind, values, said) -> None:
    with pytest.raises(ValueError, match=said):
        among(values, kind)


def test_a_whole_number_inside_a_json_is_whole() -> None:
    field = {"name": "n", "logicalType": "integer", "logicalTypeOptions": {"minimum": 0}}
    _, part = parts({"name": "c", "logicalType": "object", "properties": [field]}, "c", "JSON")
    told = next(limit for limit in part.limits if limit.option == "type")
    for given, broken in (("3", False), ("-7.0", False), ("1e3", False), ("1.5", True)):
        asked = f"select {told.broken} from (select '{given}'::json as part)"
        assert duckdb.sql(asked).fetchall() == [(broken,)], given


@pytest.mark.parametrize(
    ("value", "said"), [(2**53 + 1, "a DOUBLE holds"), (float("inf"), "no number to compare")]
)
def test_a_number_listed_inside_a_json_is_one_that_a_double_holds(value, said) -> None:
    def listed(logical: str, kind: str, one: float) -> list:
        field = {"name": "n", "logicalType": logical, "enum": [{"value": one}]}
        doc = {"name": "c", "logicalType": "object", "properties": [field]}
        return [part.listed for part in parts(doc, "c", kind) if part.listed]

    with pytest.raises(ValueError, match=said):
        listed("number", "JSON", value)
    (inside,) = listed("number", "JSON", 0.1)
    given = [("0.1", False), ("0.2", True), ("1e-1", False), ('"0.1"', None), ("null", None)]
    for text, broken in given:  # a text is no number, which is for its type to say
        asked = f"select {inside} from (select '{text}'::json as part)"
        assert duckdb.sql(asked).fetchall() == [(broken,)], text
    assert listed("integer", "STRUCT(n BIGINT)", 2**53 + 1)
    assert listed("string", "JSON", "a")


@pytest.mark.parametrize("kind", ["HUGEINT", "UHUGEINT", "DECIMAL(38, 0)", "DECIMAL(37, 0)"])
def test_the_longest_whole_number_may_have_a_bound(kind) -> None:
    longest = "9" * (37 if "37" in kind else 38)
    for bound in (0, 100):
        doc = {"logicalType": "number", "logicalTypeOptions": {"minimum": bound}}
        assert broken_by(doc, kind, longest) == []
        argument = in_test(bound, "number", kind)
        asked = f"select '{longest}'::{kind} < {argument}"
        assert duckdb.sql(asked).fetchall() == [(False,)]


@pytest.mark.parametrize("bound", [float("inf"), float("nan"), "1e400"])
def test_a_double_has_no_endless_bound(bound) -> None:
    """DuckDB took it for the name of a column."""
    doc = {"logicalType": "number", "logicalTypeOptions": {"maximum": bound}}
    with pytest.raises(ValueError, match=f"Options: {bound} is no number to compare with"):
        limits(doc, "c", "DOUBLE")


def test_a_whole_number_inside_a_json_is_bounded_where_a_double_is_exact() -> None:
    def bounded(logical: str, most: int, *listed: int) -> tuple:
        field = {"name": "n", "logicalType": logical, "logicalTypeOptions": {"maximum": most}}
        field["enum"] = [{"value": one} for one in listed]
        _, part = parts({"name": "c", "logicalType": "object", "properties": [field]}, "c", "JSON")
        return part.limits

    said = (
        r"a number inside a JSON is read as a DOUBLE, which is exact below 2\^53\. "
        "Leave it out, or give the field as text and a pattern$"
    )
    for sign in (1, -1):
        assert bounded("integer", sign * (2**53 - 1)) and bounded("number", sign * 2**53)
        with pytest.raises(ValueError, match=said):
            bounded("integer", sign * 2**53)
        with pytest.raises(ValueError, match=said):
            bounded("integer", 7, 1, sign * 2**53)
        assert bounded("integer", 7, sign * (2**53 - 1)) and bounded("number", 7, sign * 2**53)


def test_every_cent_is_a_multiple_of_a_cent() -> None:
    doc = {"logicalType": "number", "logicalTypeOptions": {"multipleOf": 0.01}}
    amounts = "select cast(i / 100 as decimal(18, 2)) as c from range(999950000, 1000050000) t(i)"
    (limit,) = limits(doc, "c", "DECIMAL(18, 2)")
    found = f"select count(*) from ({amounts}) where {limit.broken}"
    assert duckdb.sql(found).fetchall() == [(0,)]


def test_a_multiple_inside_a_list_or_an_object_is_asked_exactly() -> None:
    each = {"logicalType": "integer", "logicalTypeOptions": {"multipleOf": 5}}
    doc = {"name": "c", "logicalType": "array", "items": each}
    (part,) = (p for p in parts(doc, "c", "BIGINT[]") if p.limits)
    assert part.limits[0].broken == "part % 5 <> 0"


def test_what_only_describes_a_value_asks_nothing() -> None:
    zoned = {"logicalType": "timestamp", "logicalTypeOptions": {"timezone": True}}
    sized = {"logicalType": "vector", "logicalTypeOptions": {"dimensions": 3}}
    assert limits(zoned, "c", "TIMESTAMP WITH TIME ZONE") == ()
    assert limits(sized, "c", "FLOAT[3]") == (), "the type holds it already"


@pytest.mark.parametrize(
    ("logical", "kind", "options", "said"),
    [
        ("string", "VARCHAR", {"format": "email"}, "format of a string.*write a pattern"),
        ("string", "VARCHAR", {"maxLenght": 3}, "maxLenght of a string is not checked"),
        ("date", "DATE", {"maximum": "tomorrow"}, "tomorrow"),
        ("number", "DOUBLE", {"minimum": "low"}, "low"),
        ("object", "STRUCT(a INTEGER)", {"minProperties": 1}, "counted on a JSON or a MAP"),
    ],
)
def test_a_limit_nothing_would_check_is_refused(logical, kind, options, said) -> None:
    with pytest.raises(ValueError, match=said):
        limits({"logicalType": logical, "logicalTypeOptions": options}, "c", kind)


LABELS = {
    "name": "reading",
    "logicalType": "object",
    "properties": [
        {
            "name": "labels",
            "logicalType": "array",
            "required": True,
            "items": {
                "logicalType": "object",
                "properties": [
                    {
                        "name": "year",
                        "logicalType": "integer",
                        "logicalTypeOptions": {"minimum": 1800},
                    },
                    {
                        "name": "colour",
                        "logicalType": "string",
                        "required": True,
                        "enum": [{"value": "red"}, {"value": "white"}],
                    },
                ],
            },
        }
    ],
}
READING = "STRUCT(labels STRUCT(year INTEGER, colour VARCHAR)[])"


def broken_parts(doc: dict, kind: str, sent: str | None) -> set[str]:
    con = duckdb.connect()
    con.execute(f"create table t as select cast(cast($v as JSON) as {kind}) as c", {"v": sent})

    def asked(part: Part) -> list[tuple[str, str]]:
        found = [(limit.option, limit.broken) for limit in part.limits]
        return found + ([("enum", part.listed)] if part.listed else [])

    return {
        f"{part.path} {option}"
        for part in parts(doc, "c", kind)
        for option, condition in asked(part)
        if con.execute(f"select {part.broken(condition)} from t").fetchone()[0]
    }


@pytest.mark.parametrize("kind", ["JSON", READING])
@pytest.mark.parametrize(
    ("sent", "broken"),
    [
        ({"labels": [{"year": 1900, "colour": "red"}, {"year": None, "colour": "white"}]}, set()),
        ({"labels": []}, set()),
        (None, set()),
        ({"labels": None}, {"reading.labels required"}),
        (
            {"labels": [{"year": 1900, "colour": "red"}, {"year": 17, "colour": None}]},
            {"reading.labels[].year minimum", "reading.labels[].colour required"},
        ),
        ({"labels": [{"year": 1900, "colour": "blue"}]}, {"reading.labels[].colour enum"}),
    ],
)
def test_the_fields_inside_a_column_keep_their_promises(kind, sent, broken) -> None:
    assert broken_parts(LABELS, kind, None if sent is None else json.dumps(sent)) == broken


def test_a_number_inside_json_has_to_be_one() -> None:
    sent = json.dumps({"labels": [{"year": "old", "colour": "red"}]})
    assert broken_parts(LABELS, "JSON", sent) == {"reading.labels[].year type"}


def test_a_part_the_type_does_not_have_is_refused() -> None:
    items = {"name": "c", "logicalType": "array", "items": {"logicalType": "string"}}
    with pytest.raises(ValueError, match=r"c\[\]: STRUCT\(a INTEGER\) has no such part"):
        list(parts(items, "c", "STRUCT(a INTEGER)"))


def test_the_values_and_keys_of_a_map_are_asked_too() -> None:
    doc = {
        "name": "prices",
        "logicalType": "map",
        "map": {
            "key": {"logicalType": "string", "logicalTypeOptions": {"maxLength": 3}},
            "value": {"logicalType": "number", "logicalTypeOptions": {"minimum": 0}},
        },
    }
    for kind in ("JSON", "MAP(VARCHAR, DOUBLE)"):
        assert broken_parts(doc, kind, '{"USD": 1}') == set()
        found = broken_parts(doc, kind, '{"euro": -1}')
        assert found == {"prices{key} maxLength", "prices{value} minimum"}


@pytest.mark.parametrize(
    ("field", "kind", "said"),
    [
        ({"name": "b"}, "STRUCT(a INTEGER)", r"c\.b: STRUCT\(a INTEGER\) has no such part"),
        (
            {"name": "a", "physicalType": "INTEGER"},
            "STRUCT(a VARCHAR)",
            r"c\.a: said to be INTEGER, and STRUCT\(a VARCHAR\) holds VARCHAR there",
        ),
        ({"name": "a", "logicalType": "integer"}, "STRUCT(a VARCHAR)", r"c\.a: said to be integer"),
        ({"name": "a", "unique": True}, "JSON", r"c\.a: unique is checked on a column"),
        (
            {"name": "a", "logicalType": "string", "logicalTypeOptions": {"format": "uuid"}},
            "JSON",
            r"c\.a: format of a string",
        ),
        ({"name": "a"}, "VARCHAR", "a VARCHAR has no parts to describe"),
    ],
)
def test_a_promise_inside_a_column_that_nothing_would_check_is_refused(field, kind, said) -> None:
    with pytest.raises(ValueError, match=said):
        list(parts({"name": "c", "logicalType": "object", "properties": [field]}, "c", kind))


@pytest.mark.parametrize(
    ("values", "kind", "written"),
    [
        ([0], "UHUGEINT", ["0"]),
        ([5, 0.25], "DECIMAL(9, 2)", ["5", "0.25"]),  # a whole number as the contract says it
        # A text of as many decimals as the column has is cast to it, and a longer one would round.
        (["1.25", "1.005"], "DECIMAL(9, 2)", ["'1.25'", "1.005"]),
        (["n/a", "1.5"], "INTEGER", ["'n/a'", "1.5"]),
    ],
)
def test_a_list_is_written_so_that_no_value_becomes_another(values, kind, written) -> None:
    assert among(values, kind) == written


@pytest.mark.parametrize(
    ("values", "kind", "said"),
    [
        ([0, -1], "UHUGEINT", "-1 is no UHUGEINT"),
        # 36 digits before the point and three after it are more than DuckDB has.
        (["1.005"], "DECIMAL(38, 2)", "39 digits"),
    ],
)
def test_a_list_that_would_be_compared_as_a_double_is_refused(values, kind, said) -> None:
    with pytest.raises(ValueError, match=said):
        among(values, kind)


@pytest.mark.parametrize(
    ("bound", "kind", "said"),
    [
        ("2026-01-01T10:00:00.5", "TIMESTAMP", None),
        ("2026-01-01T10:00:00.5", "TIMESTAMP_S", "is no TIMESTAMP_S, which would"),
        ("2026-01-01", "TIMESTAMP", "a TIMESTAMP would take it for its midnight. Give the time "
         "too, such as 2026-01-01T00:00:00"),
    ],
)  # fmt: skip
def test_a_bound_is_a_moment_that_its_column_can_hold(bound, kind, said) -> None:
    doc = {"logicalType": "timestamp", "logicalTypeOptions": {"maximum": bound}}
    with pytest.raises(ValueError, match=f"{bound} .*{said}") if said else nullcontext():
        assert limits(doc, "c", kind)


def test_a_listed_value_of_another_kind_is_told_as_one_of_the_enum() -> None:
    doc = {"logicalType": "object", "properties": [
        {"name": "n", "logicalType": "integer", "enum": [{"value": "1"}]}]}  # fmt: skip
    with pytest.raises(ValueError, match="enum values are not of the column's type: '1' is no int"):
        list(parts({"name": "c", **doc}, "c", "JSON"))
