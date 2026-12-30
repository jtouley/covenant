"""The rows that moved between two builds: the list, and that it agrees with the numbers of the
guard."""

import random
from types import SimpleNamespace

import duckdb
import pytest
from builds import land, served

from covenant.build import moved, rows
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
