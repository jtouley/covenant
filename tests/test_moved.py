"""The rows that moved between two builds: the list, and that it agrees with the numbers of the
guard."""

import json
import random
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest
from builds import land, served

from covenant.build import compare, moved, rows
from covenant.build.run import BuildHeld, build
from covenant.cli import main
from covenant.sqltext import file_literal

TABLE = "marts.t"


def warehouse(path, sql: str):
    with duckdb.connect(str(path)) as con:
        con.execute(f"CREATE SCHEMA marts; CREATE TABLE {TABLE} AS {sql}")
    return path


def listed(tmp_path, old: str, new: str, key=("id",), apart=()) -> list[tuple]:
    target = tmp_path / "moved.parquet"
    files = (warehouse(tmp_path / "a.duckdb", old), warehouse(tmp_path / "b.duckdb", new))
    moved.write(*files, TABLE, [*key], target, apart=apart)
    return duckdb.sql(f"from read_parquet({file_literal(target)})").fetchall()


def values(*rows_: str) -> str:
    return f"SELECT * FROM (VALUES {', '.join(rows_)}) t(id, name, price)"


def test_each_row_is_listed_as_what_happened_to_it(tmp_path) -> None:
    old = values("(1, 'a', 1.5::DOUBLE)", "(2, 'b', 2.5)", "(3, 'c', 3.5)", "(NULL, 'd', 0)")
    new = values("(1, 'a', 1.5::DOUBLE)", "(2, 'B', 2.5)", "(4, 'e', 4.5)", "(NULL, 'd', 1)")
    assert listed(tmp_path, old, new) == [
        ("update_preimage", 2, "b", 2.5),
        ("update_postimage", 2, "B", 2.5),
        ("delete", 3, "c", 3.5),
        ("insert", 4, "e", 4.5),
        ("update_preimage", None, "d", 0.0),
        ("update_postimage", None, "d", 1.0),
    ]
    said = "\n".join(moved.describe(tmp_path / "moved.parquet", ["id"]))
    assert said.splitlines()[0] == "1 removed, 2 changed, 1 added"
    assert "changed id=2: name: b -> B" in said and "added id=4" in said
    short = [*moved.describe(tmp_path / "moved.parquet", ["id"], limit=1)]
    assert short[-1] == "  and 3 more: --out FILE.parquet writes them all"


def test_a_list_in_a_folder_named_as_a_pattern_is_read_itself(tmp_path) -> None:
    """To DuckDB a[1] is a pattern, which the folder a1 beside it fits."""
    for folder, old, new in (("a1", "(1, 'a', 1)", "(1, 'b', 1)"), ("a[1]", "(1, 'a', 1)", "")):
        (tmp_path / folder).mkdir()
        gone = "SELECT 1 AS id, 'a' AS name, 1 AS price WHERE false"
        listed(tmp_path / folder, values(old), values(new) if new else gone)
    said = [*moved.describe(tmp_path / "a[1]/moved.parquet", ["id"])]
    assert said[0] == "1 removed, 0 changed, 0 added"


def test_a_last_digit_and_a_column_that_always_moves_are_no_change(tmp_path) -> None:
    old = values("(1, 'week 1', 0.3::DOUBLE)", "(2, 'week 1', 1)")
    new = values("(1, 'week 2', 0.1 + 0.2::DOUBLE)", "(2, 'week 2', 9)")
    found = listed(tmp_path, old, new, apart=["name"])
    assert found == [("update_preimage", 2, "week 1", 1.0), ("update_postimage", 2, "week 2", 9.0)]


def test_a_column_that_only_one_build_has_is_shown_and_not_compared(tmp_path) -> None:
    old = "SELECT 1 AS id, 5::INTEGER AS n, 'x' AS was"
    new = "SELECT 1 AS id, 5::BIGINT AS n, 'y' AS came UNION ALL SELECT 2, 6, 'z'"
    assert listed(tmp_path, old, new) == [("insert", 2, 6, None, "z")]


def test_a_table_without_a_key_or_a_side_is_refused(tmp_path) -> None:
    old, new = "SELECT 1 AS id", "SELECT 1 AS id, 2 AS part"
    with pytest.raises(ValueError, match="marts.t has no primary key that both builds hold"):
        listed(tmp_path, old, new, key=("id", "part"))
    bare = tmp_path / "bare.duckdb"
    duckdb.connect(str(bare)).close()
    with pytest.raises(ValueError, match="the newer build holds no marts.t"):
        moved.write(tmp_path / "a.duckdb", bare, TABLE, ["id"], tmp_path / "x")


@pytest.mark.parametrize("seed", range(8))
def test_the_list_agrees_with_the_guard(tmp_path, seed) -> None:
    rnd = random.Random(seed)  # noqa: S311 - invented rows

    def some() -> str:
        prices = [0.3, 0.1 + 0.2, 7]
        ids = rnd.sample(range(300), 200)
        return values(*(f"({i}, '{rnd.choice('ab')}', {rnd.choice(prices)}::DOUBLE)" for i in ids))

    found = [line[0] for line in listed(tmp_path, some(), some())]
    changes = {"tables": {TABLE: {"same": False, "rows": {"old": 200, "new": 200}}}}
    contract = SimpleNamespace(
        key=[SimpleNamespace(name="id")], custom=lambda name: None, severity=lambda rule: "error"
    )
    rows.add(changes, tmp_path / "a.duckdb", tmp_path / "b.duckdb", {TABLE: contract})
    past = changes["tables"][TABLE]["past"]
    assert found.count("delete") == past["gone"] > 0
    assert found.count("update_preimage") == found.count("update_postimage") == past["changed"] > 0


def test_a_held_build_says_how_to_see_its_rows(built, capsys, tmp_path) -> None:
    first = served(built)
    land(built, b"".join([*built.sample.splitlines(keepends=True)][:55]))
    with pytest.raises(BuildHeld) as held:
        build(built.project)
    asked = f"covenant diff {first} {held.value.build_id} --rows TABLE"
    assert asked in str(held.value)
    out = tmp_path / "moved.parquet"
    args = ["diff", first, held.value.build_id, "--rows", "marts.fct_daily_sales"]
    assert main(["--root", str(built.root), *args, "--out", str(out)]) == 0
    said = capsys.readouterr().out
    assert "marts.fct_daily_sales\n" in said and " removed, " in said
    assert duckdb.sql(f"select count(*) > 0 from read_parquet('{out}')").fetchall() == [(True,)]
    assert main(["--root", str(built.root), "diff", "--out", str(out)]) == 1
    assert main(["--root", str(built.root), *args[:-1], "marts.none"]) == 1
    assert "no contract promises marts.none" in capsys.readouterr().err


def guard(tmp_path, old: str, new: str, key=("id",), ends=False, severity="error") -> dict:
    """What the guard counts of two tables."""
    files = (warehouse(tmp_path / "a.duckdb", old), warehouse(tmp_path / "b.duckdb", new))
    held = {}
    for side, file in zip(("old", "new"), files, strict=True):
        with duckdb.connect(str(file), read_only=True) as con:
            ((held[side],),) = con.execute(f"select count(*) from {TABLE}").fetchall()
    changes = {"tables": {TABLE: {"same": False, "rows": held}}}
    contract = SimpleNamespace(
        key=[SimpleNamespace(name=one) for one in key],
        custom=lambda name: {"history": ends}.get(name),
        severity=lambda rule: severity,
    )
    rows.add(changes, *files, {TABLE: contract})
    return changes["tables"][TABLE]["past"]


@pytest.mark.parametrize(
    ("old", "new", "gone"),
    [
        # The key of now stands for three rows of before: another grain, or another type.
        ("select i // 3 as id, i as n from range(30) t(i)",
         "select i as id, i * 3 as n from range(10) t(i)", 20),
        ("select timestamp '2026-01-01' + to_hours(i::int) as id from range(240) t(i)",
         "select date '2026-01-01' + i::int as id from range(10) t(i)", 230),
        ("select (i / 100)::decimal(9, 2) as id from range(400) t(i)",
         "select i::decimal(9, 0) as id from range(5) t(i)", 395),
        ("select unnest(['1', '01', '001']) as id", "select 1 as id", 2),
        ("select i % 10 as id from range(100) t(i)", "select i as id from range(10) t(i)", 90),
        # As many rows as before, and none of them the same one.
        ("select unnest(['01'] || range(1, 201)::varchar[]) as id",
         "select i as id from range(101, 302) t(i)", 101),
    ],
    ids=["grain", "day", "digits", "text", "doubled", "others"],
)  # fmt: skip
@pytest.mark.parametrize("severity", ["error", "warning"])
def test_no_row_is_lost_behind_a_key_that_stands_for_several(
    tmp_path, old, new, gone, severity
) -> None:
    """Each old row found the one that was left by its key, and so none was gone."""
    assert guard(tmp_path, old, new, severity=severity)["gone"] == gone


def test_a_key_that_only_warns_still_says_which_row_is_which(tmp_path) -> None:
    """It went by whole rows, and every version that a load had ended was a changed one."""
    old = "select i as id, i as n, null::date as valid_to from range(10) t(i)"
    new = "select i as id, i as n, date '2026-01-01' as valid_to from range(10) t(i)"
    found = guard(tmp_path, old, new, ends=True, severity="warning")
    assert (found["gone"], found["changed"], found["ended"]) == (0, 0, 10)


@pytest.mark.parametrize(
    ("old", "new", "changed"),
    [
        ("10000000000", "10000000001", 1),  # two ids
        ("0.1 + 0.2", "0.3", 0),
        ("99.99999999999999", "100", 0),
        ("4000.0000000001", "4000", 0),
        ("100.00000001", "100", 0),
        ("4000.1", "4000", 1),
        ("0.5", "0.6", 1),
        ("'nan'", "'inf'", 1),
        ("0", "-0.0::double", 0),
    ],
)
def test_numbers_without_a_key_are_told_apart_as_with_one(tmp_path, old, new, changed) -> None:
    sides = [f"select 1 as id, ({one})::double as n" for one in (old, new)]
    with_a_key, without = tmp_path / "k", tmp_path / "w"
    with_a_key.mkdir()
    without.mkdir()
    assert guard(with_a_key, *sides)["changed"] == changed
    assert guard(without, *sides, key=())["changed"] == changed


def test_a_warehouse_reports_changed_figures_and_rows_separately(tmp_path):
    def figures(cents):
        return f"""select i as id, 'private example' as label,
                   {cents}::decimal(38, 2) as price,
                   if(i < 3, {cents}, 0)::decimal(9, 2) as fee from range(22) t(i)"""

    old = warehouse(tmp_path / "old.db", figures("3.01"))
    new = warehouse(tmp_path / "new.db", figures("3.00"))
    report = compare.warehouses(old, new, {("marts", "t"): ["id"]}, "1GB")
    assert not report["same"]
    assert "private example" not in json.dumps(report)
    (table,) = report["tables"]
    assert table["changed"] == 22
    assert table["columns"] == {
        "price": {"changed": 22, "each_by": "0.01"},
        "fee": {"changed": 3, "each_by": "0.01"},
    }


def test_an_added_row_does_not_cancel_a_lost_one(tmp_path):
    old = warehouse(
        tmp_path / "old.db", values("(1, 'x', 1.00)", "(2, 'y', 1.00)", "(3, 'z', 3.00)")
    )
    new = warehouse(
        tmp_path / "new.db", values("(1, 'x', 1.01)", "(2, 'Y', null)", "(4, 'z', 3.00)")
    )
    (table,) = compare.warehouses(old, new, {("marts", "t"): ["id"]}, "1GB")["tables"]
    assert (table["removed"], table["added"], table["changed"]) == (1, 1, 2)
    assert table["columns"] == {"name": {"changed": 1}, "price": {"changed": 2}}


def test_warehouses_count_unmatched_copies_and_include_views(tmp_path):
    old = warehouse(tmp_path / "old.db", "select 1 as id from range(2)")
    new = warehouse(tmp_path / "new.db", "select 1 as id")
    with duckdb.connect(str(new)) as con:
        con.execute("create view extra as select * from marts.t")
    report = compare.warehouses(old, new, {("marts", "t"): ["id"]}, "1GB")
    extra, base = report["tables"]
    assert extra["table"] == "extra" and extra["missing_from"] == "old"
    assert (base["only_old"], base["only_new"]) == (1, 0)


def test_empty_warehouses_are_refused(shop, tmp_path, capsys):
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    duckdb.connect(str(a)).close()
    duckdb.connect(str(b)).close()
    capsys.readouterr()
    assert main(["--root", str(shop.root), "diff", "--warehouses", str(a), str(b)]) == 1
    assert "no table or view to compare" in capsys.readouterr().err


def test_diff_warehouses_prints_counts_without_serving(shop, tmp_path, capsys):
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    for path in (a, b):
        warehouse(path, "select 'unnamed' as x")
    args = ["--root", str(shop.root), "diff", "--warehouses", str(a), str(b)]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["same"]
    with duckdb.connect(str(b)) as con:
        con.execute("alter table marts.t add column y int")
    assert main(args) == 1
    assert json.loads(capsys.readouterr().out)["tables"][0]["schema_changed"]
    assert main([*args, "--rows", TABLE]) == 1
    assert main([*args[:-1], str(tmp_path / "missing.db")]) == 1
    assert not (tmp_path / "missing.db").exists()


def test_against_replays_only_the_pin_in_two_drafts(built, tmp_path, capsys):
    other = tmp_path / "other"
    shutil.copytree(built.root, other, ignore=shutil.ignore_patterns("lake", ".venv"))
    (other / ".venv").symlink_to(Path(sys.prefix), target_is_directory=True)
    lake = built.project.lake()
    original = served(built)
    land(built, built.sample, period="2026-02")
    before = set(lake.rglob("*"))
    args = ["--root", str(built.root), "diff", "--against", str(other)]
    capsys.readouterr()
    assert main(args) == 0, capsys.readouterr()
    report = json.loads(capsys.readouterr().out)
    assert report["same"] and report["pin"] == original
    assert "fct_daily_sales" in {row["table"] for row in report["tables"]}
    assert served(built) == original and before == set(lake.rglob("*"))
    assert not (other / "lake").exists()
    assert report["drafts"]["old"]["engines"] == report["drafts"]["new"]["engines"]
    assert main([*args, "--rows", TABLE]) == 1
    # A copy cannot be trusted just because its name is a digest.
    for file in (lake / "raw").iterdir():
        file.unlink()
        file.write_bytes(b"changed")
    assert main([*args, original]) == 1
    assert "pinned hash" in capsys.readouterr().err


def test_against_checks_pinned_folders_named_in_the_pin(built, tmp_path, capsys):
    rates = built.root / "rates"
    rates.mkdir()
    (rates / "r.csv").write_text("k,v\na,1\n")
    built.edit("covenant.yaml", lambda d: d.setdefault("build", {}).update(pinned=["rates"]))
    build(built.project)
    other = tmp_path / "other"
    shutil.copytree(built.root, other, ignore=shutil.ignore_patterns("lake", ".venv"))
    (other / ".venv").symlink_to(Path(sys.prefix), target_is_directory=True)
    (other / "rates" / "r.csv").write_text("k,v\na,CHANGED\n")
    args = ["--root", str(built.root), "diff", "--against", str(other)]
    capsys.readouterr()
    assert main(args) == 1
    assert "seed or project input differs from the pin" in capsys.readouterr().err
    built.edit("covenant.yaml", lambda d: d["build"].pop("pinned", None))
    capsys.readouterr()
    assert main(args) == 1
    assert "seed or project input differs from the pin" in capsys.readouterr().err


@pytest.mark.parametrize("kind", ["FLOAT", "DOUBLE"])
def test_rounding_hint_requires_uniform_changes_and_never_passes(tmp_path, kind):
    def side(name, second):
        return warehouse(
            tmp_path / name,
            f"select id, x as price from (values (1,6.80::{kind}),(2,{second}::{kind})) v(id,x)",
        )

    old = side("old", "1.01")
    with duckdb.connect(str(old)) as con:
        con.execute("update marts.t set price = 6.79 where id = 1")
    for i, value in enumerate(["1.00", "1.03", "null", "'inf'", "1e-20"]):
        new = side(str(i), value)
        report = compare.warehouses(old, new, {("marts", "t"): ["id"]}, "1GB")
        assert not report["same"]
        price = report["tables"][0]["columns"]["price"]
        assert price["changed"] == 2
        assert price.get("possible_rounding") == ("0.01" if i == 0 else None)


def test_diff_exclusions_are_explicit_and_reported(shop, tmp_path, capsys):
    a, b = (warehouse(tmp_path / name, "select 1 as x") for name in ("a", "b"))
    args = ["--root", str(shop.root), "diff", "--warehouses", str(a), str(b)]

    def exclude(name, reason):
        shop.edit(
            "covenant.yaml", lambda d: d.setdefault("build", {}).update(diff_exclude={name: reason})
        )
        return main(args)

    assert exclude(TABLE, "everything") == 1
    with duckdb.connect(str(b)) as con:
        con.execute("create table extra as select 2")
    assert exclude("main.typo", "unmatched") == 1
    assert exclude("main.extra", "   ") == 1
    capsys.readouterr()
    assert exclude("main.extra", "run metadata") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["excluded"] == {"main.extra": "run metadata"}
    assert [t["table"] for t in report["tables"]] == ["t"]
