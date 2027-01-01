"""What the generated models do with rows made by hand, in DuckDB and without dbt."""

import re

import duckdb
import pytest
import yaml
from conftest import columns, custom, keyed
from models import built, run

from covenant.contracts import ContractError
from covenant.generate import raw_sql
from covenant.guard import ContractSqlRefused
from covenant.quality import checks


def int_model(shop, name: str, customs: list, fields: list[str]) -> None:
    """A model over int_orders. A field is `name TYPE [property=value ...]`."""

    def column(text: str) -> dict:
        called, kind, *more = text.split()
        logical = {"DATE": "date", "INTEGER": "integer"}.get(kind, "string")
        given = [dict(zip(("property", "value"), m.split("=", 1), strict=True)) for m in more]
        return {"name": called, "physicalType": kind, "logicalType": logical, "description": "d",
                "customProperties": given}  # fmt: skip

    document = {
        "apiVersion": "v3.2.0", "kind": "DataContract", "id": name, "version": "1.0.0",
        "status": "active",
        "customProperties": [{"property": k, "value": v} for k, v in customs],
        "schema": [{"name": name, "physicalType": "table", "description": "d",
                    "properties": [column(f) for f in fields]}],
    }  # fmt: skip
    shop.write(f"contracts/models/{name}.odcs.yaml", yaml.safe_dump(document))


ORDERS = "contracts/orders.odcs.yaml"
INT_ORDERS = "contracts/models/int_orders.odcs.yaml"
INT = [("layer", "intermediate"), ("source", "int_orders")]


@pytest.mark.parametrize(
    ("word", "found"),
    [
        ("after", [("before", 10), ("same day", 20), ("too late", None)]),
        ("on_or_after", [("before", 10), ("same day", 10)]),
    ],
)
def test_an_asof_join_takes_the_first_row_after_or_on_the_day(shop, word, found) -> None:
    shop.edit(ORDERS, keyed("status", "ordered_on"))
    asof = {
        "model": "stg_orders",
        "equal": ["status"],
        word: "ordered_on",
        "key": "ordered_on",
        "unmatched": "drop" if word == "on_or_after" else "keep",
    }
    int_model(
        shop,
        "int_next",
        [*INT, ("asofJoin", asof)],
        ["order_id VARCHAR", "next INTEGER from=stg_orders.amount"],
    )
    rows = {
        "int_orders": "('before', 'a', date '2026-01-01'), ('same day', 'a', date '2026-01-05'), "
        "('too late', 'a', date '2026-01-09')) t(order_id, status, ordered_on)",
        "stg_orders": "('a', date '2026-01-05', 10), ('a', date '2026-01-08', 20), "
        "('b', date '2026-01-02', 99)) t(status, ordered_on, amount)",
    }
    assert sorted(run(built(shop, "int_next"), rows)) == found


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (keyed("status", "updated_at", "ordered_on"), r"\(missing: updated_at\)"),
        (
            lambda d: (
                keyed("status", "ordered_on")(d),
                columns(d)["ordered_on"].update(physicalType="TIMESTAMP", logicalType="timestamp"),
            ),
            r"compares int_orders.ordered_on, a DATE, with orders.ordered_on, a TIMESTAMP",
        ),
    ],
)
def test_an_asof_join_that_could_take_the_wrong_row_is_refused(shop, change, said) -> None:
    shop.edit(ORDERS, change)
    day = {"physicalType": "DATE", "logicalType": "date"}
    shop.edit(INT_ORDERS, lambda d: columns(d)["ordered_on"].update(day))
    asof = {"model": "stg_orders", "equal": ["status"], "after": "ordered_on", "key": "ordered_on"}
    fields = ["order_id VARCHAR", "next INTEGER from=stg_orders.amount"]
    int_model(shop, "int_next", [*INT, ("asofJoin", asof)], fields)
    with pytest.raises(ContractError, match=said):
        built(shop, "int_next")


SOFT = {"primaryKey": {"severity": "warning", "reason": "the shop sends some twice"}}


@pytest.mark.parametrize("asof", [True, False])
def test_a_join_to_a_key_that_only_warns_is_refused(shop, asof) -> None:
    shop.edit(ORDERS, keyed("status", "ordered_on") if asof else keyed("order_id"))
    shop.edit(ORDERS, lambda d: custom(d["schema"][0], "promises", SOFT))
    how = {"model": "stg_orders", "equal": ["status"], "after": "ordered_on", "key": "ordered_on"}
    link = {"relationships": [{"to": "orders.order_id"}]}
    shop.edit(
        "contracts/models/int_orders.odcs.yaml", lambda d: columns(d)["order_id"].update(link)
    )
    fields = ["order_id VARCHAR", "theirs INTEGER from=stg_orders.amount"]
    int_model(shop, "int_next", [*INT, *([("asofJoin", how)] if asof else [])], fields)
    with pytest.raises(ContractError, match="orders promises its primary key as a warning"):
        built(shop, "int_next")


@pytest.mark.parametrize("asof", [True, False])
def test_a_key_part_that_may_be_empty_is_joined_as_a_value(shop, asof) -> None:
    def may_be_empty(d) -> None:
        keyed("status", "ordered_on")(d)
        columns(d)["status"].pop("required")
        custom(columns(d)["status"], "keyMayBeEmpty", "the shop files some before it knows")

    shop.edit(ORDERS, may_be_empty)
    pair = {"from": ["int_orders.status", "int_orders.ordered_on"],
            "to": ["orders.status", "orders.ordered_on"]}  # fmt: skip
    if not asof:
        shop.edit(
            "contracts/models/int_orders.odcs.yaml",
            lambda d: d["schema"][0].update(relationships=[pair]),
        )
    how = {"model": "stg_orders", "equal": ["status"], "on_or_after": "ordered_on",
           "key": "ordered_on", "unmatched": "drop"}  # fmt: skip
    fields = ["order_id VARCHAR", "theirs INTEGER from=stg_orders.amount"]
    int_model(shop, "int_next", [*INT, *([("asofJoin", how)] if asof else [])], fields)
    day = "date '2026-01-01'"
    rows = {
        "int_orders": f"('known', 'a', {day}), ('empty', null, {day}), ('none', 'b', {day})) "
        "t(order_id, status, ordered_on)",
        "stg_orders": f"('a', {day}, 10), (null, {day}, 20)) t(status, ordered_on, amount)",
    }
    found = sorted(run(built(shop, "int_next"), rows))
    # With on_or_after, a row that finds none is left out.
    assert found == [("empty", 20), ("known", 10), *([] if asof else [("none", None)])]


def test_two_foreign_keys_to_one_model_are_told_apart_by_via(shop) -> None:
    def points_twice(d):
        for name in ("order_id", "status"):
            columns(d)[name]["relationships"] = [{"to": "orders.order_id"}]

    shop.edit(ORDERS, keyed("order_id"))
    shop.edit("contracts/models/int_orders.odcs.yaml", points_twice)
    taken = "INTEGER from=stg_orders.amount"
    int_model(shop, "int_two", INT, ["order_id VARCHAR", f"own {taken}"])
    with pytest.raises(ContractError, match=r"order_id, status of int_orders all reach orders"):
        built(shop, "int_two")
    int_model(shop, "int_two", INT, ["order_id VARCHAR", f"own {taken} via=amount"])
    with pytest.raises(ContractError, match="via amount is no foreign key of int_orders"):
        built(shop, "int_two")
    fields = ["order_id VARCHAR", f"own {taken} via=order_id", f"other {taken} via=status"]
    int_model(shop, "int_two", INT, fields)
    rows = {
        "int_orders": "('a', 'b')) t(order_id, status)",
        "stg_orders": "('a', 1), ('b', 2)) t(order_id, amount)",
    }
    assert run(built(shop, "int_two"), rows) == [("a", 1, 2)]


def test_a_column_of_the_grain_stands_beside_an_aggregate(shop) -> None:
    def grain(*names: str) -> list:
        return [*INT, ("grain", list(names))]

    int_model(
        shop, "int_numbers", grain("status"), ["status VARCHAR", "n INTEGER expression=sum(amount)"]
    )
    fields = [
        "status VARCHAR",
        "n INTEGER from=int_numbers.n",
        "most INTEGER expression=n*max(amount)",
    ]
    shop.edit("contracts/models/int_numbers.odcs.yaml", keyed("status"))
    parent = [{"to": "int_numbers.status"}]
    shop.edit(
        "contracts/models/int_orders.odcs.yaml",
        lambda d: columns(d)["status"].update(relationships=parent),
    )
    int_model(shop, "int_most", grain("status", "n"), fields)
    rows = {
        "int_orders": "('a', 1), ('a', 5), ('b', 2)) t(status, amount)",
        "int_numbers": "('a', 10), ('b', 100)) t(status, n)",
    }
    assert sorted(run(built(shop, "int_most"), rows)) == [("a", 10, 50), ("b", 100, 200)]
    fields[2] = "most INTEGER expression=amount*max(amount)"
    int_model(shop, "int_most", grain("status", "n"), fields)
    with pytest.raises(ContractSqlRefused, match="amount.* must appear in the GROUP BY"):
        shop.generate()


def derived(shop, sales="sum(amount)", **column):
    """The mart as one whose rows no single order can be read from."""

    def change(d):
        reviewed = {"reason": "sums only", "reviewed": "2026-01-01", "minimumRows": 10}
        custom(d, "derivedOutput", reviewed)
        columns(d)["sales"].update(customProperties=[], **column)
        custom(columns(d)["sales"], "expression", sales)

    return shop.edit("contracts/models/fct_daily_sales.odcs.yaml", change)


def test_a_small_group_is_left_out_of_a_derived_output(shop) -> None:
    day = "date '2026-01-0{}', 'placed', {})"
    # Nine orders; ten, one of them without its amount; and ten.
    sold = [(1, 1)] * 9 + [(2, 1)] * 9 + [(2, "null")] + [(3, 1)] * 10
    values = ", ".join("(" + day.format(*one) for one in sold)
    rows = {"int_orders": f"{values}) t(ordered_on, status, amount)"}
    found = run(built(derived(shop), "fct_daily_sales"), rows)
    assert [(str(day), *more) for day, *more in found] == [
        ("2026-01-02", 10, None),
        ("2026-01-03", 10, 10),
    ]


@pytest.mark.parametrize(
    "sales",
    [
        "max(amount)",
        "min(amount)",
        "quantile_disc(amount, 0.5)",
        "sum(amount) FILTER (WHERE order_id = 'A1')",
        "sum(CASE WHEN order_id = 'A1' THEN amount END)",
        "sum(DISTINCT amount)",
        "sum(amount * (1 // (1 + abs(quantity - 5))))",
        "sum(amount * quantity)",
        "sum(amount) - sum(quantity)",
        "avg(amount) OVER ()",
    ],
)
def test_a_derived_output_gives_nothing_that_may_be_one_rows(shop, sales) -> None:
    with pytest.raises(ContractError, match="sales: .* may be a single row's"):
        _ = derived(shop, sales).tables


@pytest.mark.parametrize("sales", ["avg(amount)", "COUNT(src.amount)", "sum(amount * amount)"])
def test_a_derived_output_may_give_a_mean_a_count_and_a_spread(shop, sales) -> None:
    sql = built(derived(shop, sales), "fct_daily_sales")
    assert re.search(r"CASE WHEN count\((src\.)?amount\) >= 10 THEN ", sql)


def given_theirs(shop, *expressions: str) -> None:
    """int_orders with a column for each expression. The last is `theirs`, the others `part0`..."""

    def change(d):
        for n, text in enumerate(expressions):
            last = n == len(expressions) - 1
            column = {**columns(d)["amount"], "name": "theirs" if last else f"part{n}"}
            column |= {"customProperties": [], "description": "Whose."}
            if not last:
                column |= {"physicalType": "BOOLEAN", "logicalType": "boolean"}
                column.pop("logicalTypeOptions", None)
            custom(column, "expression", text)
            d["schema"][0]["properties"].append(column)

    shop.edit("contracts/models/int_orders.odcs.yaml", change)


MANY = ", ".join(f"'A{n}'" for n in range(10))
ONE_ORDER = [
    ["CASE WHEN order_id = 'A1' THEN amount ELSE 0 END"],
    ["CASE order_id WHEN 'A1' THEN amount ELSE 0 END"],
    ["CASE WHEN 'a1' <> lower(src.ORDER_ID) THEN 0 ELSE amount END"],
    ["amount * (order_id IN ('A1', 'A2'))::INTEGER"],
    ["CASE WHEN list_contains(['A1'], order_id) THEN amount ELSE 0 END"],
    ["CASE WHEN order_id IN ['A1'] THEN amount ELSE 0 END"],
    ["CASE WHEN NULLIF(Lower(order_id), 'a1') IS NULL THEN amount ELSE 0 END"],
    ["CASE WHEN order_id || 'x' = 'A1x' THEN amount ELSE 0 END"],
    ["order_id = 'A1'", "CASE WHEN part0 THEN amount ELSE 0 END"],
]


@pytest.mark.parametrize("expressions", ONE_ORDER)
@pytest.mark.parametrize("figure", ["sum(theirs)", 'avg(src."theirs")', "sum(theirs * theirs)"])
def test_a_figure_worked_out_for_one_row_is_no_derived_output(shop, expressions, figure) -> None:
    given_theirs(shop, *expressions)
    shop.generate()  # as any other table it may stand
    derived(shop, figure)
    with pytest.raises(ContractSqlRefused, match=r"sales: .*theirs.* comparing order_id, which"):
        shop.generate()


def test_it_is_found_further_up_too_and_within_the_group(shop) -> None:
    given_theirs(shop, "CASE WHEN order_id = 'A1' THEN amount ELSE 0 END")
    fields = ["id VARCHAR sourceField=order_id", "ordered_on DATE", "status VARCHAR"]
    fields.append("own INTEGER sourceField=theirs")
    int_model(shop, "int_more", INT, fields)
    derived(shop, "sum(own)")
    mart = "contracts/models/fct_daily_sales.odcs.yaml"

    def from_more(d):
        source = next(p for p in d["customProperties"] if p["property"] == "source")
        source["value"] = "int_more"

    shop.edit(mart, from_more)
    with pytest.raises(ContractSqlRefused, match="own is worked out by comparing order_id"):
        shop.generate()


@pytest.mark.parametrize(
    ("status", "key", "refused"),
    [
        # With a row for each day and status, one status is one row of a day.
        ("status = 'placed'", ("ordered_on", "status"), True),
        ("status = 'placed'", ("order_id",), False),
        ("status = 'placed'", ("order_id", "status"), False),
        ("status = 'placed' AND order_id = 'A1'", ("order_id", "status"), True),
    ],
)
def test_a_key_of_several_columns_names_a_row_by_those_the_group_leaves(
    shop, status, key, refused
) -> None:
    given_theirs(shop, f"CASE WHEN {status} THEN amount ELSE 0 END")
    shop.edit("contracts/models/int_orders.odcs.yaml", keyed(*key))
    whole = [*key, *({"order_id"} - set(key))]
    shop.edit(ORDERS, keyed(*whole, "updated_at"))
    order = ["updated_at desc", *(name for name in whole if name != "order_id")]
    latest = {"key": ["order_id"], "order": order}
    shop.edit(
        "contracts/models/int_orders.odcs.yaml",
        lambda d: d["customProperties"][2].update(value=latest),
    )
    derived(shop, "sum(theirs)")
    if refused:
        with pytest.raises(ContractSqlRefused, match="so this figure of a derived output may be"):
            shop.generate()
    else:
        shop.generate()


@pytest.mark.parametrize(
    "expression",
    [
        "CASE WHEN ordered_on = DATE '2026-01-01' THEN amount ELSE 0 END",
        "CASE WHEN length(order_id) = 5 THEN amount ELSE 0 END",
        "CASE WHEN contains(order_id, 'A') THEN amount ELSE 0 END",
        "CASE WHEN order_id = status THEN amount ELSE 0 END",
        f"CASE WHEN order_id IN ({MANY}) THEN amount ELSE 0 END",
        "amount * 2",
    ],
)
def test_a_figure_worked_out_for_many_rows_may_stand_in_a_derived_output(shop, expression) -> None:
    given_theirs(shop, expression)
    derived(shop, "sum(theirs)")
    shop.generate()


def test_the_last_time_of_a_derived_output_is_there_when_a_row_lacks_one(shop) -> None:
    """The last of ten is one row's as much as the last of nine."""
    shop = derived(
        shop, "max(updated_at)", physicalType="TIMESTAMP", logicalType="timestamp", required=True
    )
    times = ["timestamp '2026-01-05'"] * 9 + ["null"]
    values = ", ".join(f"(date '2026-01-02', 'placed', {time})" for time in times)
    rows = {"int_orders": f"{values}) t(ordered_on, status, updated_at)"}
    assert [last.day for *_, last in run(built(shop, "fct_daily_sales"), rows)] == [5]


def test_an_order_of_latest_that_can_tie_is_refused_before_a_build(shop) -> None:
    shop.edit(ORDERS, keyed("order_id", "updated_at", "status"))
    said = "two rows of orders can tie, and either could be taken. Add status to order"
    with pytest.raises(ContractError, match=said):
        built(shop, "int_orders")


def test_the_latest_row_of_a_source_that_may_lack_its_key_is_refused(shop) -> None:
    shop.edit(ORDERS, lambda d: columns(d)["order_id"].pop("required"))
    with pytest.raises(ContractError, match="latest would take all rows of orders without order_"):
        built(shop, "int_orders")


@pytest.mark.parametrize(
    ("kept", "leaves_out"),
    [
        ("order_id is not null", True),
        ("status <> 'lost' and (src.order_id is not null and amount > 0)", True),
        ("order_id is not null or amount > 0", False),
        ("not (order_id is not null)", False),
        ("status is not null", False),
    ],
)
def test_a_filter_may_leave_out_the_rows_without_their_key(shop, kept, leaves_out) -> None:
    shop.edit(ORDERS, lambda d: columns(d)["order_id"].pop("required"))
    shop.edit(INT_ORDERS, lambda d: custom(d["schema"][0], "filter", kept))
    if leaves_out:
        assert "order_id" in built(shop, "int_orders").partition("where")[2]
        return
    with pytest.raises(ContractError, match="leave them out with filter: order_id is not null"):
        built(shop, "int_orders")


def typed_orders(shop, kind: str, logical: str) -> str:
    """The raw model of a file that carries types, whose amount the contract gives this one."""

    def config(d):
        d["raw"] = {"dir": "base", "read": "typed", "macro": "lake"}
        d.pop("catalog")
        d.pop("products")

    def contract(d):
        keep = [columns(d)["order_id"], columns(d)["amount"]]
        keep[1].update(physicalType=kind, logicalType=logical, logicalTypeOptions={})
        d["schema"][0]["properties"] = keep
        custom(d, "latestBy", "amount")
        keyed("order_id")(d)

    for model in (shop.root / "contracts/models").iterdir():
        model.unlink()  # they take over columns that this file has not
    shop.edit("covenant.yaml", config).edit(ORDERS, contract)
    return raw_sql(shop.tables["orders"])


@pytest.mark.parametrize(
    ("kind", "logical", "good", "bad"),
    [
        ("INTEGER", "integer", "2.0", "1.6"),
        ("INTEGER", "integer", "'2'", "'1.6'"),
        ("BIGINT", "integer", "9007199254740993", "9007199254740993.5"),
        ("DATE", "date", "timestamp '2026-01-01'", "timestamp '2026-01-01 10:00'"),
        ("DATE", "date", "'2026-01-01'", "'2026-01-01 10:00:00'"),
        ("TIMESTAMP", "timestamp", "'2026-01-01 10:00:00Z'", "'2026-01-01 10:00:00+05:00'"),
        ("TIMESTAMP", "timestamp", "'2026-01-01'", "'2026-01-01 10:00 Europe/Paris'"),
        ("TIMESTAMP", "timestamp", "'2026-01-01T10:00:00.1234560'", "'infinity'"),
        ("TIMESTAMP", "timestamp", "'2026-01-01 10:00+00'", "'2026-01-01 10:00:00.1234567'"),
        ("TIMESTAMP_S", "timestamp", "date '2026-01-01'", "timestamp '2026-01-01 10:00:00.9'"),
        ("TIME", "time", "'10:00:00.5'", "'10:00:00-08'"),
        ("TIME", "time", "'10:00'", "timestamp '2026-01-01 10:00:00'"),
        ("TIME", "time", "'10:00:00'", "'10:00 PM'"),
        ("TIME", "time", "'10:00:00+00'", "'10:00:00.1234567'"),
        ("TIME[]", "array", "[time '10:00:00']", "'[10:00:00]'"),
        ("TIMESTAMP[]", "array", "[timestamp '2026-01-01 10:00:00']", "'[2026-01-01]'"),
        ("DECIMAL(9, 0)", "number", "'5.0'", "'5.7'"),
        ("DECIMAL(9, 0)", "number", "5.0::double", "'5e-1'"),
        ("DECIMAL(9, 2)[]", "array", "[5.77::double]", "'[5.777]'"),
        ("INTEGER[]", "array", "[5]", "'[5.7]'"),
        ("BOOLEAN", "boolean", "true", "2"),
        ("BOOLEAN", "boolean", "1", "0.5"),
        ("BOOLEAN", "boolean", "'false'", "-1"),
        ("DECIMAL(9, 2)", "number", "2.01::double", "1.239::double"),
        ("DECIMAL(9, 2)", "number", "2.01::float", "1.239::float"),
        ("DECIMAL(9, 2)", "number", "1.200::decimal(18, 3)", "1.239::decimal(18, 3)"),
        ("DECIMAL(9, 2)", "number", "'+2.0100'", "'1.239'"),
        ("DECIMAL(9, 2)", "number", "'1.5e1'", "'1.5e-3'"),
        ("DECIMAL(9, 2)", "number", "7::bigint", "0.001::double"),
        ("DOUBLE", "number", "9007199254740992", "9007199254740993"),
        ("DOUBLE", "number", "'0.10'", "0.1234567890123456789::decimal(38, 19)"),
        ("FLOAT", "number", "0.5::double", "1.1::double"),
        ("BIGINT[]", "array", "[1.0::double, null]", "[1.5::double]"),
        ("STRUCT(n BIGINT)", "object", "{'n': 1::double}", "{'n': 1.5::double}"),
        (
            "TIMESTAMP WITH TIME ZONE",
            "timestamp",
            "timestamp '2026-01-01 10:00:00.5'",
            "timestamp_ns '2026-01-01 10:00:00.123456789'",
        ),
    ],
)
def test_a_typed_file_holds_what_its_contract_says_or_stops(shop, kind, logical, good, bad) -> None:
    sql = typed_orders(shop, kind, logical)
    assert len(run(sql, {"orders": f"('a', {good}), ('b', null)) t(order_id, amount)"})) == 2
    said = re.escape(f"amount: the file holds a value that is no {kind}")
    with pytest.raises(duckdb.Error, match=said):
        run(sql, {"orders": f"('a', {bad})) t(order_id, amount)"})


def test_a_typed_column_that_is_all_null_is_empty_whatever_its_type(shop) -> None:
    sql = typed_orders(shop, "DECIMAL(9, 2)", "number")
    for empty in ("null", "null::double", "null::varchar"):
        assert run(sql, {"orders": f"('a', {empty})) t(order_id, amount)"}) == [("a", None)]


def test_the_latest_typed_row_is_decided_by_its_value_and_not_its_text(shop) -> None:
    sql = typed_orders(shop, "INTEGER", "integer")
    rows = {"orders": "('a', '9'), ('a', '10')) t(order_id, amount)"}
    assert run(sql, rows) == [("a", 10)]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("sourceField", "x"),
        ("missingCodes", ["-"]),
        ("thousandsSeparator", ","),
        ("mayBeAbsent", True),
        ("tolerateUnreadable", "Why."),
    ],
)
def test_what_reads_a_publishers_text_is_refused_of_a_typed_file(shop, name, value) -> None:
    typed_orders(shop, "INTEGER", "integer")
    shop.edit(ORDERS, lambda d: custom(columns(d)["amount"], name, value))
    shop.edit(ORDERS, lambda d: columns(d)["amount"].pop("required"))
    with pytest.raises(ContractError, match=f"amount: {name} reads a publisher's text"):
        _ = shop.tables


def test_the_parts_of_a_typed_column_may_be_tolerated(shop) -> None:
    typed_orders(shop, "JSON", "object")
    part = {"name": "kg", "logicalType": "number", "logicalTypeOptions": {"minimum": 0}}

    def tolerant(d):
        columns(d)["amount"].pop("required")
        columns(d)["amount"]["properties"] = [part]
        custom(columns(d)["amount"], "tolerateUnreadable", "Lines from before the check.")

    shop.edit(ORDERS, tolerant)
    found = {c.name: c.severity for c in checks(shop.tables["orders"], shop.tables)}
    assert found["inside_amount__kg"] == "warning"


def test_a_name_sql_keeps_for_itself_is_quoted_for_dbt(shop) -> None:
    def rename(d):
        for old, new in (("amount", "order"), ("status", "2nd status")):
            columns(d)[old].update(name=new, customProperties=[
                {"property": "sourceField", "value": old}])  # fmt: skip

    shop.edit("contracts/models/int_orders.odcs.yaml", rename)
    (shop.root / "contracts/models/fct_daily_sales.odcs.yaml").unlink()
    text = shop.generate()["models/intermediate/int_orders.yml"]
    quoted = {c["name"] for c in yaml.safe_load(text)["models"][0]["columns"] if c.get("quote")}
    assert quoted == {"order", "2nd status"}
