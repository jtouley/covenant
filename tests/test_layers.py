"""The medallion: only the raw layer reads the lake, and nothing reads a later layer."""

import pytest

from covenant.contracts import ContractError

INT = "contracts/models/int_orders.odcs.yaml"


def allow(d):
    d.update(handwritten="allow")


@pytest.mark.parametrize(
    ("file", "sql", "said"),
    [
        ("intermediate/int_x", "select * from {{ ref('fct_daily_sales') }}", "the later layer"),
        ("intermediate/int_x", "select * from {{ source('raw', 'orders') }}", "reads the lake"),
        ("marts/fct_x", "select * from {{ ref('int_orders') }}", "is in marts and has no contract"),
        ("elsewhere/x", "select 1", "is in no layer's folder"),
    ],
)  # fmt: skip
def test_hand_written_sql_cannot_go_round_the_layers(shop, file, sql, said) -> None:
    shop.edit("covenant.yaml", allow).write(f"transform/models/{file}.sql", sql)
    with pytest.raises(ContractError, match=said):
        shop.generate()


def test_what_the_layers_allow_passes_and_comments_do_not_count(shop) -> None:
    sql = "-- not {{ ref('fct_daily_sales') }}\nselect * from {{ ref('stg_orders') }}"
    shop.edit("covenant.yaml", allow).write("transform/models/intermediate/int_x.sql", sql)
    shop.generate()


def test_a_generated_model_is_held_to_the_same_rule(shop) -> None:
    shop.edit(INT, lambda d: d["customProperties"][1].update(value="fct_daily_sales"))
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
