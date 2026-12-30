"""A limit is one number wherever it is judged: as a rule and as a column's bound, in the build, in
dbt's own test and when a load is read. Most of these cases were found by an independent review of
the release, and those of the second half by changing the code and seeing no test fail."""

import json
from decimal import Decimal
from types import SimpleNamespace

import duckdb
import pytest

from covenant import quality
from covenant.contracts import ContractError, Rule
from covenant.lake.typed import _outcome
from covenant.project import parse_yaml
from covenant.promises import in_test, limits, parts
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
    ((bound,), said) = limits(bounded(option, limit), "n", "FLOAT"), float(limit)
    at_the_limit = not option.startswith("exclusive")
    assert kept(rule_of(operator, limit), limit, "FLOAT") == (at_the_limit, at_the_limit)
    with holding(limit, "FLOAT") as con:
        sql = f"select {bound.broken}, n {broken} {in_test(said, 'number', 'FLOAT')} from orders"
        assert con.execute(sql).fetchone() == (not at_the_limit, not at_the_limit), sql


@pytest.mark.parametrize("sign", ["", "-"])
@pytest.mark.parametrize("limit", ["1e-38", "1.5e-38", "1e38", "3.4028234663852886e38"])
def test_a_float_column_is_bounded_where_a_rule_is_refused_its_limit(limit, sign) -> None:
    limit = sign + limit
    with pytest.raises(ContractError, match="38 digits"):
        rule_of("mustBe", limit)
    for option, (_, broken) in RULE.items():
        (bound,) = limits(bounded(option, limit), "n", "FLOAT")
        assert "AS FLOAT" in bound.broken
        with holding(limit, "FLOAT") as con:
            sql = f"n {broken} {in_test(float(limit), 'number', 'FLOAT')}"
            assert (
                con.execute(f"select {bound.broken}, {sql} from orders").fetchone()
                == (option.startswith("exclusive"),) * 2
            )


@pytest.mark.parametrize("limit", ["1e-38", "-0.00001", "1e38", "0.1"])
def test_a_value_at_the_bound_of_a_double_column_is_inside(limit) -> None:
    for option in ("minimum", "maximum"):
        (bound,) = limits(bounded(option, limit), "n", "DOUBLE")
        with holding(limit, "DOUBLE") as con:
            assert con.execute(f"select {bound.broken} from orders").fetchone() == (False,)


@pytest.mark.parametrize("limit", ["5e38", "-5e38", "1e40", "1e-39", "-1e-39", "1e-50"])
def test_a_limit_that_no_float_is_near_to_is_compared_as_a_double(limit) -> None:
    (bound,) = limits(bounded("minimum", limit), "n", "FLOAT")
    assert bound.broken == f"n < {float(limit)!r}"
    for value in ("0", "1e-39", "-3e38"):
        with holding(value, "FLOAT") as con:
            ((broken, said),) = con.execute(
                f"select {bound.broken}, n::double from orders"
            ).fetchall()
        assert broken == (said < float(limit))


@pytest.mark.parametrize("sign", ["", "-"])
@pytest.mark.parametrize("operator", ["mustBe", "mustNotBe"])
def test_a_limit_just_under_the_least_decimal_is_not_rounded_up_to_it(operator, sign) -> None:
    with pytest.raises(ContractError, match="38 digits"):
        rule_of(operator, f'"{sign}9.99999999999999999e-39"')
    told_apart = operator == "mustNotBe"
    assert kept(rule_of(operator, f'"{sign}1e-50"'), sign + LEAST, LONGEST) == (told_apart,) * 2


@pytest.mark.parametrize("sign", ["", "-"])
def test_a_limit_that_no_whole_number_reaches_is_a_double(sign) -> None:
    """A UHUGEINT has 39 digits at most, so a DOUBLE of 40 is apart from every one of them."""
    with pytest.raises(ValueError, match="38 digits"):
        number(sign + "9" * 39)
    assert number(sign + "1e39") == sign + "1e+39"
    least_above, most = (f"{sign}1e39", f"{sign}340282366920938463463374607431768211455")
    kind = "UHUGEINT" if not sign else "DOUBLE"
    assert kept(rule_of("mustBe", least_above), most, kind) == (False, False)


@pytest.mark.parametrize("sign", ["", "-"])
@pytest.mark.parametrize("option", ["minimum", "maximum"])
def test_a_column_of_38_decimals_is_bounded_at_its_last_one(option, sign) -> None:
    limit = sign + LEAST
    (bound,) = limits(bounded(option, sign + "1e-38"), "n", LONGEST)
    argument = in_test(float(limit), "number", LONGEST)
    for value in ("0", limit, sign + LEAST[:-1] + "2"):
        apart = Decimal(value) - Decimal(limit)
        beyond = apart < 0 if option == "minimum" else apart > 0
        with holding(value, LONGEST) as con:
            sql = f"select {bound.broken}, n {RULE[option][1]} {argument} from orders"
            assert con.execute(sql).fetchone() == (beyond, beyond)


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
        ("FLOAT", "0", '"1e-50"', "mustBeLessThan"),
        ("FLOAT", "0", '"-1e-50"', "mustBeGreaterThan"),
    ],
)
def test_a_float_and_a_double_are_each_judged_as_what_they_are(kind, value, limit, operator):
    limit = limit if operator == "mustBe" else limit.strip('"')
    assert kept(rule_of(operator, limit), value, kind) == (True, True)


def test_the_argument_of_dbts_test_keeps_every_digit() -> None:
    assert in_test(9007199254740993, "integer", "HUGEINT") == 9007199254740993
    assert in_test(-9007199254740993, "integer", "HUGEINT") == -9007199254740993
    assert in_test(0.125, "number", "DOUBLE") == 0.125
    long = "-9007199254740993.25"
    assert in_test(long, "number", "DECIMAL(38,2)") == long
    for text in (LEAST, f"-{LEAST}"):
        assert asked(f"select {in_test(text, 'number', LONGEST)}") == Decimal(text)


def test_a_number_is_as_long_as_the_digits_that_count() -> None:
    long = "-123456789012345678901234567890123456.78000"
    assert asked(f"select {number(long, 2)}") == Decimal(long)
    most = 10**38 - 1
    assert asked(f"select {number(most)}") == most
    with pytest.raises(ValueError, match="38 digits that are compared exactly$"):
        number(most + 1)
    with pytest.raises(ValueError, match="with the 2 decimals of its column$"):
        number("9" * 37, 2)


@pytest.mark.parametrize("limit", ["1e-38", "1.5e-38", "1e-400", "1e400", "9" * 39])
def test_a_limit_that_would_be_rounded_is_refused(limit) -> None:
    with pytest.raises(ValueError, match="38 digits"):
        number(limit)


@pytest.mark.parametrize("limit", ["1e40", "1e-50"])
def test_a_limit_far_from_every_exact_number_still_has_a_side(limit) -> None:
    with duckdb.connect(config={"threads": 1}) as con:
        sql = f"select {number('-' + limit)} < 0, {number(limit)} > 0"
        assert con.execute(sql).fetchone() == (True, True)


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
    (part,) = parts({"name": "n", "logicalType": "object", "properties": [day]}, "n", "JSON")
    (limit,) = (one for one in part.limits if one.option == "minimum")
    for given, broken in (("2026-04-14", True), ("2026-04-15", False)):
        with holding(json.dumps({"day": given}), "JSON") as con:
            sql = f"select {part.broken(limit.broken)} from orders"
            assert con.execute(sql).fetchone() == (broken,)
