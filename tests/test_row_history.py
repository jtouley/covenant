"""Every version of a row, worked out from loads that each hold the whole table."""

import random
import re

import duckdb
import pytest
import yaml
from builds import land, served
from conftest import columns, custom

from covenant.build import run
from covenant.contracts import ContractError
from covenant.generate import Resolver, model_sql
from covenant.lake import store
from covenant.quality import TABLE, checks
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

    shop.edit("covenant.yaml", typed).edit(ORDERS, plain)
    shop.write("transform/macros/lake.sql", "{% macro lake(name) %}{{ name }}{% endmacro %}")
    return shop


def of(shop, given: dict, rows: list[tuple], fields: list[str] | None = None) -> list[tuple]:
    history(shop, given, [f.format("DATE") for f in fields or WEEKLY], "orders")
    tables = shop.tables
    sql = model_sql(tables["int_order_history"], Resolver(tables))
    con = duckdb.connect()
    con.execute(
        "create table orders (order_id varchar, ordered_on date, status varchar, amount int)"
    )
    con.executemany("insert into orders values (?, ?, ?, ?)", rows)
    return sorted(con.execute(re.sub(r"\{\{ ref\('\w+'\) \}\}", "orders", sql)).fetchall(), key=str)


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


def test_a_row_the_filter_leaves_out_has_ended(weekly) -> None:
    rows = [("x", "2026-01-01", "a", 1), ("x", "2026-01-08", "b", 1)]
    # The filter leaves out all of the second load, which is a load all the same.
    given = [f.format("DATE") for f in WEEKLY]
    history(weekly, SEEN, given, "orders")
    weekly.edit(HISTORY, lambda d: custom(d, "filter", "status = 'a'"))
    tables = weekly.tables
    sql = model_sql(tables["int_order_history"], Resolver(tables))
    con = duckdb.connect()
    con.execute("create table orders (order_id varchar, ordered_on date, status varchar)")
    con.executemany("insert into orders values (?, ?, ?)", [r[:3] for r in rows])
    (row,) = con.execute(re.sub(r"\{\{ ref\('\w+'\) \}\}", "orders", sql)).fetchall()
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
    with pytest.raises(duckdb.Error, match="orders holds a key twice in one load"):
        of(weekly, SEEN, rows)


@pytest.mark.parametrize(
    ("limit", "found"),
    [(None, 1), ({"limit": "80%", "reason": "r"}, 0), ({"limit": 1, "reason": "r"}, 1),
     ({"limit": "not judged", "reason": "r"}, 0)],
)  # fmt: skip
def test_a_load_that_ends_most_rows_is_refused(weekly, limit, found) -> None:
    rows = [(str(n), "2026-01-01", "a", 1) for n in range(4)] + [("0", "2026-01-08", "a", 1)]
    given = SEEN | ({"mayEnd": limit} if limit else {})
    made = of(weekly, given, rows)
    tables = weekly.tables
    names = {c.name: c for c in checks(tables["int_order_history"], tables)}
    con = duckdb.connect()
    con.execute(
        "create table h (order_id varchar, valid_from date, status varchar, valid_to date, "
        "change varchar, ending varchar, changed varchar[])"
    )
    con.executemany("insert into h values (?, ?, ?, ?, ?, ?, ?)", made)
    query = names["rows_ended_at_once"].query.replace(TABLE, "h")
    assert con.execute(query).fetchall() == [(found,)]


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
    ],
)  # fmt: skip
def test_a_history_that_can_not_be_told_is_refused(weekly, given, fields, said) -> None:
    history(weekly, given, [f.format("DATE") for f in fields], "orders")
    with pytest.raises(ContractError, match=said):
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
