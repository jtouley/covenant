"""What a contract's fields promise of its values, asked of values made by hand: each option as a
condition, the same limit as a rule's, and what is refused because nothing would check it.

A new option or refusal is a row in a table here. Whether every type and place judge it the same is
for test_judged.py."""

import json
import re
from decimal import Decimal
from types import SimpleNamespace

import duckdb
import pytest

from covenant import quality
from covenant.contracts import ContractError, Rule
from covenant.lake.typed import _outcome
from covenant.project import parse_yaml
from covenant.promises import Part, among, in_test, limits, parts
from covenant.sqltext import number

# One for the file: opening one costs more than what is asked of it.
DB = duckdb.connect(config={"threads": 1})


def holding(value, kind: str) -> duckdb.DuckDBPyConnection:
    """The connection, with one value of this type as the column c of the table t."""
    DB.execute(f"create or replace table t as select cast($v as {kind}) as c", {"v": value})
    return DB


def broken_by(doc: dict, kind: str, value) -> list[str]:
    """The options a value of this type breaks."""
    con = holding(value, kind)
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
        ("date", "DATE", {"minimum": "2026-04-15"}, "2026-04-15", "2026-04-14"),
        (
            "timestamp",
            "TIMESTAMP",
            {"minimum": "2026-04-15T12:34:56"},
            "2026-04-15 12:34:56",
            "2026-04-15 12:34:55.999999",
        ),
        (
            "timestamp",
            "TIMESTAMP",
            {"maximum": "2026-01-01T10:00:00.5"},
            "2026-01-01 10:00:00.5",
            "2026-01-01 10:00:00.500001",
        ),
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


@pytest.mark.parametrize("kind", ["BIGINT", "HUGEINT", "DECIMAL(18, 2)", "DECIMAL(38, 0)"])
@pytest.mark.parametrize("bound", [2**53 + 1, 2**53 + 3, -(2**53) - 1, 1e15, 400, 0])
def test_a_bound_is_exact_where_its_column_is(kind, bound) -> None:
    """Above 2**53 a float skips whole numbers, so a limit written as one was off by a little."""
    around = {name: int(bound) + step for name, step in (("below", -1), ("on", 0), ("above", 1))}
    rows = " union all ".join(f"select '{n}', cast({v} as {kind})" for n, v in around.items())
    DB.execute(f"create or replace table t(name, c) as {rows}")
    for option, breaks in (
        ("minimum", {"below"}),
        ("maximum", {"above"}),
        ("exclusiveMinimum", {"below", "on"}),
        ("exclusiveMaximum", {"on", "above"}),
    ):
        doc = {"logicalType": "integer", "logicalTypeOptions": {option: bound}}
        (limit,) = limits(doc, "c", kind)
        found = DB.execute(f"select name from t where {limit.broken}").fetchall()
        assert {name for (name,) in found} == breaks, option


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
        ("UHUGEINT", [0, -1], "-1 is no UHUGEINT"),
        # 36 digits before the point and three after it are more than DuckDB has.
        ("DECIMAL(38, 2)", ["1.005"], "39 digits"),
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


def of(logical: str, **options) -> dict:
    return {"logicalType": logical, "logicalTypeOptions": options}


def as_written(option: str, limit: str) -> dict:
    """A bound as a contract's file has it."""
    return of("number", **{option: parse_yaml(limit, "a.yaml")})


NOT_TEXTS = "uniqueItems in a JSON is asked of texts"
TOO_MANY = "a DECIMAL of DuckDB has at most 38 digits"


@pytest.mark.parametrize(
    ("doc", "kind", "said"),
    [
        # Nothing would check it.
        (of("string", format="email"), "VARCHAR", "format of a string.*write a pattern"),
        (of("string", maxLenght=3), "VARCHAR", "maxLenght of a string is not checked"),
        (of("date", maximum="tomorrow"), "DATE", "tomorrow"),
        (of("number", minimum="low"), "DOUBLE", "low"),
        (of("object", minProperties=1), "STRUCT(a INTEGER)", "counted on a JSON or a MAP"),
        (of("array", uniqueItems=True), "JSON", NOT_TEXTS),
        (of("array", uniqueItems=True) | {"items": {"logicalType": "number"}}, "JSON", NOT_TEXTS),
        # It could only be compared as a DOUBLE: a value a cent below 1e36 is that same DOUBLE.
        (of("number", maximum=1e36), "DECIMAL(38, 2)", TOO_MANY),
        (of("number", maximum=1), "DECIMAL(38, 38)", TOO_MANY),
        (of("number", maximum=1e-38), "DECIMAL(9, 2)", TOO_MANY),
        # 1.000000000000000000000000000001 was a multiple of 1.
        *(
            (of("number", multipleOf=step), kind, f"a multiple of {step} in a DECIMAL.* takes more")
            for kind, step in (
                ("DECIMAL(38, 30)", 1),
                ("DECIMAL(9, 2)", 10**19),
                ("DECIMAL(38, 38)", 0.05),
            )
        ),
        # No endless bound: DuckDB took it for the name of a column.
        *(
            (of("number", maximum=end), "DOUBLE", f"Options: {end} is no number to compare with")
            for end in (float("inf"), float("nan"), "1e400")
        ),
        # A bound that does not fit beside its column: DuckDB would stop the build at the first
        # value that is too long for the type of both.
        *(
            (
                as_written("minimum", limit),
                kind,
                f"beside one with [0-9]+ decimals takes {digits} digits",
            )
            for limit, kind, digits in (
                ("0.125", "DECIMAL(38, 2)", 39),
                ("0.5", "HUGEINT", 40),
                ("1", "DECIMAL(38, 38)", 39),
                ("1e36", "DECIMAL(38, 2)", 39),
                (f"0.{'0' * 36}1", "DECIMAL(9, 2)", 44),
            )
        ),
        # Finer than the column's type.
        (
            of("timestamp", maximum="2026-01-01T10:00:00.5"),
            "TIMESTAMP_S",
            r"2026-01-01T10:00:00.5 is no TIMESTAMP_S, which would",
        ),
        # A day, which the column would take for its midnight.
        (
            of("timestamp", maximum="2026-01-01"),
            "TIMESTAMP",
            "2026-01-01 .*a TIMESTAMP would take it for its midnight. Give the time too, such as "
            "2026-01-01T00:00:00",
        ),
    ],
)
def test_a_limit_nothing_would_check_is_refused(doc, kind, said) -> None:
    with pytest.raises(ValueError, match=said):
        limits(doc, "c", kind)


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
        (
            {"name": "a", "logicalType": "integer", "enum": [{"value": "1"}]},
            "JSON",
            "enum values are not of the column's type: '1' is no int",
        ),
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


# ------------------------------ the same limit as a rule's, and as dbt's test takes it

LEAST = f"0.{'0' * 37}1"  # above zero that a DECIMAL holds
LONGEST = "DECIMAL(38, 38)"
RULE = {
    "minimum": ("mustBeGreaterOrEqualTo", "<"),
    "maximum": ("mustBeLessOrEqualTo", ">"),
    "exclusiveMinimum": ("mustBeGreaterThan", "<="),
    "exclusiveMaximum": ("mustBeLessThan", ">="),
}


def rule_of(operator: str, limit: str) -> quality.Check:
    said = f"name: limited\ntype: sql\nquery: select max(c) from {{object}}\n{operator}: {limit}\n"
    rule = Rule(parse_yaml(said, "orders.odcs.yaml"))
    rule.check()
    config = SimpleNamespace(references={})
    table = SimpleNamespace(
        id="orders", rules=lambda: [(None, rule)], project=SimpleNamespace(config=config)
    )
    return quality.own_checks(table, {"orders": table})[0]


def kept(rule: quality.Check, value: str, kind: str) -> tuple[bool, bool]:
    """Whether a rule holds, as a load is judged and as the build's SQL has it."""
    con = holding(value, kind)
    loaded = _outcome(con, rule, {quality.TABLE: "t"})
    ((built,),) = con.execute(
        f"select {rule.condition} from (select max(c) as value from t)"
    ).fetchall()
    return loaded == "pass", built


def answer(sql: str) -> object:
    return quality.answered(DB, sql)


@pytest.mark.parametrize("sign", ["", "-"])
@pytest.mark.parametrize("option", RULE)
@pytest.mark.parametrize(
    "limit",
    ["0.1", "0.0001", "0.00001", "0.0000001", "1.5e-30", "0.3", "7", "16777216", "1e16", "1e20"],
)
def test_the_bound_of_a_float_column_is_the_limit_of_a_rule(option, limit, sign) -> None:
    """DuckDB compares a FLOAT with 0.00001 as a FLOAT and with 1e-05 as a DOUBLE."""
    operator, broken = RULE[option]
    limit = sign + limit
    ((bound,), said) = limits(as_written(option, limit), "c", "FLOAT"), float(limit)
    at_the_limit = not option.startswith("exclusive")
    assert kept(rule_of(operator, limit), limit, "FLOAT") == (at_the_limit, at_the_limit)
    sql = f"select {bound.broken}, c {broken} {in_test(said, 'number', 'FLOAT')} from t"
    assert holding(limit, "FLOAT").execute(sql).fetchone() == (not at_the_limit,) * 2, sql


# More digits than a DECIMAL has, with the 0 before a point: DuckDB would compare each as a DOUBLE.
TOO_LONG = [
    "1e-38",
    "9.99999999999999999e-39",
    "1e-50",
    "1e-400",
    f"0.{'3' * 38}",
    f"12.{'3' * 37}",
]
TOO_LONG += ["1e38", "1e40", "9" * 39]


@pytest.mark.parametrize("sign", ["", "-"])
@pytest.mark.parametrize("limit", TOO_LONG)
def test_a_limit_that_duckdb_can_not_compare_exactly_is_refused(limit, sign) -> None:
    refused = (
        "takes [0-9]+ digits, and a DECIMAL of DuckDB has at most 38 digits .*/covenant/issues/90"
    )
    with pytest.raises(ContractError, match=f"limited: mustBe .* {refused}"):
        rule_of("mustBe", f'"{sign}{limit}"')
    for kind in ("FLOAT", "HUGEINT", "DECIMAL(9, 2)", "DECIMAL(38, 0)", LONGEST):
        doc = {"logicalType": "number", "logicalTypeOptions": {"minimum": sign + limit}}
        with pytest.raises(ValueError, match=f"Options: {re.escape(sign + limit)} {refused}"):
            limits(doc, "c", kind)


@pytest.mark.parametrize("limit", [f"0.{'0' * 36}1", "1" + "0" * 37, "9" * 38, f"1.{'3' * 37}"])
def test_a_limit_of_as_many_digits_as_a_decimal_has_is_exact(limit) -> None:
    assert answer(f"select {number(limit)}") == Decimal(limit)
    assert answer(f"select {number('-' + limit)}") == Decimal("-" + limit)


def test_a_limit_beside_its_column_may_take_all_38_digits() -> None:
    most = "9" * 36
    for limit, kind, held in (
        ("0.12", "DECIMAL(38, 2)", f"{most}.99"),
        ("0.125", "DECIMAL(37, 2)", f"{most[1:]}.99"),
        (f"0.{'1' * 18}", "BIGINT", "9223372036854775807"),
        ("1" + "0" * 37, "HUGEINT", "9" * 38),
        (LEAST[:-1], LONGEST, LEAST),
    ):
        ((bound,), limit) = limits(as_written("maximum", f'"{limit}"'), "c", kind), Decimal(limit)
        found = holding(held, kind).execute(f"select {bound.broken} from t").fetchone()
        assert found == (True,), limit


@pytest.mark.parametrize("limit", ["1e-38", "-0.00001", "1e38", "1e300", "0.1"])
def test_a_value_at_the_bound_of_a_double_column_is_inside(limit) -> None:
    for option in ("minimum", "maximum"):
        (bound,) = limits(as_written(option, limit), "c", "DOUBLE")
        found = holding(limit, "DOUBLE").execute(f"select {bound.broken} from t").fetchone()
        assert found == (False,)


@pytest.mark.parametrize("kind", ["DOUBLE", "FLOAT"])
def test_a_float_and_a_double_are_each_judged_as_what_they_are(kind) -> None:
    assert kept(rule_of("mustBe", "0.1"), "0.1", kind) == (True, True)


def test_the_argument_of_dbts_test_keeps_every_digit() -> None:
    assert in_test(9007199254740993, "integer", "HUGEINT") == 9007199254740993
    assert in_test(-9007199254740993, "integer", "HUGEINT") == -9007199254740993
    assert in_test(0.125, "number", "DOUBLE") == 0.125
    for edge, past in ((2**64 - 1, 2**64), (-(2**63), -(2**63) - 1)):  # as dbt's manifest has it
        assert in_test(edge, "integer", "HUGEINT") == edge
        assert in_test(past, "integer", "HUGEINT") == str(past)
    long = "-9007199254740993.25"
    assert in_test(long, "number", "DECIMAL(38,2)") == long


def test_a_limit_between_two_floats_is_the_one_that_duckdb_takes() -> None:
    """Python makes a DOUBLE of it first, which lies in the middle, and then the other FLOAT."""
    limit, value = "-251.54898834228516", "-251.54898071289062"
    assert kept(rule_of("mustBeLessOrEqualTo", limit), value, "FLOAT") == (False, False)


def test_a_number_is_as_long_as_the_digits_that_count() -> None:
    long = "-123456789012345678901234567890123456.78000"
    assert answer(f"select {number(long, 2)}") == Decimal(long)
    most = 10**38 - 1
    assert answer(f"select {number(most)}") == most
    with pytest.raises(ValueError, match="takes 39 digits"):
        number(most + 1)
    with pytest.raises(ValueError, match="beside one with 2 decimals takes 39 digits"):
        number("9" * 37, 2)


def test_a_day_in_a_json_is_bounded_as_a_day() -> None:
    day = {"name": "day", "logicalType": "date", "logicalTypeOptions": {"minimum": "2026-04-15"}}
    doc = {"name": "n", "logicalType": "object", "properties": [day]}
    assert broken_parts(doc, "JSON", '{"day": "2026-04-14"}') == {"n.day minimum"}
    assert broken_parts(doc, "JSON", '{"day": "2026-04-15"}') == set()
