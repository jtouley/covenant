"""What a contract may say, and that a mistake in one is an error that names it."""

import json
import re
from copy import deepcopy
from pathlib import Path

import pytest
from conftest import columns, custom
from models import table

from covenant import bands, quality, standards
from covenant.cli import main
from covenant.column_types import canonical, duckdb_type
from covenant.contracts import ContractError, Table, load_tables, not_run
from covenant.project import parse_yaml


def raw(change):
    return lambda d: change(d["schema"][0], d)


def keyless(d):
    for column in columns(d).values():
        column.pop("primaryKey", None)
        column.pop("primaryKeyPosition", None)


def ruled(d, **rule):
    rule = {"name": "asked", "type": "library", "mustBe": 0, "description": "d", **rule}
    d["schema"][0]["quality"] = [{"dimension": "accuracy", "severity": "error", **rule}]


def coded(d, metric, arguments):
    """A rule of the text column `status` with those codes."""
    ruled(d, metric=metric, arguments=arguments)
    columns(d)["status"]["quality"] = d["schema"][0].pop("quality")


def separated(name, type_, logical, mark=","):
    """The column of that name as one of the type, with thousandsSeparator."""

    def change(d):
        column = columns(d)[name]
        column.update(physicalType=type_, logicalType=logical)
        column.pop("logicalTypeOptions", None)
        custom(column, "thousandsSeparator", mark)

    return change


@pytest.mark.parametrize("folder", [None, "staging"], ids=["unread", "read"])
def test_a_word_about_the_publishers_text_loads_whether_or_not_covenant_reads_it(
    shop, folder
) -> None:
    """The tests of the word all have covenant read the file; v0.6.0 refused it where covenant
    reads none, and no test had such a project."""
    shop.edit("covenant.yaml", lambda d: d.update(raw={"dir": folder}, layering="off"))
    shop.edit("contracts/orders.odcs.yaml", separated("amount", "BIGINT", "integer"))
    table = shop.tables["orders"]
    assert table.column("amount").custom("thousandsSeparator") == ","
    assert table.reads_text is (folder is not None)


NO_SEPARATOR = [
    (separated(name, type_, logical, mark), f'{name}: thousandsSeparator is ",", on a number')
    for name, type_, logical, mark in (
        ("status", "VARCHAR", "string", ","),
        ("ordered_on", "DATE", "date", ","),
        ("amount", "BOOLEAN", "boolean", ","),
        ("amount", "JSON", "object", ","),
        ("amount", "BIGINT[]", "array", ","),
        ("amount", "BIGINT", "integer", "."),
        ("amount", "BIGINT", "integer", " "),
        ("amount", "BIGINT", "integer", True),
    )
]


BROKEN_RAW = [
    *NO_SEPARATOR,
    (lambda d: columns(d)["amount"].update(physicalType="MONEY"), "'MONEY' is not a DuckDB type"),
    (lambda d: columns(d)["status"].update(logicalType="date"), "does not match physicalType"),
    (lambda d: columns(d)["amount"].pop("description"), "no description: amount"),
    (lambda d: columns(d)["updated_at"].update(primaryKeyPosition=3), "must run 1, 2"),
    (lambda d: d["customProperties"].pop(), "names its catalogSource and member"),
    (lambda d: custom(d, "catalogSorce", "x"), "unknown customProperties catalogSorce"),
    (lambda d: custom(columns(d)["status"], "from", "a.b"), "raw columns are not derived"),
    (lambda d: custom(columns(d)["status"], "dateFormat", "%Y"), "dateFormat applies to DATE"),
    (lambda d: custom(columns(d)["status"], "mayBeAbsent", True), "column that is not required"),
    (lambda d: custom(d, "latestBy", "nope"), "no column nope"),
    (lambda d: custom(d, "latestBy", ["updated_at"]), "latestBy names one column, not"),
    (lambda d: custom(d, "grain", ["status"]), "grain belongs to a model contract"),
    (lambda d: columns(d)["amount"].update(enum=[{"value": "1"}]), "not of the column's type"),
    (
        lambda d: columns(d)["status"].update(enum=[{"value": "a", "label": ""}]),
        "an enum label is empty",
    ),
    (lambda d: d.pop("version"), "does not conform to odcs-json-schema"),
    (lambda d: columns(d)["status"].update(logicalTypeOptions={"format": "x"}), "status: format"),
    (lambda d: columns(d)["amount"].update(physicalType="DECIMAL"), "a bare DECIMAL to three"),
    (lambda d: columns(d)["amount"].update(physicalType="numeric"), "a bare numeric to three"),
    (lambda d: d["schema"][0].update(physicalType="tabel"), "physicalType tabel is neither table"),
    (lambda d: custom(columns(d)["status"], "via", "x"), "via goes with from"),
    (lambda d: custom(columns(d)["status"], "missingCodes", "-"), "status: missingCodes"),
    (lambda d: custom(columns(d)["status"], "missingCodes", [True]), "status: missingCodes"),
    (lambda d: custom(columns(d)["status"], "booleanValues", {"true": ["Y"]}), "booleanValues"),
    (lambda d: (custom(d, "latestBy", "updated_at"), keyless(d)), "latestBy keeps one row per"),
    (
        lambda d: (custom(d, "latestBy", "updated_at"), columns(d)["order_id"].pop("required")),
        "latestBy would take all rows without order_id for one",
    ),
    (
        lambda d: columns(d)["order_id"].update(relationships=[{"to": ["a.b", "a.c"]}]),
        "a foreign key of several columns is declared on the table",
    ),
    (
        lambda d: d["schema"][0].update(
            relationships=[{"from": ["orders.order_id", "orders.status"], "to": ["a.b", "c.d"]}]
        ),
        "a foreign key goes from columns of orders to as many",
    ),
    (lambda d: ruled(d, metric="rowCount", unit="kg"), "a unit is rows or percent"),
    (
        lambda d: ruled(d, metric="rowCount", arguments={"validValues": ["a"]}),
        "rowCount reads no validValues",
    ),
    (
        lambda d: coded(d, "missingValues", {"missingValues": [None, "", 0]}),
        "asked: status holds text, and missingValues lists 0 without quotes",
    ),
    (
        lambda d: coded(d, "invalidValues", {"validValues": ["1", True]}),
        "asked: status holds text, and validValues lists True without quotes",
    ),
    (
        lambda d: columns(d)["amount"].update(
            physicalType="DECIMAL(38,2)", enum=[{"value": 0.125}]
        ),
        "amount: enum: 0.125 beside one with 3 decimals takes 39 digits",
    ),
    (
        lambda d: columns(d)["amount"].update(
            physicalType="DOUBLE",
            quality=[
                {
                    "name": "asked",
                    "metric": "invalidValues",
                    "arguments": {"validValues": [2**53 + 1]},
                    "mustBe": 0,
                }
            ],
        ),
        "asked: validValues: 9007199254740993: a DOUBLE holds 9007199254740992 in its place",
    ),
    (
        lambda d: d["schema"][0].update(quality=[{"metric": "rowCount", "mustBe": 0}]),
        "give a snake_case name or id",
    ),
]  # fmt: skip


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda d, text: custom(columns(d)["status"], "missingCodes", [text]), "missingCodes"),
        (lambda d, text: d["customProperties"][1].update(value=text), "customProperties[member]"),
        (lambda d, text: columns(d)["status"].update(description=text), "properties[status]"),
        (lambda d, text: d["schema"][0].update(description=text), "schema[orders].description"),
        (lambda d, text: d["description"].update(purpose=text), "description.purpose"),
        (lambda d, text: columns(d)["status"].update(enum=[{"value": text}]), "enum"),
        (
            lambda d, text: columns(d)["status"].update(logicalTypeOptions={"pattern": text}),
            "logicalTypeOptions.pattern",
        ),
        (lambda d, text: ruled(d, metric="rowCount", description=text), "quality[asked]"),
        (lambda d, text: columns(d)["status"].update(name=text), "properties"),
    ],
)
@pytest.mark.parametrize("text", ["{{ env_var('HOME') }}", "x {% set y = 1 %}", "{#", "a{{2}"])
def test_no_text_of_a_contract_is_a_template_to_dbt(shop, change, text, said) -> None:
    with pytest.raises(ContractError, match=re.escape(said)) as refused:
        _ = shop.edit("contracts/orders.odcs.yaml", lambda d: change(d, text)).tables
    assert "dbt would run it as a template" in str(refused.value)


def test_no_column_name_is_a_call_to_dbt(shop) -> None:
    def change(d):
        columns(d)["order_id"].update(name="env_var('HOME')")

    with pytest.raises(ContractError, match="dbt would call the column name"):
        _ = shop.edit("contracts/orders.odcs.yaml", change).tables


@pytest.mark.parametrize(("change", "said"), BROKEN_RAW, ids=[s for _, s in BROKEN_RAW])
def test_a_mistake_in_a_raw_contract_is_refused_by_name(shop, change, said) -> None:
    shop.edit("contracts/orders.odcs.yaml", change)
    with pytest.raises(ContractError, match=re.escape(said)) as refused:
        _ = shop.tables
    assert "orders.odcs.yaml" in str(refused.value)


def test_a_contract_is_held_to_the_schema_once_and_again_when_it_changes(shop, monkeypatch) -> None:
    judged, sound = [], standards.is_sound
    monkeypatch.setattr(
        standards, "is_sound", lambda kind, text: judged.append(kind) or sound(kind, text)
    )
    shop.edit("contracts/orders.odcs.yaml", lambda d: d.update(tags=["never read before"]))
    assert shop.tables and judged == ["odcs"]
    assert shop.tables and judged == ["odcs"]
    shop.edit("contracts/orders.odcs.yaml", lambda d: d.update(status=1))
    for _ in range(2):  # a refusal is remembered as such
        with pytest.raises(ContractError, match=r"orders\.odcs\.yaml does not conform.*status"):
            _ = shop.tables
    assert judged == ["odcs", "odcs"]


def test_contracts_are_judged_again_only_when_something_of_theirs_changed(
    shop, monkeypatch
) -> None:
    judged, check = [], Table.check
    monkeypatch.setattr(Table, "check", lambda self: judged.append(self.id) or check(self))

    def again() -> set[str]:
        judged.clear()
        assert [*shop.tables] == [*load_tables(shop.project)]
        return {*judged}

    every = {"orders", "int_orders", "fct_daily_sales"}
    shop.edit("contracts/orders.odcs.yaml", lambda d: d.update(tags=["not read before"]))
    assert again() == every and len(judged) == 3  # by the first of the two alone
    assert again() == set()
    # One edit after another, and each is seen: a contract, a new one, one less, and the settings.
    shop.edit("contracts/orders.odcs.yaml", lambda d: d.update(version="1.0.1"))
    assert again() == every and shop.tables["orders"].version == "1.0.1"
    table(shop, "int_more", {"cup": "INTEGER!"})
    assert again() == every | {"int_more"}
    (shop.root / "contracts/models/int_more.odcs.yaml").unlink()
    assert again() == set() and "int_more" not in shop.tables  # as they were before it
    shop.edit("covenant.yaml", lambda d: d.update(enum_severity="error"))
    assert again() == every and shop.tables["orders"].project.config.enum_severity == "error"
    shop.write("contracts/more/int_lost.odcs.yaml", "id: int_lost")
    with pytest.raises(ContractError, match=r"int_lost.odcs.yaml: no pattern under contracts"):
        shop.edit("covenant.yaml", lambda d: d["contracts"].append("contracts/m*/int_o*.yaml"))
        _ = shop.tables


def test_a_contract_that_was_refused_is_refused_again(shop) -> None:
    shop.edit("contracts/orders.odcs.yaml", lambda d: columns(d)["amount"].pop("description"))
    for _ in range(2):
        with pytest.raises(ContractError, match="no description: amount"):
            _ = shop.tables


def test_a_file_that_was_saved_while_it_was_read_is_read_again(shop, monkeypatch) -> None:
    from covenant import contracts

    file = shop.root / "contracts/orders.odcs.yaml"
    before, read = file.read_text().replace("1.0.0", "1.0.2"), contracts.read_contract
    file.write_text(before)

    def saved_first(path):
        file.write_text(before.replace("1.0.2", "1.0.3"))
        return read(path)

    monkeypatch.setattr(contracts, "read_contract", saved_first)
    assert shop.tables["orders"].version == "1.0.3"
    file.write_text(before)
    monkeypatch.setattr(contracts, "read_contract", read)
    assert shop.tables["orders"].version == "1.0.2"


def test_whoever_changes_a_table_changes_it_for_nobody_else(shop) -> None:
    project = shop.project
    for _ in range(3):  # the one that was read first, and those that were known by then
        tables = load_tables(project)
        orders = tables["orders"]
        assert orders.version == "1.0.0" and orders.column("status").enum[0].value == "placed"
        assert orders.project is project and [*tables] == [
            "orders",
            "fct_daily_sales",
            "int_orders",
        ]
        orders.contract["version"] = "9.9.9"
        columns(orders.contract)["status"]["enum"].clear()
        del tables["int_orders"]


def _mistakes(document):
    """The document with one thing in it taken out, or another in its place, for each thing."""
    others = ("gone", None, 1, "x", [], {"other": 1}, [{"name": "x", "type": "sql"}])

    def places(held, at=()):
        for key in held if isinstance(held, dict) else range(len(held)):
            yield (*at, key)
            if isinstance(held[key], dict | list):
                yield from places(held[key], (*at, key))

    for number, (*way, key) in enumerate(places(document)):
        made = held = deepcopy(document)
        for step in way:
            held = held[step]
        if (other := others[number % len(others)]) == "gone":
            del held[key]
        else:
            held[key] = other
        yield made


@pytest.mark.parametrize("kind", ["odcs", "odps", "odps v1.1.0"])
def test_a_document_is_told_what_the_schemas_own_validator_says_of_it(shop, kind) -> None:
    from jsonschema import Draft201909Validator

    schema = standards.load_schema(kind, standards.FOLDER / standards.SCHEMAS[kind])
    # A part of a schema stands for itself wherever it is reached from, unless one names its base.
    assert '"$id"' not in json.dumps(schema)
    file = "contracts/orders.odcs.yaml" if kind == "odcs" else "products/sales.odps.yaml"
    document = json.loads(json.dumps(parse_yaml((shop.root / file).read_text(), file), default=str))

    def said(validator, given):
        found = validator.iter_errors(given)
        return sorted((e.json_path, str(e.absolute_schema_path), e.message) for e in found)

    broken = 0
    for given in _mistakes(document):
        expected = said(Draft201909Validator(schema), given)
        validator = standards._validator(kind)
        validator.forget()
        assert said(validator, given) == expected
        broken += bool(expected)
    assert broken >= 10


BROKEN_MODEL = [
    (lambda d: d["customProperties"].pop(1), "only a contract with a source is generated"),
    (lambda d: d["customProperties"][0].update(value="gold"), "covenant.yaml has no layer gold"),
    (
        lambda d: d["customProperties"][3].update(value=["nope"]),
        "grain lists columns of this table",
    ),
    (lambda d: custom(d, "latest", {"key": ["a"]}), "latest gives a key and an order"),
    (
        lambda d: custom(d, "latest", {"key": "ordered_on", "order": ["ordered_on"]}),
        "each a list of columns",
    ),
    (lambda d: custom(columns(d)["ordered_on"], "from", "int_orders"), "from names model.column"),
    (lambda d: custom(columns(d)["ordered_on"], "via", "ordered_on"), "via goes with from"),
    (lambda d: custom(columns(d)["ordered_on"], "missingCodes", ["-"]), "missingCodes"),
    (
        separated("sales", "DECIMAL(38, 2)", "number"),
        "sales: thousandsSeparator reads raw text, not a model",
    ),
    (lambda d: custom(d, "derivedOutput", {"reason": "x"}), "derivedOutput gives a reason"),
    (
        lambda d: custom(
            d, "derivedOutput", {"reason": "x", "reviewed": "2026-01-01", "minimumRows": 9}
        ),
        "derivedOutput gives a reason",
    ),
    (
        lambda d: (
            custom(
                d, "derivedOutput", {"reason": "x", "reviewed": "2026-01-01", "minimumRows": 10}
            ),
            d["customProperties"].pop(3),
        ),
        "a served table with a grain",
    ),
]


@pytest.mark.parametrize(("change", "said"), BROKEN_MODEL, ids=[s for _, s in BROKEN_MODEL])
def test_a_mistake_in_a_model_contract_is_refused(shop, change, said) -> None:
    shop.edit("contracts/models/fct_daily_sales.odcs.yaml", change)
    with pytest.raises(ContractError, match=re.escape(said)):
        _ = shop.tables


def test_a_raw_table_that_is_not_built_reads_no_text(shop) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(raw={"dir": None}))
    shop.edit("contracts/orders.odcs.yaml", separated("amount", "DECIMAL(18, 2)", "number"))
    with pytest.raises(ContractError, match="amount: thousandsSeparator reads a publisher's text"):
        _ = shop.tables


@pytest.mark.smoke
def test_the_whole_contract_in_the_docs_is_one(shop) -> None:
    text = (Path(__file__).parents[2] / "docs/contracts.md").read_text()
    (example,) = [b for b in re.findall(r"```yaml\n(.*?)```", text, re.DOTALL) if "id: visits" in b]
    shop.write("contracts/visits.odcs.yaml", example)
    assert shop.tables["visits"].column("seen_on").custom("dateFormat") == "%d/%m/%Y"


def test_a_table_is_one_however_it_is_spelt_and_check_says_what_is_none(
    shop, capsys, monkeypatch
) -> None:
    def spelt(d):
        d["schema"][0]["physicalType"] = "TABLE"
        d["schema"].append({"name": "exports", "physicalType": "file"})

    shop.edit("contracts/orders.odcs.yaml", spelt).sync()
    assert "orders" in shop.tables and "exports" not in shop.tables
    monkeypatch.chdir(shop.root)
    assert main(["check"]) == 0
    assert "exports (file)" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["contracts/more.odcs.yml", "contracts/a/b/more.odcs.yaml"])
def test_a_contract_no_pattern_takes_in_is_named(shop, name) -> None:
    shop.write(name, (shop.root / "contracts/orders.odcs.yaml").read_text())
    with pytest.raises(ContractError, match=f"{name}: no pattern under contracts: takes this"):
        _ = shop.tables


def test_a_contract_named_by_its_file_says_nothing_of_the_others_in_its_folder(shop) -> None:
    """Two projects of one repository may each take their own contracts of one folder."""
    held = sorted(
        p.relative_to(shop.root).as_posix() for p in shop.root.glob("contracts/**/*.odcs.yaml")
    )
    shop.edit("covenant.yaml", lambda d: d.update(contracts=held))
    before = set(shop.tables)
    text = (shop.root / "contracts/orders.odcs.yaml").read_text()
    shop.write("contracts/another.odcs.yaml", text)
    assert set(shop.tables) == before
    shop.edit("covenant.yaml", lambda d: d["contracts"].append("contracts/gone.odcs.yaml"))
    with pytest.raises(ContractError, match="contracts/gone.odcs.yaml: no such file"):
        _ = shop.tables


def test_two_contracts_share_no_id_and_no_table(shop) -> None:
    text = (shop.root / "contracts/orders.odcs.yaml").read_text()
    shop.write("contracts/again.odcs.yaml", text)
    with pytest.raises(ContractError) as refused:
        _ = shop.tables
    assert "orders.odcs.yaml: contracts/again.odcs.yaml has the id orders too" in str(refused.value)
    assert "the table is in two contracts" in str(refused.value)


def test_every_fault_is_named_at_once(shop) -> None:
    shop.edit("contracts/orders.odcs.yaml", lambda d: d["schema"][0].update(name="Orders"))
    shop.edit("contracts/models/fct_daily_sales.odcs.yaml", BROKEN_MODEL[1][0])
    with pytest.raises(ContractError) as refused:
        _ = shop.tables
    said = str(refused.value)
    assert len(said.splitlines()) == 3
    assert "int_orders: No contract defines model stg_orders" in said


def test_a_projects_own_properties_are_declared(shop) -> None:
    shop.edit("contracts/orders.odcs.yaml", lambda d: custom(d, "steward", "sales"))
    shop.edit("covenant.yaml", lambda d: d.update(custom_properties=["steward"]))
    assert shop.tables["orders"].custom("steward") == "sales"


def test_one_contract_may_hold_several_tables_with_their_own_properties(shop) -> None:
    def second(d):
        table = {**d["schema"][0], "name": "returns"}
        table["customProperties"] = [{"property": "member", "value": "returns.csv"}]
        d["schema"].append(table)

    shop.edit("contracts/orders.odcs.yaml", second)
    assert shop.tables["returns"].custom("member") == "returns.csv"
    assert shop.tables["orders"].custom("member") == "file"
    assert shop.tables["returns"].custom("catalogSource") == "shop-orders"


def test_a_project_may_ask_more_of_its_contracts(shop) -> None:
    asked = {"contract": ["description.usage"], "table": ["description"], "rule": ["dimension"]}
    shop.edit("covenant.yaml", lambda d: d.update(required=asked))
    rule = {"name": "some", "metric": "rowCount", "mustBeGreaterThan": 0}
    with pytest.raises(ContractError, match="the contract has no description.usage"):
        _ = shop.tables
    for file in ("orders", "models/int_orders", "models/fct_daily_sales"):
        shop.edit(
            f"contracts/{file}.odcs.yaml",
            lambda d: (
                d.update(description={"purpose": "p", "usage": "u"}),
                d["schema"][0].update(description="d"),
                [r.setdefault("dimension", "accuracy") for r in rules(d)],
            ),
        )
    assert shop.tables
    shop.edit("contracts/orders.odcs.yaml", lambda d: d["schema"][0].update(quality=[rule]))
    with pytest.raises(ContractError, match="some has no dimension"):
        _ = shop.tables


def rules(d):
    table = d["schema"][0]
    return [r for held in (table, *table["properties"]) for r in held.get("quality", [])]


def test_a_project_may_hold_one_table_to_a_contract(shop) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(one_table_per_contract=True))
    assert shop.tables
    shop.edit("contracts/orders.odcs.yaml", lambda d: d.update(id="shop_orders"))
    with pytest.raises(ContractError, match="share one name"):
        _ = shop.tables


def test_a_file_that_is_no_yaml_is_named_with_its_line(shop) -> None:
    shop.write("covenant.yaml", "version: 1\nname: [shop\nlayers:\n")
    with pytest.raises(ValueError, match=r"covenant\.yaml is not valid YAML, line 3"):
        shop.project  # noqa: B018


@pytest.mark.parametrize(
    "said",
    ["1000000000000000.01", "9007199254740993.0", "-0.30000000000000001", "1_0.10000000000000001"],
)
def test_a_number_that_a_float_would_round_is_refused(said) -> None:
    """A limit would stand somewhere else than its contract says."""
    with pytest.raises(ValueError, match=r"c\.yaml is not valid YAML, line 2: .* more digits"):
        parse_yaml(f"a: 1\nmaximum: {said}\n", "c.yaml")


@pytest.mark.parametrize(
    ("said", "value"),
    [
        ("0.1", 0.1),
        ("1.50", 1.5),
        ("9007199254740993", 2**53 + 1),
        ("0.30000000000000004", 0.30000000000000004),
        ("1.0e+3", 1000.0),
        (".inf", float("inf")),
        ('"0.30000000000000001"', "0.30000000000000001"),
    ],
)
def test_a_number_that_a_float_holds_is_read_as_it_is(said, value) -> None:
    assert parse_yaml(f"maximum: {said}", "c.yaml") == {"maximum": value}


@pytest.mark.parametrize("said", ["010", "00", "0x1F", "0b11", "1:30", "1:30.5", "-010"])
def test_a_number_that_yaml_counts_to_another_base_is_refused(said) -> None:
    """A code 010 was the number 8, and a time 1:30 was 90."""
    with pytest.raises(ValueError, match=f"line 1: {said} would be read as .* another base"):
        parse_yaml(f"value: {said}", "c.yaml")
    assert parse_yaml(f'value: "{said}"', "c.yaml") == {"value": said}


@pytest.mark.parametrize("keys", [("1", "1.0"), ("a", '"a"'), ("true", "1")])
def test_two_keys_that_python_holds_as_one_are_refused(keys) -> None:
    with pytest.raises(ValueError, match="line 3: .* is given twice"):
        parse_yaml(f"map:\n  {keys[0]}: one\n  {keys[1]}: two\n", "a.yaml")
    assert parse_yaml('map: {1: one, "1": two}', "a.yaml") == {"map": {1: "one", "1": "two"}}


def test_config_typos_are_refused(shop) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(layerz={}))
    with pytest.raises(ValueError, match="layerz"):
        _ = shop.project


@pytest.mark.parametrize(
    ("prop", "kind"),
    [
        ({"physicalType": "string"}, "VARCHAR"),
        ({"physicalType": "timestamp[s, tz=UTC]"}, "TIMESTAMP WITH TIME ZONE"),
        ({"physicalType": "list<item: string>", "items": {"physicalType": "string"}}, "VARCHAR[]"),
        (
            {
                "physicalType": "struct<a: int32>",
                "properties": [{"name": "a", "physicalType": "int32"}],
            },
            "STRUCT(a INTEGER)",
        ),
        ({"physicalType": "FLOAT[8]", "logicalType": "array"}, "FLOAT[8]"),
        ({"physicalType": "JSON", "logicalType": "object"}, "JSON"),
        ({"physicalType": "int", "logicalType": "integer"}, "INTEGER"),
        ({"physicalType": "DECIMAL(9, 2)[]", "logicalType": "array"}, "DECIMAL(9,2)[]"),
        ({"physicalType": "MAP(VARCHAR, INTEGER[3])"}, "MAP(VARCHAR, INTEGER[3])"),
        ({"physicalType": 'STRUCT("Of it" DATE, b JSON)[]'}, 'STRUCT("Of it" DATE, b JSON)[]'),
        ({"physicalType": "UNION(n INTEGER, s VARCHAR)"}, "UNION(n INTEGER, s VARCHAR)"),
        ({"physicalType": "double precision"}, "DOUBLE"),
        ({"physicalType": "TIMESTAMP(3) "}, "TIMESTAMP_MS"),
        ({"physicalType": "INTEGER ARRAY"}, "INTEGER[]"),
        ({"physicalType": "timestamp with time zone"}, "TIMESTAMP WITH TIME ZONE"),
        (
            {
                "physicalType": "struct<>",
                "properties": [{"name": 'a" INTEGER, "b', "physicalType": "int32"}],
            },
            'STRUCT("a"" INTEGER, ""b" INTEGER)',
        ),
    ],
)
def test_duckdb_and_arrow_spellings_are_read(prop, kind) -> None:
    assert duckdb_type(prop) == kind


MORE_THAN_A_TYPE = [
    "INTEGER) + (1",
    "INTEGER) IN (1",
    "INTEGER) AND (1",
    "INTEGER) AS one, (2",
    "INTEGER) FROM (SELECT 1",
    "INTEGER) WHERE (true",
    "INTEGER) UNION (SELECT 1",
    "INTEGER) WINDOW w AS (",
    'STRUCT("a" INTEGER)) + (1',
    "DECIMAL(9, 2)) + (1",
]


@pytest.mark.parametrize(
    "text", ["", "VARCHAR); drop table x", "read_csv('/x')", "nope", *MORE_THAN_A_TYPE]
)
def test_a_type_is_never_more_than_a_type(text) -> None:
    with pytest.raises(ValueError):
        canonical(text)


def test_a_contract_with_more_than_a_type_is_refused(shop) -> None:
    def more(d):
        amount = columns(d)["amount"]
        amount.clear()
        amount.update(name="amount", physicalType="INTEGER) IN (1", description="How much.")

    shop.edit("contracts/orders.odcs.yaml", more)
    with pytest.raises(ContractError, match=r"amount: 'INTEGER\) IN \(1' is not a DuckDB type"):
        _ = shop.tables


def test_a_raw_column_may_have_to_name_its_field(shop) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(required={"raw_column": ["sourceField"]}))
    with pytest.raises(ContractError, match="no sourceField"):
        _ = shop.tables

    def name_them(d):
        for name, column in columns(d).items():
            if not any(p["property"] == "sourceField" for p in column.get("customProperties", [])):
                custom(column, "sourceField", name)

    shop.edit("contracts/orders.odcs.yaml", name_them)
    assert shop.tables["orders"].column("amount").source_field == "amount"


CSVW = {
    "tables": [
        {
            "url": "LINES.tsv",
            "tableSchema": {
                "primaryKey": ["ORDER_ID"],
                "columns": [
                    {"name": "ORDER_ID", "datatype": "string", "required": True, "titles": "Id."},
                    {"name": "SOLD", "datatype": {"base": "date"}, "dc:description": "When."},
                    {"name": "PRICE", "datatype": {"base": "decimal"}},
                    {"name": "PAID", "datatype": "dateTime"},
                    {"name": "RATE", "datatype": "number"},
                ],
            },
        }
    ]
}


def test_a_draft_from_a_publishers_metadata_is_a_contract_that_loads(shop, capsys) -> None:
    path = shop.root / "metadata.json"
    path.write_text(json.dumps(CSVW))
    asked = ["draft", str(path), "LINES.tsv", "lines", "shop-orders", "--date-format", "%d-%b-%Y"]
    assert main(asked) == 0
    (shop.root / "contracts/lines.odcs.yaml").write_text(capsys.readouterr().out)
    table = shop.tables["lines"]
    assert [(c.name, c.type, c.source_field) for c in table.columns] == [
        ("order_id", "VARCHAR", "ORDER_ID"),
        ("sold", "DATE", "SOLD"),
        ("price", "DECIMAL(38, 10)", "PRICE"),
        ("paid", "TIMESTAMP", "PAID"),
        ("rate", "DOUBLE", "RATE"),
    ]
    assert table.column("sold").custom("dateFormat") == "%d-%b-%Y"
    assert main(["draft", str(path), "NONE.tsv", "none", "shop-orders"]) == 1
    CSVW["tables"][0]["tableSchema"]["columns"][2]["datatype"] = "anyURI"
    path.write_text(json.dumps(CSVW))
    assert main(asked) == 1 and "PRICE: no type is known" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("column", "why", "said"),
    [
        ("ordered_on", "one more each week", "on a column outside the primary key"),
        ("orders", True, "gives a written reason"),
        ("orders", " ", "gives a written reason"),
    ],
)
def test_a_column_expected_to_change_says_why_and_is_no_key(shop, column, why, said) -> None:
    file = "contracts/models/fct_daily_sales.odcs.yaml"
    shop.edit(file, lambda d: custom(columns(d)[column], "expectedToChange", why))
    with pytest.raises(ContractError, match=said):
        _ = shop.tables


def test_a_table_without_a_key_keeps_a_column_to_compare(shop) -> None:
    def every(contract) -> None:
        for column in columns(contract).values():
            column.pop("primaryKey", None), column.pop("primaryKeyPosition", None)
            custom(column, "expectedToChange", "it is counted again")

    shop.edit("contracts/models/fct_daily_sales.odcs.yaml", every)
    with pytest.raises(ContractError, match="leaves nothing to compare two builds by"):
        _ = shop.tables


def test_a_time_that_yaml_would_cut_off_is_refused() -> None:
    """Python's own times end at the microsecond, and nothing said so."""
    held = parse_yaml("a: 2026-01-01 10:00:00.1234560", "c.yaml")
    assert held["a"].microsecond == 123456
    with pytest.raises(ValueError, match="finer than a microsecond"):
        parse_yaml("a: 2026-01-01 10:00:00.1234567", "c.yaml")


BAND = {"of": "rows", "over": "builds", "last": 3, "times": 3}
KINDS = {
    "library": {"type": "library", "metric": "nullValues", "mustBe": 0},
    "library of rows": {"type": "library", "metric": "rowCount", "mustBeGreaterThan": 0},
    "sql": {"type": "sql", "query": "select count(*) from {object}", "mustBe": 0},
    "covenant's own": {"type": "custom", "engine": "covenant", "implementation": {"band": BAND}},
    "another engine's": {"type": "custom", "engine": "soda", "implementation": "x"},
    "text": {"type": "text"},
}


def placed(d, place, rule):
    schema = d["schema"][0]
    if place == "table":
        schema["quality"] = [rule]
    elif place == "column":
        columns(d)["amount"]["quality"] = [rule]
    else:
        item = {"logicalType": "string", "physicalType": "VARCHAR", "quality": [rule]}
        tags = {"name": "tags", "physicalType": "VARCHAR[]", "logicalType": "array"}
        schema["properties"].append(tags | {"description": "d", "items": item})


RUN, COUNTED, INSIDE = "run", "counted", "quality is checked on a column, not inside one"
UNBUILT, SPELLED = "unbuilt", "probe: engine is written covenant"
OWN = KINDS["covenant's own"]
KINDS |= {"covenant, misspelled": {**OWN, "engine": " Covenant"}}


def not_built(shop) -> None:
    """The raw table as one that dbt builds nothing for: a model reads its typed files itself."""

    def typed(d) -> None:
        d.setdefault("raw", {}).update(dir=None, read="typed")
        layers = d.setdefault("layers", {})
        layers["intermediate"] = {
            "dir": "intermediate",
            "schema": "intermediate",
            "reads_lake": True,
        }
        layers.setdefault("marts", {"dir": "marts", "schema": "marts"})

    shop.edit("covenant.yaml", typed)

    def typed_files(d) -> None:  # which carry their own names, so no column has another's
        for column in columns(d).values():
            column.pop("customProperties", None)

    shop.edit("contracts/orders.odcs.yaml", typed_files)


@pytest.mark.parametrize(
    ("kind", "place", "then"),
    [
        ("library", "table", "nullValues is a column rule"),
        ("library", "column", RUN),
        ("library of rows", "table", RUN),
        ("library of rows", "column", "rowCount is a table rule"),
        ("sql", "table", RUN),
        ("sql", "column", RUN),
        ("covenant's own", "table", RUN),
        ("covenant's own", "column", "amount: probe: .*put it on the table"),
        ("another engine's", "table", COUNTED),
        ("another engine's", "column", COUNTED),
        ("text", "table", COUNTED),
        ("text", "column", COUNTED),
        ("covenant, misspelled", "table", SPELLED),
        ("covenant, misspelled", "column", SPELLED),
        *((kind, "inside a column", INSIDE) for kind in KINDS if kind != "covenant, misspelled"),
        ("library", "column, not built", UNBUILT),
        ("library of rows", "table, not built", UNBUILT),
        ("sql", "table, not built", UNBUILT),
        ("sql", "column, not built", UNBUILT),
        ("covenant's own", "table, not built", UNBUILT),
        # A load is asked only the rules of tables that dbt builds, so `judged: true` asks none.
        ("sql", "table, not built, judged", UNBUILT),
        ("another engine's", "table, not built", COUNTED),
        ("text", "column, not built", COUNTED),
    ],
)
def test_every_rule_is_run_counted_or_refused(shop, capsys, kind, place, then) -> None:
    rule = {"name": "probe", "description": "d", **KINDS[kind]}
    place, not_here, judged = place.partition(", not built")
    if judged:
        shop.edit("catalog/shop-orders.yaml", lambda d: d.update(judged=True))
    if not_here:
        not_built(shop)
    shop.edit("contracts/orders.odcs.yaml", lambda d: placed(d, place, rule))
    if then not in (RUN, COUNTED, UNBUILT):
        with pytest.raises(ContractError, match=f"orders.odcs.yaml, orders: .*{then}"):
            _ = shop.tables
        return
    tables, ran = shop.tables, []
    if not not_here:  # covenant writes checks for the tables that dbt builds, and asks no other
        ran = [c.name for c in quality.checks(tables["orders"], tables)]
        ran += [one.name for one in bands.every(tables, over_builds=True)]
    assert any(name.endswith("probe") for name in ran) == (then == RUN)
    assert ("orders.probe" in not_run(tables.values())) == (then == COUNTED)
    assert main(["--root", str(shop.root), "generate"]) == 0
    named = "orders.probe" in capsys.readouterr().err.split()
    assert named == (then == UNBUILT)
