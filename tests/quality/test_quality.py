"""The checks a contract asks for, on small tables made by hand."""

import json
from dataclasses import replace
from decimal import Decimal
from random import Random
from types import SimpleNamespace

import duckdb
import pytest
import yaml
from builds import HEADER, ask, land, row
from conftest import Shop, columns, custom
from models import seed, table

from covenant.build import run
from covenant.build.run import BuildFailed
from covenant.contracts import ContractError
from covenant.lake.typed import _outcome
from covenant.placed import relation
from covenant.promises import in_test
from covenant.quality import (
    COMPARE,
    TABLE,
    QualityResult,
    answered,
    checks,
    dbt_tests,
    relations,
    unmeasurable,
    unreadable,
)
from covenant.sqltext import exact, recorded
from covenant.staging import problem_select


@pytest.fixture
def linked(shop: Shop) -> Shop:
    """int_orders points at orders, and gives each status to one order only."""

    def link(contract) -> None:
        found = columns(contract)
        found["order_id"]["relationships"] = [{"to": "orders.order_id"}]
        found["status"]["unique"] = True

    shop.edit("contracts/models/int_orders.odcs.yaml", link)
    return shop.edit("covenant.yaml", lambda d: d.update(tests_per="table"))


def test_a_tables_promises_are_checked_as_dbts_own_tests_would(linked) -> None:
    tables = linked.tables
    known = relations(tables)
    asked = {c.name: c for c in checks(tables["int_orders"], tables)}
    assert {"unique_key", "not_null_order_id", "unique_status", "order_id_in_orders"} <= set(asked)
    con = duckdb.connect()
    con.execute("create schema staging; create schema intermediate")
    con.execute("create table staging.stg_orders as select unnest(['A1', 'A2', null]) as order_id")
    con.execute(
        "create table intermediate.int_orders as from (values ('A1', 'placed'), ('A2', 'placed'), "
        "('A3', 'shipped'), ('A3', null), (null, null)) t(order_id, status)"
    )

    def value(name: str) -> float | None:
        sql = asked[name].sql({**known, TABLE: relation(tables["int_orders"])})
        (found,) = con.execute(sql).fetchone()
        return found

    assert value("unique_key") == 1  # A3 is there twice
    assert value("not_null_order_id") == 1
    assert value("unique_status") == 1  # two placed; a null is no repeat
    assert value("order_id_in_orders") == 2  # both A3 rows; a null points nowhere
    judged = [asked["unique_key"].judged(v) for v in (0, 1, None, float("nan"))]
    assert judged == ["pass", "fail", "error", "error"]


def test_one_test_per_table_holds_the_same_rules_as_one_per_rule(linked) -> None:
    def written() -> list[str]:
        linked.sync()
        found = []
        for path in linked.project.models_dir.rglob("*.yml"):
            for model in yaml.safe_load(path.read_text()).get("models", []):
                found += model.get("data_tests", [])
                found += [t for c in model["columns"] for t in c.get("data_tests", [])]
        return found

    tables = linked.tables
    bundled = [c for t in tables.values() for b in dbt_tests(t, tables).values() for c in b]
    together = written()
    assert sum(t["odcs_checks"]["arguments"]["sql"].count("as rule") for t in together) == len(
        bundled
    )
    linked.edit("covenant.yaml", lambda d: d.update(tests_per="rule"))
    assert len(written()) == len(bundled) > len(together)


def measured(shop: Shop, name: str, rows: str) -> dict[str, float | str]:
    """Each check of a table on rows made by hand: its number, or the error it stops with."""
    tables = shop.tables
    con = duckdb.connect()
    con.execute(f"create table held as from (values {rows}")
    found: dict[str, float | str] = {}
    for check in checks(tables[name], tables):
        try:
            row = con.execute(check.sql({TABLE: "held", "stg_orders": "held"})).fetchone()
            found[check.name] = row[0] if row else "no row"
        except duckdb.Error as exc:
            found[check.name] = str(exc)
    return found


INT = "contracts/models/int_orders.odcs.yaml"


def test_every_limit_and_every_field_inside_becomes_a_check(shop) -> None:
    def limited(d):
        found = columns(d)
        found["status"]["logicalTypeOptions"] = {"maxLength": 6, "pattern": "^[a-z]+$"}
        found["ordered_on"]["logicalTypeOptions"] = {"maximum": "2026-12-31"}
        field = {
            "name": "city",
            "logicalType": "string",
            "required": True,
            "enum": [{"value": "Lyon"}],
        }
        found["amount"].update(name="sent_to", physicalType="JSON", logicalType="object",
                               logicalTypeOptions={}, properties=[field])  # fmt: skip
        d["customProperties"] = d["customProperties"][:2]

    shop.edit(INT, limited)
    rows = """('a', date '2026-01-01', 'placed', json '{"city": "Lyon"}'),
    ('b', date '2027-01-01', 'Shipped', json '{}'),
    ('c', date '2026-01-01', 'sent', json '{"city": "Oslo"}')
    ) t(order_id, ordered_on, status, sent_to)"""
    found = measured(shop, "int_orders", rows)
    assert found["max_length_status"] == found["pattern_status"] == 1
    assert found["maximum_ordered_on"] == 1
    assert found["inside_sent_to__city"] == found["enum_sent_to__city"] == 1


def test_a_key_of_several_columns_is_looked_up_whole(shop) -> None:
    pair = {
        "from": ["int_orders.order_id", "int_orders.status"],
        "to": ["orders.order_id", "orders.status"],
    }
    shop.edit(INT, lambda d: d["schema"][0].update(relationships=[pair]))
    tables = shop.tables
    asked = {c.name: c for c in checks(tables["int_orders"], tables)}["order_id_status_in_orders"]
    con = duckdb.connect()
    con.execute("create table parent as from (values ('a', 'x'), ('b', 'y')) t(order_id, status)")
    rows = "('a', 'x'), ('a', 'y'), ('c', null)) t(order_id, status)"
    con.execute(f"create table child as from (values {rows}")
    sql = asked.sql({TABLE: "child", "stg_orders": "parent"})
    assert con.execute(sql).fetchone() == (1,), (
        "('a', 'y') is no order; a part missing points nowhere"
    )


def ruled(shop: Shop, **rule) -> dict[str, float | str]:
    rule = {"name": "asked", "description": "d", "dimension": "accuracy", "severity": "error",
            "mustBe": 0, **rule}  # fmt: skip
    shop.edit(INT, lambda d: columns(d)["status"].update(quality=[rule]))
    rows = "('a', 'placed'), ('b', 'PLACED'), ('c', 'lost')) t(order_id, status)"
    return measured(shop, "int_orders", rows)


def test_valid_values_and_a_pattern_are_both_held(shop) -> None:
    both = {"validValues": ["placed", "PLACED"], "pattern": "[a-z]+"}
    assert ruled(shop, metric="invalidValues", arguments=both)["asked"] == 2


def test_a_number_that_is_a_code_of_a_text_is_that_text_alone(shop) -> None:
    rows = "('a', '0'), ('b', '00'), ('c', 'abc'), ('d', null)) t(order_id, status)"
    for metric, codes in (("missingValues", ["0"]), ("invalidValues", ["00", "abc"])):
        said = "missingValues" if metric == "missingValues" else "validValues"
        ruled(shop, metric=metric, arguments={said: codes})
        found = measured(shop, "int_orders", rows)["asked"]
        assert found == {"missingValues": 2, "invalidValues": 1}[metric]


@pytest.mark.parametrize("asked", ["enum", "validValues", "missingValues"])
def test_a_listed_amount_is_told_from_the_one_a_cent_beside_it(shop, asked) -> None:
    """1e+16 was compared as a DOUBLE, in which the two are one."""

    def lists(doc) -> None:
        amount = columns(doc)["amount"]
        amount.update(physicalType="DECIMAL(19,2)", logicalType="number")
        if asked == "enum":
            amount["enum"] = [{"value": 1e16}]
            return
        rule = {"name": "asked", "description": "d", "dimension": "accuracy", "mustBe": 0}
        metric = "invalidValues" if asked == "validValues" else asked
        amount["quality"] = [{**rule, "metric": metric, "arguments": {asked: [1e16]}}]

    shop.edit("contracts/orders.odcs.yaml", lists)
    rows = "('a', '{}'::decimal(19, 2))) t(order_id, amount)"
    name = "enum_amount" if asked == "enum" else "asked"
    for amount, listed in (("10000000000000000.00", 1), ("10000000000000000.01", 0)):
        found = measured(shop, "orders", rows.format(amount))[name]
        assert found == (listed if asked == "missingValues" else 1 - listed), amount


@pytest.mark.parametrize(
    "query",
    [
        "select amount from (select 1 as amount from {object}) where false",
        "select cast('nan' as double) from {object} limit 1",
        "select sum(1) from {object} where false",
    ],
)
def test_a_rule_that_measures_nothing_is_never_a_pass(shop, query) -> None:
    rule = {"name": "asked", "type": "sql", "description": "d", "dimension": "accuracy",
            "severity": "error", "mustBe": 0, "query": query}  # fmt: skip
    shop.edit(INT, lambda d: d["schema"][0].update(quality=[rule]))
    tables = shop.tables
    (check,) = [c for c in checks(tables["int_orders"], tables) if c.name == "asked"]
    con = duckdb.connect()
    con.execute("create table t as select 'a' as order_id")
    with pytest.raises(duckdb.Error, match="no number"):
        con.execute(check.broken_sql().replace("{object}", "t"))


def test_a_private_sources_values_are_counted_and_not_shown(shop, tmp_path) -> None:
    warehouse = tmp_path / "w.duckdb"
    with duckdb.connect(str(warehouse)) as con:
        con.execute("create schema raw")
        fields = "order_id, updated_at, ordered_on, status, amount"
        con.execute(
            "create table raw.orders as "
            "select *, '2026-01' as _period, 'x' as _raw_sha256 from (values "
            f"('a', '2026-01-01 10:00', '2026-01-01', 'placed', 'secret')) t({fields})"
        )
    (shown,) = unreadable(warehouse, shop.tables["orders"])
    assert "amount: 1 value(s), such as 'secret', first in 2026-01" in shown
    shop.edit("catalog/shop-orders.yaml", lambda d: d.update(access="private"))
    (counted,) = unreadable(warehouse, shop.tables["orders"])
    assert "amount: 1 value(s), first in 2026-01" in counted and "secret" not in counted


def test_a_tolerated_value_is_only_warned_of(shop) -> None:
    def tolerant(d):
        columns(d)["amount"].pop("required")
        custom(columns(d)["amount"], "tolerateUnreadable", "the shop writes n/a by hand")
        sent = {"name": "sent_to", "physicalType": "JSON", "logicalType": "object"}
        city = {"name": "city", "logicalType": "string", "enum": [{"value": "Lyon"}]}
        weight = {"name": "kg", "logicalType": "number", "logicalTypeOptions": {"minimum": 0}}
        reason = {"property": "tolerateUnreadable", "value": "from before anyone looked"}
        for name, said in (("sent_to", [reason]), ("sent_back", [])):
            column = sent | {"name": name, "description": "Where.", "customProperties": said}
            d["schema"][0]["properties"].append(column | {"properties": [city, weight]})

    shop.edit("contracts/orders.odcs.yaml", tolerant)
    shop.edit("covenant.yaml", lambda d: d.update(enum_severity="error"))
    tables = shop.tables
    found = {c.name: c for c in checks(tables["orders"], tables)}
    assert found["values_are_read"].severity == "error"
    assert found["values_are_read_tolerated"].severity == "warning"
    assert "amount" in found["values_are_read_tolerated"].query
    assert "amount" not in found["values_are_read"].query
    # A part of it that breaks its promise is a value like that too.
    inside = {name: check.severity for name, check in found.items() if "__" in name}
    assert inside == {
        "enum_sent_to__city": "warning",
        "inside_sent_to__city": "warning",
        "inside_sent_to__kg": "warning",
        "enum_sent_back__city": "error",
        "inside_sent_back__city": "error",
        "inside_sent_back__kg": "error",
    }


@pytest.mark.usefixtures("no_pause")
@pytest.mark.parametrize("tolerated", [False, True])
def test_a_grouped_number_is_one_number_to_every_check(shop, tolerated) -> None:
    def grouped(contract) -> None:
        amount = columns(contract)["amount"]
        del amount["required"]
        amount["logicalTypeOptions"] = {"minimum": 0, "maximum": 2000}
        custom(amount, "thousandsSeparator", ",")
        if tolerated:
            custom(amount, "tolerateUnreadable", "the shop slips at times")

    shop.edit("contracts/orders.odcs.yaml", grouped)
    for name, column in (("int_orders", "amount"), ("fct_daily_sales", "sales")):
        path = f"contracts/models/{name}.odcs.yaml"
        shop.edit(path, lambda d, column=column: columns(d)[column].pop("required", None))
    shop.sync()

    def sent(*amounts) -> bytes:
        rows = [row(f"A{at}", amount=f'"{amount}"') for at, amount in enumerate(amounts, 1)]
        return b"".join([HEADER, *rows])

    land(shop, sent("1,005.567", "5", "1,00"))
    tables = shop.tables
    if tolerated:
        run.build(shop.project)
        assert ask(shop, "select amount from intermediate.int_orders order by order_id") == [
            (Decimal("1005.57"),), (Decimal("5.00"),), (None,)
        ]  # fmt: skip
        _, warehouse = run.latest_build(shop.project.lake())
        listing = problem_select(tables["orders"], tolerated=True)
        (told,) = unreadable(warehouse, tables["orders"], listing)
        assert "amount: 1 value(s), such as '1,00'" in told
    else:
        with pytest.raises(BuildFailed, match="such as '1,00'") as refused:
            run.build(shop.project)
        assert "1,005" not in str(refused.value) and "amount: 1 value(s)" in str(refused.value)
    # A limit judges the number.
    land(shop, sent("2,000.00", "2,001"), "2026-02")
    land(shop, sent("5", "6", "7"))
    with pytest.raises(BuildFailed, match="at most 2000. 1 breaks this"):
        run.build(shop.project)


@pytest.mark.parametrize(
    ("measured", "operator", "limit", "held"),
    [
        # A DOUBLE has only every 16th whole number there.
        (Decimal("90071992547409934.25"), "mustBeLessThan", 90071992547409935, True),
        (Decimal("90071992547409929.75"), "mustBeLessOrEqualTo", 90071992547409929, False),
        (2**53 + 1, "mustBeLessOrEqualTo", 2**53, False),
        (2**53 + 1, "mustBe", 2**53 + 1, True),
        # What is written with the same digits is the same number, whatever holds it.
        (Decimal("0.10"), "mustBe", 0.1, True),
        (0.1, "mustBe", 0.1, True),
        (Decimal("0.30"), "mustBeGreaterThan", 0.3, False),
        # Two decimals that are the same DOUBLE are two numbers.
        (Decimal("12.30"), "mustBe", Decimal("12.3000000000000001"), False),
        (Decimal("12.30"), "mustNotBe", Decimal("12.3000000000000001"), True),
    ],
)
def test_a_measured_number_is_judged_as_sql_judges_it(
    linked, measured, operator, limit, held
) -> None:
    """After a build, of one load by itself, and by the condition that dbt's test asks."""
    check = _key_of(linked)
    held_in = "double" if isinstance(measured, float) else "decimal(38, 2)"
    asked = replace(check, operator=operator, threshold=(limit,), severity="error",
                    query=f"select '{measured}'::{held_in} from {{object}}", reads={})  # fmt: skip
    said = "pass" if held else "fail"
    con = duckdb.connect()
    con.execute("create table one as select 1 as n")
    assert _outcome(con, asked, {TABLE: "one"}) == said
    assert asked.judged(measured) == said
    judged = f"select {asked.condition} from (select '{measured}'::{held_in}) as t(value)"
    assert con.execute(judged).fetchone() == (held,)


def _key_of(shop):
    tables = shop.tables
    return next(c for c in checks(tables["int_orders"], tables) if c.name == "unique_key")


def _near(drawn: Random, kind: str) -> tuple[int | Decimal, int | Decimal]:
    """A number that a column of that type holds, and a limit so near that a DOUBLE may be both."""
    if kind == "bigint":
        limit = drawn.randrange(10 ** drawn.randint(1, 18)) * drawn.choice((-1, 1))
        return limit + drawn.randint(-2, 2), limit
    value = drawn.randrange(-(10**7), 10**7) * Decimal("0.01")
    return value, value + drawn.randint(-1, 1) * Decimal(1).scaleb(-drawn.randint(1, 22))


@pytest.mark.parametrize("kind", ["bigint", "decimal(9, 2)", "decimal(18, 2)"])
def test_exact_numbers_are_judged_as_python_compares_them(linked, kind) -> None:
    """Random ones with a neighbour: by dbt, of one load by itself, and after a build."""
    drawn = Random(54)  # noqa: S311  (the same rows each time)
    con, check = duckdb.connect(), _key_of(linked)
    con.execute(f"create table one as select 0::{kind} as n")
    for _ in range(300):
        (value, limit), word = _near(drawn, kind), drawn.choice(list(COMPARE))
        con.execute("update one set n = $1", [value])
        asked = replace(check, operator=word, threshold=(exact(limit),), severity="error",
                        query="select max(n) from {object}", reads={})  # fmt: skip
        logical = "integer" if kind == "bigint" else "number"
        ends = {end: in_test(limit, logical, kind.upper()) for end in ("minimum", "maximum")}
        said = {
            "dbt": con.execute(f"select {asked.condition} from (select n as value from one)")
            .fetchone()[0],
            "one load": _outcome(con, asked, {TABLE: "one"}) == "pass",
            "after a build": asked.judged(answered(con, asked.sql({TABLE: "one"}))) == "pass",
        }  # fmt: skip
        assert set(said.values()) == {COMPARE[word](value, limit)}, (value, word, limit, said)
        out = f"select n < {ends['minimum']}, n > {ends['maximum']} from one"
        assert con.execute(out).fetchone() == (value < limit, value > limit), (value, ends)


@pytest.mark.parametrize("limit", [0.1, 0.10000000149, Decimal("0.1000001"), 1e37, 1e-30])
@pytest.mark.parametrize("word", COMPARE)
def test_a_number_of_a_float_column_is_judged_as_sql_judges_it(linked, limit, word) -> None:
    """DuckDB makes the limit a FLOAT before it compares the two."""
    asked = replace(_key_of(linked), operator=word, threshold=(limit,), severity="error",
                    query="select max(n) from {object}", reads={})  # fmt: skip
    con = duckdb.connect()
    con.execute("create table one as select 0.1::float as n")
    judged = f"select {asked.condition} from (select max(n) as value from one)"
    held = con.execute(judged).fetchone()[0]
    assert (_outcome(con, asked, {TABLE: "one"}) == "pass") == held


@pytest.mark.parametrize("value", [2**53 + 3, Decimal("90071992547409929.75"), 97.5, 0, None])
def test_a_report_keeps_the_number_that_was_measured(value) -> None:
    said = {"contract": "a", "rule": "b", "column": None, "dimension": "accuracy"}
    said |= {"severity": "error", "condition": "value > 0", "status": "pass"}
    result = QualityResult(**said, value=None if value is None else recorded(value))
    assert result.value == value
    assert QualityResult.model_validate_json(result.model_dump_json()) == result


@pytest.mark.parametrize(
    ("said", "asked"),
    [
        ({"mustBeLessThan": 2**53 + 3}, "value < 9007199254740995"),
        ({"mustBe": "9007199254740993.25"}, "value = 9007199254740993.25"),
        ({"mustBe": "-" + "7" * 33 + ".25"}, "value = -" + "7" * 33 + ".25"),
        ({"mustBe": 0}, "value = 0.0"),
        ({"mustBeBetween": [0, 0.5]}, "value > 0.0 AND value < 0.5"),
        ({"mustBe": "few"}, None),
        ({"mustBe": True}, None),
        ({"mustBeLessThan": float("inf")}, None),
        ({"mustBeGreaterThan": 1e-50}, None),
        # DuckDB has no exact number as long as these, and would compare a DOUBLE. The last but one
        # has a type that holds it, but no value of 1 or more fits beside it.
        ({"mustBe": "12." + "3" * 37}, None),
        ({"mustNotBe": "0." + "3" * 39}, None),
        ({"mustNotBe": "0." + "3" * 38}, None),
        ({"mustBe": "1e-400"}, None),
    ],
)
def test_the_limit_of_a_rule_is_the_number_that_the_contract_says(linked, said, asked) -> None:
    rule = {"name": "limited", "type": "library", "metric": "rowCount"} | said

    def limited(contract) -> None:
        contract["schema"][0]["quality"] = [rule]

    linked.edit("contracts/models/int_orders.odcs.yaml", limited)
    if asked is None:
        with pytest.raises(
            ContractError, match="limited: must.* (takes a number|has at most 38 digits)"
        ):
            checks(linked.tables["int_orders"], linked.tables)
        return
    held = checks(linked.tables["int_orders"], linked.tables)
    assert [c.condition for c in held if c.name == "limited"] == [asked]


# A list that the table below asks already ------------------------------------------------

LIST = ["placed", "shipped", "cancelled"]


@pytest.mark.parametrize(
    ("status", "customs", "where"),
    [
        ({}, {}, "odcs__orders__enum_status"),
        ({"sourceField": "status"}, {}, "odcs__orders__enum_status"),
        # Anything that may leave a row out, or give one several times, keeps its own.
        ({}, {"filter": "amount > 1"}, None),
        ({}, {"latest": {"key": ["order_id"], "order": ["updated_at desc"]}}, None),
        ({}, {"matching": [{"model": "stg_orders", "rows": "keep", "on": {
            "order_id": "order_id", "updated_at": "updated_at"}}]}, None),
        ({}, {"keep": ["is_sound"]}, None),
        ({}, {"joins": {"near": {"model": "stg_orders", "equal": ["order_id"],
            "on_or_before": "updated_at", "key": "updated_at", "unmatched": "drop"}}}, None),
        ({}, {"joins": {"near": {"model": "stg_orders", "equal": ["order_id"],
            "on_or_before": "updated_at", "key": "updated_at"}}}, "odcs__orders__enum_status"),
        ({}, {"joins": {"near": {"model": "stg_orders", "on": {
            "order_id": "order_id", "updated_at": "updated_at"}}}}, "odcs__orders__enum_status"),
        ({}, {"source": "int_orders"}, "odcs__int_orders__enum_status"),  # which keeps its own
        ({}, {"layer": "marts"}, None),  # a table of its own, which costs one look
        ({}, {"grain": ["order_id", "status"]}, None),  # grouped, so stored in a layer of views
        ({"enum": [*LIST, "lost"]}, {}, None),
        ({"default": "placed"}, {}, None),
        ({"expression": "lower(status)"}, {}, None),
        ({"mapped": {"placed": "placed", "shipped": "shipped", "cancelled": "placed"}}, {}, None),
        ({"from": "shipped.status"}, {"joins": {"shipped": {"model": "stg_orders", "on": {
            "order_id": "order_id", "updated_at": "updated_at"}}}}, None),
        ({}, {"source": [{"model": "stg_orders"},
                         {"model": "stg_orders", "values": {"status": "shipped"}}]}, None),
    ],
)  # fmt: skip
def test_a_view_asks_no_list_again_that_the_table_below_asks(shop, status, customs, where) -> None:
    fields = {"order_id": "VARCHAR!", "updated_at": "TIMESTAMP!"}
    if customs.get("source") == "int_orders" or "grain" in customs:
        fields = {"order_id": "VARCHAR!"}
    column = ("VARCHAR", {"enum": LIST, **status})
    fields["status"] = column
    if "near" in customs.get("joins", {}):  # a join that no column reads is refused
        fields["paid"] = ("DOUBLE", {"from": "near.amount"})
    if "keep" in customs:
        fields["is_sound"] = ("BOOLEAN", {"expression": "order_id is not null"})
    table(shop, "int_seen", fields, **{"source": "stg_orders", **customs})
    tables = shop.tables
    (found,) = [c for c in checks(tables["int_seen"], tables) if c.name == "enum_status"]
    assert found.judged_by == where
    assert ("odcs__int_seen__enum_status" in dbt_tests(tables["int_seen"], tables)) is (
        where is None
    )


@pytest.mark.parametrize("how", ["reports only", "another type", "another list"])
def test_a_view_asks_itself_where_the_table_below_asks_something_else(shop, how) -> None:
    def change(contract) -> None:
        if how == "reports only":
            custom(contract, "reportOnly", "a person reads it after the release")
            shop.edit("covenant.yaml", lambda d: d["build"].update(report_only="later"))
        elif how == "another list":
            del columns(contract)["status"]["enum"][0]
        columns(contract)["amount"]["enum"] = [{"value": 1, "description": "d"}]

    shop.edit("contracts/orders.odcs.yaml", change)
    name, kind, listed = ("status", "VARCHAR", LIST)
    if how == "another type":
        name, kind, listed = ("amount", "DOUBLE", [1])
    fields = {"order_id": "VARCHAR!", "updated_at": "TIMESTAMP!"}
    table(shop, "int_seen", {**fields, name: (kind, {"enum": listed})}, source="stg_orders")
    tables = shop.tables
    (found,) = [c for c in checks(tables["int_seen"], tables) if c.name == f"enum_{name}"]
    assert found.judged_by is None


def test_views_that_name_each_other_are_left_for_dbt_to_refuse(shop) -> None:
    fields = {"status": ("VARCHAR", {"enum": LIST})}
    table(shop, "int_seen", fields, source="int_again")
    table(shop, "int_again", fields, source="int_seen")
    assert checks(shop.tables["int_seen"], shop.tables)


def test_a_view_over_a_view_is_answered_by_the_table_that_asks(shop) -> None:
    fields = {"order_id": "VARCHAR!", "updated_at": "TIMESTAMP!"}
    fields["status"] = ("VARCHAR", {"enum": LIST})
    table(shop, "int_mid", fields, source="stg_orders")
    table(shop, "int_seen", fields, source="int_mid")
    (found,) = [c for c in checks(shop.tables["int_seen"], shop.tables) if c.name == "enum_status"]
    assert found.judged_by == "odcs__orders__enum_status"


# Both settings of tests_per say the same -------------------------------------


def without_the_macro(shop: Shop) -> None:
    """A project whose dbt builds a named schema as main_<schema>, as one not made by init."""
    (shop.root / "transform/macros/generate_schema_name.sql").unlink()


def refused(shop: Shop, tests_per: str) -> list[str]:
    """The rules that a build names as broken, one test for each or one for each table."""
    shop.edit("covenant.yaml", lambda d: d.update(tests_per=tests_per)).sync()
    with pytest.raises(BuildFailed) as failed:
        run.build(shop.project, rebuild=True)
    lines = str(failed.value).splitlines()
    return sorted(line.strip() for line in lines if line.startswith("  int_orders."))


@pytest.mark.parametrize("macro", [True, False], ids=["where it is said", "elsewhere"])
def test_both_settings_name_the_same_broken_rules(shop, macro) -> None:
    def rules(d) -> None:
        columns(d)["order_id"]["quality"] = [
            {"name": "short_id", "type": "library", "metric": "invalidValues", "mustBe": 0,
             "arguments": {"pattern": "^x$"}, "description": "Every id is x."}]  # fmt: skip
        d["schema"][0]["quality"] = [
            {"name": "none_at_all", "type": "library", "metric": "rowCount", "mustBe": 0,
             "description": "No order."},
            {"name": "barely_any", "type": "library", "metric": "rowCount", "mustBe": 0,
             "severity": "warning", "description": "Warns."},
        ]  # fmt: skip

    land(shop, HEADER + row("A1"))
    shop.edit("contracts/models/int_orders.odcs.yaml", rules)
    if not macro:  # dbt builds main_intermediate
        without_the_macro(shop)
    each = refused(shop, "rule")
    assert [line.split(":")[0] for line in each] == [
        "int_orders.none_at_all",
        "int_orders.short_id",
    ]
    assert refused(shop, "table") == each


def test_a_seed_that_dbt_builds_elsewhere_has_every_rule_measured(shop) -> None:
    """A project that names no schema of its own still has `seeds` named for it."""
    seed(shop, "word\npeach\n", {"word": "VARCHAR!"})
    shop.edit(
        "contracts/models/flavor_lexicon.odcs.yaml",
        lambda d: d["schema"][0].update(
            quality=[{"name": "one_word", "type": "library", "metric": "rowCount", "mustBe": 1}]
        ),
    )
    shop.edit("covenant.yaml", lambda d: [x.pop("schema", None) for x in d["layers"].values()])
    without_the_macro(shop)
    land(shop, HEADER + row("A1"))
    shop.sync()
    made = run.build(shop.project)
    assert ask(shop, "select count(*) from main_seeds.flavor_lexicon") == [(1,)]
    mine = {r.rule: r.value for r in made.quality if r.contract == "flavor_lexicon"}
    assert mine["one_word"] == 1 and None not in mine.values()


def test_a_table_that_cannot_be_asked_says_why(shop, tmp_path) -> None:
    rule = {"name": "every_id", "type": "library", "metric": "nullValues", "mustBe": 0}
    shop.edit(
        "contracts/models/int_orders.odcs.yaml",
        lambda d: columns(d)["order_id"].update(quality=[rule]),
    )
    made = shop.tables["int_orders"]
    statuses = dict.fromkeys(dbt_tests(made, shop.tables), "pass")
    warehouse = tmp_path / "warehouse.duckdb"
    other = tmp_path / "other.duckdb"
    (tmp_path / "dbt").mkdir()

    def asked(*sql: str, database: str = "warehouse", name: str = "int_orders") -> list[str]:
        warehouse.unlink(missing_ok=True)
        with duckdb.connect(str(warehouse)) as con:
            for one in sql:
                con.execute(one)
        node = {"resource_type": "model", "name": name, "alias": "int_orders"}
        node |= {"database": database, "schema": "intermediate"}
        (tmp_path / "dbt/manifest.json").write_text(json.dumps({"nodes": {"n": node}}))
        return [why for _, why in unmeasurable(warehouse, shop.tables, statuses, {})]

    assert asked(name="another") == ["dbt names no relation for it"]
    assert asked() == ['intermediate."int_orders" isn\'t there after the build']
    (elsewhere,) = asked(database="other")
    assert elsewhere.startswith('"other"."intermediate"."int_orders" is in another database')
    view = (
        f"attach '{other}' as other",
        "create table other.main.t as select 1 as order_id",
        "create schema intermediate",
        "create view intermediate.int_orders as from other.main.t",
    )
    assert asked(*view) == ['intermediate."int_orders" can\'t be read']
    empty = ("create schema intermediate", "create table intermediate.int_orders (x int)")
    assert any("its rule every_id can't be asked" in why for why in asked(*empty))


@pytest.mark.parametrize("reports_only", [True, False])
def test_a_report_that_cannot_be_asked_holds_nothing(
    shop, monkeypatch, capsys, reports_only
) -> None:
    found = [(SimpleNamespace(id="a_report", reports_only=reports_only), "it can't be read")]
    monkeypatch.setattr(run, "unmeasurable", lambda *given: found)
    land(shop, HEADER + row("A1"))
    shop.sync()
    if reports_only:
        run.build(shop.project)
        assert "WARN a_report: it can't be read" in capsys.readouterr().err
    else:
        with pytest.raises(BuildFailed, match="a_report: it can't be read"):
            run.build(shop.project)


def test_both_settings_say_the_same_of_a_model_that_fails(shop) -> None:
    """Its tests are skipped, and no rule of it is told as broken."""
    table(shop, "int_made", {"shop": "VARCHAR!"})
    shop.write("transform/models/intermediate/int_made.sql", "select error('boom') as shop")
    shop.edit("covenant.yaml", lambda d: d.update(handwritten="allow"))
    land(shop, HEADER + row("A1"))

    def said(tests_per: str) -> list[str]:
        shop.edit("covenant.yaml", lambda d: d.update(tests_per=tests_per)).sync()
        with pytest.raises(BuildFailed, match="model.s. not built") as failed:
            run.build(shop.project, rebuild=True)
        return [x for x in str(failed.value).splitlines() if x.startswith("  int_made.")]

    assert said("rule") == said("table") == []


def recorded_as(value) -> object:
    """A measured number as the JSON of a result has it."""
    result = QualityResult(
        contract="orders", rule="price", column=None, dimension="accuracy", severity="error",
        condition="value > 0", status="pass", value=recorded(value),
    )  # fmt: skip
    return json.loads(result.model_dump_json())["value"]


def answer(sql: str) -> object:
    with duckdb.connect() as con:
        return answered(con, sql)


def test_a_result_keeps_the_kind_and_the_digits_of_its_number() -> None:
    assert recorded_as(Decimal("0.10")) == 0.1
    assert recorded_as(Decimal("9007199254740993.25")) == "9007199254740993.25"
    whole = recorded_as(exact("9007199254740993.00"))
    assert type(whole) is int and whole == 9007199254740993


@pytest.mark.parametrize("value", [True, False])
def test_a_truth_that_was_measured_is_a_count(value) -> None:
    counted = answer(f"select {value}")
    assert type(counted) is int and counted == int(value) == recorded_as(counted)


def test_a_number_that_is_missing_is_not_zero() -> None:
    assert answer("select null::float") is None
    assert answer("select 1 where false") is None
