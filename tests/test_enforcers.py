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
PYTHON = """
# def test_noted(): it was here once
class Usual:
    def test_usual(self): ...

class TestShop(Usual):
    def test_it(self): ...

class TestOther:
    def test_other(self):
        def test_within(): ...

if True:
    async def test_later(): ...
"""


@pytest.fixture
def held(shop):
    """What a rule with this engine and implementation is told."""
    shop.write("transform/tests/adds_up.sql", "select 1 where false")
    shop.write("transform/models/checks.yml", YAML)
    shop.write("tests/test_shop.py", PYTHON)
    shop.write("tests/test_torn.py", "def test_it(:\n")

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
        ("dbt", {"file": "tests/adds_up.sql"}),
        ("DBT", {"file": "models/checks.yml", "model": "stg_orders", "columns": ["status"]}),
        ("pytest", "tests/test_shop.py"),
        ("pytest", "tests/test_shop.py::TestShop::test_usual"),
        ("Pytest", "tests/test_shop.py::test_later"),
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
        ("PyTest", "tests/test_gone.py", "and the repository has no such file"),
        ("DBT", "tests/gone.sql", "and transform has no such file"),
        ("pytest", "tests/test_shop.py::test_noted", "names test_noted, which"),
        ("pytest", "tests/test_shop.py::test_it", "names test_it, which"),
        ("pytest", "tests/test_shop.py::test_within", "names test_within, which"),
        (
            "pytest",
            "tests/test_shop.py::TestShop::test_other",
            "names test_other, which TestShop in tests/test_shop.py does not define",
        ),
        ("pytest", "tests/test_torn.py::test_it", "names tests/test_torn.py, which is no Python"),
        ("dbt", "tests/adds_up.sql::it", "names it in adds_up.sql, and only pytest's tests are"),
        (
            "dbt",
            _yaml(None, ["status", "amount"]),
            "names the column stg_orders.amount, which models/checks.yml does not describe",
        ),
    ],
)
def test_a_rule_whose_test_is_gone_is_named(held, engine, given, said) -> None:
    (found,) = held(engine, given)
    assert found.startswith(f"{RAW}, orders: the rule asked ")
    assert said in found


@pytest.mark.parametrize(
    ("engine", "given", "said"),
    [
        ("dbt", {"file": "models/checks.yml", "test": "unique"}, "gives test and no model"),
        ("dbt", {"file": "tests/adds_up.sql", "test": "adds_up"}, "gives test with adds_up.sql"),
        ("dbt", {"file": "tests/adds_up.sql", "model": "stg_orders"}, "gives model with adds_up"),
        ("dbt", {"file": "tests/adds_up.sql", "tests": "a"}, "gives tests: an implementation has"),
        ("pytest", {"file": "tests/test_shop.py", "test": "test_it"}, "only dbt has; name file::"),
    ],
)
def test_a_rule_that_says_half_of_which_test_it_means_is_refused(held, engine, given, said) -> None:
    (found,) = held(engine, given)
    assert said in found
