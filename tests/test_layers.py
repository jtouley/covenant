"""The medallion: only the raw layer reads the lake, and nothing reads a later layer."""

import pytest
import yaml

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
    assert main(["--root", str(shop.root), "check"]) == 0
    assert "calls lake()" not in capsys.readouterr().err
    shop.write("transform/tests/past.sql", "select 1 from {{ lake('orders') }}")
    assert main(["--root", str(shop.root), "check"]) == 0
    assert "WARN transform/tests/past.sql calls lake()" in capsys.readouterr().err
