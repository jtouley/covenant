"""Tables that share a name or are copies of a model, and which of a contract's promises only warn
or allow an empty key part."""

import copy

import pytest
import yaml
from conftest import columns, custom

from covenant.cli import main
from covenant.contracts import ContractError, every_table

INT, MART = "contracts/models/int_orders.odcs.yaml", "contracts/models/fct_daily_sales.odcs.yaml"
RAW, EXPORT = "contracts/orders.odcs.yaml", "contracts/export.odcs.yaml"
SOFT = {"severity": "warning", "reason": "a benchmark"}


@pytest.fixture
def export(shop):
    """A copy of the mart, written by other code, with the build it came from."""
    d = copy.deepcopy(shop.full(MART))
    d.update(id="exported", customProperties=[])
    custom(d["schema"][0], "exportOf", "fct_daily_sales")
    d["schema"][0].pop("quality")
    for column in columns(d).values():
        column.pop("customProperties", None)
    build = {"name": "build_id", "physicalType": "VARCHAR", "logicalType": "string"}
    build |= {"required": True, "description": "The build it was copied from."}
    custom(build, "notInModel", "the copy says which build it is of")
    d["schema"][0]["properties"].append(build)
    shop.write(EXPORT, yaml.safe_dump(d, sort_keys=False))
    return shop


def test_an_export_is_held_to_its_model_and_generates_nothing(export) -> None:
    assert [t.id for t in every_table(export.project)].count("fct_daily_sales") == 2
    assert export.tables["fct_daily_sales"].contract_id == "fct_daily_sales"
    assert export.sync() == []


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda d: columns(d)["sales"].update(physicalType="DOUBLE"), r"sales is DECIMAL\(38,2\)"),
        (lambda d: d["schema"][0]["properties"].pop(1), "has orders, which is not listed"),
        (lambda d: columns(d)["build_id"].pop("customProperties"), "has no build_id"),
        (lambda d: custom(columns(d)["sales"], "notInModel", "x"), "sales says notInModel, and"),
        (lambda d: columns(d)["sales"].update(unique=True), "sales promises unique, and"),
        (lambda d: custom(d["schema"][0], "layer", "marts"), "layer: nothing here builds"),
        (
            lambda d: d["schema"][0]["customProperties"][0].update(value="fct_gone"),
            "exportOf: no contract describes fct_gone",
        ),
    ],
)
def test_an_export_that_is_no_copy_is_refused(export, change, said) -> None:
    export.edit(EXPORT, change)
    with pytest.raises(ContractError, match=said):
        _ = export.tables


@pytest.mark.parametrize(
    ("rule", "refused"),
    [
        ({"type": "custom", "engine": "covenant", "implementation": {"band": {}}}, True),
        ({"type": "custom", "engine": "soda", "implementation": "x"}, False),
        ({"type": "text"}, False),
    ],
    ids=["covenant's own", "another engine's", "text"],
)
def test_a_rule_of_an_export_is_counted_or_refused(export, capsys, rule, refused) -> None:
    rule = {"name": "probe", "description": "d", **rule}
    export.edit(EXPORT, lambda d: d["schema"][0].update(quality=[rule]))
    assert main(["--root", str(export.root), "generate"]) == (1 if refused else 0)
    said = capsys.readouterr()
    if refused:
        assert "probe: nothing here builds or measures an export" in said.err
    else:
        assert "1 rules of type custom or text are not run by covenant" in said.out


def test_how_a_copy_writes_its_times_is_no_promise(shop) -> None:
    d = yaml.safe_load((shop.root / RAW).read_text())
    d.update(id="exported", customProperties=[{"property": "exportOf", "value": "orders"}])
    columns(d)["ordered_on"].pop("customProperties")
    columns(d)["updated_at"].update(logicalTypeOptions={"timezone": False})
    shop.write(EXPORT, yaml.safe_dump(d))
    assert shop.tables["orders"].contract_id == "orders"


def test_one_name_in_two_contracts_needs_an_answer(export) -> None:
    export.edit(EXPORT, lambda d: d["schema"][0].pop("customProperties"))
    export.edit(EXPORT, lambda d: custom(d, "layer", "marts"))
    export.edit(EXPORT, lambda d: columns(d)["build_id"].pop("customProperties"))
    with pytest.raises(ContractError, match=r"in two contracts, this and .* exportOf"):
        _ = export.tables
    export.edit("covenant.yaml", lambda d: d.update(exclude_tables=["fct_daily_sales"]))
    with pytest.raises(ContractError, match=r"Say which: .*exported\.fct_daily_sales"):
        _ = export.tables
    export.edit("covenant.yaml", lambda d: d.update(exclude_tables=["exported.fct_daily_sales"]))
    assert export.tables["fct_daily_sales"].contract_id == "fct_daily_sales"


def test_a_table_may_stand_for_a_model_of_another_name(shop) -> None:
    def other_name(d):
        d["schema"][0]["name"] = "orders_now"
        custom(d, "dbtModel", "int_orders")

    before = shop.generate()
    shop.edit(MART, lambda d: d["schema"][0].pop("quality"))  # it reads the table by its name
    shop.edit(INT, other_name)
    files = shop.generate()
    assert (
        files["models/intermediate/int_orders.sql"] == before["models/intermediate/int_orders.sql"]
    )
    shop.edit(INT, lambda d: d["customProperties"][-1].update(value="orders_now"))
    with pytest.raises(ContractError, match="a intermediate table starts int_"):
        _ = shop.tables


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda c: custom(c["status"], "keyMayBeEmpty", "x"), "on a column of the primary key"),
        (lambda c: custom(c["order_id"], "keyMayBeEmpty", "x"), "that is not required"),
        (
            lambda c: (c["order_id"].pop("required"), custom(c["order_id"], "keyMayBeEmpty", True)),
            "keyMayBeEmpty gives a written reason",
        ),
        (
            lambda c: custom(c["amount"], "promises", {"require": SOFT}),
            "promises names one or more",
        ),
        (lambda c: custom(c["amount"], "promises", {"unique": SOFT}), "nothing here promises"),
        (
            lambda c: (
                c["order_id"].update(unique=True),
                custom(c["order_id"], "promises", {"unique": SOFT}),
            ),
            "is the whole primary key, whose check holds it unique all the same. Soften primaryKey",
        ),
        (
            lambda c: custom(c["amount"], "promises", {"required": {"severity": "warning"}}),
            "reason: <why>",
        ),
        (
            lambda c: custom(c["amount"], "promises", {"required": {**SOFT, "severity": "error"}}),
            "severity: warning",
        ),
        (lambda c: custom(c["amount"], "notInModel", "x"), "belongs to a table with exportOf"),
    ],
)
def test_a_softer_promise_says_which_and_why(shop, change, said) -> None:
    shop.edit(INT, lambda d: change(columns(d)))
    with pytest.raises(ContractError, match=said):
        _ = shop.tables


def _tests(entry):
    return [t if isinstance(t, str) else next(iter(t)) for t in entry.get("data_tests") or []]


@pytest.mark.parametrize("tests_per", ["rule", "table"])
def test_a_promise_that_only_warns_is_a_warning_in_both_forms(shop, tests_per) -> None:
    def soften(d):
        custom(d["schema"][0], "promises", {"primaryKey": SOFT, "relationships": SOFT})
        d["schema"][0]["relationships"] = [
            {"from": ["int_orders.order_id"], "to": ["orders.order_id"]}
        ]
        custom(columns(d)["amount"], "promises", {"required": SOFT})

    shop.edit("covenant.yaml", lambda d: d.update(tests_per=tests_per)).edit(INT, soften)
    from covenant.quality import checks

    tables = shop.tables
    severity = {c.name: c.severity for c in checks(tables["int_orders"], tables)}
    assert severity["unique_key"] == severity["not_null_amount"] == "warning"
    assert severity["order_id_in_orders"] == "warning"
    assert severity.get("not_null_status", "error") == "error"
    model = yaml.safe_load(shop.generate()["models/intermediate/int_orders.yml"])["models"][0]
    assert "unique_key" not in _tests(model)
    amount = next(c for c in model["columns"] if c["name"] == "amount")
    assert "not_null" not in _tests(amount)


def test_the_key_test_with_empty_parts_is_written_only_where_it_is_used(shop) -> None:
    before = shop.generate()
    assert "macros/covenant/unique_key.sql" not in before
    by_hand = {"name": "int_x", "data_tests": [{"unique_key": {"arguments": {}}}]}
    arguments = by_hand["data_tests"][0]["unique_key"]["arguments"]
    arguments.update(columns=["a", "b"], may_be_empty=["b"])
    shop.edit("covenant.yaml", lambda d: d.update(handwritten="allow"))
    shop.write("transform/models/intermediate/int_x.sql", "select 1 as a, 2 as b")
    shop.write("transform/models/intermediate/x.yml", yaml.safe_dump({"models": [by_hand]}))
    after = shop.generate()
    assert "may_be_empty" in after.pop("macros/covenant/unique_key.sql")
    generic = "macros/covenant/generic_tests.sql"
    assert "test unique_key(" not in after[generic]
    assert "test value_between(" in after[generic]
    before.pop(generic), after.pop(generic)
    assert before == after


def test_a_key_that_may_lack_a_part_passes_it_on(shop) -> None:
    def change(d):
        found = copy.copy(columns(d))
        found["status"].update(primaryKey=True, primaryKeyPosition=2)
        found["status"].pop("required")
        custom(found["status"], "keyMayBeEmpty", "not known yet")

    shop.edit(INT, change)
    model = yaml.safe_load(shop.generate()["models/intermediate/int_orders.yml"])["models"][0]
    asked = next(t for t in model["data_tests"] if "unique_key" in t)["unique_key"]["arguments"]
    assert asked == {"columns": ["order_id", "status"], "may_be_empty": ["status"]}
