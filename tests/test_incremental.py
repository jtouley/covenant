"""Silver that keeps the rows whose input is as it was. With real dbt: each build that carried rows
is built again in full, and has to be the same, table by table."""

import os
import random
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

import duckdb
import pytest
from builds import HEADER, KEPT, SERVED, ask, land, pushed, row, served
from conftest import Api, Shop, custom
from incremental_shop import ANSWERS, IN_PYTHON, IN_SQL, answers, furnish

from covenant.build import run
from covenant.build.carry import describe
from covenant.build.run import BuildFailed
from covenant.lake import ingest, remote, store
from covenant.lake.huggingface import HuggingFace
from covenant.lake.landing import landings
from covenant.lake.sources import context, load_catalog
from covenant.project import Dataset, Export

MACROS, MODELS = "transform/macros", "transform/models/intermediate"
SCORED, GRADED = f"{MODELS}/int_scored.sql", f"{MODELS}/int_graded.py"
ALL = {"int_scored", "int_graded", "int_orders", "int_order_history", "int_seen_history"}
FIRST = ("A0021", "2026-01-03 10:00:00", "good")
MORE = ("A0021", "2026-02-03 11:00:00", "better")


@pytest.fixture(scope="module")
def furnished_once(template, tmp_path_factory):
    root = tmp_path_factory.mktemp("incremental") / "shop"
    shutil.copytree(template, root)
    shop = furnish(Shop(root))
    land(shop, shop.sample)
    land(shop, answers(FIRST), "2026-01", ANSWERS)
    run.build(shop.project)
    return root


@pytest.fixture
def silver(furnished_once, tmp_path, monkeypatch) -> Shop:
    """The furnished shop with one build, in full."""
    for name in ("COVENANT_LAKE", "COVENANT_BUILD_PIN", "COVENANT_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    shutil.copytree(furnished_once, tmp_path / "shop")
    return Shop(tmp_path / "shop")


def carried(manifest: run.BuildManifest) -> set[str]:
    print(*describe(manifest.carried), sep="\n")  # shown where a test fails
    return {name for name, said in manifest.carried.items() if said["from"]}


def why(manifest: run.BuildManifest, name: str = "int_scored") -> str:
    return str(manifest.carried[name].get("why"))


def in_full_too(shop: Shop) -> None:
    """Work the build in use out in full, and hold it to that: each table to its digest, and not
    only as far as covenant asks of two builds."""
    build_id = str(served(shop))
    given = run.read_manifest(shop.project.lake(), build_id).outputs
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(run, "_differing", lambda passed, given, again: _unlike(passed, again))
        assert run.build(shop.project, rebuild=True).outputs == given


def _unlike(passed: run.BuildManifest, again: run.BuildManifest) -> list[str]:
    old, new = passed.outputs["tables"], again.outputs["tables"]
    return [name for name in {**old, **new} if old.get(name) != new.get(name)] or ["the rest"]


def test_only_what_changed_is_worked_out(silver) -> None:
    before = served(silver)
    land(silver, answers(("A0002", "2026-02-03 10:00:00", "late"), MORE), "2026-02", ANSWERS)
    land(silver, HEADER + row("B1"), "2026-02")
    manifest = run.build(silver.project)
    assert carried(manifest) == ALL
    assert manifest.carried["int_scored"] == {"from": before, "kept": 38, "worked_out": 3}
    assert manifest.carried["int_orders"] == {"from": before, "kept": 40, "worked_out": 1}
    assert f"int_scored: 38 rows kept from {before}, 3 worked out" in describe(manifest.carried)
    kinds = "select _change_type, count(*) from intermediate.{}__changes group by 1 order by 1"
    assert ask(silver, kinds.format("int_graded")) == [
        *(("insert", 1), ("update_postimage", 2), ("update_preimage", 2)),
    ]
    assert ask(silver, kinds.format("int_seen_history")) == [
        *(("insert", 2), ("update_postimage", 1), ("update_preimage", 1)),
    ]
    was = "select answer from intermediate.int_graded__changes where order_id = 'A0021' and "
    assert ask(silver, was + "_change_type = 'update_preimage'") == [("GOOD",)]
    in_full_too(silver)


def test_a_file_that_is_sent_again_moves_only_the_rows_that_differ(silver) -> None:
    """Staging names the file of each row, and every row of this one came with another."""
    before = served(silver)
    land(silver, silver.sample.replace(b"163.91", b"160.00"), "2026-01")
    manifest = run.build(silver.project)
    assert manifest.carried["int_orders"] == {"from": before, "kept": 39, "worked_out": 1}
    assert manifest.carried["int_scored"] == {"from": before, "kept": 39, "worked_out": 1}


def test_a_filter_for_the_newest_rows_would_have_been_wrong(silver) -> None:
    """An answer comes later for an older order. The filter that dbt's documentation shows takes
    the rows that are newer than the table's newest, and so leaves the older order as it was."""
    given = "select order_id, answer from main.int_inputs"
    held = dict(ask(silver, given))
    ((newest,),) = ask(silver, "select max(ordered_on) from intermediate.int_scored")
    land(silver, answers(("A0002", "2026-02-03 10:00:00", "late")), "2026-02", ANSWERS)
    land(silver, HEADER + row("B1"), "2026-02")
    run.build(silver.project)
    now = dict(ask(silver, given))
    by_date = held | dict(ask(silver, f"{given} where ordered_on > date '{newest}'"))
    assert {k for k in now if by_date[k] != now[k]} == {"A0002"}
    assert dict(ask(silver, "select order_id, answer from intermediate.int_scored")) == now


# --------------------------------------------------------------- many sequences


def land_anyway(shop: Shop, content: bytes, month: str, source: str = "shop-orders") -> None:
    try:
        land(shop, content, month, source)
    except ingest.Refused:  # it lost most of its rows, which the owner takes
        ctx = context(shop.project, load_catalog(shop.project)[source], shop.tables)
        ingest.reparse(ctx, list(landings(ctx.lake, source))[-1][0], accept_drop="a test")


class Lake:
    """What a shop's publisher and its customers do, at random, and what a person does to it."""

    def __init__(self, shop: Shop, seed: int) -> None:
        self.shop, self.chance = shop, random.Random(seed)  # noqa: S311
        sent = [line.split(",") for line in shop.sample.decode().splitlines()[1:]]
        # Each month's rows, by the order and when it took its status.
        self.orders = {"2026-01": {(o, at): (day, s, a) for o, day, s, a, at in sent}}
        self.answers: dict[str, dict[tuple[str, str], str]] = {}
        self.aside: list[tuple[str, str]] = []

    def step(self) -> None:
        ways = [self._orders, self._answers, self._aside, self._back, self._edit]
        for way in self.chance.sample(ways, k=3):
            way()

    def _moment(self, month: str) -> str:
        c = self.chance
        return f"{month}-{c.randint(1, 28):02} {c.randint(0, 23):02}:00:00"

    def _orders(self) -> None:
        """A month's file, new or sent again: some rows are gone, some other, some new or back."""
        month = self.chance.choice(["2026-01", "2026-02", "2026-03"])
        rows = self.orders.setdefault(month, {})
        for key in list(rows):
            if self.chance.random() < 0.15:
                del rows[key]
            elif self.chance.random() < 0.15:
                rows[key] = (rows[key][0], *self._state())
        for _ in range(self.chance.randint(3, 25)):
            key = (f"C{self.chance.randint(1, 40):03}", self._moment(month))
            rows[key] = (key[1][:10], *self._state())
        lines = [f"{o},{d},{s},{a},{at}\n" for (o, at), (d, s, a) in rows.items()]
        self.chance.shuffle(lines)
        land_anyway(self.shop, HEADER + "".join(lines).encode(), month)

    def _state(self) -> tuple[str, str]:
        return self.chance.choice(["placed", "shipped"]), f"{self.chance.randint(1, 9)}.50"

    def _answers(self) -> None:
        month = self.chance.choice(["2026-01", "2026-02", "2026-03"])
        given = self.answers.setdefault(month, {})
        for key in list(given):
            if self.chance.random() < 0.2:
                del given[key]
        for _ in range(self.chance.randint(1, 12)):
            who = self.chance.choice(["A0021", "A0002", f"C{self.chance.randint(1, 40):03}"])
            # An empty answer, the same one from several, and one that is a word for nothing.
            given[who, self._moment(month)] = self.chance.choice(
                ["", "same", "same ", "NULL", "ça, va"]
            )
        rows = [
            (who, at, f'"{said}"' if "," in said else said) for (who, at), said in given.items()
        ]
        land_anyway(self.shop, answers(*rows), month, ANSWERS)

    def _aside(self) -> None:
        """Somebody sets a load aside, but never the last of its source."""
        lake, source = self.shop.project.lake(), self.chance.choice(["shop-orders", ANSWERS])
        there = [load.dataset_version for load in store.manifests(lake, source)]
        if len(there) > 1:
            one = self.chance.choice(there)
            store.decide(lake, source, one, "reject", "a test")
            self.aside.append((source, one))

    def _back(self) -> None:
        """Somebody takes a load back in, which then comes out of its order."""
        if self.aside:
            source, one = self.aside.pop(self.chance.randrange(len(self.aside)))
            store.decide(self.shop.project.lake(), source, one, "accept", "a test")

    def _edit(self) -> None:
        if self.chance.random() < 0.3:
            text = IN_SQL.replace("* amount", f"* amount * {self.chance.randint(2, 9)}")
            self.shop.write(SCORED, text)


@pytest.mark.parametrize("seed", [1, 2])
def test_a_build_that_carried_rows_is_the_build_in_full(silver, seed) -> None:
    lake, kept = Lake(silver, seed), Counter()
    for _ in range(5):
        lake.step()
        manifest = run.build(silver.project)
        kept.update(carried(manifest))
        in_full_too(silver)
    assert kept.keys() == ALL  # else nothing was tried


def test_a_load_that_holds_a_part_of_its_table_is_refused(silver) -> None:
    """The versions that were kept say how many rows there were."""
    part = silver.sample.splitlines(keepends=True)[:3]
    land_anyway(silver, b"".join(part), "2026-01")
    with pytest.raises(BuildFailed, match="int_order_history.rows_ended_at_once: No load of"):
        run.build(silver.project)
    land(silver, silver.sample.replace(b"163.91", b"160.00"), "2026-01")
    with pytest.raises(BuildFailed, match="int_order_history.rows_ended_at_once: No load of"):
        run.build(silver.project)


# ------------------------------------------------- when nothing may be carried


def with_package(shop: Shop, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Have the builds hash a package of the shop's own, which they can import."""
    shop.write(f"{name}/__init__.py", "")
    monkeypatch.syspath_prepend(shop.root)
    monkeypatch.setenv("PYTHONPATH", str(shop.root))
    shop.edit("covenant.yaml", lambda c: c.setdefault("build", {}).update(packages=[name]))


def test_a_clock_in_a_package_is_found_by_building_it_again(silver, monkeypatch) -> None:
    """Its own import of `time` is refused before anything is built; what it calls is not read."""
    with_package(silver, monkeypatch, "silver_clock")
    silver.write("silver_clock/ticks.py", "import time\n\ndef tick():\n    return time.time_ns()")
    clock = f"from silver_clock.ticks import tick\n{IN_PYTHON}"
    silver.write(GRADED, clock.replace("answer and answer.upper()", "str(tick())"))
    run.build(silver.project)
    land(silver, HEADER + row("B1"), "2026-02")
    assert "int_graded" in carried(run.build(silver.project))
    with pytest.raises(BuildFailed, match=r"int_graded.*kept rows of an earlier build"):
        run.build(silver.project, rebuild=True)


def test_what_a_macro_reads_is_found_in_the_record_of_dbt(silver) -> None:
    """A text does not show it: dbt works out the name of the model, and the SQL of the macro."""
    before = served(silver)
    silver.write(f"{MODELS}/int_rates.sql", "select 1 as rate, 'a day' as given")
    macros = "{% macro table_of(name) %}{{ ref(name) }}{% endmacro %}\n"
    macros += "{% macro called(name) %}{{ name }}(){% endmacro %}"
    silver.write(f"{MACROS}/rates.sql", macros)
    more = "cross join {{ table_of('int_rates') }} as r where {{ called('now') }} is not null"
    silver.write(SCORED, IN_SQL + more)
    with pytest.raises(BuildFailed) as failed:
        run.build(silver.project)
    assert "int_scored reads int_rates beside its input. A row is kept" in str(failed.value)
    assert "int_scored calls now. A row is kept" in str(failed.value)
    assert served(silver) == before


@pytest.mark.subprocess_dbt
def test_a_function_of_a_plugin_counts_for_a_model_in_sql(silver, monkeypatch) -> None:
    with_package(silver, monkeypatch, "silver_words")
    code = (
        "from dbt.adapters.duckdb.plugins import BasePlugin\n\n\n"
        "class Plugin(BasePlugin):\n"
        "    def configure_connection(self, conn):\n"
        "        conn.execute(\"create or replace macro said(x) as x || '{}'\")\n"
    )
    silver.write("silver_words/plugin.py", code.format("!"))
    plugin = {"module": "silver_words.plugin", "alias": "silver_words"}
    local = "transform/profiles.yml"
    silver.edit(local, lambda p: p["shop"]["outputs"]["local"]["plugins"].append(plugin))
    silver.write(SCORED, IN_SQL.replace(", answer,", ", said(answer) as answer,"))
    run.build(silver.project)
    asked = "select distinct answer from intermediate.int_scored where answer is not null"
    assert ask(silver, asked) == [("good!",)]
    silver.write("silver_words/plugin.py", code.format("?"))
    manifest = run.build(silver.project)
    assert carried(manifest) == ALL - {"int_scored"}
    assert why(manifest) == "silver_words/plugin.py changed"
    assert ask(silver, asked) == [("good?",)]


def test_rows_that_say_another_input_and_models_that_read_the_feed_are_refused(silver) -> None:
    silver.write(SCORED, IN_SQL.replace("input_hash", "md5(input_hash) as input_hash"))
    more = "select * from {{ ref('int_scored__changes') }}"
    silver.write("transform/models/intermediate/int_more.sql", more)
    # A test too: it could pass in one build and fail in another of the same inputs.
    silver.write("transform/tests/no_more.sql", f"{more} where _change_type is null")
    with pytest.raises(BuildFailed) as failed:
        run.build(silver.project)
    assert "int_more reads int_scored__changes, which says what this build" in str(failed.value)
    assert "no_more reads int_scored__changes" in str(failed.value)
    assert "int_scored holds rows whose input_hash or key is not that of" in str(failed.value)


def test_other_code_of_the_model_has_its_table_worked_out_in_full(silver) -> None:
    land(silver, HEADER + row("B1"), "2026-02")
    silver.write(SCORED, IN_SQL.replace("* amount", "* amount * 2"))
    # Other models, macros that no one calls and pages of documentation have no part in any row.
    silver.write(f"{MODELS}/int_extra.sql", "select 1 as one")
    silver.write(f"{MACROS}/extra.sql", "{% macro extra() %}1{% endmacro %}")
    silver.write("transform/models/extra.md", "{% docs extra %}Words.{% enddocs %}")
    manifest = run.build(silver.project)
    assert carried(manifest) == ALL - {"int_scored"}
    assert why(manifest) == f"{SCORED} changed"


def test_a_python_model_counts_the_modules_it_reaches(silver, monkeypatch) -> None:
    with_package(silver, monkeypatch, "silver_kit")
    for name in ("loud", "apart"):
        silver.write(f"silver_kit/{name}.py", "")
    silver.write("silver_kit/words.py", "from .loud import louder")
    silver.write("silver_kit/loud.py", "def louder(word):\n    return word and word.upper()")
    model = IN_PYTHON.replace("answer and answer.upper()", "louder(answer)")
    silver.write(GRADED, f"from silver_kit.words import louder\n{model}")
    assert carried(run.build(silver.project)) == set()  # covenant.yaml is another
    silver.write("silver_kit/apart.py", "A = 1")
    assert carried(run.build(silver.project)) == ALL - {"int_scored"}
    silver.write("silver_kit/loud.py", "def louder(word):\n    return word and word.lower()")
    manifest = run.build(silver.project)
    # Nothing tells which of them gives DuckDB a function, so all count for a model in SQL.
    assert carried(manifest) == ALL - {"int_graded", "int_scored"}
    assert why(manifest, "int_graded") == "silver_kit/loud.py changed"
    in_full_too(silver)


def test_a_build_that_was_damaged_since_is_not_gone_on_from(silver) -> None:
    directory = silver.project.lake() / "builds" / str(served(silver))
    file = directory / "warehouse.duckdb"
    file.chmod(0o644)
    with duckdb.connect(str(file)) as con:
        con.execute("update intermediate.int_scored set score = 0 where order_id = 'A0021'")
    land(silver, HEADER + row("B1"), "2026-02")
    manifest = run.build(silver.project)
    assert carried(manifest) == ALL - {"int_scored"}
    assert "is not what" in why(manifest)
    in_full_too(silver)


def test_dbt_by_hand_works_everything_out_each_time(silver, tmp_path) -> None:
    env = dict(os.environ, COVENANT_WAREHOUSE=str(tmp_path / "own.duckdb"))
    run_dbt = "import sys; from dbt.cli.main import cli; sys.exit(cli())"
    asked = [sys.executable, "-c", run_dbt, "--quiet", "build", "--profiles-dir", "."]
    names = sorted(ALL)
    counts = "select " + ", ".join(f"(select count(*) from intermediate.{n})" for n in names)

    def rows() -> dict[str, int]:
        subprocess.run(asked, cwd=silver.root / "transform", env=env, check=True)
        with duckdb.connect(str(tmp_path / "own.duckdb"), read_only=True) as con:
            return dict(zip(names, con.execute(counts).fetchall()[0], strict=True))

    before = rows()
    land(silver, HEADER + row("B1"), "2026-02")
    assert rows() == {n: k + (n != "int_seen_history") for n, k in before.items()}


# ------------------------------------------------------- on another machine


def start_elsewhere(shop: Shop, lake: Path, monkeypatch) -> Path:
    """Pull what this machine pushed into a lake that is empty, where the publisher's files land
    as they did here. The folder of the build that came."""
    remote.pull(pushed(shop), lake, KEPT, SERVED)
    for source in ("landing", "manifests", "raw"):
        shutil.copytree(shop.root / "lake" / source, lake / source, dirs_exist_ok=True)
    came = lake / "builds" / str(served(shop))
    monkeypatch.setenv("COVENANT_LAKE", str(lake))
    return came


def test_a_machine_that_starts_empty_goes_on_from_what_it_pulled(
    silver, tmp_path, monkeypatch
) -> None:
    came = start_elsewhere(silver, tmp_path / "elsewhere", monkeypatch)
    copied = {p.name for p in (came / "incremental").iterdir()}
    assert "intermediate.int_scored.parquet" in copied
    assert "intermediate.int_order_history__loads.parquet" in copied
    land(silver, HEADER + row("B1"), "2026-02")
    manifest = run.build(silver.project)
    assert carried(manifest) == ALL
    assert manifest.carried["int_scored"]["from"] == came.name
    assert "intermediate.int_scored" not in manifest.outputs["served"]
    in_full_too(silver)


def test_a_dataset_without_the_tables_has_the_first_build_in_full(
    silver, tmp_path, monkeypatch
) -> None:
    shutil.rmtree(start_elsewhere(silver, tmp_path / "elsewhere", monkeypatch) / "incremental")
    land(silver, HEADER + row("B1"), "2026-02")
    manifest = run.build(silver.project)
    assert carried(manifest) == set()
    assert "no copy of intermediate.int_scored came with" in why(manifest)


def test_a_table_that_never_leaves_its_machine_is_not_carried(silver) -> None:
    silver.edit(
        "contracts/models/int_scored.odcs.yaml",
        lambda d: custom(d, "keepNoCopy", "names of people"),
    )
    run.build(silver.project)
    land(silver, HEADER + row("B1"), "2026-02")
    manifest = run.build(silver.project)
    assert carried(manifest) == ALL - {"int_scored"}
    assert "keepNoCopy" in why(manifest)
    pushed(silver)
    kept = silver.project.lake() / "builds" / str(served(silver)) / "incremental"
    assert "intermediate.int_scored.parquet" not in {p.name for p in kept.iterdir()}


@pytest.mark.parametrize("name", ["int_scored", "int_order_history"])
def test_no_export_writes_what_stands_beside_a_table_that_is_not_copied(silver, name) -> None:
    """The rows to be worked out, the rows that changed and the loads hold the same people."""
    silver.edit(
        f"contracts/models/{name}.odcs.yaml", lambda d: custom(d, "keepNoCopy", "names of people")
    )
    patterns = {"path": "own/{table}.parquet", "tables": ["intermediate.*", "raw.*"], "with": "run"}
    sets = {"shop-kept": {"served": True, "exports": [patterns]}}
    held = {"store": "huggingface", "owner": "owner", "datasets": sets}
    silver.edit("covenant.yaml", lambda c: c.update(remote=held))
    run.build(silver.project)
    land(silver, HEADER + row("B1"), "2026-02")
    run.build(silver.project)
    api = Api()
    lake = silver.project.lake()
    remote._moved(silver.project, lake, HuggingFace(api), "push", "shop-kept", KEPT)
    sent = {file.removeprefix("own/") for file in api.repos[KEPT] if file.startswith("own/")}
    assert {file for file in sent if file.startswith((f"{name}.", f"{name}__"))} == set()
    assert "int_orders.parquet" in sent
    kept = lake / "builds" / str(served(silver)) / "warehouse.duckdb"
    with duckdb.connect(str(kept), read_only=True) as con:  # a build that is done can't be written
        made = {
            t for (t,) in con.sql("select table_name from information_schema.tables").fetchall()
        }
    assert {f"{name}__pending", f"{name}__changes"} <= made


@pytest.mark.parametrize("since", ["the build", "the push"])
def test_nothing_beside_a_table_that_never_leaves_its_machine_does(silver, since) -> None:
    """The rows it works out and those it changed stand in tables of their own."""
    lake = silver.project.lake()
    if since == "the push":
        pushed(silver)  # which writes the copies beside the build
    silver.edit(
        "contracts/models/int_scored.odcs.yaml",
        lambda d: custom(d, "keepNoCopy", "names of people"),
    )
    if since == "the build":
        run.build(silver.project)
    export = {"path": "own/{table}.parquet", "tables": ["intermediate.*"], "with": "run"}
    held = Dataset(served=True, exports=[Export.model_validate(export)])
    never = run.never_copied_now(silver.tables)
    there = HuggingFace(Api())
    run.keep_served(silver.project, lake)
    remote.push(there, lake, KEPT, held, never=never)
    sent = {name for name in there.api.repos[KEPT] if name.endswith(".parquet")}
    assert "own/int_order_history.parquet" in sent
    assert not [name for name in sent if "int_scored" in name]
