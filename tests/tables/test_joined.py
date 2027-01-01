"""A column of a join that SQL reads and the table does not publish, against SQL by hand."""

import pytest
from conftest import custom
from incremental_shop import contract
from models import ROWS, built, run, table

from covenant import words
from covenant.layers import Medallion

SAID = (
    "(1, 'in', true, 7), (2, 'out', false, 7), (4, null, true, null)) t(cup, act, is_sure, shelf)"
)
OF_SAID = {"of_said": {"model": "int_said", "on": {"cup": "cup"}}}
GOES = {"expression": "case of_said.act when 'in' then true when 'out' then false else is_hot end"}


@pytest.fixture
def said(cups):
    table(cups, "int_said", {"cup": "INTEGER!", "act": "VARCHAR", "is_sure": "BOOLEAN",
                             "shelf": "INTEGER"})  # fmt: skip
    return cups


def made(shop, fields: dict, joins: object = OF_SAID, **customs) -> list[tuple]:
    table(shop, "int_made", fields, **({"source": "int_cups", "joins": joins} | customs))
    shop.generate()
    return sorted(run(built(shop, "int_made"), {**ROWS, "int_said": SAID}), key=str)


def refused(shop, why: str, fields: dict, joins: object = OF_SAID, **customs) -> None:
    with pytest.raises(ValueError, match=why):
        made(shop, fields, joins, **customs)


ONE = {"cup": "INTEGER!"}


def test_an_expression_reads_it_and_the_table_does_not_hold_it(said) -> None:
    fields = {**ONE, "goes": ("BOOLEAN", GOES)}
    assert made(said, fields) == [(1, True), (2, False), (3, False), (4, None)]
    sql = built(said, "int_made")
    assert "of_said" not in sql.partition("from")[2] and sql.count("join") == 1
    assert made(said, fields, keep=["goes"]) == [(1, True)]


def test_wherever_a_column_holds_sql(said) -> None:
    said.write("transform/macros/loud.sql", "{% macro loud(x) %}upper({{ x }}){% endmacro %}")
    rule = {"arguments": ["VARCHAR"], "returns": "VARCHAR", "macro": "loud", "description": "Loud"}
    said.edit("covenant.yaml", lambda d: d.update(
        rules={"loud": rule | {"description": "a text in capitals"}},
        settings={"usual": {"type": "VARCHAR"}}))  # fmt: skip
    table(said, "int_made", {
        **ONE,
        "word": ("VARCHAR", {"expression": "loud(of_said.act)", "default": "none"}),
        "pair": ("VARCHAR", {"expression": "OF_SAID.act || 'é of_said.a' || \"of_said\".\"act\""}),
        "is_usual": ("BOOLEAN", {"expression": "of_said.act = $usual"}),
        "below": ("VARCHAR", {"expression": "pair || of_said.shelf"}),
        "act": ("VARCHAR", {"from": "of_said.act"}),
    }, source="int_cups", joins=OF_SAID)  # fmt: skip
    sql = said.generate()["models/intermediate/int_made.sql"]
    assert """{{ loud('j1."__j1_act"') }}""" in sql
    assert sql.count("left join") == 1
    sql = sql.replace("""{{ loud('j1."__j1_act"') }}""", 'upper(j1."__j1_act")')
    sql = sql.replace('{{ covenant_setting(var("usual"), "usual", "VARCHAR") }}', "'in'")
    assert run(sql, {**ROWS, "int_said": SAID})[0] == (
        1, "IN", "iné of_said.ain", True, "iné of_said.ain7", "in"
    )  # fmt: skip


def test_a_filter_reads_it_and_the_table_does_not_hold_it(said) -> None:
    assert made(said, ONE, filter="of_said.shelf > cup and of_said.act = 'in'") == [(1,)]
    assert made(said, ONE, filter="of_said.act is null or price > 2") == [(2,), (3,), (4,)]
    sql = built(said, "int_made")
    assert sql.index("left join") < sql.index("where")
    # Before the rows are grouped, and before one of them is the latest.
    count = {"shop": "VARCHAR!", "n": ("BIGINT", {"measure": {"count": "rows"}})}
    assert made(said, count, filter="of_said.is_sure", grain=["shop"]) == [("a", 1), ("b", 1)]
    latest = {"key": ["shop"], "order": ["cup desc"]}
    fields = {"shop": "VARCHAR!", "cup": "INTEGER"}
    assert made(said, fields, filter="of_said.shelf = 7", latest=latest) == [("a", 2)]
    assert "int_said" in words.models(said.tables["int_made"])


def test_a_group_counts_by_the_rows_of_the_join(said) -> None:
    fields = {
        "shop": "VARCHAR!",
        "sure": ("BIGINT", {"measure": {"count": "rows", "where": ["of_said.is_sure"]}}),
        "hot": (
            "BIGINT",
            {"measure": {"count": "rows", "where": ["is_hot", "not of_said.is_sure"]}},
        ),
        "spent": ("DECIMAL(9, 2)", {"measure": {"sum": "price", "where": "of_said.is_sure"}}),
        "shelves": ("BIGINT", {"expression": "count(distinct of_said.shelf)"}),
    }
    assert made(said, fields, grain=["shop"]) == [("a", 1, 1, 2, 1), ("b", 1, 0, 5, 0)]
    kept_in = {"count": "rows", "where": {"of_said.act": "in", "shop": "a"}}
    paid = {"sum": "price", "where": {"of_said.shelf": 7}}
    fields = {
        "shop": "VARCHAR!",
        "kept_in": ("BIGINT", {"measure": kept_in}),
        "paid": ("DECIMAL(9, 2)", {"measure": paid}),
    }
    assert made(said, fields, grain=["shop"]) == [("a", 1, 5), ("b", 0, None)]
    assert built(said, "int_made").count("left join") == 1


@pytest.mark.parametrize(
    ("where", "why"),
    [
        ({"of_said.act": 7}, "of_said.act|act: 7 is no VARCHAR"),
        ({"of_said.shelf": "in"}, "shelf: 'in' is no INTEGER"),
        ({"of_said.acts": "in"}, "int_said has no column acts"),
        ({"of_other.act": "in"}, "this table has no join of_other"),
        ({"of_said.is_sure": True}, "is_sure is true or false, so its name says it"),
        ({"of_said.act": None}, "an empty value equals none"),
    ],
)
def test_a_value_of_the_join_is_one_that_its_column_may_hold(said, where, why) -> None:
    fields = {"shop": "VARCHAR!", "n": ("BIGINT", {"measure": {"count": "rows", "where": where}})}
    refused(said, why, fields, grain=["shop"])


def test_a_key_that_a_contract_declares_has_one_name_in_a_table(cups) -> None:
    table(cups, "int_shops", {"shop": "VARCHAR!", "city": "VARCHAR", "size": "INTEGER"})
    path = "contracts/models/int_cups.odcs.yaml"
    cups.edit(path, lambda d: d["schema"][0]["properties"][1].update(
        relationships=[{"to": "int_shops.shop"}]))  # fmt: skip
    joins = {"of_shop": {"model": "int_shops", "on": {"shop": "shop"}}}
    size = ("INTEGER", {"expression": "of_shop.size + 1"})
    table(cups, "int_made", {**ONE, "size": size, "city": ("VARCHAR", {"from": "of_shop.city"})},
          source="int_cups", joins=joins)  # fmt: skip
    rows = {**ROWS, "int_shops": "('a', 'Rome', 3)) t(shop, city, size)"}
    assert (1, 4, "Rome") in run(built(cups, "int_made"), rows)
    city = ("VARCHAR", {"from": "int_shops.city"})
    refused(cups, r"of_shop is that key of int_shops, so put of_shop.<column> in place of int_sho",
            {**ONE, "size": size, "city": city}, joins)  # fmt: skip
    refused(cups, "declare that key, and no SQL reads the join. Take it out, and put from",
            {**ONE, "city": ("VARCHAR", {"from": "of_shop.city"})}, joins)  # fmt: skip


@pytest.mark.parametrize(
    ("fields", "customs", "why"),
    [
        ({"act": ("VARCHAR", {"expression": "of_said.act"})}, {}, "put from: of_said.act"),
        ({}, {"filter": "of_said.acts = 'in'"}, "int_said has no column acts"),
        ({}, {"filter": "max(of_said.shelf) > 1"}, "max|aggregate"),
        ({"n": ("INTEGER", {"expression": "of_said.shelves + 1"})}, {}, "int_said has no column"),
        ({"n": ("INTEGER", {"expression": "of_other.shelf + 1"})}, {}, "of_other"),
        ({"n": ("DOUBLE", {"expression": "round(of_said.shelf / 3, 1)"})}, {}, "rounds a DOUBLE"),
        ({"n": ("BIGINT", {"expression": "loud(of_said.act)"})}, {}, "loud is not on the list"),
    ],
)  # fmt: skip
def test_what_says_nothing_or_is_not_there_is_refused(said, fields, customs, why) -> None:
    refused(said, why, {**ONE, **fields}, **customs)


@pytest.mark.parametrize("rule", ["of_said.act", "of_other.is_sure", "of_said.is_it"])
def test_a_figure_is_of_rows_by_true_or_false_columns(said, rule) -> None:
    count = {"measure": {"count": "rows", "where": [rule]}}
    fields = {"shop": "VARCHAR!", "n": ("BIGINT", count)}
    refused(said, "where names true or false columns, of the source or|has no column is_it", fields,
            grain=["shop"], joins=OF_SAID)  # fmt: skip


def test_a_name_of_the_source_is_no_name_of_a_join(said) -> None:
    joins = {"notes": OF_SAID["of_said"]}
    n = ("INTEGER", {"expression": "notes.shelf + 1"})
    refused(said, "SQL would read notes as something else; give the join another", {**ONE, "n": n},
            joins)  # fmt: skip


def test_the_layers_and_the_kept_rows_know_the_model(said) -> None:
    def layered(document) -> None:
        document["layering"] = "enforce"

    said.edit("covenant.yaml", layered)
    path = "contracts/models/int_said.odcs.yaml"
    said.edit(path, lambda d: d["customProperties"][0].update(value="marts"))
    table(said, "int_made", {**ONE, "goes": ("BOOLEAN", GOES)}, source="int_cups", joins=OF_SAID)
    assert any("int_said" in problem for problem in Medallion(said.project, said.tables).problems())


@pytest.mark.parametrize("word", ["filter", "said"])
def test_a_table_that_keeps_its_rows_reads_no_join(shop, word) -> None:
    fields = ["order_id VARCHAR*", "said BOOLEAN", "input_hash VARCHAR!"]
    of_sale = {"of_sale": {"model": "int_orders", "on": {"order_id": "order_id"}}}
    given = [
        ("source", "stg_orders"),
        ("latest", {"key": ["order_id"], "order": ["updated_at desc"]}),
        ("incremental", {"fingerprint": "input_hash"}),
        ("joins", of_sale),
        ("filter", "of_sale.amount > 1" if word == "filter" else "true"),
    ]
    path = "contracts/models/int_kept.odcs.yaml"
    shop.write(path, contract("int_kept", fields, *given))
    asked = "of_sale.amount > 1" if word == "said" else "true"
    shop.edit(path, lambda d: custom(d["schema"][0]["properties"][1], "expression", asked))
    with pytest.raises(ValueError, match=f"incremental: {word} reads another model than the so"):
        shop.generate()


@pytest.mark.parametrize(
    "asked",
    [["of_said.is_sure"], "not of_said.is_sure", ["has of_said.act"], {"of_said.act": "in"}],
)
def test_the_where_of_a_measure_reads_the_model_of_the_join(said, asked) -> None:
    said.edit("covenant.yaml", lambda d: d.update(layering="enforce"))
    path = "contracts/models/int_said.odcs.yaml"
    said.edit(path, lambda d: d["customProperties"][0].update(value="marts"))
    count = ("BIGINT", {"measure": {"count": "rows", "where": asked}})
    fields = {"shop": "VARCHAR!", "n": count}
    table(said, "int_made", fields, source="int_cups", joins=OF_SAID, grain=["shop"])
    assert set(words.models(said.tables["int_made"])) == {"int_said"}
    assert any("int_said" in problem for problem in Medallion(said.project, said.tables).problems())
