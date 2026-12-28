"""An optional column that empties from one build to the next warns, and holds nothing."""

import json

import duckdb
import pytest
from builds import served, with_a_note

from covenant.build import manifest as build_manifest
from covenant.build import release, run
from covenant.build.manifest import BuildManifestError
from covenant.cli import main

MART = "marts.fct_daily_sales"
NOTE = f"{MART}.note"


def digested(rows: int, filled: int | None, columns: tuple[str, ...] = ("id", "note")) -> dict:
    """What a manifest says of a table; `filled` is of its note, None where nothing was counted."""
    shape = [[name, "VARCHAR"] for name in columns]
    counts = {"filled": {} if filled == rows else {"note": filled}} if filled is not None else {}
    return {"rows": rows, "columns": shape, "sha256": f"{rows}-{filled}"} | counts


def emptied(old: dict, new: dict, limit: float = 0.25) -> list[str]:
    (change,) = release.compare_tables({"t": old}, {"t": new}).values()
    return release.emptied(change, limit, ["note"])


@pytest.mark.parametrize(
    ("old", "new", "warns"),
    [
        ((1000, 1000), (1000, 750), True),  # one of four sources went silent
        ((1000, 1000), (1000, 751), False),
        ((1000, 100), (1000, 0), True),  # ten points, and all it had
        ((1000, 100), (1000, 80), False),
        ((1000, 1000), (2000, 1000), True),  # no new row has it
        ((1000, 500), (4000, 2000), False),  # as many as were to be expected
        ((1000, 500), (100, 50), False),
        ((1000, 9), (1000, 0), False),  # always nearly empty
        ((9, 9), (9, 0), False),  # tiny
        ((10, 10), (10, 0), True),
        ((0, 0), (1000, 0), False),
        ((1000, 1000), (0, 0), False),  # held already, as every row is gone
        ((1000, 200), (1000, 900), False),
    ],
)
def test_a_column_that_lost_a_quarter_of_its_share_has_emptied(old, new, warns) -> None:
    assert emptied(digested(*old), digested(*new)) == (["note"] if warns else [])


def test_only_what_both_builds_counted_is_compared() -> None:
    full, empty = digested(1000, 1000), digested(1000, 0)
    assert emptied(digested(1000, None), empty) == []  # an older covenant made it
    assert emptied(digested(1000, 1000, ("id",)), empty) == []  # the column is new
    assert emptied(full, digested(1000, 0, ("id",))) == []
    assert emptied(full, digested(1000, 600), limit=0.5) == []
    (change,) = release.compare_tables({}, {"t": empty}).values()
    assert "fell" not in change


def test_the_digest_counts_what_is_filled_in_its_one_pass(tmp_path, monkeypatch) -> None:
    db = tmp_path / "a.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute(
            "create table t as select i as id, if(i < 3, 'x', null) as \"a note\", '' as empty, "
            "if(i = 0, [null], null) as list from range(10) r(i)"
        )
    asked = []

    class Counted:
        def __init__(self, con):
            self.con = con

        def execute(self, sql, *given):
            asked.append(sql)
            return self.con.execute(sql, *given)

    with duckdb.connect(str(db)) as con:
        found = build_manifest.table_digest(Counted(con), "main", "t")
    assert found["filled"] == {"a note": 3, "list": 1}
    assert sum("query_table" in sql for sql in asked) == 1


def test_a_column_that_the_digest_would_take_for_its_own_is_refused(tmp_path) -> None:
    db = tmp_path / "a.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute(f"create table t as select 1 as {build_manifest._HASH}")
    with pytest.raises(BuildManifestError, match="has a column named __covenant_digest_hash__"):
        build_manifest.digests(db)


def test_a_build_whose_column_emptied_warns_and_is_served(built, capsys) -> None:
    with_a_note(built, "max(status)")
    run.build(built.project)
    with_a_note(built, "max(CASE WHEN amount < 0 THEN status END)")
    capsys.readouterr()
    assert main(["--root", str(built.root), "build"]) == 0
    out, err = capsys.readouterr()
    said = f"{NOTE} was filled in 100.0% of 18 rows, and is in 0.0% of 18"
    assert f"WARN {said}" in err
    assert "  emptied: note, filled in 100.0% -> 0.0% of the rows" in out
    path = built.project.lake() / "builds" / served(built) / "diff.json"
    assert json.loads(path.read_text())["tables"][MART]["emptied"] == ["note"]
    main(["--root", str(built.root), "status"])
    assert f"  warning {said}" in capsys.readouterr().out
    # The project says that it may.
    first = release.replaced_by(path.parents[1], served(built))
    may = {NOTE: "the shop stopped asking for it"}
    built.edit("covenant.yaml", lambda d: d.update(build={"may_empty": may}))
    changes = run.build_diff(built.project, built.tables, built.project.lake(), first)
    assert "emptied" not in changes["tables"][MART]


@pytest.mark.parametrize("name", [f"{MART}.nothing", f"{MART}.orders", "staging.stg_orders.amount"])
def test_an_entry_that_names_no_optional_column_is_refused(shop, capsys, name) -> None:
    may = {name: "it was thought to be one"}
    shop.edit("covenant.yaml", lambda d: d.update(build={"may_empty": may}))
    with pytest.raises(run.BuildFailed, match=f"{name}, which is no optional column"):
        run.build(shop.project)
    assert main(["--root", str(shop.root), "check"]) == 1
    assert f"FAIL build.may_empty names {name}" in capsys.readouterr().err
