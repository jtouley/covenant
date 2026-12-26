"""What a contract may say of an incremental table, and what its model may read. No build."""

import pytest
import yaml
from conftest import Shop, custom
from incremental_shop import (
    FROM_INPUTS,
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


def test_each_table_beside_one_has_the_test_of_its_key(furnished) -> None:
    text = next(t for name, t in furnished.generate().items() if name.endswith("/int_scored.yml"))
    models = yaml.safe_load(text)["models"]
    tests = {m["name"]: m["data_tests"][0]["unique_key"]["arguments"]["columns"] for m in models}
    assert tests == {
        "int_scored": ["order_id"],
        "int_scored__pending": ["order_id"],
        "int_scored__changes": ["_change_type", "order_id"],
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


OVER = (
    "select order_id, ordered_on, {} as score, answer, input_hash "
    "from {{{{ ref('int_scored__pending') }}}}"
)


@pytest.mark.parametrize(
    ("text", "said"),
    [
        (OVER.format("sum(amount) over (partition by status)"), r"the window sum\(\)"),
        (OVER.format("row_number() over (order by order_id)"), r"the window row_number\(\)"),
        (OVER.format("max(amount)") + " group by all", None),
        (OVER.format("max(amount)") + " group by ordered_on", r"the aggregate max\(\)"),
        (OVER.format("(select avg(amount) from {{ ref('int_scored__pending') }})"), r"avg\(\)"),
        (OVER.format("amount") + " limit 10", "a `limit`"),
        (OVER.format("amount") + " tablesample 10%", "a sample"),
        (OVER.format("sum(amount) over (partition by order_id)"), None),
        (OVER.format("(select sum(n) from unnest([1, 2]) as each(n))"), None),
    ],
)
def test_a_model_in_sql_puts_no_rows_of_several_keys_together(furnished, text, said) -> None:
    """It is handed only the rows that have to be worked out."""
    furnished.write(f"{INT}/int_scored.sql", text)
    if said is None:
        furnished.sync()
    else:
        refused(furnished, rf"int_scored\.sql has .*{said} over rows of several keys")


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


@pytest.mark.parametrize(
    ("word", "value"),
    [
        ("from", "int_seen.answer"),
        ("default", ["none", {"from": "int_seen.answer"}]),
        ("matching", {"model": "int_seen", "on": {"order_id": "order_id"}}),
    ],
)
def test_a_latest_row_that_takes_from_elsewhere_can_change_by_itself(
    furnished, word, value
) -> None:
    path = furnished.root / "contracts/models/int_orders.odcs.yaml"
    document = yaml.safe_load(path.read_text())
    status = document["schema"][0]["properties"][2]
    custom(status, word, value)
    path.write_text(yaml.safe_dump(document))
    refused(furnished, "status reads another model")


@pytest.mark.parametrize(
    "expression",
    [
        "sum(amount) over (partition by status)",
        "coalesce(lag(amount) over (order by order_id, updated_at), 0)",
        "row_number() over (partition by order_id order by updated_at)",
        "(select max(amount))",
    ],
)
def test_an_expression_of_a_latest_row_looks_at_that_row_alone(furnished, expression) -> None:
    """A build that keeps rows reads the source's rows of a few keys, and a window those alone."""
    path = "contracts/models/int_orders.odcs.yaml"
    column = {"name": "placed", "physicalType": "DECIMAL(18, 2)", "logicalType": "number"}
    column |= {"description": "d"}
    custom(column, "expression", expression)
    furnished.edit(path, lambda d: d["schema"][0]["properties"].append(column))
    refused(furnished, "int_orders: incremental: placed has the .* looks at several rows")


def test_a_name_that_covenant_gives_is_nobody_elses(furnished) -> None:
    furnished.write(f"{INT}/int_scored__changes.sql", "select 1 as one")
    refused(furnished, "int_scored__changes: covenant gives that name")
