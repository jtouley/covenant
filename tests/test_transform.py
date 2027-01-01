"""Rows that a function of the project's own gives (transform.py, callables.py), with real dbt."""

import json
import shutil
from pathlib import Path

import incremental_shop
import pytest
import transform_shop
from builds import HEADER, ask, land, row, served
from conftest import Shop
from incremental_shop import ANSWERS, answers
from transform_shop import LISTS, MODELS, RULES, WORDS

from covenant.build import run
from covenant.build.run import BuildFailed

FIRST = ("A0021", "2026-01-03 10:00:00", "good and strong")
UNSEEN = "zebra-7341"  # what a customer said, which no text of a build may show


@pytest.fixture(scope="module")
def called_once(template, tmp_path_factory):
    root = tmp_path_factory.mktemp("transform") / "shop"
    shutil.copytree(template, root)
    shop = incremental_shop.furnish(Shop(root))
    with pytest.MonkeyPatch.context() as patch:
        transform_shop.package(shop, patch)
        transform_shop.furnish(shop)
        land(shop, shop.sample)
        land(shop, answers(FIRST), "2026-01", ANSWERS)
        run.build(shop.project)
    return root


@pytest.fixture
def made(called_once, tmp_path, monkeypatch) -> Shop:
    """The shop whose functions gave their rows in one build, in full."""
    for name in ("COVENANT_LAKE", "COVENANT_BUILD_PIN", "COVENANT_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    shutil.copytree(called_once, tmp_path / "shop")
    shop = Shop(tmp_path / "shop")
    transform_shop.package(shop, monkeypatch)
    return shop


def worked_out(manifest: run.BuildManifest) -> dict[str, tuple[int, int]]:
    """How many rows of each table that keeps them were kept, and how many given anew."""
    said = {name: manifest.carried[name] for name in MODELS}
    return {name: (one.get("kept", 0), one.get("worked_out", -1)) for name, one in said.items()}


def in_full_too(shop: Shop) -> None:
    given = {name: ask(shop, f"select * from intermediate.{name} order by all") for name in MODELS}
    run.build(shop.project, rebuild=True)
    for name, rows in given.items():
        assert ask(shop, f"select * from intermediate.{name} order by all") == rows


def test_each_function_gives_its_rows(made) -> None:
    of = "select * exclude (input_hash) from intermediate.{} where order_id in ('A0021', 'A0002')"
    marked = ("GOOD AND STRONG", ["good", "and", "strong", None], {"word": "good", "size": 4})
    assert ask(made, of.format("int_marked") + " order by all") == [
        ("A0002", None, [None], None),
        ("A0021", *marked),
    ]
    said = "select said, count(*) from intermediate.int_placed group by 1 order by 1"
    assert ask(made, said) == [("Placed", 7), ("Shipped", 25), (None, 8)]


def test_dbt_knows_what_each_reads_and_whose_code_gave_it(made) -> None:
    record = json.loads(sorted((made.root / "lake/builds").rglob("manifest.json"))[0].read_text())[
        "nodes"
    ]
    nodes = {node["name"]: node for node in record.values() if node["resource_type"] == "model"}
    reads = {
        name: sorted(one.rpartition(".")[2] for one in nodes[name]["depends_on"]["nodes"])
        for name in MODELS
    }
    assert reads == {
        "int_marked": ["int_marked__pending"],
        "int_placed": ["int_placed__pending", "kinds"],
    }
    assert nodes["int_marked"]["config"]["meta"]["callable"] == "shop_rules.rules:marked"


def test_the_same_input_calls_no_function(made) -> None:
    before = served(made)
    run.build(made.project)
    assert served(made) == before, "nothing at all is another, so there is no new build"
    made.write("shop_rules/other.py", "ANYTHING = 1\n")  # which none of the functions reaches
    manifest = run.build(made.project)
    assert served(made) != before
    assert worked_out(manifest) == dict.fromkeys(MODELS, (40, 0))


def test_rows_that_come_change_and_go(made) -> None:
    land(made, answers(("A0002", "2026-02-03 10:00:00", "late")), "2026-02", ANSWERS)
    land(made, HEADER + row("B1") + row("B2", status="returned"), "2026-02")
    assert worked_out(run.build(made.project)) == dict.fromkeys(MODELS, (39, 3))
    in_full_too(made)
    made.write(
        "transform/models/intermediate/int_inputs.sql",
        incremental_shop.INPUTS
        + "where newest.order_id <> 'A0001' and newest.status <> 'returned'\n",
    )
    assert worked_out(run.build(made.project)) == dict.fromkeys(MODELS, (40, 0))
    left = "select count(*) from intermediate.int_marked where order_id in ('A0001', 'B2')"
    assert ask(made, left) == [(0,)]
    in_full_too(made)


def test_a_rule_that_a_function_reaches_has_every_row_given_anew(made) -> None:
    made.write("shop_rules/words.py", WORDS.replace('""', '"VERY "'))
    manifest = run.build(made.project)
    assert {manifest.carried[name]["why"] for name in MODELS} == {"shop_rules/words.py changed"}
    said = "select answer from intermediate.int_marked where order_id = 'A0021'"
    assert ask(made, said) == [("VERY GOOD AND STRONG",)]


def test_a_whole_table_counts_for_every_row_as_far_as_it_is_read(made) -> None:
    made.write("seeds/kinds.csv", LISTS.replace(",2", ",3"))
    assert worked_out(run.build(made.project))["int_placed"] == (40, 0)
    made.write("seeds/kinds.csv", LISTS.replace("Placed", "PLACED"))
    manifest = run.build(made.project)
    assert worked_out(manifest)["int_placed"] == (0, 40)
    assert worked_out(manifest)["int_marked"] == (40, 0)
    said = "select distinct said from intermediate.int_placed order by 1"
    assert ask(made, said) == [("PLACED",), ("Shipped",), (None,)]
    in_full_too(made)


def in_texts(shop: Shop, word: str) -> list[Path]:
    """The files of a build that people and tools read, with this word in them."""
    kinds = {".json", ".log", ".sql", ".yml", ".txt", ".html", ""}
    return [
        path
        for path in shop.root.rglob("*")
        if path.is_file()
        and path.suffix in kinds
        and "raw" not in path.parts  # the publisher's own files
        and word.encode() in path.read_bytes()
    ]


GOOD = 'return {"answer": row["answer"] and LEAD + row["answer"].upper(), "words": [*words, None],'
FAILS = {
    "raises": ("raise ValueError(row)", "raised ValueError in shop_rules.rules, line 10"),
    "stops Python": ("raise SystemExit(row)", "raised SystemExit in shop_rules.rules, line 10"),
    "lacks a column": ('return {"answer": None, "words": []}', "gives no best"),
    "has one more": (
        'return {"answer": None, "words": [], "best": None, row["answer"]: 1}',
        "gives more columns, 1 that its contract does not have",
    ),
    "another type": (
        'return {"answer": row["answer"].encode(), "words": [], "best": None}',
        "gives answer a value that is no string",
    ),
    "another key": (
        'return {"answer": None, "words": [], "best": None, "order_id": row["answer"]}',
        "gives a row another key than its input has",
    ),
    "its own fingerprint": (
        'return {"answer": None, "words": [], "best": None, "input_hash": row["answer"]}',
        "gives more columns, 1 that its contract does not have",
    ),
}


@pytest.mark.parametrize("what", FAILS)
@pytest.mark.subprocess_dbt
def test_a_function_that_fails_halfway_leaves_the_build_in_use(made, what, capfd) -> None:
    """After the rows before it went well, and with nothing of its row in any text."""
    before = served(made)
    bad, told = FAILS[what]
    word = '"-".join(("zebra", "7341"))'  # so that the rules themselves do not show it
    wrong = f'if row["answer"] == {word}:\n        {bad}\n    {GOOD}'
    made.write(
        "shop_rules/rules.py",
        RULES.replace(GOOD, wrong),
    )
    land(made, answers(("A0040", "2026-02-03 10:00:00", UNSEEN)), "2026-02", ANSWERS)
    with pytest.raises(BuildFailed) as failed:
        run.build(made.project)
    printed = "".join(capfd.readouterr())
    assert f"int_marked: shop_rules.rules:marked {told}" in str(failed.value) + printed
    assert UNSEEN not in str(failed.value) + printed
    assert in_texts(made, UNSEEN) == []
    assert served(made) == before
    made.write("shop_rules/rules.py", RULES)
    manifest = run.build(made.project)
    assert worked_out(manifest)["int_marked"] == (39, 1)
    assert manifest.carried["int_marked"]["from"] == before
