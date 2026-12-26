"""What a contract may say of an incremental table, and what its model may read. No build."""

import pytest
import yaml
from conftest import Shop, custom
from incremental_shop import (
    FROM_INPUTS,
    HISTORY,
    IN_PYTHON,
    IN_SQL,
    KEY,
    MARK,
    contract,
    furnish,
)

from covenant.contracts import ContractError

INT = "transform/models/intermediate"
CONTRACT = "contracts/models/int_scored.odcs.yaml"
OF_ORDERS = {"from": "int_orders", "fingerprint": "input_hash"}


@pytest.fixture
def furnished(shop) -> Shop:
    return furnish(shop)


def refused(shop: Shop, said: str) -> None:
    with pytest.raises(ContractError, match=said):
        shop.sync()


def test_a_project_without_one_has_no_file_more(shop) -> None:
    before = shop.generate()
    assert not [name for name in before if "incremental" in name or "__" in name]
    assert "transform/macros/covenant/incremental.sql" in {
        p.relative_to(shop.root).as_posix() for p in furnish(shop).root.rglob("*.sql")
    }


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("select * from {{ ref('int_inputs') }}", r"reads int_inputs itself: read ref\('int_scor"),
        (IN_SQL + "join {{ ref('stg_answers') }} using (order_id)", "reads stg_answers beside its"),
        ("select 1 as order_id", r"does not read ref\('int_scored__pending'\)"),
        (IN_SQL + "where ordered_on < current_date", "calls current_date"),
        (IN_SQL + "where random() < 1", "calls random"),
        (IN_SQL + "join read_csv('a.csv') using (order_id)", "calls read_csv"),
        (IN_SQL + "{% if is_incremental() %}where 1 = 1{% endif %}", "uses is_incremental"),
        (IN_SQL + "-- {{ x }}\nunion all from {{ this }}", "uses this"),
        ("{{ config(materialized='table') }}" + IN_SQL, "sets materialized, which covenant sets"),
        (IN_SQL + "where '{{ env_var('COVENANT_BUILD_ID') }}' <> ''", "asks for COVENANT_BUILD_ID"),
    ],
)
def test_a_model_in_sql_reads_its_input_and_nothing_else(furnished, text, said) -> None:
    furnished.write(f"{INT}/int_scored.sql", text)
    refused(furnished, rf"int_scored\.sql .*{said}")


def test_words_in_a_text_or_a_comment_are_no_calls(furnished) -> None:
    text = IN_SQL + "where answer <> 'now() is current_date' -- not {{ ref('stg_orders') }}, now()"
    furnished.write(f"{INT}/int_scored.sql", text).sync()


@pytest.mark.parametrize(
    ("old", "new", "said"),
    [
        ("int_graded__pending", "int_inputs", "reads int_inputs itself"),
        ("    made =", "    dbt.ref('stg_orders')\n    made =", "reads stg_orders beside its"),
        ("    made =", "    dbt.this\n    made =", "uses dbt.this"),
        ("    made =", "    dbt.config(materialized='table')\n    made =", "sets materialized"),
        ("    made =", "    session.sql('select now()')\n    made =", "calls now"),
        ("import pyarrow as pa", "import pyarrow as pa\nimport own_rules", "imports own_rules"),
    ],
)
def test_a_model_in_python_reads_its_input_and_nothing_else(furnished, old, new, said) -> None:
    furnished.write(f"{INT}/int_graded.py", IN_PYTHON.replace(old, new))
    refused(furnished, rf"int_graded\.py .*{said}")


def test_a_package_that_the_build_hashes_may_be_imported(furnished) -> None:
    text = IN_PYTHON.replace("import pyarrow as pa", "import pyarrow as pa\nimport own_rules")
    furnished.write(f"{INT}/int_graded.py", text)
    furnished.edit("covenant.yaml", lambda c: c["build"].update(packages=["own_rules"])).sync()


def test_what_one_build_had_to_work_out_is_for_the_table_alone(furnished) -> None:
    furnished.write(f"{INT}/int_more.sql", "select * from {{ ref('int_scored__pending') }}")
    refused(furnished, r"int_more\.sql reads int_scored__pending.* Read int_scored")


@pytest.mark.parametrize(
    ("fields", "given", "said"),
    [
        ([KEY, MARK], True, r"incremental is \{from: <the model"),
        ([KEY, MARK], {"from": "int_inputs"}, r"incremental is \{from: <the model"),
        ([KEY, MARK], FROM_INPUTS | {"key": ["who"]}, "has no column who"),
        ([KEY, MARK], FROM_INPUTS | {"from": "int_none"}, "no model is named int_none"),
        ([KEY, MARK], FROM_INPUTS | {"from": "int_scored"}, "models read each other"),
        ([KEY, "input_hash VARCHAR"], FROM_INPUTS, "fingerprint of an incremental table is a VAR"),
        ([KEY, "input_hash DATE!"], FROM_INPUTS, "fingerprint of an incremental table is a VAR"),
        (["order_id VARCHAR!", MARK], FROM_INPUTS, "has a primary key"),
        (["order_id DATE*", MARK], OF_ORDERS,
         "order_id is DATE here and VARCHAR in int_orders"),
        ([KEY, MARK], OF_ORDERS, "column input_hash of it"),
    ],
)  # fmt: skip
def test_a_contract_that_can_not_be_kept_to_is_refused(furnished, fields, given, said) -> None:
    furnished.write(CONTRACT, contract("int_scored", fields, ("incremental", given)))
    refused(furnished, said)


def test_a_generated_table_says_how_its_rows_are_known(furnished) -> None:
    furnished.edit(
        "contracts/models/fct_daily_sales.odcs.yaml", lambda d: custom(d, "incremental", True)
    )
    refused(furnished, "incremental is for a table with history or latest")


def test_a_latest_row_that_takes_from_elsewhere_can_change_by_itself(furnished) -> None:
    path = furnished.root / "contracts/models/int_orders.odcs.yaml"
    document = yaml.safe_load(path.read_text())
    status = document["schema"][0]["properties"][2]
    custom(status, "from", "int_seen.answer")
    path.write_text(yaml.safe_dump(document))
    refused(furnished, "status is taken from another model")


def test_a_history_holds_its_columns_in_the_types_of_its_source(furnished) -> None:
    fields = [f.replace("DECIMAL(18, 2)", "DECIMAL(18, 4)") for f in HISTORY]
    given = [("source", "stg_orders"), ("history", {"from": "snapshots"}), ("incremental", True)]
    name = "int_order_history"
    furnished.write(f"contracts/models/{name}.odcs.yaml", contract(name, fields, *given))
    refused(furnished, r"amount is DECIMAL\(18,4\) here and DECIMAL\(18,2\) in orders")
