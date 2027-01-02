"""The medallion: only the raw layer reads the lake, and nothing reads a later layer."""

import pytest
import yaml
from conftest import custom, keyed
from models import table

from covenant.cli import main
from covenant.contracts import ContractError

INT = "contracts/models/int_orders.odcs.yaml"
INT_X = "intermediate/int_x"


def allow(d):
    d.update(handwritten="allow")


@pytest.mark.parametrize(
    ("file", "sql", "said"),
    [
        (INT_X, "select * from {{ ref('fct_daily_sales') }}", "the later layer"),
        (INT_X, "select * from {{ source('raw', 'orders') }}", "reads the lake"),
        ("marts/fct_x", "select * from {{ ref('int_orders') }}", "is in marts and has no contract"),
        ("elsewhere/x", "select 1", "is in no layer's folder"),
        (INT_X, "select * from marts.fct_daily_sales", "reads marts.fct_daily_sales by its"),
        (INT_X, 'select 1 from a join "raw"."orders" b', "reads raw.orders by its"),
        (INT_X, "select '--', * from {{ ref('fct_daily_sales') }}", "the later layer"),
        (INT_X, "select 1 from {{ ref(which) }}", "the model's name inside ref"),
    ],
)  # fmt: skip
def test_hand_written_sql_cannot_go_round_the_layers(shop, file, sql, said) -> None:
    shop.edit("covenant.yaml", allow).write(f"transform/models/{file}.sql", sql)
    with pytest.raises(ContractError, match=said):
        shop.generate()


def test_what_the_layers_allow_passes_and_comments_do_not_count(shop) -> None:
    sql = """
    -- not {{ ref('fct_daily_sales') }}, nor marts.fct_daily_sales: it isn't read
    {# from raw.orders #}
    select extract(year from src.updated_at) as "from" from {{ ref('stg_orders', v=1) }} as src
    where src.status is distinct from src.order_id
    """
    shop.edit("covenant.yaml", allow).write("transform/models/intermediate/int_x.sql", sql)
    shop.generate()


def test_a_table_that_no_model_makes_can_not_be_read(shop) -> None:
    def contract_only(d):
        d["layers"]["intermediate"]["dir"] = None

    shop.edit("covenant.yaml", contract_only)
    with pytest.raises(ContractError, match="reads int_orders, and dbt builds no model int_orders"):
        shop.generate()
    # the project makes that table itself
    shop.edit("covenant.yaml", allow).write("transform/models/marts/int_orders.sql", "select 1")
    shop.generate()


RAW = "contracts/orders.odcs.yaml"
LIMIT = {"limit": "100%", "reason": "made up"}


@pytest.fixture
def unbuilt(shop):
    """The shop, whose raw table dbt builds nothing for: int_orders reads its files."""

    def config(d):
        d["raw"] = {"dir": None, "read": "typed", "macro": "lake"}
        d["layers"]["intermediate"]["reads_lake"] = True
        d.pop("catalog"), d.pop("products")

    def plain(d):
        d["customProperties"] = []
        for column in d["schema"][0]["properties"]:
            column.pop("customProperties", None)

    return shop.edit("covenant.yaml", config).edit(RAW, plain)


def test_a_model_reads_the_files_of_a_raw_table_that_has_no_model(unbuilt) -> None:
    made = unbuilt.generate()
    text = made["models/intermediate/int_orders.sql"]
    assert "{{ lake('orders') }}" in text and "ref(" not in text
    assert "the file holds a value that is no DATE" in text, "a type that changes a value stops"
    assert not [name for name in made if "stg_orders" in name]
    unbuilt.edit("covenant.yaml", lambda d: d["raw"].update(cast=False))
    text = unbuilt.generate()["models/intermediate/int_orders.sql"]
    assert "error(" not in text


@pytest.mark.parametrize(
    ("file", "change", "said"),
    [
        (
            "covenant.yaml",
            lambda d: d["layers"]["intermediate"].pop("reads_lake"),
            "int_orders reads the files of orders, and intermediate models do not read the lake",
        ),
        (RAW, lambda d: custom(d, "latestBy", "updated_at"), "say `latest` in int_orders"),
    ],
)
def test_what_reads_raw_files_otherwise_is_refused(unbuilt, file, change, said) -> None:
    with pytest.raises(ContractError, match=said):
        unbuilt.edit(file, change).generate()


def test_a_model_by_hand_is_not_passed_by(unbuilt) -> None:
    unbuilt.edit("covenant.yaml", allow)
    unbuilt.write("transform/models/intermediate/orders.sql", "select 1")
    unbuilt.edit("covenant.yaml", lambda d: d["raw"].update(prefix=""))
    unbuilt.edit(INT, lambda d: d["customProperties"][1].update(value="orders"))
    with pytest.raises(ContractError, match="there is a model orders by hand"):
        unbuilt.generate()


@pytest.mark.parametrize(
    "words",
    [
        {"history": {"from": "snapshots", "seen": "updated_at", "mayEnd": LIMIT}},
        {"matching": [{"model": "orders", "on": {"order_id": "order_id"}, "rows": "drop"}]},
    ],
)
def test_raw_files_are_read_whole_and_by_a_source_alone(unbuilt, words) -> None:
    fields = {"order_id": "VARCHAR!", "status": "VARCHAR*"}
    if "history" in words:
        fields |= {"valid_from": "TIMESTAMP!", "valid_to": "TIMESTAMP"}
        fields |= {"change": "VARCHAR*", "ending": "VARCHAR"}
    table(unbuilt, "int_more", fields, source="int_orders" if "matching" in words else "orders")
    unbuilt.edit(
        "contracts/models/int_more.odcs.yaml",
        lambda d: [custom(d, name, given) for name, given in words.items()],
    )
    with pytest.raises(ContractError) as refused:
        unbuilt.generate()
    print(refused.value)
    assert "read them in a model of their own first" in str(refused.value)


def test_raw_files_are_not_joined(unbuilt) -> None:
    unbuilt.edit(RAW, keyed("order_id"))
    table(unbuilt, "int_more", {"order_id": "VARCHAR!"}, source="int_orders")

    def more(d):
        custom(d, "joins", {"o": {"model": "orders", "on": {"order_id": "order_id"}}})
        channel = {"name": "at", "physicalType": "TIMESTAMP", "description": "d"}
        d["schema"][0]["properties"].append(channel)
        custom(channel, "from", "o.updated_at")

    unbuilt.edit("contracts/models/int_more.odcs.yaml", more)
    with pytest.raises(ContractError, match="orders is read from its files and stands in no table"):
        unbuilt.generate()


@pytest.mark.parametrize(
    ("layers", "served"),
    [
        ({"silver": {"dir": "silver"}, "gold": {"dir": "gold"}, "api": {"dir": None}}, ["gold"]),
        ({"gold": {"dir": None}}, []),  # dbt builds none, so nothing is served
    ],
)
def test_the_last_layer_that_is_built_is_served_unless_the_project_says(
    shop, layers, served
) -> None:
    def rename(d):
        del d["build"]
        d.update(layers=layers)

    shop.edit("covenant.yaml", rename)
    assert shop.project.config.build.served_layers == served
    shop.edit("covenant.yaml", lambda d: d.update(build={"served_layers": ["marts"]}))
    with pytest.raises(ValueError, match="marts"):
        _ = shop.project


def test_a_generated_model_is_held_to_the_same_rule(shop) -> None:
    document = shop.full(INT)
    document["customProperties"][1].update(value="fct_daily_sales")
    shop.write(INT, yaml.safe_dump(document))
    with pytest.raises(ContractError) as refused:
        shop.generate()
    assert "int_orders (intermediate) reads fct_daily_sales" in str(refused.value)
    assert "models read each other" in str(refused.value)


def test_an_exception_needs_a_reason_and_something_to_excuse(shop) -> None:
    sql = "select * from {{ ref('fct_daily_sales') }}"
    shop.write("transform/models/intermediate/int_x.sql", sql)
    why = {"int_x": "until the bars move to an int_ model"}
    shop.edit("covenant.yaml", lambda d: d.update(handwritten="allow", layer_exceptions=why))
    shop.generate()
    (shop.root / "transform/models/intermediate/int_x.sql").unlink()
    with pytest.raises(ContractError, match="names int_x, which breaks no rule"):
        shop.generate()
    shop.edit("covenant.yaml", lambda d: d.update(layer_exceptions={"int_x": ""}))
    with pytest.raises(ValueError, match="layer_exceptions"):
        _ = shop.project


def test_a_dbt_test_that_reads_the_lake_itself_is_named(shop, capsys) -> None:
    def typed(d):
        d["raw"].update(read="typed", macro="lake")
        d.pop("catalog"), d.pop("products")

    def plain(d):
        for column in d["schema"][0]["properties"]:
            column.pop("customProperties", None)

    shop.edit("covenant.yaml", typed).edit("contracts/orders.odcs.yaml", plain)
    macro = "{% macro lake(name) %}read_parquet('{{ name }}'){% endmacro %}"
    shop.write("transform/macros/lake.sql", macro)
    shop.write("transform/tests/fine.sql", "-- not lake('orders')\nselect 1 where false").sync()
    shop.let_in()
    assert main(["--root", str(shop.root), "check"]) == 0
    assert "calls lake()" not in capsys.readouterr().err
    shop.write("transform/tests/past.sql", "select 1 from {{ lake('orders') }}")
    shop.let_in()
    assert main(["--root", str(shop.root), "check"]) == 0
    assert "WARN transform/tests/past.sql calls lake()" in capsys.readouterr().err
