"""A private source hides the tables that it reaches (reach.py), along every way that a table is
made from another, and where the way cannot be told."""

import shutil

import pytest
import yaml
from conftest import Shop, columns, custom
from models import rule, table

from covenant import broken_rows
from covenant.quality import built, checks, hides_values, hiding, late, results

KEY = {"order_id": "VARCHAR!"}
BY_KEY = {"order_id": "order_id"}
SQL = "transform/models/intermediate/{}.sql"


@pytest.fixture
def two(shop: Shop) -> Shop:
    """The shop, and beside its orders a raw table of a private source."""
    source = yaml.safe_load((shop.root / "catalog/shop-orders.yaml").read_text())
    source |= {"id": "shop-secrets", "access": "private"}
    shop.write("catalog/shop-secrets.yaml", yaml.safe_dump(source))
    contract = yaml.safe_load((shop.root / "contracts/orders.odcs.yaml").read_text())
    contract["id"] = contract["schema"][0]["name"] = "secrets"
    contract["customProperties"][0]["value"] = "shop-secrets"
    shop.write("contracts/secrets.odcs.yaml", yaml.safe_dump(contract, sort_keys=False))
    shop.edit("covenant.yaml", lambda d: d.update(handwritten="allow"))
    return shop


def private(shop: Shop, *models: str) -> dict[str, bool]:
    hides = hiding(shop.tables)
    return {model: hides(model) for model in models}


def test_the_private_source_hides_its_own_tables_and_no_other(two) -> None:
    assert private(two, "stg_secrets", "stg_orders", "int_orders", "fct_daily_sales") == {
        "stg_secrets": True,
        "stg_orders": False,
        "int_orders": False,
        "fct_daily_sales": False,
    }
    assert hides_values(two.tables)  # for what cannot be said of one table
    assert not hides_values(two.tables, "int_orders")
    assert hides_values(two.tables, "int_orders", "stg_secrets")


def test_without_a_private_source_nothing_is_hidden(two) -> None:
    two.edit("catalog/shop-secrets.yaml", lambda d: d.update(access="public"))
    assert not hides_values(two.tables)
    assert not hides_values(two.tables, "a_name_that_nothing_knows")


@pytest.mark.parametrize(
    "why", ["a private build", "a table that is never copied", "a model never stored"]
)
def test_the_other_reasons_still_hide_every_table(two, why) -> None:
    if why == "a private build":
        two.edit("covenant.yaml", lambda d: d.setdefault("build", {}).update(private=True))
    elif why == "a table that is never copied":
        mart = "contracts/models/fct_daily_sales.odcs.yaml"
        two.edit(mart, lambda d: custom(d["schema"][0], "keepNoCopy", "names of people"))
    else:
        two.edit(
            "covenant.yaml",
            lambda d: d["layers"]["intermediate"].update(materialized="ephemeral"),
        )
    assert hides_values(two.tables, "stg_orders")


# Each way that a contract says a table is made from another --------------------------


def _other(from_: str) -> dict:
    """The words of a table over the public orders that reaches `from_` in one way."""
    match = {"model": from_, "on": BY_KEY}
    joined = ("VARCHAR", {"from": "other.status"})
    return {
        "its source": ({}, {"source": from_}),
        "one of several sources": ({}, {"source": [{"model": "stg_orders"}, {"model": from_}]}),
        "a join": ({"s": joined}, {"joins": {"other": match}}),
        "a column's matching": ({"s": ("BOOLEAN", {"matching": match})}, {}),
        "its matching": ({}, {"matching": [match | {"rows": "drop"}]}),
        "its pairs": ({}, {"pairs": {"other": match}}),
        "a default": ({"s": ("VARCHAR", {"default": {"from": f"{from_}.status"}})}, {}),
        "a from": ({"s": ("VARCHAR", {"from": f"{from_}.status"})}, {}),
        "a transform": ({}, {"transform": {"callable": "grade"}}),
        "what a transform reads beside": (
            {},
            {
                "transform": {
                    "callable": "grade",
                    "beside": {"b": {"model": from_, "columns": ["order_id"]}},
                }
            },
        ),
    }


@pytest.mark.parametrize("way", _other("x"))
@pytest.mark.parametrize("from_", ["stg_secrets", "stg_orders"])
def test_every_way_from_one_table_to_another_is_followed(two, way, from_) -> None:
    two.edit("covenant.yaml", lambda d: d.update(transforms={"grade": "shop.grades:grade"}))
    fields, customs = _other(from_)[way]
    if way == "a transform":
        customs = customs | {"source": from_}
    customs = {"source": "stg_orders"} | customs
    table(two, "int_made", KEY | fields, **customs)
    assert private(two, "int_made") == {"int_made": from_ == "stg_secrets"}


@pytest.mark.parametrize("from_", ["stg_secrets", "stg_orders"])
def test_a_history_and_what_is_made_from_it_are_followed(two, from_) -> None:
    fields = KEY | {"valid_from": "TIMESTAMP!"}
    table(two, "int_history", fields, source=from_, history={"from": "snapshots"})
    table(two, "int_made", KEY, source="int_history")
    hidden = from_ == "stg_secrets"
    assert private(two, "int_history", "int_made") == {"int_history": hidden, "int_made": hidden}


def test_what_covenant_writes_for_a_public_table_hides_none(two) -> None:
    """The SQL it writes names tables of its own beside a model, such as those of each load."""
    two.edit("covenant.yaml", lambda d: d.pop("products"))
    change = {"change": "VARCHAR*", "ending": "VARCHAR", "amount": "DECIMAL(18, 2)"}
    fields = KEY | {"valid_from": "TIMESTAMP!", "valid_to": "TIMESTAMP"} | change
    table(two, "int_history", fields, source="stg_orders", history={"from": "snapshots"})
    carried = {"fingerprint": "print"}
    table(
        two,
        "int_carried",
        KEY | {"print": "VARCHAR*"},
        source="int_orders",
        latest={"key": ["order_id"], "order": ["ordered_on"]},
        incremental=carried,
    )
    two.sync()
    assert private(two, "int_history", "int_carried", "fct_daily_sales") == {
        "int_history": False,
        "int_carried": False,
        "fct_daily_sales": False,
    }


def test_a_seed_is_no_private_source(two) -> None:
    two.write("seeds/words.csv", "order_id\na\n")
    table(two, "words", KEY, layer=None, seed="words.csv")
    table(two, "int_made", KEY, source="words")
    assert private(two, "words", "int_made") == {"words": False, "int_made": False}


def test_what_was_served_before_is_not_told_so_it_hides(two) -> None:
    mart = "contracts/models/fct_daily_sales.odcs.yaml"
    two.edit("covenant.yaml", lambda d: d.pop("products"))
    two.edit(mart, lambda d: columns(d)["ordered_on"].update(primaryKey=True))
    table(two, "int_before", {"ordered_on": "DATE!"}, source={"served": "fct_daily_sales"})
    assert private(two, "int_before", "fct_daily_sales") == {
        "int_before": True,
        "fct_daily_sales": False,
    }


def test_a_raw_table_that_names_no_source_of_the_catalog_hides(two) -> None:
    contract = "contracts/orders.odcs.yaml"
    two.edit(contract, lambda d: d["customProperties"][0].update(value="nobodys"))
    assert private(two, "int_orders") == {"int_orders": True}


# Hand-written SQL ------------------------------------------------------------------


def by_hand(shop: Shop, sql: str, name: str = "int_made") -> None:
    table(shop, name, KEY)
    shop.write(SQL.format(name), sql)


PUBLIC = "select order_id from {{ ref('stg_orders') }}"


@pytest.mark.parametrize(
    "sql",
    [
        PUBLIC,
        "select order_id from {{ source('raw', 'orders') }}",
        "{{ config(materialized='table', tags=['x']) }} " + PUBLIC,
        "{# ref('stg_secrets') #} " + PUBLIC + " -- from stg_secrets",
        "with a as (" + PUBLIC + ") select order_id from a, range(2) as r(n)",
    ],
    ids=["ref", "source", "config", "comments", "cte"],
)
def test_hand_written_sql_over_public_tables_shows(two, sql) -> None:
    by_hand(two, sql)
    assert private(two, "int_made") == {"int_made": False}


@pytest.mark.parametrize(
    "sql",
    [
        "select order_id from {{ ref('stg_secrets') }}",
        "select order_id from {{ source('raw', 'secrets') }}",
        PUBLIC + " union all select order_id from {{ ref('stg_secrets') }}",
        PUBLIC + " where order_id in (select order_id from {{ ref('stg_secrets') }})",
        PUBLIC + " where order_id in (select order_id from stg_secrets)",
        "select order_id from staging.stg_secrets",
        "select order_id from 'private.csv'",
        "select content as order_id from read_text('private.csv')",
        "select * from read_csv('private.csv')",
        "select * from query_table('stg_secrets')",
        "select order_id from {{ ref('nothing_here') }}",
        "select order_id from {{ ref('other_project', 'stg_orders') }}",
        "select order_id from {{ source('other', 'orders') }}",
        "select order_id from {{ read_private() }}",
        "{% if true %} " + PUBLIC + " {% endif %}",
        "{{ config(post_hook='x') }} " + PUBLIC,
        "not a query",
        "select main.value_of(order_id) as order_id from {{ ref('stg_orders') }}",
        "select 1 as order_id; select * from read_csv('private.csv')",
        "with recursive stg_secrets as (select * from stg_secrets union all " + PUBLIC + ") "
        "select order_id from stg_secrets",
    ],
)
def test_hand_written_sql_that_reaches_or_may_reach_it_hides(two, sql) -> None:
    by_hand(two, sql)
    assert private(two, "int_made") == {"int_made": True}


@pytest.mark.parametrize("from_", ["stg_secrets", "stg_orders"])
def test_a_model_without_a_contract_is_followed_by_its_file(two, from_) -> None:
    two.write(SQL.format("int_between"), f"select * from {{{{ ref('{from_}') }}}}")
    by_hand(two, "select order_id from {{ ref('int_between') }}")
    assert private(two, "int_made") == {"int_made": from_ == "stg_secrets"}


def test_a_list_of_dbts_own_is_public_and_a_model_in_python_by_hand_is_not_told(two) -> None:
    two.write("transform/seeds/days.csv", "order_id\na\n")
    by_hand(two, "select order_id from {{ ref('days') }}")
    two.write("transform/models/intermediate/int_py.py", "def model(dbt, session): ...\n")
    table(two, "int_py", KEY)
    assert private(two, "int_made", "int_py") == {"int_made": False, "int_py": True}


@pytest.mark.parametrize(
    "what",
    ["a hook of the run", "a hook of a model", "a query in a macro", "a plugin", "a package"],
)
def test_what_can_write_into_another_table_hides_every_table(two, what) -> None:
    assert private(two, "int_orders") == {"int_orders": False}
    if what == "a hook of the run":
        hook = "insert into a select * from b"
        two.edit("transform/dbt_project.yml", lambda d: d["on-run-start"].append(hook))
    elif what == "a hook of a model":
        two.edit("transform/dbt_project.yml", lambda d: d["models"].update({"+post-hook": "x"}))
    elif what == "a query in a macro":
        two.write(
            "transform/macros/fill.sql", "{% macro fill() %}{{ run_query('x') }}{% endmacro %}"
        )
    elif what == "a plugin":
        two.edit(
            "transform/profiles.yml",
            lambda d: d["shop"]["outputs"]["local"]["plugins"].append({"module": "mine"}),
        )
    else:
        shutil.copy(two.root / "uv.lock", two.root / "transform/packages.yml")
    assert private(two, "int_orders") == {"int_orders": True}


# What a record and a screen say ------------------------------------------------------


def measured(shop: Shop, name: str) -> dict[str, tuple[object, bool]]:
    """The value and whether it is hidden, of each rule of a table that measures 7."""
    tables = shop.tables
    found = {c.test_name: 7 for t in built(tables) for c in checks(t, tables) if c.measures}
    quality = results(tables, {}, found)
    return {
        r.rule: (r.value, r.value_hidden) for r in quality if r.contract == name and r.rule in NAMES
    }


NAMES = ("own", "of_both")


@pytest.mark.parametrize("other", ["stg_secrets", "stg_orders"])
def test_a_rule_over_two_tables_hides_if_either_side_does(two, other) -> None:
    both = f"select count(*) from {{object}} join {other.removeprefix('stg_')} using (order_id)"
    asked = [rule("own", "select count(*) from {object}"), rule("of_both", both)]
    two.edit(
        "contracts/models/int_orders.odcs.yaml", lambda d: d["schema"][0].update(quality=asked)
    )
    secret = other == "stg_secrets"
    assert measured(two, "int_orders") == {
        "own": (7, False),
        "of_both": (None, True) if secret else (7, False),
    }


@pytest.mark.parametrize("seeded", [True, False])
def test_a_reference_is_public_where_it_is_a_list_of_the_project(two, seeded) -> None:
    reference = {"model": "days", "schema": "main", "columns": {"day": "DATE"}}
    two.edit("covenant.yaml", lambda d: d.update(references={"days": reference}))
    if seeded:
        two.write("transform/seeds/days.csv", "day\n2026-01-01\n")
    asked = [rule("of_both", "select count(*) from {object}, {days}")]
    two.edit(
        "contracts/models/int_orders.odcs.yaml", lambda d: d["schema"][0].update(quality=asked)
    )
    assert measured(two, "int_orders") == {"of_both": (7, False) if seeded else (None, True)}


def test_the_rows_of_a_public_table_are_listed_and_of_a_hidden_one_not(two, tmp_path) -> None:
    import duckdb

    asked = [rule("none", "select order_id from {object}") | {
        "customProperties": [{"property": "listsBroken", "value": True}]
    }]  # fmt: skip
    for name in ("int_orders", "int_made"):
        if name == "int_made":
            table(two, name, KEY, source="stg_secrets")
        two.edit(
            f"contracts/models/{name}.odcs.yaml", lambda d: d["schema"][0].update(quality=asked)
        )
    warehouse = tmp_path / "w.duckdb"
    with duckdb.connect(str(warehouse)) as con:
        con.execute("create schema intermediate")
        for name in ("int_orders", "int_made"):
            con.execute(f"create table intermediate.{name} as select 'A1' as order_id")
    tables = two.tables
    broken = [
        (tables[name], c)
        for name in ("int_orders", "int_made")
        for c in checks(tables[name], tables)
        if c.name == "none"
    ]
    written = broken_rows.write(tmp_path, tables, broken, warehouse)
    assert written and "int_orders.none" in (held := written.read_text())
    assert "int_made" not in held


@pytest.mark.parametrize("once", [True, False])
def test_how_old_a_table_is_is_told_of_a_public_one_alone(two, tmp_path, once) -> None:
    import duckdb

    sla = {"property": "latency", "element": "int_orders.ordered_on", "value": 1, "unit": "d"}
    two.edit("contracts/models/int_orders.odcs.yaml", lambda d: d.update(slaProperties=[sla]))
    warehouse = tmp_path / "w.duckdb"
    with duckdb.connect(str(warehouse)) as con:
        con.execute("create schema intermediate")
        con.execute(
            "create table intermediate.int_orders as select date '2000-01-01' as ordered_on"
        )
    held = ["int_orders"] if once else []
    ((_, said),) = late(warehouse, two.tables, held)
    assert said.endswith("It is older.") is once
    two.edit(
        "contracts/models/int_orders.odcs.yaml",
        lambda d: d["customProperties"][1].update(value="stg_secrets"),
    )
    ((_, said),) = late(warehouse, two.tables)
    assert said.endswith("It is older.")
