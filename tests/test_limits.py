"""A limit is one number wherever it is judged: as a rule and as a column's bound, in the build, in
dbt's own test and when a load is read. Most of these cases were found by an independent review of
the release, and those of the second half by changing the code and seeing no test fail."""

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
from covenant.promises import limits, parts
from covenant.sqltext import exact, number, recorded

LEAST = f"0.{'0' * 37}1"  # above zero that a DECIMAL holds
LONGEST = "DECIMAL(38, 38)"
RULE = {
    "minimum": ("mustBeGreaterOrEqualTo", "<"),
    "maximum": ("mustBeLessOrEqualTo", ">"),
    "exclusiveMinimum": ("mustBeGreaterThan", "<="),
    "exclusiveMaximum": ("mustBeLessThan", ">="),
}


def rule_of(operator: str, limit: str) -> quality.Check:
    said = f"name: limited\ntype: sql\nquery: select max(n) from {{object}}\n{operator}: {limit}\n"
    rule = Rule(parse_yaml(said, "orders.odcs.yaml"))
    rule.check()
    config = SimpleNamespace(references={})
    table = SimpleNamespace(
        id="orders", rules=lambda: [(None, rule)], project=SimpleNamespace(config=config)
    )
    return quality.own_checks(table, {"orders": table})[0]


def bounded(option: str, limit: str) -> dict:
    return {"logicalType": "number", "logicalTypeOptions": {option: parse_yaml(limit, "a.yaml")}}


def holding(value: str, kind: str) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(config={"threads": 1})
    con.execute(f"create table orders as select '{value}'::{kind} as n")
    return con


def kept(rule: quality.Check, value: str, kind: str) -> tuple[bool, bool]:
    """Whether a rule holds, as a load is judged and as the build's SQL has it."""
    with holding(value, kind) as con:
        loaded = _outcome(con, rule, {quality.TABLE: "orders"})
        ((built,),) = con.execute(
            f"select {rule.condition} from (select max(n) as value from orders)"
        ).fetchall()
    return loaded == "pass", built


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
    (bound,) = limits(bounded(option, limit), "n", "FLOAT")
    at_the_limit = not option.startswith("exclusive")
    assert kept(rule_of(operator, limit), limit, "FLOAT") == (at_the_limit, at_the_limit)
    with holding(limit, "FLOAT") as con:
        sql = f"select {bound.broken}, n {broken} {bound.argument} from orders"
        assert con.execute(sql).fetchone() == (not at_the_limit, not at_the_limit), sql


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
            limits(doc, "n", kind)


@pytest.mark.parametrize("limit", [f"0.{'0' * 36}1", "1" + "0" * 37, "9" * 38, f"1.{'3' * 37}"])
def test_a_limit_of_as_many_digits_as_a_decimal_has_is_exact(limit) -> None:
    assert asked(f"select {number(limit)}") == Decimal(limit)
    assert asked(f"select {number('-' + limit)}") == Decimal("-" + limit)


@pytest.mark.parametrize(
    ("limit", "kind", "digits"),
    [
        ("0.125", "DECIMAL(38, 2)", 39),
        ("0.5", "HUGEINT", 40),
        ("1", LONGEST, 39),
        ("1e36", "DECIMAL(38, 2)", 39),
        (f"0.{'0' * 36}1", "DECIMAL(9, 2)", 44),
    ],
)
def test_a_limit_that_does_not_fit_beside_its_column_is_refused(limit, kind, digits) -> None:
    """DuckDB would stop the build at the first value that is too long for the type of both."""
    with pytest.raises(ValueError, match=f"beside one with [0-9]+ decimals takes {digits} digits"):
        limits(bounded("minimum", limit), "n", kind)


def test_a_limit_beside_its_column_may_take_all_38_digits() -> None:
    most = "9" * 36
    for limit, kind, held in (
        ("0.12", "DECIMAL(38, 2)", f"{most}.99"),
        ("0.125", "DECIMAL(37, 2)", f"{most[1:]}.99"),
        (f"0.{'1' * 18}", "BIGINT", "9223372036854775807"),
        ("1" + "0" * 37, "HUGEINT", "9" * 38),
        (LEAST[:-1], LONGEST, LEAST),
    ):
        ((bound,), limit) = limits(bounded("maximum", f'"{limit}"'), "n", kind), Decimal(limit)
        with holding(held, kind) as con:
            assert con.execute(f"select {bound.broken} from orders").fetchone() == (True,), limit


@pytest.mark.parametrize("limit", ["1e-38", "-0.00001", "1e38", "1e300", "0.1"])
def test_a_value_at_the_bound_of_a_double_column_is_inside(limit) -> None:
    for option in ("minimum", "maximum"):
        (bound,) = limits(bounded(option, limit), "n", "DOUBLE")
        with holding(limit, "DOUBLE") as con:
            assert con.execute(f"select {bound.broken} from orders").fetchone() == (False,)


# ------------------------------------------------- what no test noticed when the code was changed


def recorded_as(value) -> object:
    """A measured number as the JSON of a result has it."""
    result = quality.QualityResult(
        contract="orders", rule="price", column=None, dimension="accuracy", severity="error",
        condition="value > 0", status="pass", value=recorded(value),
    )  # fmt: skip
    return json.loads(result.model_dump_json())["value"]


def asked(sql: str) -> object:
    with duckdb.connect(config={"threads": 1}) as con:
        return quality.answered(con, sql)


def test_a_result_keeps_the_kind_and_the_digits_of_its_number() -> None:
    assert recorded_as(Decimal("0.10")) == 0.1
    assert recorded_as(Decimal("9007199254740993.25")) == "9007199254740993.25"
    whole = recorded_as(exact("9007199254740993.00"))
    assert type(whole) is int and whole == 9007199254740993


@pytest.mark.parametrize("value", [True, False])
def test_a_truth_that_was_measured_is_a_count(value) -> None:
    counted = asked(f"select {value}")
    assert type(counted) is int and counted == int(value) == recorded_as(counted)


def test_a_number_that_is_missing_is_not_zero() -> None:
    assert asked("select null::float") is None
    assert asked("select 1 where false") is None


@pytest.mark.parametrize(
    ("kind", "value", "limit", "operator"),
    [
        ("DOUBLE", "0.1", "0.1", "mustBe"),
        ("FLOAT", "0.1", "0.1", "mustBe"),
    ],
)
def test_a_float_and_a_double_are_each_judged_as_what_they_are(kind, value, limit, operator):
    assert kept(rule_of(operator, limit), value, kind) == (True, True)


def test_the_argument_of_dbts_test_keeps_every_digit() -> None:
    def argument(given, logical, kind):
        doc = {"logicalType": logical, "logicalTypeOptions": {"maximum": given}}
        (bound,) = limits(doc, "n", kind)
        return bound.argument

    assert argument(9007199254740993, "integer", "HUGEINT") == 9007199254740993
    assert argument(-9007199254740993, "integer", "HUGEINT") == -9007199254740993
    assert argument(0.125, "number", "DOUBLE") == 0.125
    for edge, past in ((2**64 - 1, 2**64), (-(2**63), -(2**63) - 1)):  # as dbt's manifest has it
        assert argument(edge, "integer", "HUGEINT") == edge
        assert argument(past, "integer", "HUGEINT") == str(past)
    long = "-9007199254740993.25"
    assert argument(long, "number", "DECIMAL(38,2)") == long


def test_a_limit_between_two_floats_is_the_one_that_duckdb_takes() -> None:
    """Python makes a DOUBLE of it first, which lies in the middle, and then the other FLOAT."""
    limit, value = "-251.54898834228516", "-251.54898071289062"
    assert kept(rule_of("mustBeLessOrEqualTo", limit), value, "FLOAT") == (False, False)


def test_a_number_is_as_long_as_the_digits_that_count() -> None:
    long = "-123456789012345678901234567890123456.78000"
    assert asked(f"select {number(long, 2)}") == Decimal(long)
    most = 10**38 - 1
    assert asked(f"select {number(most)}") == most
    with pytest.raises(ValueError, match="takes 39 digits"):
        number(most + 1)
    with pytest.raises(ValueError, match="beside one with 2 decimals takes 39 digits"):
        number("9" * 37, 2)


@pytest.mark.parametrize(
    ("kind", "bound"),
    [("time", "12:34:56"), ("date", "2026-04-15"), ("timestamp", "2026-04-15T12:34:56")],
)
def test_a_time_at_its_bound_is_inside(kind, bound) -> None:
    doc = {"logicalType": kind, "logicalTypeOptions": {"minimum": bound}}
    (limit,) = limits(doc, "n", kind.upper())
    with holding(bound, kind) as con:
        assert con.execute(f"select {limit.broken} from orders").fetchone() == (False,)


def test_a_day_in_a_json_is_bounded_as_a_day() -> None:
    day = {"name": "day", "logicalType": "date", "logicalTypeOptions": {"minimum": "2026-04-15"}}
    _, part = parts({"name": "n", "logicalType": "object", "properties": [day]}, "n", "JSON")
    (limit,) = (one for one in part.limits if one.option == "minimum")
    for given, broken in (("2026-04-14", True), ("2026-04-15", False)):
        with holding(json.dumps({"day": given}), "JSON") as con:
            sql = f"select {part.broken(limit.broken)} from orders"
            assert con.execute(sql).fetchone() == (broken,)


@pytest.mark.parametrize("word", ["mustBeBetween", "mustNotBeBetween"])
@pytest.mark.parametrize("value", [-1, 0, 1, 99, 100, 101])
def test_between_leaves_both_ends_out(word, value):
    rule = rule_of(word, "[0, 100]")
    expected = (0 < value < 100) == (word == "mustBeBetween")
    assert kept(rule, str(value), "INTEGER") == (expected, expected)
    assert (rule.judged(value) == "pass") == expected


@pytest.mark.parametrize(
    ("word", "limit", "reason"),
    [
        ("mustBeBetween", "1", "takes .*low, high"),
        ("mustNotBeBetween", "[1, 2, 3]", "takes .*low, high"),
        ("mustBeBetween", "[2, 1]", "low first"),
        ("mustBeBetween", "[1, 1]", "low first"),
        ("mustBeBetween", "[1.0e+23, 99999999999999999999999]", "low first"),
        ("mustBe", "[1]", "takes a number"),
        ("mustBe", "[1, 2]", "takes a number"),
    ],
)
def test_an_operator_requires_its_own_number_of_limits(word, limit, reason):
    with pytest.raises(ContractError, match=reason):
        rule_of(word, limit)


def test_range_order_uses_the_same_numbers_as_the_query():
    check = rule_of("mustBeBetween", "[99999999999999999999998, 1.0e+23]")
    assert kept(check, "99999999999999999999999", "DECIMAL(24,0)") == (True, True)
