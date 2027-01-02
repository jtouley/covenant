"""Every version of a row, worked out from loads that each hold the whole table."""

import random
import re
from typing import get_args

import duckdb
import pytest
import yaml
from builds import HEADER, ask, land, served
from builds import row as order
from conftest import columns, custom, keyed

from covenant.build import run
from covenant.contracts import METRICS, ContractError
from covenant.generate import model_sql
from covenant.joins import Resolver
from covenant.lake import store
from covenant.quality import Kind, checks
from covenant.status import build_problems

ORDERS = "contracts/orders.odcs.yaml"
HISTORY = "contracts/models/int_order_history.odcs.yaml"
KINDS = {
    "DATE": "date",
    "TIMESTAMP": "timestamp",
    "BOOLEAN": "boolean",
    "INTEGER": "integer",
    "VARCHAR[]": "array",
}


def history(shop, given: dict, fields: list[str], source: str = "stg_orders") -> None:
    """A history over `source`. A field is `name TYPE`, with a * where it is part of the key."""

    def column(text: str, place: int) -> dict:
        name, kind = text.removesuffix("*").split(" ", 1)
        made = {"name": name, "physicalType": kind, "logicalType": KINDS.get(kind, "string")}
        made |= {"description": "d"}
        if kind == "VARCHAR[]":
            made["items"] = {"logicalType": "string", "physicalType": "VARCHAR"}
        if kind.startswith("DECIMAL"):
            made["logicalType"] = "number"
        key = {"required": True, "primaryKey": True, "primaryKeyPosition": place}
        return made | (key if text.endswith("*") else {})

    document = {
        "apiVersion": "v3.2.0", "kind": "DataContract", "id": "int_order_history",
        "version": "1.0.0", "status": "active",
        "customProperties": [
            {"property": "layer", "value": "intermediate"}, {"property": "source", "value": source},
            {"property": "history", "value": given},
        ],
        "schema": [{"name": "int_order_history", "physicalType": "table", "description": "d",
                    "properties": [column(f, n) for n, f in enumerate(fields, 1)]}],
    }  # fmt: skip
    shop.write(HISTORY, yaml.safe_dump(document))


MADE = ["valid_to {}", "change VARCHAR", "ending VARCHAR", "changed_columns VARCHAR[]"]
WEEKLY = ["order_id VARCHAR*", "valid_from DATE*", "status VARCHAR", *MADE]
SEEN = {"from": "snapshots", "seen": "ordered_on"}


@pytest.fixture
def weekly(shop):
    """Orders whose files carry types, each row with the day it was seen."""

    def typed(d):
        d["raw"] = {"dir": "base", "read": "typed", "macro": "lake"}

    def plain(d):
        for column in columns(d).values():
            column.pop("customProperties", None)

    shop.edit("covenant.yaml", typed).edit(ORDERS, plain).edit(
        ORDERS, keyed("order_id", "ordered_on")
    )
    shop.write("transform/macros/lake.sql", "{% macro lake(name) %}{{ name }}{% endmacro %}")
    return shop


def model(shop) -> str:
    tables = shop.tables
    sql = model_sql(tables["int_order_history"], Resolver(tables))
    return re.sub(r"\{\{ ref\('\w+'\) \}\}", "orders", sql)


def sent(rows: list[tuple]) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute(
        "create table orders (order_id varchar, ordered_on date, status varchar, "
        "amount decimal(9, 3))"
    )
    con.executemany("insert into orders values (?, ?, ?, ?)", rows)
    return con


def of(shop, given: dict, rows: list[tuple], fields: list[str] | None = None) -> list[tuple]:
    history(shop, given, [f.format("DATE") for f in fields or WEEKLY], "orders")
    return sorted(sent(rows).execute(model(shop)).fetchall(), key=str)


def ended_at_once(shop, con) -> int:
    """The loads that ended too many rows, as the check finds them in the source's own rows."""
    tables = shop.tables
    (check,) = [c for c in checks(tables["int_order_history"], tables) if "ended" in c.name]
    return con.execute(check.sql(dict.fromkeys(["{object}", *check.reads.values()], "orders")))\
        .fetchall()[0][0]  # fmt: skip


def day(row: tuple) -> tuple:
    return tuple(str(v)[8:] if hasattr(v, "year") else v for v in row)


LOADS = [
    ("same", "2026-01-01", "a", 1), ("same", "2026-01-08", "a", 1), ("same", "2026-01-15", "a", 1),
    ("moved", "2026-01-01", "a", 1), ("moved", "2026-01-08", "b", 1),
    ("moved", "2026-01-15", "b", 1),
    ("gone", "2026-01-01", "a", 1), ("gone", "2026-01-08", "a", 1),
    ("back", "2026-01-01", "a", 1), ("back", "2026-01-15", "a", 1),
    ("new", "2026-01-15", None, 1),
]  # fmt: skip


def test_each_version_says_when_and_how_it_began_and_ended(weekly) -> None:
    random.shuffle(LOADS)
    assert [day(row) for row in of(weekly, SEEN, LOADS)] == [
        ("back", "01", "a", "08", "first_load", "removed", []),
        ("back", "15", "a", None, "returned", None, []),
        ("gone", "01", "a", "15", "first_load", "removed", []),
        ("moved", "01", "a", "08", "first_load", "changed", []),
        ("moved", "08", "b", None, "changed", None, ["status"]),
        ("new", "15", None, None, "added", None, []),
        ("same", "01", "a", None, "first_load", None, []),
    ]


def test_an_untracked_column_makes_no_version(weekly) -> None:
    rows = [("x", "2026-01-01", "a", 1), ("x", "2026-01-08", "a", 2)]
    fields = [*WEEKLY, "amount INTEGER"]
    assert len(of(weekly, SEEN | {"tracks": ["status"]}, rows, fields)) == 1
    (_, last) = of(weekly, SEEN, rows, fields)
    assert last[6] == ["amount"]


def test_a_history_that_tracks_nothing_has_arrivals_and_removals(weekly) -> None:
    ways = [day(row)[4:] for row in of(weekly, SEEN | {"tracks": []}, LOADS)]
    assert [how for how in ways if how != ("first_load", None, [])] == [
        ("first_load", "removed", []),
        ("returned", None, []),
        ("first_load", "removed", []),
        ("added", None, []),
    ]


def test_the_date_of_a_load_is_no_change(weekly) -> None:
    rows = [("x", f"2026-01-0{n}", "a", 1) for n in (1, 2, 3)]
    (only,) = of(weekly, SEEN, rows, [*WEEKLY, "ordered_on DATE"])
    assert day(only)[-1] == "01"


def test_two_versions_are_compared_as_the_table_holds_them(weekly) -> None:
    fields = [*WEEKLY, "amount DECIMAL(9, 2)"]
    rows = [("x", "2026-01-01", "a", "1.001"), ("x", "2026-01-08", "a", "1.002")]
    assert len(of(weekly, SEEN, rows, fields)) == 1
    # The filter reads the source, as it came.
    weekly.edit(HISTORY, lambda d: custom(d, "filter", "amount > 1.001"))
    assert day(sent(rows).execute(model(weekly)).fetchall()[0])[1] == "08"


def test_a_row_the_filter_leaves_out_has_ended(weekly) -> None:
    rows = [("x", "2026-01-01", "a", 1), ("x", "2026-01-08", "b", 1)]
    # The filter leaves out all of the second load, which is a load all the same.
    history(weekly, SEEN, [f.format("DATE") for f in WEEKLY], "orders")
    weekly.edit(HISTORY, lambda d: custom(d, "filter", "status = 'a'"))
    (row,) = sent(rows).execute(model(weekly)).fetchall()
    assert day(row)[3:6] == ("08", "first_load", "removed")


def test_a_shop_that_was_not_reached_ends_nothing(weekly) -> None:
    fields = ["status VARCHAR*", "order_id VARCHAR*", "valid_from DATE*", "amount INTEGER", *MADE]
    rows = [
        ("1", "2026-01-01", "near", 1), ("1", "2026-01-08", "near", 1),
        ("1", "2026-01-15", "near", 1),
        ("2", "2026-01-01", "far", 1), ("2", "2026-01-15", "far", 1),
    ]  # fmt: skip
    ends = [day(row)[4:6] for row in of(weekly, SEEN | {"per": ["status"]}, rows, fields)]
    assert ends == [(None, "first_load"), (None, "first_load")]
    assert len(of(weekly, SEEN, rows, fields)) == 3


def test_a_key_twice_in_one_load_stops_the_build(weekly) -> None:
    rows = [("x", "2026-01-01", "a", 1), ("x", "2026-01-01", "b", 1)]
    with pytest.raises(duckdb.Error, match="orders holds a key twice in one load, 2026-01-01"):
        of(weekly, SEEN, rows)
    rows = [("x", "2026-01-01", "a", 1), (None, "2026-01-08", "a", 1)]
    with pytest.raises(
        duckdb.Error, match="order_id is not there or can't be read, in load 2026-01-08"
    ):
        of(weekly, SEEN, rows)


@pytest.mark.parametrize(
    ("limit", "found"),
    [(None, 1), ({"limit": "80%", "reason": "r"}, 0), ({"limit": 1, "reason": "r"}, 1),
     ({"limit": "not judged", "reason": "r"}, 0)],
)  # fmt: skip
def test_a_load_that_ends_most_rows_is_refused(weekly, limit, found) -> None:
    rows = [(str(n), "2026-01-01", "a", 1) for n in range(4)] + [("0", "2026-01-08", "a", 1)]
    of(weekly, SEEN | ({"mayEnd": limit} if limit else {}), rows)
    assert ended_at_once(weekly, sent(rows)) == found


def test_a_part_of_one_shops_rows_is_refused_however_many_the_others_have(weekly) -> None:
    fields = ["status VARCHAR*", "order_id VARCHAR*", "valid_from DATE*", "amount INTEGER", *MADE]
    rows = [(str(n), "2026-01-01", shop, 1) for shop in ("near", "far", "sea") for n in range(9)]
    rows += [("0", "2026-01-08", "near", 1), *((str(n), "2026-01-08", "far", 1) for n in range(9))]
    of(weekly, SEEN | {"per": ["status"]}, rows, fields)
    assert ended_at_once(weekly, sent(rows)) == 1


def test_a_load_is_compared_with_the_one_before_it(weekly) -> None:
    """Rows that came and went earlier are not held any more."""
    rows = [(f"{n}{k}", f"2026-01-0{n}", "a", 1) for n in (1, 2, 3) for k in range(4)]
    rows += [("30", "2026-01-04", "a", 1)]
    of(weekly, SEEN, rows)
    assert ended_at_once(weekly, sent(rows)) == 3


@pytest.mark.parametrize(
    ("given", "fields", "said"),
    [
        ({"from": "log", "seen": "ordered_on"}, WEEKLY, "history is {from: snapshots"),
        ({"from": "snapshots"}, WEEKLY, "history is {from: snapshots"),
        (SEEN | {"every": 1}, WEEKLY, "history is {from: snapshots"),
        (SEEN | {"per": ["status"]}, WEEKLY, "per names status, no part of the key"),
        (SEEN | {"tracks": ["order_id"]}, WEEKLY, "tracks names order_id"),
        (SEEN, [*WEEKLY[:5], WEEKLY[6]], "history needs the columns ending"),
        (SEEN, ["order_id VARCHAR*", "valid_from DATE", *WEEKLY[2:]], "key of a history"),
        (SEEN, ["order_id VARCHAR*", "valid_from TIMESTAMP*", *WEEKLY[2:]], "are each a DATE"),
        (SEEN | {"mayEnd": 5}, WEEKLY, "mayEnd gives a limit and a reason"),
        (SEEN, [*WEEKLY, "amuont INTEGER"], "orders has no column amuont"),
        (SEEN, [*WEEKLY[:4], "change INTEGER", *WEEKLY[5:]], "change is a VARCHAR"),
        (SEEN, [*WEEKLY, "is_current VARCHAR"], "is_current is a BOOLEAN"),
        (SEEN, [*WEEKLY, "__Since INTEGER"], "__Since: a history gives such names to columns"),
        (SEEN | {"seen": "updated_at"}, WEEKLY, "one row per order_id, ordered_on, so no two"),
    ],
)  # fmt: skip
def test_a_history_that_can_not_be_told_is_refused(weekly, given, fields, said) -> None:
    history(weekly, given, [f.format("DATE") for f in fields], "orders")
    with pytest.raises(ContractError, match=said):
        weekly.generate()


def test_a_source_that_keeps_the_latest_rows_has_no_loads(weekly) -> None:
    history(weekly, SEEN, [f.format("DATE") for f in WEEKLY], "orders")
    weekly.edit(ORDERS, lambda d: custom(d, "latestBy", "updated_at"))
    with pytest.raises(ContractError, match="orders keeps the latest row per key, not whole loads"):
        weekly.generate()


def test_a_history_is_the_only_thing_that_decides_its_rows(weekly) -> None:
    history(weekly, SEEN, [f.format("DATE") for f in WEEKLY], "orders")
    latest = {"key": ["order_id"], "order": ["ordered_on"]}
    weekly.edit(HISTORY, lambda d: custom(d, "latest", latest))
    with pytest.raises(ContractError, match="latest: history decides the rows"):
        weekly.generate()


LOADED = [
    *("order_id VARCHAR*", "updated_at TIMESTAMP*", "valid_from TIMESTAMP*", "status VARCHAR"),
    *("amount DECIMAL(18, 2)", "is_current BOOLEAN", *(m.format("TIMESTAMP") for m in MADE)),
]


def test_a_file_the_publisher_sent_again_leaves_its_earlier_values_in_the_history(shop) -> None:
    """Staging reads the newest file of a period, and the history every one it had."""
    history(shop, {"from": "snapshots"}, LOADED)
    shop.sync()
    land(shop, shop.sample)
    rows = shop.sample.decode().splitlines(keepends=True)
    restated = rows[2].replace("163.91", "160.00")
    first = land(shop, "".join([rows[0], restated, *rows[3:]]).encode())
    run.build(shop.project)
    lake = shop.project.lake()

    def asked(sql: str) -> list[tuple]:
        file = lake / "builds" / str(served(shop)) / "warehouse.duckdb"
        with duckdb.connect(str(file), read_only=True) as con:
            return con.execute(sql).fetchall()

    said = "select change, ending, count(*), min(changed_columns) from {} where change = 'changed' "
    said += "or ending is not null group by all order by all"
    assert asked(said.format("intermediate.int_order_history")) == [
        ("changed", None, 1, ["amount"]),
        ("first_load", "changed", 1, []),
        ("first_load", "removed", 1, []),
    ]
    ((now, typed),) = asked(
        "select (select count(*) from intermediate.int_order_history where is_current), "
        "(select count(*) from staging.stg_orders)"
    )
    assert now == typed == len(rows) - 2
    assert build_problems(shop.tables, lake) == []
    # Setting the older of the two aside changes the history, though not staging.
    older = min(e.dataset_version for e in store.manifests(lake, "shop-orders"))
    assert older != first.dataset_version
    store.decide(lake, "shop-orders", older, "reject", "typed by hand")
    (problem,) = build_problems(shop.tables, lake)
    assert "still holds shop-orders 2026-01, set aside since: typed by hand" in problem


def test_a_file_from_before_a_column_was_there_is_a_load_all_the_same(shop) -> None:
    """The newest file has to have it; an older one is empty there."""
    land(shop, HEADER + order("A1") + order("A2"))

    def gains(d) -> None:
        more = {"name": "till", "physicalType": "VARCHAR", "logicalType": "string"}
        read = {"name": "fetched", "physicalType": "TIMESTAMP", "logicalType": "timestamp"}
        custom(read, "sourceField", "file:retrieved_at")
        d["schema"][0]["properties"] += [column | {"description": "d"} for column in (more, read)]

    shop.edit(ORDERS, gains)
    history(shop, {"from": "snapshots"}, [*LOADED, "till VARCHAR", "fetched TIMESTAMP"])
    # A filter may name the file that a row came with.
    shop.edit(HISTORY, lambda d: custom(d, "filter", "_raw_sha256 <> 'x'"))
    shop.sync()
    with pytest.raises(run.BuildFailed, match=r"not built \(stg_orders\)"):
        run.build(shop.project)
    head = HEADER.replace(b"\n", b",till\n")
    land(shop, head + order("A1").replace(b"\n", b",3\n") + order("A2").replace(b"\n", b",4\n"))
    run.build(shop.project)
    asked = "select till, change, changed_columns from intermediate.int_order_history order by all"
    assert ask(shop, asked) == [
        ("3", "changed", ["till"]),
        ("4", "changed", ["till"]),
        *[(None, "first_load", [])] * 2,
    ]


def test_a_value_that_an_older_load_holds_unread_is_no_change(shop) -> None:
    history(shop, {"from": "snapshots", "mayEnd": {"limit": 9, "reason": "r"}}, LOADED)
    shop.sync()
    land(shop, HEADER + order("A1"))
    bad = land(shop, HEADER + order("A1", amount="about 5"))
    land(shop, HEADER + order("A1"))
    with pytest.raises(run.BuildFailed) as failed:
        run.build(shop.project)
    said = f"'about 5', first in 2026-01, load {bad.dataset_version}"
    assert "int_order_history.loads_are_read: amount: 1 value(s)" in str(failed.value)
    assert said in str(failed.value)
    shop.edit("catalog/shop-orders.yaml", lambda d: d.update(access="private"))
    with pytest.raises(run.BuildFailed) as failed:
        run.build(shop.project)
    assert "about 5" not in str(failed.value)
    store.decide(shop.project.lake(), "shop-orders", bad.dataset_version, "reject", "by hand")
    run.build(shop.project)
    assert ask(shop, "select change from intermediate.int_order_history") == [("first_load",)]


@pytest.mark.parametrize("carried", [False, True], ids=["every load", "incremental"])
def test_a_load_that_was_refused_is_judged_before_a_history_takes_it_in(shop, carried) -> None:
    """Staging reads the newest file, so a good one would take the bad one past the rules."""
    history(shop, {"from": "snapshots"}, LOADED)
    if carried:
        shop.edit(HISTORY, lambda d: custom(d, "incremental", True))
    shop.sync()

    def sent(amount: str):
        return land(shop, HEADER + order("A1", amount=amount))

    def build() -> str:
        """A build whose one changed price the owner accepts, once its rules hold."""
        try:
            return run.build(shop.project).build_id
        except run.BuildHeld as held:
            yes = {"accept_id": held.build_id, "accept_shrink": "the shop's own"}
            return run.build(shop.project, **yes).build_id

    sent("50.00")
    first = build()
    bad = sent("-1.00")
    with pytest.raises(run.BuildFailed, match="at least 0"):
        build()
    sent("52.00")
    with pytest.raises(run.BuildFailed) as failed:
        build()
    said = str(failed.value)
    assert f"the load {bad.dataset_version} of 2026-01" in said and "at least 0" in said
    assert f"covenant ingest shop-orders --reject {bad.dataset_version} --reason WHY" in said
    assert served(shop) == first and said.count("--reject") == 1
    store.decide(shop.project.lake(), "shop-orders", bad.dataset_version, "reject", "by hand")
    build()
    amounts = "select amount from intermediate.int_order_history order by valid_from"
    assert ask(shop, amounts) == [(50,), (52,)]

    # What a served build judged is not asked again, of a rule that came later neither.
    def dearer(d) -> None:
        columns(d)["amount"]["logicalTypeOptions"] = {"minimum": 51}

    shop.edit(ORDERS, dearer).sync()
    sent("53.00")
    build()
    assert ask(shop, amounts) == [(50,), (52,), (53,)]


ERRORS = [kind for kind in get_args(Kind) if kind != "rule"]
ERRORS += [f"rule {metric}" for metric in (*METRICS, "sql")]
# Those that no load of a source can break by itself, and why.
NOT_OF_ONE_LOAD = {
    "has_rows": "ingest takes no load without a row",
    "rows_raw_to_staging": "the staging SQL that covenant writes drops no row",
    "shape": "of a model in Python, and a source's table is none",
    "latest": "a history is refused over a source that keeps the latest row per key",
    "either": "a source reads a value and its reason from one cell, which holds one of them",
    "rows_ended_at_once": "of the history, which asks every load itself",
    "one_row": "of a model that rolls rows up",
    "one_row_per_grain": "of a model that rolls rows up",
    "latency": "the age of a file, which every older one has",
}


def said(name: str, **rule) -> dict:
    return {"name": name, "description": f"Broke {name}.", "severity": "error"} | rule


def ruled(column: str | None, rule: dict, **also):
    def change(d) -> None:
        holder = columns(d)[column] if column else d["schema"][0]
        holder["quality"] = [rule]
        if column:
            holder.update(also)

    return change


def library(column: str | None, metric: str, bad: list, rule: dict, **also) -> tuple:
    """A row of BROKEN for a rule of that metric."""
    name = f"my_{metric.lower()}"
    rule = said(name, type="library", metric=metric, **rule)
    return ruled(column, rule, **also), [{}], bad, name, f"Broke {name}"


def declared(column: str, **given):
    return lambda d: columns(d)[column].update(given)


def added(name: str, kind: str, **given):
    column = {"name": name, "physicalType": kind, "description": "d", **given}
    column.setdefault("logicalType", "array" if kind == "VARCHAR[]" else "string")
    return lambda d: d["schema"][0]["properties"].append(column)


def sent_rows(*rows: dict, without: str = "", also: tuple[str, ...] = ()) -> bytes:
    """A file of orders, each row as it differs from a good one."""
    names = [*HEADER.decode().strip().split(","), *also]
    names = [name for name in names if name != without]
    good = {"order_date": "2026-02-03", "status": "placed", "amount": "10.00"}
    lines = [",".join(names)]
    for number, given in enumerate(rows):
        values = {"order_id": f"A{number}", "updated_at": "2026-02-03 10:00:00", **good, **given}
        lines.append(",".join(str(values[name]) for name in names))
    return "\n".join([*lines, ""]).encode()


DAYS = [{"order_date": f"2026-02-0{day}"} for day in (1, 2, 3)]
TAGS = {"logicalType": "string", "logicalTypeOptions": {"maxLength": 2}}
BAND = {"of": "amount", "over": "ordered_on", "times": 3, "last": 5, "atLeast": 2}
# The kind: what changes the contract, a good file, one that breaks it, and what is said of it as
# the newest and once another has taken its place.
BROKEN = {
    "columns_have_values": (
        declared("status", required=False),
        [{}] * 20,
        [{"status": ""}] * 20,
        "columns_have_values",
        "wholly empty",
    ),
    "values_are_read": (None, [{}], [{"order_date": "soon"}], "ordered_on", "could read every"),
    "loads_are_read": (None, [{}], [{"amount": "some"}], "amount", "loads_are_read"),
    "not_null": (None, [{}], [{"amount": ""}], "not_null_amount", "don't call amount required"),
    "unique_key": (None, [{}], [{"order_id": "A1"}] * 2, "unique_key", "One row per"),
    "unique": (
        declared("amount", unique=True),
        [{}],
        [{}, {}],
        "unique_amount",
        "No two rows share",
    ),
    "between": (None, [{}], [{"amount": "-1.00"}], "between_amount", "at least 0"),
    "reference": (
        [
            lambda d: columns(d)["status"].pop("enum"),
            declared("status", relationships=[{"to": "orders.order_id"}]),
        ],
        [{"status": "A0"}],
        [{"status": "Z9"}],
        "status_in_orders",
        "is a order_id of orders",
    ),
    "enum": (None, [{}], [{"status": "lost"}], "enum_status", "one the contract lists"),
    "limit": (
        declared("status", logicalTypeOptions={"maxLength": 9}),
        [{}],
        [{"status": "misdelivered"}],
        "max_length_status",
        "Every status",
    ),
    "inside": (
        added("tags", "VARCHAR[]", items=TAGS),
        [{"tags": '["ab"]'}],
        [{"tags": '["abc"]'}],
        "inside_tags",
        "Every tags",
    ),
    "band": (
        ruled(
            None, said("in_band", type="custom", engine="covenant", implementation={"band": BAND})
        ),
        DAYS,
        [*DAYS[:2], {**DAYS[2], "amount": "5000.00"}],
        "in_band",
        "Broke in_band",
    ),
    "rule nullValues": library(
        "amount", "nullValues", [{"amount": ""}], {"mustBe": 0}, required=False
    ),
    "rule missingValues": library(
        "status",
        "missingValues",
        [{"status": "?"}],
        {"mustBe": 0, "arguments": {"missingValues": ["?"]}},
    ),
    "rule invalidValues": library(
        "status",
        "invalidValues",
        [{"status": "shipped"}],
        {"mustBe": 0, "arguments": {"validValues": ["placed"]}},
    ),
    "rule duplicateValues": library(
        None,
        "duplicateValues",
        [{"order_id": "A1"}, {"order_id": "A1", "updated_at": "2026-02-04 10:00:00"}],
        {"mustBe": 0, "arguments": {"properties": ["order_id"]}},
    ),
    "rule rowCount": library(None, "rowCount", [{}] * 2, {"mustBeLessThan": 2}),
    "rule sql": (
        ruled(
            None,
            said(
                "small",
                type="sql",
                query="select count(*) from {object} where amount > 99",
                mustBe=0,
            ),
        ),
        [{}],
        [{"amount": "100.00"}],
        "orders.small",
        "Broke small",
    ),
}


def test_every_kind_of_error_has_a_load_that_breaks_it_or_a_reason() -> None:
    assert sorted([*BROKEN, *NOT_OF_ONE_LOAD]) == sorted(ERRORS)


@pytest.mark.parametrize("kind", [kind for kind in ERRORS if kind not in NOT_OF_ONE_LOAD])
def test_a_load_refused_as_the_newest_is_refused_once_another_took_its_place(shop, kind) -> None:
    changes, good, bad, newest, past = BROKEN[kind]
    changes = changes if isinstance(changes, list) else [changes] if changes else []
    ends = {"limit": "not judged", "reason": "each file holds other rows"}
    history(shop, {"from": "snapshots", "mayEnd": ends}, LOADED)
    shop.edit("covenant.yaml", lambda d: d.update(enum_severity="error"))
    for change in changes:
        shop.edit(ORDERS, change)
    shop.sync()
    also = ("tags",) if "tags" in good[0] else ()

    def sent(rows, day: str):
        return land(
            shop, sent_rows(*({"updated_at": f"{day} 10:00:00", **r} for r in rows), also=also)
        )

    sent(good, "2026-02-03")
    run.build(shop.project)
    version = sent(bad, "2026-02-04").dataset_version
    with pytest.raises(run.BuildFailed, match=re.escape(newest)):
        run.build(shop.project)
    sent(good, "2026-02-05")
    with pytest.raises(run.BuildFailed) as failed:
        run.build(shop.project)
    assert f"the load {version} of 2026-01" in str(failed.value) and past in str(failed.value)
    assert str(failed.value).count("which it takes in and") == 1


def test_a_file_without_a_column_is_asked_only_whether_it_is_required(shop, capsys) -> None:
    history(shop, {"from": "snapshots"}, LOADED)
    absent = [{"property": "mayBeAbsent", "value": True}]
    may = declared("status", required=False, customProperties=absent)
    none = said("my_nullvalues", type="library", metric="nullValues", mustBe=0)
    shop.edit(ORDERS, ruled("status", none)).edit(ORDERS, may).sync()
    old = land(shop, sent_rows({}, without="status"))
    land(shop, sent_rows({"amount": "11.00"}))
    named = f"the load {old.dataset_version} of 2026-01"
    # The contract calls the column required only after the file came.
    shop.edit(ORDERS, declared("status", required=True, customProperties=[])).sync()
    with pytest.raises(run.BuildFailed) as failed:
        run.build(shop.project)
    assert "don't call status required" in str(failed.value) and named in str(failed.value)
    assert "Broke my_nullvalues" not in str(failed.value)
    assert f"{named} has no column status" in capsys.readouterr().err
    shop.edit(ORDERS, declared("status", required=False)).sync()
    run.build(shop.project)
    assert f"{named} has no column status" in capsys.readouterr().err


def test_a_part_of_one_period_is_refused_however_many_the_others_have(shop) -> None:
    history(shop, {"from": "snapshots"}, LOADED)
    shop.sync()
    for period in ("2026-01", "2026-02", "2026-03"):
        land(shop, HEADER + b"".join(order(f"{period}-{n}") for n in range(9)), period)
    land(shop, HEADER + b"".join(order(f"other-{n}") for n in range(9)))
    with pytest.raises(run.BuildFailed, match="rows_ended_at_once: No load of orders lacks more"):
        run.build(shop.project)


def test_a_name_that_a_history_gives_is_no_contracts(shop) -> None:
    history(shop, {"from": "snapshots"}, LOADED)
    other = yaml.safe_load((shop.root / ORDERS).read_text()) | {"id": "orders_every_load"}
    other["schema"][0]["name"] = "orders_every_load"
    shop.write("contracts/orders_every_load.odcs.yaml", yaml.safe_dump(other))
    with pytest.raises(ContractError, match="orders_every_load: covenant gives that name"):
        shop.generate()


def test_a_served_history_goes_on_from_build_to_build(shop) -> None:
    """Each load ends versions of the build before, and gives none of them another beginning."""
    history(shop, {"from": "snapshots", "tracks": ["amount"]}, LOADED)
    shop.edit("covenant.yaml", lambda d: d["build"].update(served_layers=["intermediate", "marts"]))
    ports = [
        {"name": name, "version": "1.0.0", "contractId": name}
        for name in ("int_orders", "int_order_history")
    ]
    shop.edit("products/sales.odps.yaml", lambda d: d["outputPorts"].extend(ports))
    shop.sync()
    first = land(shop, HEADER + b"".join(order(f"A{n}") for n in range(9)))
    run.build(shop.project)
    land(shop, HEADER + b"".join(order(f"A{n}", amount="6.00") for n in range(9)))
    # The orders hold other amounts, and are held for it. The history is not.
    with pytest.raises(run.BuildHeld, match="int_orders changed 9 of 9 rows") as held:
        run.build(shop.project)
    assert "int_order_history" not in str(held.value)
    run.build(shop.project, accept_id=held.value.build_id, accept_shrink="the shop's own")
    changes = run.build_diff(shop.project, shop.tables, shop.project.lake())
    past = changes["tables"]["intermediate.int_order_history"]["past"]
    assert past == {"gone": 0, "changed": 0, "ended": 9, "pooled": False}
    # Without the first load, each version of the build before is another one.
    store.decide(shop.project.lake(), "shop-orders", first.dataset_version, "reject", "by hand")
    with pytest.raises(run.BuildHeld, match="int_order_history lost 9 of 18 rows"):
        run.build(shop.project)


def test_a_history_over_files_that_may_change_a_value_is_refused(shop) -> None:
    """5.04 and 4.95 are both 5.0 with one decimal, so a change of price was none."""
    fields = ["order_id VARCHAR*", "valid_from TIMESTAMP*", "amount DECIMAL(9,1)"]
    history(shop, {"from": "snapshots"}, [*fields, *[one.format("TIMESTAMP") for one in MADE]])
    with pytest.raises(ContractError, match=r"amount is DECIMAL\(9,1\), and .*amount, which it"):
        shop.generate()
