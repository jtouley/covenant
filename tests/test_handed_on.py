"""A column that a table takes as it is needs only its name."""

import pytest
import yaml
from conftest import columns
from models import table

from covenant.cli import main
from covenant.contracts import ContractError
from covenant.respell import fix
from covenant.roads import told

FILE = "contracts/models/{}.odcs.yaml"
MART = "contracts/models/fct_daily_sales.odcs.yaml"


def bare(shop, name: str, columns: list[dict], **customs) -> None:
    """A model's contract with its columns just as they are written here."""
    table(shop, name, {"cup": "INTEGER!"}, **customs)

    def change(document):
        document["schema"][0]["properties"] = columns

    shop.edit(FILE.format(name), change)


TYPE = {"physicalType": "DECIMAL(9, 2)", "logicalType": "number"}
KEY = {"name": "cup", "primaryKey": True, "primaryKeyPosition": 1, "required": True}


def says(name: str, **words) -> dict:
    return {
        "name": name,
        "customProperties": [{"property": k, "value": v} for k, v in words.items()],
    }


def test_a_name_is_enough_through_two_tables(cups):
    bare(cups, "int_next", [KEY, {"name": "price"}, {"name": "notes"}], source="int_cups")
    bare(cups, "int_last", [KEY, says("paid", sourceField="price")], source="int_next")
    price, paid = cups.tables["int_next"].column("price"), cups.tables["int_last"].column("paid")
    assert price.type == paid.type == "DECIMAL(9, 2)"
    assert paid.description == "d"
    assert cups.tables["int_next"].column("notes").type == "VARCHAR[]"


def test_what_a_column_says_itself_stands(cups):
    said = {"name": "price", "description": "What was paid."}
    bare(cups, "int_next", [KEY, said], source="int_cups")
    price = cups.tables["int_next"].column("price")
    assert (price.description, price.type) == ("What was paid.", "DECIMAL(9, 2)")


def test_a_promise_is_not_taken_over(cups):
    bare(cups, "int_next", [KEY, {"name": "shop"}], source="int_cups")
    assert cups.tables["int_cups"].column("shop").required
    assert not cups.tables["int_next"].column("shop").required


def test_a_joined_column_needs_only_its_name_and_where_it_is_from(cups):
    table(cups, "int_shops", {"shop": "VARCHAR!", "city": "VARCHAR"}, source="int_cups")
    bare(
        cups, "int_next", [KEY, {"name": "shop"}, says("town", **{"from": "int_shops.city"})],
        source="int_cups", joins={"int_shops": {"model": "int_shops", "on": {"shop": "shop"}}},
    )  # fmt: skip
    assert cups.tables["int_next"].column("town").type == "VARCHAR"


@pytest.mark.parametrize("words", [{"expression": "price * 2"}, {"default": 0}])
def test_a_column_that_is_worked_out_says_its_own_type(cups, words):
    bare(cups, "int_next", [KEY, says("price", **words)], source="int_cups")
    with pytest.raises(ContractError, match="price. Only a column that is taken as it is"):
        _ = cups.tables


def test_parts_that_do_not_agree_are_refused(cups):
    table(cups, "int_more", {"cup": "INTEGER!", "price": "DOUBLE"})
    parts = [{"model": "int_cups"}, {"model": "int_more"}]
    bare(cups, "int_all", [KEY, {"name": "price"}], source=parts)
    with pytest.raises(ContractError, match="price: the parts of the source do not agree on its"):
        _ = cups.tables


def test_two_tables_that_take_a_column_from_each_other_are_named(cups):
    bare(cups, "int_one", [KEY, {"name": "price"}], source="int_two")
    bare(cups, "int_two", [KEY, {"name": "price"}], source="int_one")
    with pytest.raises(ContractError, match="price is taken from int_one, which takes it from"):
        _ = cups.tables


def test_a_limit_stands_beside_its_type(cups):
    limited = {"name": "price", "logicalTypeOptions": {"minimum": 0}}
    bare(cups, "int_next", [KEY, limited], source="int_cups")
    with pytest.raises(ContractError, match="price: a column with logicalTypeOptions says its"):
        _ = cups.tables
    bare(cups, "int_next", [KEY, limited | TYPE], source="int_cups")
    assert not [said for said in told(cups.project, cups.tables)[0] if "int_next" in said]


def test_the_same_files_come_out_as_when_all_is_said(cups):
    table(cups, "int_next", {"cup": "INTEGER!", "price": "DECIMAL(9, 2)"}, source="int_cups")
    long = cups.generate()
    bare(cups, "int_next", [KEY, {"name": "price"}], source="int_cups")
    assert cups.generate() == long


def test_an_unknown_name_is_still_refused(cups):
    bare(cups, "int_next", [KEY, {"name": "prise"}], source="int_cups")
    with pytest.raises(ContractError, match="prise"):
        cups.generate()


def test_what_is_said_again_is_refused_and_taken_out(shop, capsys):
    """The scaffold's contracts, with a column that says all of the one below once more."""
    assert main(["--root", str(shop.root), "check"]) == 0
    path = shop.root / MART
    short, before = path.read_text(), shop.tables["fct_daily_sales"]
    full = dict(before.column("ordered_on").doc)
    document = yaml.safe_load(short)
    columns(document)["ordered_on"].update(full)
    path.write_text(yaml.safe_dump(document, sort_keys=False))
    capsys.readouterr()
    assert main(["--root", str(shop.root), "check"]) == 1
    assert "fct_daily_sales: these columns are taken from" in capsys.readouterr().err
    assert main(["--root", str(shop.root), "lint", "--fix", "contracts"]) == 0
    assert yaml.safe_load(path.read_text()) == yaml.safe_load(short)
    assert main(["--root", str(shop.root), "check"]) == 0


FLOW = """- {name: price, description: d, logicalType: number, physicalType: 'DECIMAL(9, 2)'}"""
BLOCK = """- name: price
      # what was paid
      physicalType: DECIMAL(9, 2)
      logicalType: number
      description: d
      required: true"""


@pytest.mark.parametrize(
    ("written", "left"),
    [
        (FLOW, "- {name: price}"),
        (BLOCK, "- name: price\n      # what was paid\n      required: true"),
        (
            BLOCK.replace("number", "number  # not a float"),
            "- name: price\n      # what was paid\n      physicalType: DECIMAL(9, 2)\n"
            "      logicalType: number  # not a float\n      required: true",
        ),
    ],
)
def test_the_rest_of_the_file_stays_as_it_is(cups, written, left):
    path = cups.root / FILE.format("int_next")
    text = """apiVersion: v3.2.0
kind: DataContract
id: int_next
version: 1.0.0
status: active
customProperties:
- {property: layer, value: intermediate}
- {property: source, value: int_cups}
schema:
- name: int_next
  physicalType: table
  description: d
  properties:
    - {name: cup, primaryKey: true, primaryKeyPosition: 1, required: true}
    WRITTEN
"""
    path.write_text(text.replace("WRITTEN", written))
    fix(cups.project)
    now = path.read_text()
    assert now == text.replace("WRITTEN", left)
