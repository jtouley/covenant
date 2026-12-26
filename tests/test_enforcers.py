"""Rules of a contract that dbt or pytest runs: what they name must be there."""

import pytest
from conftest import columns

from covenant import enforcers

RAW = "contracts/orders.odcs.yaml"
YAML = """
models:
- name: stg_orders
  data_tests:
  - {test_name: at_least_one, name: has_some}
  - row_count_holds
  - odcs_check: {name: known, arguments: {measure_sql: select 1}, config: {meta: {column: status}}}
  columns:
  - name: status
    data_tests: [not_null, {accepted_values: {name: known_status, arguments: {values: [a]}}}]
"""


@pytest.fixture
def held(shop):
    """What a rule with this engine and implementation is told."""
    shop.write("transform/tests/adds_up.sql", "select 1 where false")
    shop.write("transform/models/checks.yml", YAML)
    shop.write("tests/test_shop.py", "class TestShop:\n    def test_it(self): ...\n")

    def ask(engine, given):
        rule = {"name": "asked", "type": "custom", "engine": engine, "implementation": given}
        shop.edit(RAW, lambda d: columns(d)["status"].update(quality=[rule]))
        return enforcers.problems(shop.project)

    return ask


def _yaml(test, columns=None, model="stg_orders"):
    named = {"file": "models/checks.yml", "model": model, "test": test}
    return named | ({"columns": columns} if columns else {})


@pytest.mark.parametrize(
    ("engine", "given"),
    [
        ("dbt", "tests/adds_up.sql"),
        ("dbt", _yaml("not_null", ["status"])),
        ("dbt", _yaml("known_status", ["status"])),
        ("dbt", _yaml("row_count_holds")),
        ("dbt", _yaml("at_least_one")),
        ("dbt", _yaml("has_some")),
        ("dbt", _yaml("odcs_check", ["status"])),
        ("pytest", "tests/test_shop.py"),
        ("pytest", "tests/test_shop.py::TestShop::test_it[a-1]"),
        ("soda", "nothing covenant knows"),
    ],
)
def test_a_rule_whose_test_is_there_passes(held, engine, given) -> None:
    assert held(engine, given) == []


@pytest.mark.parametrize(
    ("engine", "given", "said"),
    [
        ("dbt", "tests/gone.sql", "names tests/gone.sql, and transform has no such file"),
        ("dbt", "", "names no file"),
        ("dbt", _yaml("not_null", ["amount"]), "names a test not_null on stg_orders.amount, and"),
        ("dbt", _yaml("odcs_check", ["amount"]), "names a test odcs_check on stg_orders.amount"),
        ("dbt", _yaml("unique"), "names a test unique on stg_orders, and"),
        ("dbt", _yaml("unique", model="stg_gone"), "names the model stg_gone, which"),
        ("pytest", "tests/test_gone.py::test_it", "and the repository has no such file"),
        ("pytest", "tests/test_shop.py::test_i", "names test_i, which tests/test_shop.py does not"),
    ],
)
def test_a_rule_whose_test_is_gone_is_named(held, engine, given, said) -> None:
    (found,) = held(engine, given)
    assert found.startswith(f"{RAW}, orders: the rule asked ")
    assert said in found
