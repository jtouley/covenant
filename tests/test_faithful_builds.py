"""The faults of test_faithful.py that only a whole build shows: what dbt and the gate make of a
rule, and what a table, a history and a copy hold in the end."""

import json
from decimal import Decimal

import pytest
from builds import HEADER, land, row, served
from conftest import columns, custom
from models import rule, table

from covenant.build.run import BuildFailed, BuildHeld, build
from covenant.contracts import ContractError
from covenant.guard import ContractSqlRefused
from covenant.transform import Transform, check_read

INT = "contracts/models/int_orders.odcs.yaml"
ORDERS = "contracts/orders.odcs.yaml"
MART = "contracts/models/fct_daily_sales.odcs.yaml"


def days(many: int, **more: str) -> bytes:
    """One order for each of so many days."""
    return b"".join(
        row(f"A{n}", f"2026-{1 + n // 28:02}-{1 + n % 28:02}", **more) for n in range(many)
    )


@pytest.mark.parametrize("tests_per", ["rule", "table"])
def test_a_rule_is_asked_as_it_is_written(shop, tests_per) -> None:
    """A text that names a table was looked for as another one, which no row holds."""
    moved = "select count(*) from {object} where status = 'moved from orders'"
    shop.edit(ORDERS, lambda d: columns(d)["status"].pop("enum"))
    shop.edit(INT, lambda d: d["schema"][0].update(quality=[rule("no_moved", moved)]))
    shop.edit("covenant.yaml", lambda d: d.update(tests_per=tests_per))
    shop.sync()
    land(shop, HEADER + row("A") + row("B", status="moved"))
    build(shop.project)
    first = served(shop)
    land(shop, HEADER + row("A") + row("B", status="moved from orders"))
    with pytest.raises(BuildFailed, match="no_moved"):
        build(shop.project)
    assert served(shop) == first


def test_a_part_of_a_query_with_the_name_of_a_table_is_refused(shop) -> None:
    named = "with int_orders as (select * from {object}) select count(*) from int_orders"
    shop.edit(INT, lambda d: d["schema"][0].update(quality=[rule("none", named)]))
    with pytest.raises(ContractSqlRefused, match="takes the name of the table int_orders"):
        shop.generate()


@pytest.mark.parametrize("tests_per", ["rule", "table"])
def test_a_column_named_as_a_word_of_sql_is_a_parent_like_any_other(shop, tests_per) -> None:
    """dbt's own test asked for `select group`, which no build could run."""
    kinds = {"group": "VARCHAR!"}
    table(shop, "int_kinds", kinds, source="int_orders", grain=["group"])
    shop.edit(
        "contracts/models/int_kinds.odcs.yaml",
        lambda d: custom(columns(d)["group"], "sourceField", "status"),
    )
    shop.edit(INT, lambda d: columns(d)["status"].update(relationships=[{"to": "int_kinds.group"}]))
    shop.edit("covenant.yaml", lambda d: d.update(tests_per=tests_per)).sync()
    land(shop, HEADER + row("A"))
    build(shop.project)
    assert served(shop)


def test_an_order_without_its_number_keeps_a_build_out(shop) -> None:
    """Where a part of a key is not required either, the key was unique with it."""
    shop.edit(ORDERS, lambda d: columns(d)["order_id"].pop("required"))
    shop.edit(INT, lambda d: custom(d, "filter", "order_id is not null"))
    table(shop, "int_changes", {"order_id": "VARCHAR!", "updated_at": "TIMESTAMP!"},
          source="stg_orders")  # fmt: skip
    shop.edit("contracts/models/int_changes.odcs.yaml",
              lambda d: columns(d)["order_id"].pop("required"))  # fmt: skip
    shop.sync()
    land(shop, HEADER + row("A"))
    build(shop.project)
    first = served(shop)
    land(shop, HEADER + row("A") + row(""))
    with pytest.raises(BuildFailed, match="unique_key"):
        build(shop.project)
    assert served(shop) == first


def test_the_gate_lets_through_what_its_limit_says_and_no_row_more(shop) -> None:
    """29% of 100 days is 29 of them."""
    shop.edit(MART, lambda d: custom(d, "mayLose", {"limit": "29%", "reason": "taken back"}))
    shop.sync()
    land(shop, HEADER + days(100))
    build(shop.project)
    given = days(100).splitlines(keepends=True)

    def without(many: int) -> bytes:
        gone = [line.replace(b"placed", b"cancelled") for line in given[:many]]
        return HEADER + b"".join([*gone, *given[many:]])

    first = served(shop)
    land(shop, without(30))
    with pytest.raises(BuildHeld):
        build(shop.project)
    assert served(shop) == first
    land(shop, without(29))
    build(shop.project)
    assert served(shop) != first


def test_the_gate_counts_a_list_that_becomes_no_value(shop) -> None:
    """DuckDB hashes [] as it does NULL, so a column could empty without a word."""
    seen = "case when max(status) = 'shipped' then cast([] as varchar[]) end"

    def with_seen(d) -> None:
        d["schema"][0]["properties"].append(
            {"name": "seen", "physicalType": "VARCHAR[]", "logicalType": "array",
             "items": {"logicalType": "string", "physicalType": "VARCHAR"}, "description": "d",
             "customProperties": [{"property": "expression", "value": seen}]}
        )  # fmt: skip

    shop.edit(MART, with_seen)
    shop.sync()
    land(shop, HEADER + days(20, status="shipped"))
    build(shop.project)
    first = served(shop)
    land(shop, HEADER + days(12) + b"".join(days(20, status="shipped").splitlines(True)[12:]))
    with pytest.raises(BuildHeld):
        build(shop.project)
    assert served(shop) == first


def test_a_share_a_little_below_its_limit_does_not_reach_it(shop) -> None:
    """99.9999% of the orders was 100 once it was written with a few digits."""
    most = (
        "select 100.0 * count(*) filter (where status <> 'x') / count(*) + 0.0000001 from {object}"
    )
    asked = rule("full", most, mustBe=100)
    shop.edit(INT, lambda d: d["schema"][0].update(quality=[asked]))
    with pytest.raises(ContractSqlRefused):  # it says nothing of a table without rows
        shop.generate()
    asked["query"] = most.replace("/ count(*)", "/ greatest(count(*), 1)")
    shop.edit(INT, lambda d: d["schema"][0].update(quality=[asked]))
    shop.sync()
    land(shop, HEADER + row("A"))
    with pytest.raises(BuildFailed, match=r"100\.0000001"):
        build(shop.project)


def test_the_filter_of_a_band_is_held_to_what_a_rule_is(shop) -> None:
    band = {"of": "rows", "over": "ordered_on", "share": "50%", "atLeast": 2, "last": 3}
    asked = {"name": "steady", "type": "custom", "engine": "covenant", "severity": "error"}

    def filtered(by: str) -> None:
        given = asked | {"implementation": {"band": band | {"filter": by}}}
        shop.edit(MART, lambda d: d["schema"][0].update(quality=[given]))

    filtered("orders > 0 or orders = 0")
    shop.generate()
    for by in (
        "nothing_there > 0",
        "(select count(*) from int_orders) = 1",
        "orders > 0; select 1",
    ):
        filtered(by)
        with pytest.raises((ContractSqlRefused, ContractError)):
            shop.generate()


@pytest.mark.parametrize(
    ("kind", "changes"),
    [
        ("HUGEINT", False),
        ("JSON", False),
        ("UUID", False),
        ("TIMESTAMP WITH TIME ZONE", False),
        ("TIME WITH TIME ZONE", True),
        ("STRUCT(opens TIME WITH TIME ZONE)", True),
        ("UHUGEINT", True),
    ],
)
def test_a_function_is_not_handed_a_value_that_arrow_changes(shop, kind, changes) -> None:
    """A type of another name is no other value: the text of a JSON is all of it."""
    table(shop, "int_long", {"order_id": "VARCHAR!", "n": kind}, source="int_orders")
    logical = {"HUGEINT": "integer", "UHUGEINT": "integer", "UUID": "string", "JSON": "object"}
    logical |= {"TIMESTAMP WITH TIME ZONE": "timestamp", "TIME WITH TIME ZONE": "time"}
    said = {"logicalType": logical.get(kind, "object")}
    shop.edit("contracts/models/int_long.odcs.yaml", lambda d: columns(d)["n"].update(said))
    own = {"order_id": "VARCHAR!", "word": "VARCHAR"}
    table(shop, "int_said", own, source="int_orders")
    tables = shop.tables
    one = Transform(tables["int_said"], "rules:said", "int_long", {})
    if not changes:
        check_read(one, tables)
        return
    with pytest.raises(ContractError, match=r"int_long.n is .*, and Arrow hands on another value"):
        check_read(one, tables)


def _measured_cases():
    """At each end and inside the range, with a cent either side of the single limit."""
    from decimal import Decimal

    import judge

    # #54: a measured 12.30 used to equal the quoted, slightly larger limit.
    amount = Decimal("12.30")
    query = "select coalesce(max(amount), -1) from {object} where order_id = 'A1230'"
    for name, limit in (
        ("equal", "12.30"),
        ("above", "12.3000000000000001"),
        ("below", "1.22999999999999999e1"),
    ):
        doc = rule(name, query, severity="warning") | {"mustBe": limit}
        yield "A1230", amount, doc, "pass" if judge.compare(amount, limit) == 0 else "warn"

    for cents in (0, 9, 10, 11, 20, 21):
        amount = Decimal(cents).scaleb(-2)
        order = f"A{cents}"
        query = f"select coalesce(max(amount), -1) from {{object}} where order_id = '{order}'"
        offset = judge.compare(amount, 0.1)
        inside = judge.compare(amount, 0) > 0 and judge.compare(amount, 0.2) < 0
        for word, limit, holds in (
            ("mustBe", 0.1, offset == 0),
            ("mustNotBe", 0.1, offset != 0),
            ("mustBeGreaterThan", 0.1, offset > 0),
            ("mustBeLessThan", 0.1, offset < 0),
            ("mustBeGreaterOrEqualTo", 0.1, offset >= 0),
            ("mustBeLessOrEqualTo", 0.1, offset <= 0),
            ("mustBeBetween", [0, 0.2], inside),
            ("mustNotBeBetween", [0, 0.2], not inside),
        ):
            name = f"{word.lower()}_{cents}"
            doc = rule(name, query, severity="warning")
            del doc["mustBe"]
            yield order, amount, doc | {word: limit}, "pass" if holds else "warn"


def _amount_promises(shop, amounts):
    import judge

    # DECIMAL(18, 2) turns 0.015 into 0.02, so only a coarser multiple can be broken.
    options = {"minimum": 0, "maximum": 12.3, "multipleOf": 0.1}
    listed = [0, 0.1, 12.3]

    def change(d):
        columns(d)["amount"].update(logicalTypeOptions=options, enum=[{"value": n} for n in listed])

    shop.edit(ORDERS, change)

    def holds(*names):
        return all(
            judge.option(name, options[name], amount, "number", False)
            for amount in amounts
            for name in names
        )

    outside = sum(
        not any(judge.same(amount, n, "number", False) for n in listed) for amount in amounts
    )
    return {
        "between_amount": "pass" if holds("minimum", "maximum") else "fail",
        "multiple_of_amount": "pass" if holds("multipleOf") else "fail",
        "enum_amount": "warn" if outside else "pass",
    }, outside


@pytest.mark.parametrize("tests_per", ["rule", "table"])
def test_measured_rules_agree_from_load_to_dbt_to_report(shop, tests_per):
    """Exercise the actual generated tests in one build for the whole set of examples."""
    from covenant import quality

    cases = list(_measured_cases())
    orders = {order: amount for order, amount, _, _ in cases}
    orders["Abelow"] = Decimal("-0.01")
    orders["Aabove"] = Decimal("12.31")
    expected = {doc["name"]: status for _, _, doc, status in cases}
    promises, outside = _amount_promises(shop, orders.values())
    expected.update(promises)
    rules = [doc for _, _, doc, _ in cases]
    shop.edit(ORDERS, lambda d: d["schema"][0].update(quality=rules))
    shop.edit("covenant.yaml", lambda d: d.update(tests_per=tests_per)).sync()
    data = b"".join(row(order, amount=str(amount)) for order, amount in orders.items())
    entry = land(shop, HEADER + data)
    project, tables = shop.project, shop.tables
    table = tables["orders"]
    assert _loaded(project, tables, entry, expected) == expected

    build_id, reported, failed = _built_or_failed(project)
    path = project.lake() / "builds" / build_id / "dbt" / "run_results.json"
    actual = quality.read_run_results(path)
    assert failed == any(status == "fail" for status in expected.values())
    _dbt_agrees(table, tables, actual, expected, tests_per, failed)
    _report_agrees(reported, expected, outside, failed)


def _loaded(project, tables, entry, expected):
    from covenant import quality
    from covenant.lake import sources, typed

    source = sources.load_catalog(project)["shop-orders"]
    ctx = sources.context(project, source, tables)
    table = tables["orders"]
    with typed.typed(ctx, entry) as con:
        here = {quality.TABLE: quality.relation(table)}
        return {
            c.name: typed._outcome(con, c, here)
            for c in quality.checks(table, tables, promises=True)
            if c.name in expected
        }


def _want(held):
    return "fail" if "fail" in held else "warn" if "warn" in held else "pass"


def _dbt_agrees(table, tables, actual, expected, tests_per, failed):
    from covenant import quality

    if tests_per == "rule":
        # dbt owns the generic bounds test in this mode. It has no separate report row.
        bounds = [
            v
            for k, v in actual.items()
            if "value_between" in k and table.model_name in k and "amount" in k
        ]
        assert bounds == [expected.pop("between_amount")], actual
    seen = set()
    for test, checks in quality.dbt_tests(table, tables).items():
        names = {c.name for c in checks} & expected.keys()
        if not names:
            continue
        seen.update(names)
        # A failed error stops the tests after it. Those are skipped, not agreed.
        if actual[test] == "skipped":
            assert failed
        else:
            assert actual[test] == _want([expected[n] for n in names])
    assert seen == expected.keys()


def _report_agrees(reported, expected, outside, failed):
    said = {r["rule"]: r["status"] for r in reported if r["rule"] in expected}
    for name, status in expected.items():
        if said.get(name) == "skipped":
            assert failed
        else:
            assert said.get(name) == status, name
    if said.get("enum_amount") != "skipped":
        assert [
            r["value"] for r in reported if r["rule"] == "enum_amount" and r["contract"] == "orders"
        ] == [outside]


def _built_or_failed(project):
    """A broken bound fails the build. The report is still in that build's folder."""
    try:
        made = build(project, draft="check measured rules")
    except BuildFailed:
        record = json.loads(next((project.lake() / "builds").glob("*/failure.json")).read_text())
        return record["build_id"], record["quality"], True
    return made.build_id, [r.model_dump(mode="json") for r in made.quality], False
