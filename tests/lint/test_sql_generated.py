"""Every kind of model that covenant writes passes its own `sql` gate."""

import pytest
import yaml
from conftest import columns, custom
from incremental_shop import ANSWERS, HISTORY, KEY, SALES, contract, furnish
from models import CUPS, table

from covenant.generate import is_generated
from covenant.lint import sql as gate
from covenant.project import SQL_KINDS

DERIVED = {"reason": "sums over many orders", "reviewed": "2026-01-01", "minimumRows": 10}
REASON = "a step that no contract can say"
BY_HAND = {
    **dict.fromkeys(["int_inputs", "int_scored", "int_seen"], "parsing"),
    "int_graded": "package",
}
# What makes the reason of each true.
APART = {
    "int_inputs.sql": (
        "select newest.order_id",
        "select split_part(newest.order_id, '#', 1) as order_id",
    ),
    "int_scored.sql": ("order_id,", "split_part(order_id, '#', 1) as order_id,\n   "),
    "int_seen.sql": ("max(answer)", "max(split_part(answer, '#', 1))"),
    "int_graded.py": ("import pyarrow as pa\n", "import pyarrow as pa\nimport shop.grades\n"),
}
STRICT = {
    "levels": dict.fromkeys(SQL_KINDS, "error"),
    "exceptions": [
        {"kind": "by_hand", "model": name, "what": what, "reason": REASON}
        for name, what in BY_HAND.items()
    ],
}
STRICT_ALONE = {"levels": STRICT["levels"]}
QUALIFIED = (
    "select shop from {{ ref('int_marks') }}\n"
    "qualify rank() over (partition by shop order by day) = 1"
)
FILE = [("catalogSource", ANSWERS), ("member", "file")]
PAPERS = ["paper VARCHAR*", "seen TIMESTAMP*", "day DATE", "status VARCHAR!", "gone BOOLEAN"]
PAPERS.append("amount DECIMAL(18, 2)")
LINES = ["line VARCHAR*", "at TIMESTAMP!", "wide VARCHAR"]


def field(d: dict, column: str, name: str, value: object) -> None:
    custom(columns(d)[column], name, value)


def with_customs(text: str, **given: dict[str, object]) -> str:
    """A contract with customProperties at its columns."""
    d = yaml.safe_load(text)
    for column, customs in given.items():
        for name, value in customs.items():
            field(d, column, name, value)
    return yaml.safe_dump(d, sort_keys=False)


def as_in_the_file(d: dict) -> None:
    """Take out what reads a publisher's text."""
    for column in columns(d).values():
        column.pop("customProperties", None)


def every_kind(shop):
    """The incremental tables and histories of incremental_shop, and what else a contract asks."""
    furnish(shop)
    models = "contracts/models"
    said = {"handwritten": "allow", "sql": STRICT}
    shop.edit("covenant.yaml", lambda c: c.update(said))
    shop.edit("covenant.yaml", lambda c: c["build"].update(packages=["shop"]))
    for name, (plain, taken_apart) in APART.items():
        ((path, text),) = [(p, p.read_text()) for p in shop.project.models_dir.rglob(name)]
        assert plain in text
        path.write_text(text.replace(plain, taken_apart, 1))
    shop.write("contracts/papers.odcs.yaml", contract("papers", PAPERS, *FILE, layer=""))
    lines = contract("lines", LINES, *FILE, ("latestBy", "at"), layer="")
    shop.write("contracts/lines.odcs.yaml", lines)
    fields = {
        "id": ("VARCHAR!", {"sourceField": "paper"}),
        "status": ("VARCHAR*", {"default": "placed"}),
        "gone": ("BOOLEAN*", {"default": False}),
        "seen": "TIMESTAMP*",
    }
    said = {"filter": "seen is not null", "leavesOut": ["day", "amount"]}
    said["latest"] = {"key": ["paper"], "order": ["seen desc", "status asc"]}
    table(shop, "int_open_papers", fields, source="stg_papers", **said)
    # A history of every load, read in full.
    full = ("history", {"from": "snapshots"})
    history = contract("int_full_history", HISTORY, ("source", "stg_orders"), full)
    shop.write(f"{models}/int_full_history.odcs.yaml", history)
    link = {"relationships": [{"to": "int_scored.order_id"}]}
    shop.edit(f"{models}/int_orders.odcs.yaml", lambda d: columns(d)["order_id"].update(link))
    # The columns of another model, by a key, by two keys and by the first day after.
    fees = contract("fees", ["status VARCHAR*", "day DATE*", "fee DECIMAL(18, 2)"], *FILE, layer="")
    shop.write("contracts/fees.odcs.yaml", fees)
    asof = {"model": "stg_fees", "equal": ["status"], "after": "ordered_on", "key": "day"}
    joined = contract(
        "int_joined",
        [KEY, "sum DECIMAL(18, 2)", "next DECIMAL(18, 2)", "state VARCHAR"],
        ("source", "int_orders"),
        ("asofJoin", asof),
        ("filter", "src.amount > 0"),
    )
    shop.write(
        f"{models}/int_joined.odcs.yaml",
        with_customs(
            joined,
            sum={"from": "int_scored.score"},
            next={"from": "stg_fees.fee"},
            state={"expression": "case when src.status = 'cancelled' then 'gone' else 'open' end"},
        ),
    )
    shop.edit(SALES, lambda d: custom(d, "derivedOutput", DERIVED))
    return shop


def test_every_model_that_covenant_writes_passes_the_gate(shop, capsys) -> None:
    every_kind(shop).sync()
    written = {p.stem for p in shop.project.models_dir.rglob("*.sql") if is_generated(p)}
    assert {"stg_papers", "stg_lines", "int_full_history", "int_open_papers"} <= written
    assert {"int_seen_history__loads", "int_order_history__changes", "int_joined"} <= written
    code = gate.run(shop.root)
    assert (capsys.readouterr().out, code) == ("", 0)


@pytest.mark.parametrize("cast", [True, False])
def test_so_do_those_over_files_that_carry_types(shop, capsys, cast) -> None:
    raw = {"read": "typed", "macro": "lake_rows", "cast": cast}
    shop.edit("covenant.yaml", lambda c: (c["raw"].update(raw), c.update(sql=STRICT_ALONE)))
    macro = "{% macro lake_rows(name) %}\nread_parquet('{{ name }}/*.parquet')\n{% endmacro %}\n"
    shop.write("transform/macros/lake_rows.sql", macro)
    shop.edit("contracts/orders.odcs.yaml", as_in_the_file)
    kinds = ["number BIGINT", "at_hour TIME", "text VARCHAR"]
    shop.write("contracts/papers.odcs.yaml", contract("papers", [*PAPERS, *kinds], layer=""))
    lines = contract("lines", LINES, ("latestBy", "at"), layer="")
    shop.write("contracts/lines.odcs.yaml", lines).sync()
    code = gate.run(shop.root)
    assert (capsys.readouterr().out, code) == ("", 0)


def write_cups(cups) -> None:
    """The one model by hand, which the others read."""
    rows = ",\n".join(
        f"    cast(split_part(order_id, '-', {place}) as {kind.rstrip('!*').lower()}) as {name}"
        for place, (name, kind) in enumerate(CUPS.items(), 1)
    )
    cups.write(
        "transform/models/intermediate/int_cups.sql",
        f"select\n{rows}\nfrom {{{{ ref('stg_orders') }}}}\n",
    )


def test_what_every_word_writes_passes_the_sql_gate(cups, capsys) -> None:
    money = "DECIMAL(9, 2)"
    one = {"cup": "INTEGER!"}

    def made(name, fields, **customs):
        table(cups, f"int_{name}", fields, **({"source": "int_cups"} | customs))

    cups.edit("covenant.yaml", lambda d: d.update(sql_functions=["map"]))
    figures = {
        "rows": ("BIGINT", {"measure": {"count": "rows"}}),
        "paid": ("BIGINT", {"measure": {"count": "price"}}),
        "grades": ("BIGINT", {"measure": {"count_distinct": "grade"}}),
        "total": (money, {"measure": {"sum": "price", "where": ["is_hot", "not is_big"]}}),
        "mean": (money, {"measure": {"average": "price"}}),
        "middle": (money, {"measure": {"median": "price"}}),
        "high": ("DOUBLE", {"measure": {"quantile": "price", "at": 0.9}, "default": 0.0}),
        "newest": ("VARCHAR", {"measure": {"last": "grade", "by": ["day", "cup"]}}),
        "oldest": ("VARCHAR", {"measure": {"first": "grade", "by": ["day"]}}),
        # Beside `oldest` by one order, so the model asks whether rows tie (same_row.py).
        "paid_first": (money, {"measure": {"first": "price", "by": ["day"]}}),
        # And of another `where`, which the model asks about in another way.
        "first_paid": (
            money,
            {"measure": {"first": "price", "by": ["day"], "where": ["has price"]}},
        ),
        "hot": ("BOOLEAN", {"measure": {"any": "is_hot"}}),
        "all_hot": ("BOOLEAN", {"measure": {"every": "is_hot"}}),
        "least": (money, {"measure": {"min": "price"}}),
        "most": (money, {"measure": {"max": "price"}}),
    }
    made("figures", {"shop": "VARCHAR!", **figures}, grain=["shop"])
    along = {"column": "price", "per": ["shop"], "by": ["day", "cup"]}
    made(
        "along",
        {
            **one,
            "before": (money, {"previous": along}),
            "then": (money, {"next": along | {"steps": 2}}),
            "over": (money, {"next": {"column": "price", "by": ["cup"]}}),
        },
    )
    marks = {"good": "g", "bad": "b", "best": "g"}
    made(
        "mapped",
        {
            **one,
            "strict": ("VARCHAR", {"sourceField": "grade", "mapped": {"map": marks}}),
            "loose": (
                "VARCHAR",
                {"sourceField": "grade", "mapped": {"map": marks, "otherwise": "x"}},
            ),
            "empty": (
                "VARCHAR",
                {"sourceField": "grade", "mapped": {"map": marks, "otherwise": None}},
            ),
            "partly": (
                "VARCHAR",
                {"sourceField": "grade", "mapped": {"map": marks | {"bad": None}}},
            ),
            "said": ("VARCHAR", {"expression": "concat(partly, '!')"}),
            "pairs": ("MAP(VARCHAR, DOUBLE)", {"expression": "map([grade], [price])"}),
            "usual": ("VARCHAR", {"sourceField": "grade", "default": [{"column": "shop"}, "none"]}),
        },
    )
    made(
        "notes",
        {**one, "place": "INTEGER!", "note": "VARCHAR"},
        elements={"of": "notes", "element": "note", "position": "place"},
    )
    note = ("VARCHAR", {"to": "int_words.note"})
    rows = ("BIGINT", {"from": "int_words.rows", "via": "note"})
    made("words", {"note": "VARCHAR!", "rows": ("BIGINT", {"measure": {"count": "rows"}})},
         source="int_notes", grain=["note"])  # fmt: skip
    listed = {"of": "notes", "element": "note", "position": "place"}
    made("read", {**one, "place": "INTEGER!", "note": note, "rows": rows}, elements=listed)
    order = [
        {"column": "grade", "ranking": ["best", "good"]},
        "day desc",
        "price desc nulls last",
        "cup",
    ]
    made("first", {"shop": "VARCHAR!", "cup": "INTEGER"}, latest={"key": ["shop"], "order": order})
    made("opened", {"shop": "VARCHAR!"}, grain=["shop"])
    dear = ("BOOLEAN", {"expression": "price > 4"})
    first = "row_number() over (partition by shop order by price desc, cup asc) <= 2"
    made("dear", {**one, "is_dear": dear, "is_hot": "BOOLEAN"}, keep=["is_dear", "not is_hot"])
    made("two", {**one, "is_first": ("BOOLEAN", {"expression": first})}, keep=["is_first"])
    any_hot = ("BOOLEAN", {"measure": {"any": "is_hot"}})
    made("hot", {"shop": "VARCHAR!", "is_hot": any_hot}, grain=["shop"], keep=["is_hot"])
    on = {"model": "int_opened", "on": {"shop": "shop"}}
    made(
        "kept",
        {**one, "is_open": ("BOOLEAN", {"matching": on})},
        matching=[on | {"rows": "keep"}],
        filter="price > 1",
    )
    made("dropped", one, matching=[on | {"rows": "drop"}])
    made("paid", {**one, "price": ("DECIMAL(9, 2)", {"default": 0})})
    made(
        "both",
        {**one, "price": money, "mark": "VARCHAR"},
        source=[
            {"model": "int_cups", "values": {"mark": "own"}},
            {"model": "int_along", "columns": {"price": "before"}, "values": {"mark": None}},
            {
                "model": "int_cups",
                "values": {"mark": {"expression": "grade || '!'"}},
                "filter": "price > 3 or is_big",
                "matching": [on | {"rows": "drop"}],
            },
        ],
    )
    styles = {"scope": "VARCHAR!", "shop": "VARCHAR!", "body": "BIGINT"}
    made("styles", styles, source=[
        {"model": "int_figures", "columns": {"body": "rows"}, "values": {"scope": "shop"}},
        {"model": "int_figures", "columns": {"body": "paid"}, "values": {"scope": "all"}},
    ])  # fmt: skip
    of_shop = {"model": "int_styles", "on": {"scope": {"value": "shop"}, "shop": "shop"}}
    of_grade = {"model": "int_styles", "on": {"scope": {"value": "all"}, "shop": "grade"}}
    body = ("BIGINT", {"from": "of_shop.body", "default": [{"from": "of_grade.body"}, 0]})
    made("styled", {**one, "body": body}, joins={"of_shop": of_shop, "of_grade": of_grade})
    made("set", {**one, "grade": ("VARCHAR", {"default": "$usual"})}, filter="day <= $as_of")
    word = {"expression": "tidy_name(grade || shop) || $usual"}
    words = {"expression": "tidy_name(concat(tidy_name(grade), $usual))"}
    ruled = {**one, "word": ("VARCHAR", word), "words": ("VARCHAR", words)}
    made("ruled", ruled, filter="tidy_name(shop) = 'a'")
    text = "trim(lower({{ text }}), {{ in_quotes(var('trimmed')) }})"
    macro = f"{{% macro tidy(text) %}}{text}{{% endmacro %}}"
    quotes = """{% macro in_quotes(text) %}'{{ text | replace("'", "''") }}'{% endmacro %}"""
    cups.write("transform/macros/tidy.sql", f"{macro}\n\n{quotes}\n")
    tidy = {"arguments": ["VARCHAR"], "returns": "VARCHAR", "macro": "tidy"}
    tidy |= {"variables": ["trimmed"], "description": "A name as names are compared"}
    given = {"kind": "by_hand", "model": "int_cups", "what": "parsing", "reason": REASON}
    cups.edit(
        "covenant.yaml",
        lambda d: d.update(
            sql={"levels": STRICT["levels"], "exceptions": [given]},
            rules={"tidy_name": tidy},
            settings={"as_of": {"type": "DATE"}, "usual": {"type": "VARCHAR", "var": "x.usual"}},
        ),
    )
    write_cups(cups)
    cups.sync()
    status = gate.run(cups.root)
    assert status == 0, capsys.readouterr().out


def test_a_latest_whose_rows_may_tie_passes_and_the_same_by_hand_does_not(cups, capsys) -> None:
    table(cups, "int_marks", {"shop": "VARCHAR*", "day": "DATE*"}, source="int_cups")
    fields = {"shop": "VARCHAR!", "day": "DATE*"}
    table(cups, "int_last", fields, source="int_marks", latest={"key": ["shop"], "order": ["day"]})
    given = {"kind": "by_hand", "model": "int_cups", "what": "parsing", "reason": REASON}
    cups.edit("covenant.yaml", lambda d: d.update(sql=STRICT_ALONE | {"exceptions": [given]}))
    write_cups(cups)
    cups.sync()
    assert "rank() over" in next(cups.project.models_dir.rglob("int_last.sql")).read_text()
    code = gate.run(cups.root)
    assert (capsys.readouterr().out, code) == ("", 0)
    macro = f"{{% macro last() %}}\n{QUALIFIED}\n{{% endmacro %}}\n"
    cups.write("transform/macros/last.sql", macro)
    assert gate.run(cups.root) == 1
    assert "`rank()` keeps every row that ties" in capsys.readouterr().out
