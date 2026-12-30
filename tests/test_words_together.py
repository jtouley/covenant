"""Each word beside each other one: it gives the rows of SQL by hand, or a message says why not.

WORKS is the table: a word that is not beside another there is refused with it. `part` is one model
of a source of several, `joins` a named join, and `element` one that is a key.
"""

import duckdb
import jinja2
import pytest
from builds import HEADER, ask, land, row, served
from conftest import custom
from incremental_shop import ANY, KEY, MARK, SALES, contract
from models import ROWS, run, table

from covenant.build.run import build
from covenant.lint import sql as gate
from covenant.sqlrules import Judge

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
                 {"model": "int_days", "equal": ["shop"], "on_or_after": "day", "key": "day",
                  "unmatched": "drop"}}),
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
    frozenset({"joins", "grain"}): "a row is joined before rows are grouped",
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


# ---------------------------------------------------- what stands below reads what stands above

FLAGS = {
    "int_open": "('a', true), ('b', false)) t(shop, is_open)",
    "int_flags": "('a', date '2026-01-02', true), ('b', date '2026-01-05', null)) "
    "t(shop, day, is_on)",
}
OPENED = {"joins": {"opened": {"model": "int_open", "on": {"shop": "shop"}}}}
NEXT_FLAG = {
    "model": "int_flags",
    "equal": ["shop"],
    "on_or_after": "day",
    "key": "day",
    "unmatched": "drop",
}
IN_A_LIST = {"note": (TEXT, {"to": "int_tastes.word"})}
BY_CUP = {"column": "is_hot", "by": ["cup"]}
# A true or false column of each word: what it says, the properties and columns that go with it.
EACH: dict[str, tuple[dict, dict, dict]] = {
    "sourceField": ({"sourceField": "is_hot"}, {}, {}),
    "default": ({"sourceField": "is_hot", "default": False}, {}, {}),
    "setting": ({"sourceField": "is_hot", "default": "$is_usual"}, {}, {}),
    "joins": ({"from": "opened.is_open"}, OPENED, {}),
    "asofJoin": ({"from": "int_flags.is_on"}, {"asofJoin": NEXT_FLAG}, {}),
    "element": ({"from": "int_tastes.is_sharp", "via": "note"}, {"elements": SPREAD}, IN_A_LIST),
    "previous": ({"previous": BY_CUP}, {}, {}),
    "next": ({"next": BY_CUP, "default": True}, {}, {}),
    "window": ({"expression": "row_number() over (order by src.cup desc) > 1"}, {}, {}),
    "expression": ({"expression": "cup > 1 and not contains(shop, 'b')"}, {}, {}),
    "rule": ({"expression": "louder(shop) = 'A!'"}, {}, {}),
    "mapped": ({"sourceField": "shop", "mapped": {"map": {"a": True, "b": False}}}, {}, {}),
    "mapped or default": (
        {"sourceField": "grade", "default": "$is_usual",
         "mapped": {"map": {"good": True, "best": True, "bad": False}}}, {}, {}),
    "otherwise": (
        {"sourceField": "shop", "mapped": {"map": {"a": True}, "otherwise": None}}, {}, {}),
    "matching": ({"matching": {"model": "int_days", "on": {"day": "day"}}}, {}, {}),
    "matching some": ({"matching": {"model": "int_flags", "on": {"is_on": "is_hot"}}}, {}, {}),
    "matching an element": (
        {"matching": {"model": "int_tastes", "on": {"word": "note"}}}, {"elements": SPREAD},
        IN_A_LIST),
    "measure": ({"measure": {"any": "is_hot"}}, {"grain": ["shop"]}, {}),
    "group": ({"expression": "count(*) > 1"}, {"grain": ["shop"]}, {}),
}  # fmt: skip
# What reads it, and the same over the rows without it.
READERS = {
    "expression": ({"said": (TEXT, {"expression": "concat(it, '!')"})}, {}, "concat(it, '!')", ""),
    "twice": (
        {"said": (TEXT, {"expression": "concat(it, '!')"}),
         "again": (TEXT, {"expression": "coalesce(said, '') || cast(it is null as varchar)"})},
        {}, "concat(it, '!'), concat(it, '!') || cast(it is null as varchar)", ""),
    "keep": ({}, {"keep": ["it"]}, "", "it"),
    "keep not": ({}, {"keep": ["not it"]}, "", "not it"),
    "rule": (
        {"loud": (TEXT, {"expression": "louder(cast(it as varchar))"})}, {},
        "upper(cast(it as varchar)) || '!'", ""),
}  # fmt: skip


@pytest.fixture
def shop_of_flags(shop_of_all):
    shop = shop_of_all
    table(shop, "int_open", {"shop": "VARCHAR!", "is_open": "BOOLEAN"})
    table(shop, "int_flags", {"shop": "VARCHAR!", "day": "DATE!", "is_on": "BOOLEAN"})
    settings = {"is_usual": {"type": "BOOLEAN"}, "usual": {"type": "VARCHAR"}}
    return shop.edit("covenant.yaml", lambda d: d.update(settings=settings))


def of_flags(shop, word: str, columns: dict, properties: dict) -> list[tuple]:
    """The rows of a table with a column `it` of that word, and what is given besides."""
    said, more, beside = EACH[word]
    key = {"shop": "VARCHAR!"} if "grain" in more else {"cup": "INTEGER"}
    placed = {"place": "INTEGER"} if beside else {}
    fields = key | placed | beside | {"it": ("BOOLEAN", said)} | columns
    table(shop, "int_made", fields, source="int_cups", **more, **properties)
    named = {"louder": RULE} if "louder" in str(fields) else {}
    shop.edit("covenant.yaml", lambda d: d.update(rules=named))
    sql = shop.generate()["models/intermediate/int_made.sql"]
    env = sql.replace('covenant_setting(var("is_usual"), "is_usual", "BOOLEAN")', "'true'")
    return sorted(run(written(shop, env), ROWS | MORE | FLAGS), key=str)


@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("word", EACH)
def test_a_column_of_each_word_is_read_below(shop_of_flags, word, reader) -> None:
    shop, (columns, properties, computed, held) = shop_of_flags, READERS[reader]
    if word == "sourceField" and reader.startswith("keep"):
        with pytest.raises(ValueError, match="keep is for columns that this table works out"):
            of_flags(shop, word, columns, properties)
        return
    plain = of_flags(shop, word, {}, {})
    assert len({row[-1] for row in plain}) > 1
    names = [f"c{at}" for at in range(len(plain[0]) - 1)]
    con = duckdb.connect()
    con.execute(f"create table t ({', '.join([*(f'{n} varchar' for n in names), 'it boolean'])})")
    con.executemany(f"insert into t values ({', '.join('?' * len(plain[0]))})", plain)
    wanted = con.execute(
        f"select it{', ' * bool(computed)}{computed} from t{' where ' * bool(held)}{held}"
    ).fetchall()
    found = [row[len(names) :] for row in of_flags(shop, word, columns, properties)]
    assert (found or reader == "keep not") and sorted(found, key=str) == sorted(wanted, key=str)


def test_a_column_that_is_read_below_has_the_name_of_one_of_the_source(shop_of_flags) -> None:
    """The name is the source's there, and `keep` means the table's own."""
    shop = shop_of_flags
    fields = {"cup": "INTEGER!", "is_hot": ("BOOLEAN", EACH["mapped"][0]),
              "is_big": ("BOOLEAN", EACH["matching"][0])}  # fmt: skip
    table(shop, "int_made", fields, source="int_cups", keep=["is_hot", "not is_big"])
    sql = shop.generate()["models/intermediate/int_made.sql"]
    assert sorted(run(sql, ROWS | MORE)) == [(1, True, False), (2, True, False), (3, True, False)]


def test_what_is_worked_out_beside_the_row_passes_the_sql_gate(shop_of_flags) -> None:
    shop, columns = shop_of_flags, {}
    for at, word in enumerate(("mapped", "mapped or default", "matching", "matching some"), 1):
        columns[f"is_{at}"] = ("BOOLEAN", EACH[word][0])
    said = (TEXT, {"expression": "concat(is_1, is_2, is_3, is_4)"})
    table(shop, "int_made", {"cup": "INTEGER!", **columns, "said": said}, source="int_cups")
    written = shop.generate()["models/intermediate/int_made.sql"]
    assert written.count("cross join (") == 1 and written.count("select distinct") == 2
    path = "transform/models/intermediate/int_made.sql"
    shop.write(path, written)
    judge = Judge(shop.project)
    assert not judge.unread
    assert not [f.text for f in judge.findings() if f.model == "int_made"]
    assert not gate._lint(shop.root, "intermediate/int_made.sql")


@pytest.mark.parametrize(
    ("properties", "columns", "why"),
    [
        (
            {},
            {"before": ("BOOLEAN", {"previous": BY_CUP}),
             "seen": ("BOOLEAN", {"expression": "bool_or(before) over (order by src.cup)"})},
            r"seen: DuckDB .*window function calls cannot be nested\). Read before in a",
        ),
        (
            {"grain": ["shop"]},
            {"most": ("INTEGER", {"measure": {"max": "cup"}}),
             "seen": ("INTEGER", {"expression": "sum(most)"})},
            r"seen: DuckDB .*aggregate function calls cannot be nested\). Read most in a",
        ),
    ],
)  # fmt: skip
def test_what_cannot_be_read_below_is_refused(shop_of_flags, properties, columns, why) -> None:
    key = {"shop": "VARCHAR!"} if properties else {"cup": "INTEGER!"}
    table(shop_of_flags, "int_made", key | columns, source="int_cups", **properties)
    with pytest.raises(ValueError, match=why) as refused:
        shop_of_flags.generate()
    assert "contracts/models/int_made.odcs.yaml, int_made: " in str(refused.value)


def test_a_build_with_dbt_reads_such_columns_too(shop) -> None:
    fields = [KEY, "is_open BOOLEAN", "is_there BOOLEAN", "said VARCHAR"]
    path = "contracts/models/int_open.odcs.yaml"
    kept = ("keep", ["is_there", "not is_open"])
    shop.write(path, contract("int_open", fields, ("source", "int_orders"), kept))
    pairs = {"placed": True, "shipped": False, "cancelled": False}

    def says(document) -> None:
        _, is_open, is_there, said = document["schema"][0]["properties"]
        custom(is_open, "sourceField", "status")
        custom(is_open, "mapped", {"map": pairs})
        custom(is_there, "matching", {"model": "stg_orders", "on": {"order_id": "order_id"}})
        custom(said, "expression", "concat(is_there, ' and ', is_open)")

    shop.edit(path, says)
    shop.sync()
    land(shop, HEADER + row("O1") + row("O2", status="shipped") + row("O3", status="cancelled"))
    build(shop.project)
    said = "true and false"
    assert ask(shop, "from intermediate.int_open order by all") == [
        ("O2", False, True, said), ("O3", False, True, said)]  # fmt: skip
