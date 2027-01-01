"""`$build_id`: the build that made a row, as a column that no comparison of two builds counts."""

import duckdb
import pytest
from builds import ask, land, served
from conftest import Shop, custom
from incremental_shop import contract
from models import table

from covenant.build import run
from covenant.contracts import ContractError

MART = "contracts/models/fct_daily_sales.odcs.yaml"
BY = ("VARCHAR", {"expression": "$build_id"})
ID = {"name": "made_by", "physicalType": "VARCHAR", "logicalType": "string", "description": "d"}


def test_every_row_bears_the_build_and_no_row_counts_as_changed(shop: Shop) -> None:
    def with_a_build(document) -> None:
        column = dict(ID)
        custom(column, "expression", "$build_id")
        document["schema"][0]["properties"].append(column)

    written = shop.edit(MART, with_a_build).sync()
    assert any(name.endswith("macros/covenant/build_id.sql") for name in written)
    land(shop, shop.sample)
    made = []
    for words in ("One row a day.", "One row for each day."):
        shop.edit(MART, lambda d, said=words: d["schema"][0].update(description=said)).sync()
        made.append(run.build(shop.project, rebuild=True).build_id)
        held = ask(shop, "select distinct made_by from marts.fct_daily_sales")
        assert held == [(made[-1],)] and served(shop) == made[-1]
        assert shop.sync() == []  # it is no part of what covenant writes
    assert made[0] != made[1]
    moved = run.build_diff(shop.project, shop.tables, shop.project.lake())["tables"]
    held = moved["marts.fct_daily_sales"]
    assert held["expected"] == ["made_by"] and held["past"]["changed"] == 0


def test_without_a_build_it_is_empty(cups) -> None:
    table(cups, "int_made", {"cup": "INTEGER!", "made_by": BY}, source="int_cups")
    macro = cups.generate()["macros/covenant/build_id.sql"]
    assert "{{ covenant_build_id() }}" in cups.generate()["models/intermediate/int_made.sql"]
    assert "cast(nullif('{{ env_var(\"COVENANT_BUILD_ID\", \"\") }}', '') as varchar)" in macro
    assert duckdb.execute("select cast(nullif('', '') as varchar)").fetchall() == [(None,)]
    table(cups, "int_made", {"cup": "INTEGER!"}, source="int_cups")
    assert "macros/covenant/build_id.sql" not in cups.generate()


@pytest.mark.parametrize(
    ("fields", "customs", "said"),
    [
        ({"n": ("VARCHAR", {"expression": "$build_id || cup"})}, {}, "n: .build_id .*stands alone"),
        ({"n": ("VARCHAR", {"default": "$build_id"})}, {}, "n: .build_id .*stands alone"),
        ({}, {"filter": "grade <> $build_id"}, "filter: .build_id .*stands alone"),
        ({"n": ("VARCHAR!", {"expression": "$build_id"})}, {}, "out of the primary key"),
        ({"made_by": BY, "n": ("VARCHAR", {"expression": "upper(made_by)"})}, {},
         "n reads made_by, the id of the build"),
        ({"made_by": ("INTEGER", {"expression": "$build_id"})}, {}, "is a VARCHAR, not a INTEGER"),
    ],
)  # fmt: skip
def test_nothing_is_worked_out_of_it(cups, fields, customs, said) -> None:
    table(cups, "int_made", {"cup": "INTEGER!", **fields}, source="int_cups", **customs)
    with pytest.raises(ContractError, match=said):
        cups.generate()


def test_a_table_that_reads_one_says_it_too(cups) -> None:
    table(cups, "int_made", {"cup": "INTEGER!", "made_by": BY}, source="int_cups")
    for given in ({}, {"expression": "made_by"}):
        fields = {"cup": "INTEGER!", "made_by": ("VARCHAR", given)}
        table(cups, "int_next", fields, source="int_made")
        with pytest.raises(ContractError, match="the id of the build"):
            cups.generate()
    table(cups, "int_next", {"cup": "INTEGER!", "made_by": BY}, source="int_made")
    assert "covenant_build_id()" in cups.generate()["models/intermediate/int_next.sql"]


def test_a_table_that_keeps_its_rows_holds_none(shop: Shop) -> None:
    fields = ["order_id VARCHAR*", "status VARCHAR", "made_by VARCHAR", "input_hash VARCHAR!"]
    latest = ("latest", {"key": ["order_id"], "order": ["updated_at desc"]})
    given = [("source", "stg_orders"), latest, ("incremental", {"fingerprint": "input_hash"})]
    path = "contracts/models/int_kept.odcs.yaml"
    shop.write(path, contract("int_kept", fields, *given))
    shop.edit(path, lambda d: custom(d["schema"][0]["properties"][2], "expression", "$build_id"))
    with pytest.raises(ContractError, match="made_by: an incremental table keeps rows of earlier"):
        _ = shop.tables


def test_a_part_of_several_sources_may_hold_it(cups) -> None:
    def made(first, second, **more) -> str:
        parts = [{"model": "int_cups", "values": {"made_by": first}, **more},
                 {"model": "int_cups", "values": {"made_by": second}}]  # fmt: skip
        table(cups, "int_made", {"cup": "INTEGER", "made_by": "VARCHAR"}, source=parts)
        return cups.generate()["models/intermediate/int_made.sql"]

    of_it = {"expression": "$build_id"}
    assert made(of_it, None).count("{{ covenant_build_id() }}") == 1
    # What compares two builds leaves the column out, whichever part fills it.
    assert cups.tables["int_made"].expected_to_change == ("made_by",)
    table(cups, "int_next", {"cup": "INTEGER", "made_by": "VARCHAR"}, source="int_made")
    with pytest.raises(ContractError, match="made_by takes int_made.made_by, which is the id of"):
        cups.generate()
    (cups.root / "contracts/models/int_next.odcs.yaml").unlink()
    for given in ("$build_id", {"expression": "$build_id || '!'"}):
        with pytest.raises(ContractError, match="source: made_by: .build_id .*stands alone"):
            made(of_it, given)
    with pytest.raises(ContractError, match="source: .build_id .*stands alone"):
        made(of_it, None, filter="shop = $build_id")


def test_a_setting_of_that_name_is_refused(shop: Shop) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(settings={"build_id": {"type": "VARCHAR"}}))
    with pytest.raises(ValueError, match="build_id is covenant's own"):
        _ = shop.project
