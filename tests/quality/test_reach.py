"""A private source hides the tables that it reaches (reach.py), along every way that a table is
made from another, and where the way cannot be told."""

from types import SimpleNamespace

import pytest
import yaml
from conftest import Shop, columns, custom
from models import rule, table

from covenant import broken_rows
from covenant.build import carry
from covenant.build import manifest as build_manifest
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
        "select order_id from {{ ref('orders') }}",
        "select order_id from {{ ref('STG_ORDERS') }}",
        "select order_id from {{ source('raw', 'stg_orders') }}",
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


def test_a_list_of_dbts_own_is_public(two) -> None:
    two.write("transform/seeds/days.csv", "order_id\na\n")
    by_hand(two, "select order_id from {{ ref('days') }}")
    assert private(two, "int_made") == {"int_made": False}


@pytest.mark.parametrize("contracted", [True, False])
def test_a_model_in_python_by_hand_hides_every_table(two, contracted) -> None:
    two.write("transform/models/intermediate/int_py.py", "def model(dbt, session): ...\n")
    if contracted:
        table(two, "int_py", KEY)
    assert private(two, "int_orders") == {"int_orders": True}


def test_a_name_that_cannot_be_traced_for_certain_hides(two) -> None:
    two.write(SQL.format("orders"), "select order_id from {{ ref('stg_secrets') }}")
    by_hand(two, "select order_id from {{ ref('orders') }}")
    assert private(two, "int_made", "orders") == {"int_made": True, "orders": True}


PROFILE = "transform/profiles.yml"


def plugins_on_one_line(shop: Shop, plugins: str) -> None:
    said = yaml.safe_load((shop.root / PROFILE).read_text())
    said["shop"]["outputs"]["local"]["plugins"] = "HERE"
    shop.write(PROFILE, yaml.safe_dump(said).replace("HERE", plugins))


OURS = "{module: covenant.dbt_plugin}"


@pytest.mark.parametrize(
    ("plugins", "hidden"),
    [
        (f"[{OURS}]", False),
        (f"[{OURS}, {{module: mine}}]", True),
        ("[{'module': mine}]", True),
        ("\"{{ env_var('PLUGINS') }}\"", True),
        ("[", True),
    ],
)
def test_the_profile_is_read_as_yaml(two, plugins, hidden) -> None:
    plugins_on_one_line(two, plugins)
    assert private(two, "int_orders") == {"int_orders": hidden}


@pytest.mark.parametrize(
    ("file", "text"),
    [
        (SQL.format("int_x"), "{{ config(alias='orders') }} select 1 as n"),
        (SQL.format("int_x"), "{{ config({'schema': 'raw'}) }} select 1 as n"),
        ("transform/models/by.yml", "models:\n- name: int_x\n  config: {schema: raw}\n"),
        ("transform/models/by.yml", "models:\n- name: int_x\n  config: {alias: orders}\n"),
        ("transform/models/by.yml", "models:\n- name: int_x\n  versions: [{v: 1}]\n"),
        ("transform/macros/by.sql", "{% macro generate_alias_name(a, b) %}x{% endmacro %}"),
        ("transform/models/by.yml", "models: [\n"),
    ],
    ids=["alias", "schema", "schema in yaml", "alias in yaml", "versions", "naming", "unread"],
)
def test_what_gives_a_model_another_name_or_place_hides_every_table(two, file, text) -> None:
    two.write(file, text)
    assert private(two, "int_orders") == {"int_orders": True}


@pytest.mark.parametrize(
    ("file", "text"),
    [
        (SQL.format("int_x"), "{{ config(schema='marts') }} select 1 as n"),
        ("transform/models/by.yml", "models:\n- name: int_x\n  config: {schema: marts}\n"),
        ("transform/models/by.yml", "seeds:\n- name: days\n  config: {schema: calendar}\n"),
        (
            "transform/macros/generate_schema_name.sql",
            "{# Said in other words. #}\n"
            "{% macro generate_schema_name(custom_schema_name, node) -%}\n"
            "    {{ custom_schema_name if custom_schema_name is not none else target.schema }}\n"
            "{%- endmacro %}\n",
        ),
    ],
)
def test_a_schema_that_is_not_that_of_the_raw_tables_hides_nothing(two, file, text) -> None:
    two.write(file, text)
    assert private(two, "int_orders") == {"int_orders": False}


# What is carried from the build in use --------------------------------------------


@pytest.mark.parametrize("now", ["stg_secrets", "stg_orders"])
def test_rows_of_a_table_that_was_hidden_are_not_carried_into_a_public_one(
    two, monkeypatch, now
) -> None:
    """Neither the table's contract nor a file of its own changes, only what is above it."""
    change = {"change": "VARCHAR*", "ending": "VARCHAR", "valid_to": "DATE"}
    fields = KEY | {"valid_from": "DATE!"} | change
    two.edit("covenant.yaml", lambda d: d.pop("products"))
    table(two, "int_between", KEY | {"ordered_on": "DATE!"}, source="stg_secrets")
    history = {"from": "snapshots", "seen": "ordered_on"}
    table(two, "int_history", fields, source="int_between", history=history, incremental=True)
    two.sync()

    def planned() -> carry.Carried:
        tables = two.tables
        project = next(iter(tables.values())).project
        code = dict.fromkeys(("package_sha256", "adapters_sha256", "uv_lock_sha256"), "0")
        pinned = build_manifest.pin(project, {}, code=code)
        found = carry.plan(project, tables, project.lake(), pinned, {}, "build-1")
        return found["int_history"]

    before = SimpleNamespace(
        outputs={"incremental": ["intermediate.int_history", "intermediate.int_history__loads"]},
        decided_by={"int_history": planned().decided_by},
        inputs={},
    )
    monkeypatch.setattr(carry, "_source", lambda *_: (("build-0", before), ""))
    assert planned().source == "build-0"
    two.edit(
        "contracts/models/int_between.odcs.yaml",
        lambda d: d["customProperties"][1].update(value=now),
    )
    two.sync()
    assert planned().source == ("build-0" if now == "stg_secrets" else None)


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


@pytest.mark.parametrize(
    "source, told", [("stg_orders", (7, False)), ("stg_secrets", (None, True))]
)
def test_how_many_rows_have_a_value_and_a_reason_is_told_of_a_public_table_alone(two, source, told):
    why = ("VARCHAR", {"enum": ["S"], "reasonFor": "cases"})
    table(two, "int_reasons", KEY | {"cases": "BIGINT", "cases_why": why}, source=source)
    tables = two.tables
    asked = {c.test_name: 7 for t in built(tables) for c in checks(t, tables)}
    found = {(r.contract, r.rule): r for r in results(tables, {}, asked)}
    one = found["int_reasons", "either_cases_or_cases_why"]
    assert (one.value, one.value_hidden) == told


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


@pytest.mark.parametrize("hidden", ["latency_ordered_on", "own"])
def test_how_old_a_table_is_is_told_of_a_public_one_alone(two, tmp_path, hidden) -> None:
    """What the build hid of another rule does not count, what it hid of the age itself does."""
    import duckdb

    sla = {"property": "latency", "element": "int_orders.ordered_on", "value": 1, "unit": "d"}
    two.edit("contracts/models/int_orders.odcs.yaml", lambda d: d.update(slaProperties=[sla]))
    warehouse = tmp_path / "w.duckdb"
    with duckdb.connect(str(warehouse)) as con:
        con.execute("create schema intermediate")
        con.execute(
            "create table intermediate.int_orders as select date '2000-01-01' as ordered_on"
        )
    record = [SimpleNamespace(contract="int_orders", rule=hidden, value_hidden=True)]
    ((_, said),) = late(warehouse, two.tables, record)
    assert said.endswith("It is older.") is hidden.startswith("latency_")
    two.edit(
        "contracts/models/int_orders.odcs.yaml",
        lambda d: d["customProperties"][1].update(value="stg_secrets"),
    )
    ((_, said),) = late(warehouse, two.tables)
    assert said.endswith("It is older.")


@pytest.mark.parametrize("reads_a_file", [False, True])
def test_a_private_source_that_no_contract_names_hides_where_a_model_may_read_it(
    two, reads_a_file
) -> None:
    (two.root / "contracts/secrets.odcs.yaml").unlink()
    sql = "select * from read_csv('x.csv')" if reads_a_file else PUBLIC
    by_hand(two, sql)
    assert private(two, "int_made", "int_orders") == {
        "int_made": reads_a_file,
        "int_orders": False,
    }
    assert hides_values(two.tables) is reads_a_file
