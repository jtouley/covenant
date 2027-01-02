"""Each generated table against its source, by queries that none of the model's writers wrote."""

import ast
import json
import re
from pathlib import Path

import duckdb
import pytest
from builds import served
from models import ROWS, built, table

from covenant import compare
from covenant.build import run

TOWNS = "('a', 'Ada'), ('b', 'Bay')) t(shop, town)"
PLAIN = {"cup": "INTEGER!", "shop": "VARCHAR*", "day": "DATE*", "price": "DECIMAL(9, 2)"}


def warehouse(shop, fields: dict, **customs) -> Path:
    """int_made and what it reads, as a build would leave them."""
    table(shop, "int_towns", {"shop": "VARCHAR!", "town": "VARCHAR"})
    table(shop, "int_made", fields, **({"source": "int_cups"} | customs))
    shop.generate()
    path = shop.root / "made.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("create schema intermediate")
        for name, values in (ROWS | {"int_towns": TOWNS}).items():
            con.execute(f"create table intermediate.{name} as from (values {values}")
        sql = re.sub(r"\{\{ ref\('(\w+)'\) \}\}", r"intermediate.\1", built(shop, "int_made"))
        con.execute(f"create table intermediate.int_made as {sql}")
    return path


def found(shop, path: Path) -> compare.Result:
    return next(r for r in compare.compare(shop.tables, path) if r.table == "int_made")


def change(path: Path, *statements: str) -> None:
    with duckdb.connect(str(path)) as con:
        for statement in statements:
            con.execute(statement)


def test_it_shares_no_code_with_what_writes_a_model() -> None:
    tree = ast.parse(Path(compare.__file__).read_text(encoding="utf-8"))
    taken = {
        (node.module, alias.name)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("covenant")
        for alias in node.names
    }
    assert {module for module, _ in taken} == {"covenant.contracts", "covenant.sqltext"}
    assert {name for module, name in taken if module == "covenant.sqltext"} == {"quote"}
    assert not [node for node in ast.walk(tree) if isinstance(node, ast.Import) and any(
        alias.name.startswith("covenant") for alias in node.names)]  # fmt: skip


CUPS = "intermediate.int_made"


@pytest.mark.parametrize(
    "customs, fields",
    [
        ({}, PLAIN),
        ({"filter": "price > 2"}, PLAIN),
        ({"matching": [{"model": "int_towns", "on": {"shop": "shop"}, "rows": "keep"}]}, PLAIN),
        ({"joins": {"of": {"model": "int_towns", "on": {"shop": "shop"}}}},
         PLAIN | {"town": ("VARCHAR", {"from": "of.town"})}),
        ({"latest": {"key": ["shop"], "order": ["day desc", "cup desc"]}},
         {"shop": "VARCHAR!", "cup": "INTEGER*", "price": "DECIMAL(9, 2)"}),
        ({"grain": ["shop"]},
         {"shop": "VARCHAR!", "cups": ("BIGINT", {"measure": {"count": "rows"}})}),
        ({"elements": {"of": "notes", "element": "note", "position": "place"}},
         {"cup": "INTEGER!", "place": "INTEGER!", "note": "VARCHAR"}),
        ({"source": [{"model": "int_cups"}, {"model": "int_cups"}]},
         {"cup": "INTEGER*", "shop": "VARCHAR*", "price": "DECIMAL(9, 2)"}),
    ],
    ids=["copied", "filter", "matching", "joins", "latest", "grain", "elements", "union"],
)  # fmt: skip
def test_a_model_as_written_is_equal_and_a_lost_row_holds(shop, cups, customs, fields) -> None:
    path = warehouse(shop, fields, **customs)
    assert found(shop, path) == compare.Result("int_made")
    change(path, f"delete from {CUPS} where rowid = (select min(rowid) from {CUPS})")
    assert found(shop, path).differs


@pytest.mark.parametrize(
    "fault",
    [
        [f"update {CUPS} set cup = 2 where cup = 1"],  # one row lost, another doubled
        [f"update {CUPS} set price = price + 1 where cup = 1"],
        [f"update {CUPS} set price = case cup when 1 then 3.00 when 2 then 2.00 else price end"],
        [f"insert into {CUPS} select 9, shop, day, price from {CUPS} where cup = 1"],
    ],
    ids=["same count", "changed", "swapped between rows", "invented"],
)
def test_a_copied_value_that_is_not_the_sources_holds(shop, cups, fault) -> None:
    path = warehouse(shop, PLAIN)
    change(path, *fault)
    said = found(shop, path).differs
    assert said and "price" in said[0] and "3.00" not in said[0]


def test_what_cannot_be_judged_is_named_with_why(shop, cups) -> None:
    fields = PLAIN | {"dear": ("BOOLEAN", {"expression": "price > 2"})}
    path = warehouse(shop, fields, keep=["dear"])
    result = found(shop, path)
    assert result.skipped == ("rows left out: keep reads what the table works out",)
    assert "int_made" in "\n".join(compare.told([result]))
    change(path, f"insert into {CUPS} from {CUPS}")  # a row doubled is still seen
    assert found(shop, path).differs


def test_a_build_writes_what_it_compared_and_a_difference_holds_it(built, monkeypatch) -> None:
    latest = built.project.lake() / "builds"
    listed = [json.loads(p.read_text()) for p in latest.glob("*/compare.json")]
    assert listed and all(not one["differs"] for one in listed[0])
    wrong = compare.Result("int_orders", ("1 row(s) of the source are not here",))
    monkeypatch.setattr(compare, "compare", lambda tables, warehouse: [wrong])
    with pytest.raises(run.BuildFailed, match="int_orders differs from its source"):
        run.build(built.project, rebuild=True)


def test_a_planning_error_holds_the_build_without_showing_data(built, monkeypatch) -> None:
    class Broken:
        def execute(self, sql):
            raise duckdb.IOException("private path")

    before = served(built)
    assert before
    binds = compare._binds
    monkeypatch.setattr(compare, "_binds", lambda con, sql: binds(Broken(), sql))
    with pytest.raises(run.BuildFailed, match="comparison could not run .*IOException") as held:
        run.build(built.project, rebuild=True)
    assert "private path" not in str(held.value)
    assert served(built) == before
