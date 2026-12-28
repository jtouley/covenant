"""How full a column has to be: by its contract, and next to the build in use."""

import json
import re

import duckdb
import pytest
from builds import HEADER, land, row, served, with_a_note
from conftest import columns, custom

from covenant.build import manifest as build_manifest
from covenant.build import release, run
from covenant.build.manifest import BuildManifestError
from covenant.build.run import BuildFailed, BuildHeld
from covenant.cli import main
from covenant.contracts import ContractError

MART = "marts.fct_daily_sales"
NOTE = f"{MART}.note"


def digested(rows: int, filled: int | None, columns: tuple[str, ...] = ("id", "note")) -> dict:
    """What a manifest says of a table; `filled` is of its note, None where nothing was counted."""
    shape = [[name, "VARCHAR"] for name in columns]
    counts = {"filled": {} if filled == rows else {"note": filled}} if filled is not None else {}
    return {"rows": rows, "columns": shape, "sha256": f"{rows}-{filled}"} | counts


def judged(old: dict, new: dict, limit: float = 0.25) -> str | None:
    """What becomes of the note: it `warns`, or holds the build as it is `empty`."""
    (change,) = release.compare_tables({"t": old}, {"t": new}).values()
    release.judge_emptied(change, limit, {"note"}, {"note": None})
    said = [word for word in ("emptied", "empty") if "note" in change.get(word, ())]
    return said[0] if said else None


@pytest.mark.parametrize(
    ("old", "new", "said"),
    [
        ((1000, 1000), (1000, 750), "emptied"),  # one of four sources went silent
        ((1000, 1000), (1000, 751), None),
        ((1000, 100), (1000, 1), "emptied"),
        ((1000, 100), (1000, 0), "empty"),  # ten points, and all it had
        ((1000, 100), (1000, 80), None),
        ((1000, 1000), (2000, 1000), "emptied"),  # no new row has it
        ((1000, 500), (4000, 2000), None),  # as many as were to be expected
        ((1000, 500), (100, 50), None),
        ((1000, 9), (1000, 0), None),  # always nearly empty
        ((1000, 10), (1000, 0), "empty"),
        ((12, 12), (12, 3), None),  # too few to tell a share
        ((12, 6), (12, 0), "empty"),  # all of it tells, in a table of any size
        ((12, 5), (12, 0), None),
        ((2, 2), (2, 0), "empty"),
        ((1, 1), (1, 0), None),
        ((0, 0), (1000, 0), None),
        ((1000, 1000), (0, 0), None),  # held already, as every row is gone
        ((1000, 200), (1000, 900), None),
    ],
)
def test_a_quarter_gone_warns_and_all_of_it_holds(old, new, said) -> None:
    assert judged(digested(*old), digested(*new)) == said


def test_only_what_both_builds_counted_is_compared() -> None:
    full, empty = digested(1000, 1000), digested(1000, 0)
    assert judged(digested(1000, None), empty) is None  # an older covenant made it
    assert judged(digested(1000, 1000, ("id",)), empty) is None  # the column is new
    assert judged(full, digested(1000, 0, ("id",))) is None
    assert judged(full, digested(1000, 600), limit=0.5) is None
    assert judged(full, empty, limit=1) == "empty"  # that limit is for the warning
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


def note(shop) -> dict:
    """What the build in use says of the mart, next to the one before it."""
    path = shop.project.lake() / "builds" / served(shop) / "diff.json"
    return json.loads(path.read_text())["tables"][MART]


def test_a_column_that_lost_a_part_warns_and_the_build_is_served(built, capsys) -> None:
    with_a_note(built, "max(status)")
    run.build(built.project)
    with_a_note(built, "max(CASE WHEN ordered_on < DATE '2026-01-05' THEN status END)")
    capsys.readouterr()
    assert main(["--root", str(built.root), "build"]) == 0
    out, err = capsys.readouterr()
    said = f"{NOTE} was filled in 100.0% of 18 rows, and is in 11.1% of 18"
    assert f"WARN {said}" in err
    assert "  emptied: note, filled in 100.0% -> 11.1% of the rows" in out
    assert note(built)["emptied"] == ["note"]
    main(["--root", str(built.root), "status"])
    assert f"  warning {said}" in capsys.readouterr().out


GONE = "max(CASE WHEN amount < 0 THEN status END)"
WHY = "the shop stopped asking for it"


def test_a_column_that_is_empty_now_holds_the_build_until_the_owner_says(built) -> None:
    with_a_note(built, "max(status)")
    first = run.build(built.project).build_id
    with_a_note(built, GONE)
    said = f"{NOTE} holds nothing in 18 rows, and was filled in 100.0% of 18"
    with pytest.raises(BuildHeld, match=re.escape(said)) as held:
        run.build(built.project)
    # An edited contract explains other values, and no column without any.
    assert served(built) == first and "mayEmpty" in str(held.value)
    assert f"--accept-shrink {held.value.build_id}" in str(held.value)
    run.build(built.project, accept_shrink=WHY, accept_id=held.value.build_id)
    assert served(built) == held.value.build_id
    last = release.serving_log(built.project.lake() / "builds")[-1]
    assert last["action"] == "accept_shrink" and said in last["reason"]
    # From here on it is compared with a build in which it was empty.
    land(built, HEADER + row("B1"), "2026-02")
    assert run.build(built.project).build_id == served(built)


def test_a_column_that_may_be_empty_by_its_contract_is_let_through(built, capsys) -> None:
    with_a_note(built, "max(status)")
    run.build(built.project)
    with_a_note(built, GONE, may_empty=WHY)
    capsys.readouterr()
    assert run.build(built.project).build_id == served(built)
    assert "WARN" not in capsys.readouterr().err
    last = release.serving_log(built.project.lake() / "builds")[-1]
    assert last["action"] == "serve"
    assert f"{NOTE} holds nothing in 18 rows" in last["reason"]
    assert f"its contract lets it be empty: {WHY}" in last["reason"]


@pytest.mark.parametrize("tests_per", ["rule", "table"])
@pytest.mark.parametrize(
    ("metric", "arguments", "otherwise"),
    [("nullValues", {}, "NULL"), ("missingValues", {"missingValues": [None, "", "n/a"]}, "'n/a'")],
)
def test_a_contract_says_how_full_a_column_has_to_be(
    built, capsys, tests_per, metric, arguments, otherwise
) -> None:
    built.edit("covenant.yaml", lambda d: d.update(tests_per=tests_per))
    rule = {"name": "note_is_full", "metric": metric, "unit": "percent"}
    rule |= {"mustBeLessOrEqualTo": 20, "dimension": "completeness", "severity": "error"}
    rule |= {"description": "Four of five days have one."}
    rule |= {"arguments": arguments} if arguments else {}
    filled = f"max(CASE WHEN ordered_on < DATE '2026-02-01' THEN status ELSE {otherwise} END)"
    with_a_note(built, filled, quality=[rule])
    run.build(built.project)

    def lacking(days: int) -> bytes:
        found = [row(f"B{day}", day=f"2026-02-{day:02}") for day in range(1, days + 1)]
        return HEADER + b"".join(found)

    land(built, lacking(4), "2026-02")  # 4 of 22 days: 18.2%
    good = run.build(built.project)
    (result,) = [r for r in good.quality if r.rule == "note_is_full"]
    assert result.status == "pass" and round(result.value, 1) == 18.2
    assert served(built) == good.build_id
    land(built, lacking(5), "2026-02")  # 5 of 23: 21.7%
    capsys.readouterr()
    with pytest.raises(BuildFailed, match=r"note_is_full: .* Measured 21\.7") as failed:
        run.build(built.project)
    assert served(built) == good.build_id
    (record,) = (built.project.lake() / "builds").glob("*/failure.json")
    keys = record.with_name("broken_rows.json")
    held = json.loads(keys.read_text())["fct_daily_sales.note_is_full"]
    assert held["rows"] == 5 and str(keys) in str(failed.value)
    assert [str(r["ordered_on"]) for r in held["first"]] == [f"2026-02-0{n}" for n in range(1, 6)]


@pytest.mark.parametrize(("codes", "share"), [(["", "n/a"], 0), (["", "5"], 100)])
def test_a_code_that_is_no_number_is_missing_from_no_number(built, codes, share) -> None:
    """The codes are compared as the column holds them, and one that it can't hold is not there."""
    rule = {"name": "note_is_full", "metric": "missingValues", "unit": "percent"}
    rule |= {"arguments": {"missingValues": codes}, "mustBeLessOrEqualTo": 100}
    rule |= {"dimension": "completeness", "description": "Most days have one."}
    number = {"physicalType": "DECIMAL(18, 2)", "logicalType": "number", "quality": [rule]}
    with_a_note(built, "5 * count(DISTINCT 1)", **number)
    (result,) = [r for r in run.build(built.project).quality if r.rule == "note_is_full"]
    assert (result.status, result.value) == ("pass", share)


def test_a_rule_on_how_full_it_is_takes_the_place_of_the_warning(built, capsys) -> None:
    """The contract says what is enough, so a fall within it is none to warn of."""
    rule = {"name": "note_is_full", "metric": "nullValues", "unit": "percent"}
    rule |= {"mustBeLessOrEqualTo": 95, "dimension": "completeness", "description": "Some have."}
    with_a_note(built, "max(status)", quality=[rule])
    run.build(built.project)
    with_a_note(
        built, "max(CASE WHEN ordered_on < DATE '2026-01-05' THEN status END)", quality=[rule]
    )
    capsys.readouterr()
    assert run.build(built.project).build_id == served(built)
    assert "WARN" not in capsys.readouterr().err and "emptied" not in note(built)


def test_a_rule_that_lets_all_of_it_be_missing_is_no_leave_to_lose_it(built) -> None:
    rule = {"name": "note_is_full", "metric": "nullValues", "mustBeLessOrEqualTo": 500}
    rule |= {"dimension": "completeness", "description": "Not too many days lack one."}
    with_a_note(built, "max(status)", quality=[rule])
    run.build(built.project)
    with_a_note(built, GONE, quality=[rule])
    with pytest.raises(BuildHeld, match="holds nothing in 18 rows"):
        run.build(built.project)


def may_empty(shop, column: str, why: object, file: str = "fct_daily_sales") -> None:
    path = f"contracts/models/{file}.odcs.yaml"
    shop.edit(path, lambda d: custom(columns(d)[column], "mayEmpty", why))


@pytest.mark.parametrize("column", ["ordered_on", "orders"])
def test_a_column_that_has_to_be_filled_may_not_be_empty_as_well(shop, column) -> None:
    may_empty(shop, column, WHY)
    with pytest.raises(ContractError, match=f"{column}: mayEmpty gives a written reason"):
        _ = shop.tables


def test_leave_to_be_empty_has_a_reason_and_a_served_table(shop) -> None:
    with_a_note(shop, "max(status)")
    may_empty(shop, "note", True)
    with pytest.raises(ContractError, match="mayEmpty gives a written reason"):
        _ = shop.tables


def test_only_a_served_table_is_compared_so_only_it_has_the_leave(shop) -> None:
    def softer(d) -> None:
        columns(d)["status"]["required"] = False
        custom(columns(d)["status"], "mayEmpty", WHY)

    shop.edit("contracts/models/int_orders.odcs.yaml", softer)
    with pytest.raises(ContractError, match="mayEmpty on status is for a served table"):
        _ = shop.tables
