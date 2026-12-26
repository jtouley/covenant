"""Each word beside each other one: it gives the rows of SQL by hand, or a message says why not.

WORKS is the table: a word that is not beside another there is refused with it. `part` is one model
of a source of several, `joins` a named join, and `element` one that is a key.
"""

import jinja2
import pytest
from builds import HEADER, ask, land, row, served
from conftest import custom
from incremental_shop import ANY, KEY, MARK, SALES, contract
from models import ROWS, run, table

from covenant.build.run import build

NEW = ("keep", "part", "joins", "element", "rule")
BESIDE = ("grain", "latest", "history", "incremental", "asofJoin", "elements", "matching",
          "setting", *NEW)  # fmt: skip
WORKS = {
    "keep": "grain latest incremental asofJoin elements matching setting keep joins element rule",
    "part": "matching setting part rule",
    "joins": "latest asofJoin elements matching setting keep joins element rule",
    "element": "asofJoin elements matching setting keep joins element rule",
    "rule": "grain latest incremental asofJoin elements matching setting keep part joins element "
    "rule",
}
MORE = {
    "int_styles": "('shop', 'a', 1, 'Sweet'), ('shop', 'b', 1, null), ('all', 'a', 2, 'Rich')) "
    "t(scope, shop, place, body)",
    "int_tastes": "('sour', true), ('sweet', null)) t(word, is_sharp)",
    "int_days": "('a', date '2026-01-02', 'x'), ('b', date '2026-01-05', 'y')) t(shop, day, mark)",
}
RULE = {"arguments": ["VARCHAR"], "returns": "VARCHAR", "macro": "louder",
        "description": "a name, but louder"}  # fmt: skip
SCOPE = {"scope": {"value": "shop"}, "shop": "shop"}
STYLED = {"model": "int_styles", "on": {**SCOPE, "place": {"value": 1}}}
SPREAD = {"of": "notes", "element": "note", "position": "place"}
TEXT = "VARCHAR"
SHARP = ("BOOLEAN", {"from": "int_tastes.is_sharp", "via": "note"})
# What each word puts into a contract: columns, and properties of the table.
SAID: dict[str, tuple[dict, dict]] = {
    "keep": ({"is_ok": ("BOOLEAN", {"expression": "cup <> 2"})}, {"keep": ["is_ok"]}),
    "joins": ({"body": (TEXT, {"from": "styled.body"})}, {"joins": {"styled": STYLED}}),
    "element": ({"sharp": SHARP}, {"elements": SPREAD}),
    "rule": ({"loud": (TEXT, {"expression": "louder(grade)"})}, {}),
    "latest": ({}, {"latest": {"key": ["shop"], "order": ["day desc", "cup desc"]}}),
    "incremental": ({"mark": "VARCHAR*"}, {"incremental": {"fingerprint": "mark"}, "latest":
                    {"key": ["shop"], "order": ["day desc", "cup desc"]}}),
    "history": ({}, {"history": {"from": "snapshots", "seen": "day"}}),
    "asofJoin": ({"then": (TEXT, {"from": "int_days.mark"})}, {"asofJoin":
                 {"model": "int_days", "equal": ["shop"], "on_or_after": "day", "key": "day"}}),
    "elements": ({"note": (TEXT, {"to": "int_tastes.word"}), "place": "INTEGER!"},
                 {"elements": SPREAD}),
    "matching": ({}, {"matching": [{"model": "int_days", "on": {"shop": "shop"}, "rows": "keep"}]}),
    "setting": ({"usual": (TEXT, {"default": "$usual", "sourceField": "grade"})}, {}),
    "grain": ({}, {"grain": ["shop"]}),
}  # fmt: skip
SELECT = {"is_ok": "true", "body": "s.body", "sharp": "t.is_sharp", "loud": "upper(grade) || '!'",
          "then": "d.mark", "usual": "coalesce(grade, 'plain')", "note": "note",
          "place": "place"}  # fmt: skip


@pytest.fixture
def shop_of_all(cups):
    table(cups, "int_styles", {"scope": "VARCHAR!", "shop": "VARCHAR!", "place": "INTEGER!",
                               "body": "VARCHAR"})  # fmt: skip
    table(cups, "int_tastes", {"word": "VARCHAR!", "is_sharp": "BOOLEAN"})
    table(cups, "int_days", {"shop": "VARCHAR!", "day": "DATE!", "mark": "VARCHAR"})
    louder = "{% macro louder(text) %}upper({{ text }}) || '!'{% endmacro %}"
    cups.write("transform/macros/louder.sql", louder)
    kinds = {"usual": {"type": "VARCHAR"}}
    return cups.edit("covenant.yaml", lambda d: d.update(settings=kinds))


def said_by(*asked: str) -> tuple[dict, dict]:
    """The columns and the properties of a table that says all of these."""
    rolled = "grain" in asked
    fields: dict = {"shop": "VARCHAR!"} if rolled or {"latest", "incremental"} & {*asked} else {}
    fields |= {} if rolled else {"cup": "INTEGER!" if not fields else "INTEGER"}
    customs: dict = {"source": "int_cups"}
    if "element" in asked:
        asked = ("elements", *asked)
    for word in asked:
        columns, more = SAID[word]
        fields, customs = fields | columns, customs | more
    if rolled and "is_ok" in fields:
        fields["is_ok"] = ("BOOLEAN", {"expression": "count(*) > 1"})
    if rolled and "loud" in fields:
        fields["loud"] = (TEXT, {"expression": "max(louder(grade))"})
    return fields, customs


def of_parts(*asked: str) -> tuple[dict, dict]:
    """The same of a source of two parts, the second of which holds what is asked for."""
    fields, customs = {"cup": "INTEGER", "said": TEXT}, {}
    second = {"model": "int_cups", "values": {"said": {"expression": "upper(shop)"}},
              "filter": "cup > 2"}  # fmt: skip
    if "rule" in asked:
        second["values"]["said"]["expression"] = "louder(shop)"
    elif "setting" in asked:
        second["values"]["said"] = "$usual"
    elif "matching" in asked:
        second |= SAID["matching"][1]
    for word in {*asked} - {"part", "rule", "setting", "matching"}:
        fields, customs = fields | SAID[word][0], customs | SAID[word][1]
    first = {"model": "int_cups", "columns": {"said": "grade"}}
    return fields, customs | {"source": [first, second]}


def by_hand(asked: set[str], names: list[str]) -> str:
    """The rows that the words ask for, in SQL that no one but this test writes."""
    if "part" in asked:
        return of_parts_by_hand(asked)
    if "grain" in asked:
        loud = ", max(upper(grade) || '!')" if "rule" in asked else ""
        kept = " having count(*) > 1" if "keep" in asked else ""
        return f"select shop{', true' if kept else ''}{loud} from int_cups group by shop{kept}"
    made = {"shop": "c.shop", "cup": "c.cup", "place": "e.place"}
    listed = ", ".join(made.get(name, SELECT.get(name, name)) for name in names)
    held = [sql for word, sql in HELD.items() if word in asked]
    sql = f"select {listed} from {joined_by_hand(asked)} where {' and '.join(['true', *held])}"
    if "latest" in asked:
        sql += " qualify row_number() over (partition by c.shop order by c.day desc, c.cup desc)=1"
    return sql


HELD = {"keep": "c.cup <> 2", "matching": "c.shop in (select shop from int_days)"}


def of_parts_by_hand(asked: set[str]) -> str:
    said = "'plain'" if "setting" in asked else "upper(shop)" + " || '!'" * ("rule" in asked)
    held = " and shop in (select shop from int_days)" if "matching" in asked else ""
    first = "select cup, grade from int_cups union all select"
    return f"{first} cup, {said} from int_cups where cup > 2{held}"


def joined_by_hand(asked: set[str]) -> str:
    joined = "int_cups as c left join int_styles as s on s.scope = 'shop' and s.shop = c.shop"
    joined += " and s.place = 1"
    if "asofJoin" in asked:
        joined += """ join int_days as d on d.day = (select min(o.day) from int_days as o
            where o.shop = c.shop and o.day >= c.day) and d.shop = c.shop"""
    if {"elements", "element"} & asked:
        joined += " cross join unnest(c.notes) with ordinality as e(note, place)"
        joined += " left join int_tastes as t on t.word = e.note"
    return joined


def written(shop, sql: str) -> str:
    macros = "".join(p.read_text() for p in (shop.root / "transform/macros").glob("*.sql"))
    env = jinja2.Environment()  # noqa: S701  # it writes SQL
    env.globals |= {"ref": str, "var": lambda _: "plain"}
    env.globals["covenant_setting"] = lambda value, *_: f"'{value}'"
    return env.from_string(macros + sql).render()


PAIRS = [(new, other) for new in NEW for other in BESIDE if new != other]


@pytest.mark.parametrize(("new", "other"), PAIRS)
def test_a_word_beside_another(shop_of_all, new, other) -> None:
    shop, asked = shop_of_all, {new, other}
    if "rule" in asked:
        shop.edit("covenant.yaml", lambda d: d.update(rules={"louder": RULE}))
    fields, customs = (of_parts if "part" in asked else said_by)(new, other)
    if other == "incremental":
        fingerprinted = {"cup": "INTEGER!", "shop": "VARCHAR*", "day": "DATE*", "grade": TEXT,
                         "mark": "VARCHAR*"}  # fmt: skip
        table(shop, "int_cups", fingerprinted)
    table(shop, "int_made", fields, **customs)
    if other not in WORKS[new].split():
        with pytest.raises(ValueError, match=REFUSED[frozenset(asked)]) as refused:
            shop.generate()
        assert "contracts/models/int_made.odcs.yaml, int_made" in str(refused.value)
        return
    sql = shop.generate()["models/intermediate/int_made.sql"]
    if other == "incremental":
        # Only the rows of the keys that are pending compete; the build with dbt is below.
        assert sql.index("inner join") < sql.index("qualify")
        assert "ref('int_made__pending')" in sql
        return
    given = ROWS | MORE
    found = sorted(run(written(shop, sql), given), key=str)
    assert found == sorted(run(by_hand(asked, list(fields)), given), key=str)
    assert found


ONLY_ROWS = "a table of several sources only puts their rows one below the other"
REFUSED = {
    frozenset({"keep", "history"}): "keep: history decides the rows; use two models",
    frozenset({"joins", "history"}): "joins: history decides the rows; use two models",
    frozenset({"element", "history"}): "elements: history decides the rows; use two models",
    frozenset({"rule", "history"}): "loud: history takes its source's columns as is",
    frozenset({"part", "history"}): "history: " + ONLY_ROWS,
    frozenset({"joins", "grain"}): "joins and grain: a row is joined before rows are grouped",
    frozenset({"element", "grain"}): "elements and grain|elements.*grain",
    frozenset({"element", "latest"}): "elements and latest|elements.*latest",
    frozenset({"element", "incremental"}): "elements.*latest|elements",
    frozenset({"joins", "incremental"}): "body reads another model",
    **{frozenset({"part", word}): f"{word}.*: {ONLY_ROWS}" for word in
       ("grain", "latest", "asofJoin", "elements", "keep", "joins")},
    frozenset({"part", "element"}): "elements, sharp: " + ONLY_ROWS,
    frozenset({"part", "incremental"}): ONLY_ROWS + "|incremental",
}  # fmt: skip


def test_the_words_of_the_matrix_say_the_same_both_ways() -> None:
    for new in NEW:
        for other in set(NEW) - {new}:
            assert (other in WORKS[new].split()) == (new in WORKS[other].split())


def test_a_build_that_goes_on_keeps_and_drops_rows_as_one_in_full(shop) -> None:
    """An order that is sent again may no longer be one that `keep` keeps, or may become one."""
    fields = [KEY, "status VARCHAR", "loud VARCHAR", "is_open BOOLEAN", MARK]
    given = [
        ("source", "stg_orders"), ("latest", {"key": ["order_id"], "order": ["updated_at desc"]}),
        ("incremental", {"fingerprint": "input_hash"}), ("keep", ["is_open"]),
    ]  # fmt: skip
    path = "contracts/models/int_open.odcs.yaml"
    shop.write(path, contract("int_open", fields, *given))

    def says(document) -> None:
        _, _, loud, is_open, _ = document["schema"][0]["properties"]
        custom(loud, "expression", "louder(status)")
        custom(is_open, "expression", "loud <> 'SHIPPED!'")

    shop.edit(path, says)
    for move in ("mayLose", "mayChange"):
        shop.edit(SALES, lambda d, move=move: custom(d, move, ANY))
    shop.edit("covenant.yaml", lambda d: d.update(rules={"louder": RULE}))
    louder = "{% macro louder(text) %}upper({{ text }}) || '!'{% endmacro %}"
    shop.write("transform/macros/louder.sql", louder)
    shop.sync()

    def held() -> list[tuple]:
        return ask(shop, "select order_id, status, loud from intermediate.int_open order by all")

    in_full = """
        select order_id, status, upper(status) || '!' from (
            select * from staging.stg_orders where status is not null and status <> 'shipped'
            qualify row_number() over (partition by order_id order by updated_at desc) = 1)
        order by all"""

    def landed(period: str, **orders: str) -> None:
        rows = (row(order, f"{period}-03", status) for order, status in orders.items())
        land(shop, HEADER + b"".join(rows), period)

    landed("2026-02", O1="placed", O2="shipped", O3="placed")
    build(shop.project)
    assert held() == ask(shop, in_full)
    assert [order for order, *_ in held()] == ["O1", "O3"]
    # Of O1 an older row is left, which keep has compete alone. O3 is sent again as another.
    landed("2026-02", O1="placed", O2="shipped", O3="shipped")
    landed("2026-03", O1="shipped", O2="returned", O4="shipped", O5="returned")
    before = served(shop)
    manifest = build(shop.project)
    assert manifest.carried["int_open"]["from"] == before
    assert held() == ask(shop, in_full)
    assert [order for order, *_ in held()] == ["O1", "O2", "O5"]
