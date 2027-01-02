"""`elements` with `read: json` or `yaml`: a row for each item or key that `at` names, and `key` for
what an item holds. A text that cannot be read is counted by a check."""

import json

import pytest
import yaml
from builds import ask, land
from models import built, run, table

from covenant.build import run as building
from covenant.contracts import ContractError
from covenant.yaml_json import to_json

# ------------------------------------------------------------------ YAML as YAML 1.2 reads it


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("on: off", '{"on":"off"}'),
        ("a: [yes, No, ON]", '{"a":["yes","No","ON"]}'),
        ("a: [true, True, FALSE, null, ~, Null]", '{"a":[true,true,false,null,null,null]}'),
        ("a: [012, -7, +5, 0o17, 0x1F]", '{"a":[12,-7,5,15,31]}'),
        ("a: 1:30", '{"a":"1:30"}'),
        ("a: 1_000", '{"a":"1_000"}'),
        ("a: [1.5, .5, 2e3]", '{"a":[1.5,0.5,2000.0]}'),
        ("a: [.inf, -.inf, .nan]", '{"a":["Infinity","-Infinity","NaN"]}'),
        ("a: 2026-01-02", '{"a":"2026-01-02"}'),
        ("a: '012'\nb: \"true\"\nc: |\n  null\n", '{"a":"012","b":"true","c":"null\\n"}'),
        ("a: 1\na: 2\n", '{"a":1,"a":2}'),
        ("1: a\ntrue: b\n~: c\n", '{"1":"a","true":"b","":"c"}'),
        ("a: &x {k: 1}\nb: *x\n", '{"a":{"k":1},"b":{"k":1}}'),
        ("a: {k: 1}\nb: {<<: {k: 2}}\n", '{"a":{"k":1},"b":{"<<":{"k":2}}}'),
        ("a: 1\n---\nb: 2\n", '[{"a":1},{"b":2}]'),
        ("", "null"),
        ("# only a comment\n", "null"),
        ("é: ü", '{"é":"ü"}'),
        # What json.dumps writes for a character beyond the first plane, and JSON is YAML.
        ('{"a": "\\ud83d\\ude00", "\\ud83d\\ude00": 1}', '{"a":"😀","😀":1}'),
        ("a: !!str 012\nb: !!str null\nc: !!str true\n", '{"a":"012","b":"null","c":"true"}'),
        ('a: !!int "012"\nb: !!bool "true"\n!!str null: 1\n', '{"a":12,"b":true,"null":1}'),
        ("a: 1e999", '{"a":"Infinity"}'),
    ],
)
def test_yaml_as_json(text, said) -> None:
    assert to_json(text) == said


@pytest.mark.parametrize(
    "text",
    [
        "a: [",
        "a: &x [*x]",
        "a: *nothing",
        'a: "\\ud800"',
        '"\\udc00": 1',
        'a: "\\ude00\\ud83d"',
        'a: "\\UFFFFFFFF"',
        "[" * 101 + "]" * 101,
        "[" * 100_000,
        "a: " + "x" * 2_000_000,
        "a: &a [x,x,x,x,x,x,x,x,x,x]\n"
        + "".join(
            f"{n}: &{n} [{','.join(['*' + p] * 10)}]\n"
            for p, n in zip("abcdefg", "bcdefgh", strict=True)
        ),
        "a: &a " + "x" * 100_000 + "\nb: [" + ",".join(["*a"] * 300) + "]",
    ],
    ids=[
        "broken",
        "holds itself",
        "no such anchor",
        "lone high",
        "lone low",
        "pair turned",
        "no such character",
        "deep",
        "very deep",
        "long",
        "aliases",
        "long aliases",
    ],
)
def test_yaml_that_cannot_be_read_is_nothing(text) -> None:
    assert to_json(text) is None


def test_yaml_of_ordinary_files_is_what_pyyaml_reads() -> None:
    """Where the two versions of YAML agree."""
    text = yaml.safe_dump({"a": [1, {"b": None, "c": "d e"}], "f": {"g": 2.5}, "h": []})
    assert json.loads(to_json(text)) == yaml.safe_load(text)


@pytest.mark.parametrize("read", ["json", "yaml"])
def test_surrogates_through_the_function_that_duckdb_calls(files, read) -> None:
    """A pair is its character. A lone half is a text that cannot be read, which stops no query."""
    texts = [r'["\ud83d\ude00"]', r'["\ud800"]', r'{"\udc00": 1}']
    assert spread(files, texts, read=read, at="[*]") == [(0, 1, '"😀"')]


@pytest.mark.parametrize("read", ["yaml", "json"])
def test_deeply_nested_and_very_long_numbers_stop_no_query(files, read) -> None:
    texts = ["[" * 100_000, "[" + "9" * 5_000 + "]"]
    assert {note for note, *_ in spread(files, texts, read=read, at="[*]")} <= {1}


def test_lines_and_matches_take_the_same_letters_as_any_other(files) -> None:
    """A text in DuckDB is UTF-8, so what looks like a surrogate in it is six letters."""
    texts = [r'"\ud800"' + "\U0001f600"]
    assert spread(files, texts, read="lines") == [(0, 1, texts[0])]


# ------------------------------------------------------------------------------ rows

DOC = {
    "jobs": {"one": {"name": "First", "steps": [{"run": "a"}, {"run": "b"}]}, "two": {"steps": []}},
    "repos": [{"hooks": [{"id": "x"}, {"id": "y"}]}, {"hooks": [{"id": "z", "n": 3}]}, {}],
}
TEXTS = [json.dumps(DOC), None, "{}", "[1, 2,]", '{"jobs": {"one": 1, "one": 2}}', "{broken", ""]


def rows() -> dict[str, str]:
    said = (f"({n}, {'null' if t is None else repr(t)})" for n, t in enumerate(TEXTS))
    return {"int_notes": f"{', '.join(said)}) t(note, body)"}


@pytest.fixture
def files(shop):
    table(shop, "int_notes", {"note": "INTEGER!", "body": "VARCHAR"})
    return shop


def spread(files, texts: list[str], **given) -> list[tuple]:
    """The items of these texts, as (which text, place, item)."""
    columns = {"note": "INTEGER!", "place": "INTEGER!", "item": "VARCHAR"}
    given |= {"of": "body", "element": "item", "position": "place"}
    table(files, "int_made", columns, source="int_notes", elements=given)
    files.generate()
    said = ", ".join(f"({n}, '{t}')" for n, t in enumerate(texts))
    return sorted(run(built(files, "int_made"), {"int_notes": f"{said}) t(note, body)"}))


def made(files, fields: dict, **spread) -> list[tuple]:
    given = {"of": "body", "read": "json", "element": "item"} | spread
    columns = {"note": "INTEGER!", "place": "INTEGER!", "item": "VARCHAR"} | fields
    table(files, "int_made", columns, source="int_notes", elements={**given, "position": "place"})
    files.generate()
    return sorted(run(built(files, "int_made"), rows()), key=str)


def test_a_row_for_each_item_of_a_list_with_its_keys_as_columns(files) -> None:
    hook = {
        "id": ("VARCHAR", {"key": {"of": "item", "at": "id"}}),
    }
    table(files, "int_item", {"note": "INTEGER!", "place": "INTEGER!", "item": "VARCHAR"})
    got = made(files, {}, at="repos[*].hooks[*]")
    assert [(n, p, json.loads(i)) for n, p, i in got] == [
        (0, 1, {"id": "x"}),
        (0, 2, {"id": "y"}),
        (0, 3, {"id": "z", "n": 3}),
    ]
    table(files, "int_ids", {"note": "INTEGER!", "place": "INTEGER!", **hook}, source="int_made")
    files.generate()
    said = ", ".join(f"({n}, {p}, {i!r})" for n, p, i in got)
    ids = run(built(files, "int_ids"), {"int_made": f"{said}) t(note, place, item)"})
    assert sorted(ids) == [(0, 1, "x"), (0, 2, "y"), (0, 3, "z")]


def test_a_row_for_each_value_of_a_mapping_with_its_key_also_said_twice(files) -> None:
    got = made(files, {"named": "VARCHAR"}, at="jobs.*", key="named")
    assert [(n, named, p) for n, p, _, named in got] == [
        (0, "one", 1),
        (0, "two", 2),
        (4, "one", 1),
        (4, "one", 2),
    ]


def test_a_list_that_is_the_whole_text(files) -> None:
    assert made(files, {}, at="[*]") == [(3, 1, "1"), (3, 2, "2")]


def test_every_key_and_item(files) -> None:
    got = made(files, {"path": "VARCHAR", "kind": "VARCHAR"}, at="**", path="path", type="kind")
    of_the_list = [(p, i, path, kind) for n, p, i, path, kind in got if n == 3]
    assert [(i, path, kind) for _, i, path, kind in sorted(of_the_list)] == [
        ("1", "$[0]", "UBIGINT"),
        ("2", "$[1]", "UBIGINT"),
    ]
    assert {n for n, *_ in got} == {0, 3, 4}
    for note in (0, 3, 4):
        places = sorted(p for n, p, *_ in got if n == note)
        assert places == list(range(1, len(places) + 1))


@pytest.mark.parametrize(
    ("spread", "said"),
    [
        ({}, "read: json takes at"),
        ({"at": "jobs"}, "at ends in"),
        ({"at": "jobs.'a'[*]"}, "at ends in"),
        ({"at": "**", "pattern": "x"}, "pattern, group, line and lastLine go with read: matches"),
        ({"at": "**", "group": 1}, "pattern, group, line and lastLine go with read: matches"),
        ({"at": "jobs.*", "path": "item"}, "path and type go with at: "),
        ({"at": "repos[*]", "key": "item"}, "is a column of its own"),
        ({"at": "repos[*]", "key": "named"}, "key goes with at: "),
        ({"read": "lines", "at": "a[*]"}, "type and tolerateUnreadable go with"),
    ],
)
def test_what_it_cannot_say_is_refused(files, spread, said) -> None:
    with pytest.raises(ContractError, match=said):
        made(files, {"named": "VARCHAR"}, **spread)


# ------------------------------------------------------------- in a build

BODY = "case when status = 'placed' then 'a: [x, y]' else 'b: 1' end"


def layered(d: dict) -> None:
    """A layer of tables, one that is never stored, and then views."""
    prep = {"dir": "prep", "schema": "prep", "materialized": "table"}
    passing = {"dir": "passing", "schema": "passing", "materialized": "ephemeral"}
    d["layers"]["intermediate"]["materialized"] = "view"
    d["layers"] = {"prep": prep, "passing": passing} | d["layers"]


def with_texts(shop, body: str, filter: str | None = None, read: str = "yaml", **more) -> None:
    land(shop, shop.sample)
    rows_repeat = "the sample sends an order again when its status changes"
    body_ = ("VARCHAR", {"expression": body})
    texts = {"order_id": "VARCHAR", "status": "VARCHAR", "body": body_}
    table(shop, "int_texts", texts, source="stg_orders", layer=more.pop("before", "intermediate"),
          noKey=rows_repeat)  # fmt: skip
    given = {"of": "body", "read": read, "at": "a[*]", "element": "item", "position": "place"}
    columns = {"order_id": "VARCHAR", "place": "BIGINT", "item": "VARCHAR"}
    if tolerated := more.pop("tolerateUnreadable", None):
        given["tolerateUnreadable"] = tolerated
    if filter:
        more["filter"] = filter
    items = {"source": "int_texts", "elements": given, "noKey": rows_repeat}
    table(shop, "int_items", columns, **items, **more)
    shop.sync()


def test_a_build_reads_yaml(shop) -> None:
    with_texts(shop, BODY)
    building.build(shop.project)
    assert {item for (item,) in ask(shop, "select distinct item from intermediate.int_items")} == {
        '"x"',
        '"y"',
    }


BROKEN = "case when status = 'placed' then 'a: [x' else 'a: [x]' end"


def test_a_text_that_cannot_be_read_holds_the_build(shop) -> None:
    with_texts(shop, BROKEN)
    with pytest.raises(building.BuildFailed, match="texts_are_read"):
        building.build(shop.project)


def test_a_json_text_that_cannot_be_read_holds_the_build(shop) -> None:
    body = """case when status = 'placed' then '{"a": [' else '{"a": [1]}' end"""
    with_texts(shop, body, read="json")
    with pytest.raises(building.BuildFailed, match="texts_are_read"):
        building.build(shop.project)


def test_yaml_that_is_never_stored_is_refused(shop) -> None:
    """A view over it would call covenant's function, which only covenant has."""
    shop.edit("covenant.yaml", layered)
    with pytest.raises(ContractError, match="int_items: read: yaml .*a layer that is stored"):
        with_texts(shop, BODY, before="prep", layer="passing")


def test_a_view_over_yaml_is_read_without_covenant(shop) -> None:
    """Where the layer says views, the model that reads the text is a table all the same."""
    shop.edit("covenant.yaml", layered)
    with_texts(shop, BODY, before="prep")
    table(shop, "int_read", {"order_id": "VARCHAR", "item": "VARCHAR"}, source="int_items",
          noKey="the items as they are")  # fmt: skip
    shop.sync()
    building.build(shop.project)
    assert ask(shop, "select count(*) from intermediate.int_read")[0][0] > 0


def test_one_that_is_tolerated_for_a_reason_only_warns(shop) -> None:
    with_texts(shop, BROKEN, tolerateUnreadable="people write these files, and one may be broken")
    said = building.build(shop.project)
    (check,) = [r for r in said.quality if "texts_are_read" in r.model_dump_json()]
    assert (check.status, check.value > 0) == ("warn", True)


FILES = "case when status = 'placed' then 'a: [x]' else 'a title: [' end"


def test_a_text_that_the_filter_leaves_out_is_not_counted(shop) -> None:
    with_texts(shop, FILES, filter="status = 'placed'")
    said = building.build(shop.project)
    (check,) = [r for r in said.quality if "texts_are_read" in r.model_dump_json()]
    assert check.status == "pass"


def test_a_broken_text_that_the_filter_takes_holds_the_build(shop) -> None:
    with_texts(shop, FILES, filter="status <> 'placed'")
    with pytest.raises(building.BuildFailed, match="texts_are_read"):
        building.build(shop.project)


MATCHING = [{"model": "int_texts", "on": {"order_id": "order_id"}, "rows": "keep"}]


@pytest.mark.parametrize(
    ("more", "said"),
    [
        ({"filter": "item <> 'x'"}, "filter of a table that reads json or yaml"),
        ({"matching": MATCHING}, "leaves out texts"),
        ({"filter": "item -> 'id' is not null"}, "filter of a table that reads json or yaml"),
    ],
)
def test_what_would_leave_out_a_text_unseen_by_the_check_is_refused(shop, more, said) -> None:
    with pytest.raises(ContractError, match=said):
        with_texts(shop, FILES, **more)


def test_a_filter_is_judged_before_it_is_run(files, tmp_path) -> None:
    mark = tmp_path / "mark.csv"
    filtered = f"true); copy (select 1) to '{mark}'; select (true"
    columns = {"note": "INTEGER", "item": "VARCHAR"}
    given = {"of": "body", "read": "json", "at": "a[*]", "element": "item"}
    table(files, "int_made", columns, source="int_notes", elements=given, filter=filtered,
          noKey="a row for each item of a text")  # fmt: skip
    with pytest.raises(ValueError):  # noqa: PT011 - whoever refuses it, nothing is written
        files.generate()
    assert not mark.exists()
