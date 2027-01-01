"""Rows that a served table lost because whoever they are of was taken out: what the gate excuses,
what it still counts, and what a contract may say of it."""

import json
from pathlib import Path

import duckdb
import pytest
import yaml
from builds import HEADER, ask, land, log, row, served
from conftest import custom
from models import table

from covenant import taken_out
from covenant.build import release, rows, run
from covenant.build.run import BuildHeld, build, build_diff, serve
from covenant.build.staged import Staged
from covenant.contracts import ContractError

BEANS = "marts.fct_beans"
LIST = "intermediate.int_left"
GIVEN = {"list": "int_left", "on": {"maker": "roaster"}, "names": 2, "reason": "they asked"}
MODEL = "contracts/models/fct_beans.odcs.yaml"


@pytest.fixture
def roasted(shop):
    """A served table of beans, each of a roaster, and the list of those who left."""
    table(shop, "int_left", {"maker": "VARCHAR!"}, source="int_orders")
    fields = {"bean": "INTEGER!", "roaster": "VARCHAR", "price": "DOUBLE"}
    table(shop, "fct_beans", fields, layer="marts", source="int_orders", takenOut=GIVEN)
    return shop


def warehouse(path: Path, held: str, listed: str | None = "select null::varchar as maker") -> Path:
    with duckdb.connect(str(path)) as con:
        con.execute("create schema marts; create schema intermediate")
        con.execute(f"create table {BEANS} as {held}")
        if listed is not None:
            con.execute(f"create table {LIST} as {listed}")
    return path


# 1,000 beans: 300 of `big`, 20 of `small` and 680 of 68 others, ten each.
OLD = """select i::integer as bean, 1.0::double as price, case when i < 300 then 'big'
when i < 320 then 'small' else 'r' || (i // 10) end as roaster from range(1000) t(i)"""
LEFT = "select unnest([{}])::varchar as maker"


def judged(shop, tmp_path, new: str, listed: str | None, old: str = OLD, **variables):
    """What holds the build, what was let through and what the record holds."""
    first = warehouse(tmp_path / "old.db", old)
    second = warehouse(tmp_path / "new.db", new.format(old=f"({old})"), listed)
    counts = []
    for path in (first, second):
        with duckdb.connect(str(path), read_only=True) as con:
            counts += con.execute(f"select count(*) from {BEANS}").fetchone()
    change = {"rows": dict(zip(("old", "new"), counts, strict=True)), "same": False, "columns": {}}
    changes = {"old": "a", "new": "b", "inputs": {}, "tables": {BEANS: change}}
    changes["contracts"] = {"added": {}, "removed": {}, "changed": {}}
    tables = shop.tables
    rows.add(
        changes,
        first,
        second,
        {BEANS: tables["fct_beans"]},
        left_out=taken_out.of(tables, taken_out.counts(tables, variables)),
    )
    allowed = run._allowed(tables)
    return (
        release.shrunk(changes, 0.01, allowed),
        release.let_through(changes, 0.01, allowed),
        changes,
    )


@pytest.mark.smoke
@pytest.mark.parametrize("pass_rows", [20_000_000, 90])
def test_a_large_request_alone_is_served_and_its_rows_are_counted(
    roasted, tmp_path, monkeypatch, pass_rows
) -> None:
    monkeypatch.setattr(rows, "PASS_ROWS", pass_rows)
    new = "from {old} where roaster not in ('big', 'small')"
    # A name that stands twice is one, and an empty one is nobody's.
    held, through, changes = judged(
        roasted, tmp_path, new, LEFT.format("'big', 'big', 'small', null")
    )
    assert held == []
    assert through == [
        f"{BEANS}: 320 of 1,000 rows were taken out: 2 names in int_left: they asked"
    ]
    past = changes["tables"][BEANS]["past"]
    assert past["gone"] == 320
    assert past["taken"] == {
        "list": "int_left", "most": 2, "reason": "they asked", "rows": 320, "names": 2
    }  # fmt: skip
    said = release.describe(changes)
    assert "  of those gone, taken out: 320 of 2 names in int_left: they asked" in said
    assert "big" not in json.dumps(changes) + "".join([*held, *through, *said])


def allows(shop, word: str, limit: object) -> None:
    """A limit of the contract's own, in place of the one for all tables."""
    if limit:
        shop.edit(MODEL, lambda d: custom(d, word, {"limit": limit, "reason": "sold out"}))


# The 1% for all tables, and a contract's own share: each of the 700 that are left to judge.
AT_THE_LIMIT = [(None, 7, True), (None, 8, False), ("2%", 14, True), ("2%", 15, False)]


@pytest.mark.smoke
@pytest.mark.parametrize(("own", "lost", "passes"), AT_THE_LIMIT)
def test_other_losses_count_as_if_those_taken_out_had_never_been_there(
    roasted, tmp_path, own, lost, passes
) -> None:
    """8 of all 1,000 rows would be 0.8%, and 15 would be 1.5%: both would pass."""
    allows(roasted, "mayLose", own)
    new = f"from {{old}} where roaster <> 'big' and bean < {1000 - lost}"
    # New rows do not make up for them either.
    new += " union all by name select bean + 5000 as bean, 'new' as roaster, price from {old}"
    held, through, _ = judged(roasted, tmp_path, new, LEFT.format("'big'"))
    said = f"{BEANS} lost {lost} of 700 rows ({lost / 700:.1%}), beside 300 of 1 name in int_left"
    assert [line.split(", where its contract")[0] for line in held] == ([] if passes else [said])
    taken = f"{BEANS}: 300 of 1,000 rows were taken out: 1 name in int_left: they asked"
    allowed = [f"{said}: its contract allows 2%: sold out"] if own and passes else []
    assert through == [taken, *allowed]


@pytest.mark.smoke
@pytest.mark.parametrize(("own", "changed", "passes"), AT_THE_LIMIT)
def test_other_values_are_judged_among_the_rows_that_are_left(
    roasted, tmp_path, own, changed, passes
) -> None:
    """The same rows that hold a build as lost ones do as changed ones."""
    allows(roasted, "mayChange", own)
    new = (
        f"select * replace (if(bean >= {1000 - changed}, 9.0, price)::double as price) "
        "from {old} where roaster <> 'big'"
    )
    held, _, _ = judged(roasted, tmp_path, new, LEFT.format("'big'"))
    said = f"{BEANS} changed {changed} of 700 rows ({changed / 700:.1%})"
    assert [line.split(", where its contract")[0] for line in held] == ([] if passes else [said])


NO_BIG = "from {old} where roaster <> 'big'"
ALL = "lost 300 of 1,000 rows (30.0%)"


@pytest.mark.smoke
@pytest.mark.parametrize(
    ("new", "listed", "said"),
    [
        pytest.param(NO_BIG, LEFT.format("'nobody'"), ALL, id="the list names somebody else"),
        pytest.param(NO_BIG, LEFT.format(""), ALL, id="the list is empty"),
        pytest.param(NO_BIG, LEFT.format("'BIG', ' big'"), ALL, id="a name that is nearly it"),
        pytest.param(
            NO_BIG, None, f"{ALL}, and nothing tells which of them were taken out: int_left is not "
            "in the new build", id="no list",
        ),
        pytest.param(
            NO_BIG, "select 'big' as name", f"{ALL}, and nothing tells which of them were taken "
            "out: roaster or the maker of int_left is missing or of another type", id="other list",
        ),
        pytest.param(
            NO_BIG, "select 'big'::blob as maker", f"{ALL}, and nothing tells which of them were "
            "taken out: roaster or the maker of int_left is missing or of another type",
            id="a list of another type",
        ),
        pytest.param(
            "from {old} where bean >= 299", LEFT.format("'big'"), "lost 299 of 1,000 rows (29.9%)",
            id="one row of the name is still there",
        ),
        pytest.param(
            "from {old} where bean >= 340", LEFT.format("'big', 'small', 'r32', 'r33'"),
            "lost 340 of 1,000 rows (34.0%), 340 of 4 names in int_left, where its contract "
            "excuses 2 names at most", id="more names than the contract says",
        ),
        pytest.param(
            "from {old} where false", LEFT.format("'big', 'small'"),
            "lost 1,000 of 1,000 rows (100.0%), 320 of 2 names in int_left",
            id="the table is empty",
        ),
        pytest.param(
            f"{NO_BIG} union all from {{old}} where bean = 999", LEFT.format("'big'"),
            f"{ALL}, and nothing tells which of them were taken out: a key stands twice",
            id="a key stands twice",
        ),
        pytest.param(
            "select * replace (bean::bigint as bean) from {old} where roaster <> 'big'",
            LEFT.format("'big'"), f"{ALL}, and nothing tells which of them were taken out: its key "
            "has other columns than before", id="a key of another type",
        ),
    ],
)  # fmt: skip
def test_what_was_not_shown_to_be_taken_out_is_lost(roasted, tmp_path, new, listed, said) -> None:
    held, through, changes = judged(roasted, tmp_path, new, listed)
    assert held == [f"{BEANS} {said}"]
    assert through == []
    assert "they asked" not in "\n".join(release.describe(changes))


@pytest.mark.smoke
def test_a_row_of_nobody_is_lost_whatever_the_list_holds(roasted, tmp_path) -> None:
    old = f"select * replace (nullif(roaster, 'big') as roaster) from ({OLD})"
    new = "from {old} where roaster is not null"
    held, _, _ = judged(roasted, tmp_path, new, LEFT.format("null"), old)
    assert held == [f"{BEANS} {ALL}"]


@pytest.mark.smoke
def test_a_row_that_only_got_another_name_was_not_taken_out(roasted, tmp_path) -> None:
    """Counted as taken out, the 300 that stayed would make up for the 11 that went."""
    new = "select * replace (replace(roaster, 'big', 'new') as roaster) from {old} where bean < 989"
    held, through, _ = judged(roasted, tmp_path, new, LEFT.format("'big'"))
    lost = f"{BEANS} lost 11 of 1,000 rows (1.1%)"
    assert held == [lost, f"{BEANS} changed 300 of 1,000 rows (30.0%)"] and through == []


@pytest.mark.smoke
def test_two_builds_from_before_the_columns_excuse_nothing(roasted, tmp_path) -> None:
    old = f"select * exclude (roaster) from ({OLD})"
    held, _, _ = judged(roasted, tmp_path, "from {old} where bean >= 300", "select 1 as x", old)
    assert len(held) == 1 and f"{ALL}, and nothing tells which" in held[0]


@pytest.mark.smoke
def test_what_a_contract_lets_it_lose_is_counted_without_those_taken_out(roasted, tmp_path) -> None:
    roasted.edit(MODEL, lambda d: custom(d, "mayLose", {"limit": 10, "reason": "sold out"}))
    new = "from {old} where roaster <> 'big' and bean < 990"
    held, through, _ = judged(roasted, tmp_path, new, LEFT.format("'big'"))
    assert held == [] and len(through) == 2
    (tmp_path / "again").mkdir()
    held, _, _ = judged(
        roasted, tmp_path / "again", new.replace("990", "989"), LEFT.format("'big'")
    )
    assert held == [
        f"{BEANS} lost 11 of 700 rows (1.6%), beside 300 of 1 name in int_left, where its "
        "contract allows 10 rows"
    ]


@pytest.mark.smoke
@pytest.mark.parametrize(
    ("held_by", "said"),
    [(1, None), (0, "where its contract excuses 0 names at most"), (2.0, "no whole number"),
     (True, "no whole number"), ("many", "no whole number"), (None, "no whole number"),
     (-1, "the setting may_leave is below 0"),
     (2**31 - 1, None), (2**31, "too large for its type, INTEGER"),
     (10**30, "too large for its type, INTEGER")],
)  # fmt: skip
def test_only_a_whole_number_of_its_type_says_how_many_may_go(
    roasted, tmp_path, held_by, said
) -> None:
    roasted.edit("covenant.yaml", lambda d: d.update(
        settings={"may_leave": {"type": "INTEGER", "var": "asked.names"}}))  # fmt: skip
    path = roasted.root / MODEL
    path.write_text(path.read_text().replace("names: 2", "names: $may_leave"))
    asked = {} if held_by is None else {"asked": {"names": held_by}}
    new = "from {old} where roaster <> 'big'"
    held, through, _ = judged(roasted, tmp_path, new, LEFT.format("'big'"), **asked)
    assert (len(held), len(through)) == ((0, 1) if said is None else (1, 0))
    assert said is None or said in held[0]


@pytest.mark.smoke
def test_a_build_that_wrote_down_no_value_excuses_nothing(roasted) -> None:
    roasted.edit("covenant.yaml", lambda d: d.update(settings={"may_leave": {"type": "INTEGER"}}))
    path = roasted.root / MODEL
    path.write_text(path.read_text().replace("names: 2", "names: $may_leave"))
    (given,) = taken_out.of(roasted.tables, {}).values()
    assert given.names is None and "wrote down no value" in str(given.unsaid)


# ------------------------------------- the whole way, for a project that stages its own files

# 60 orders of `big` and 140 of `b`; then those of `big` are gone, and one more of it says why.
BEFORE = [f"{maker}-{n}" for maker, many in (("big", 60), ("b", 140)) for n in range(many)]
AFTER = [*BEFORE[60:], "big-left"]
LEFT_ONE = "1 name in int_left"


def staged(shop, ids: list[str], **given: object) -> Staged:
    """What the project's own job wrote, and the dbt variables it gives the build."""
    folder = shop.root / f"lake-of-{len(ids)}"
    if not folder.is_dir():
        listed = ", ".join(f"'{one}'" for one in ids)
        duckdb.sql(
            f"COPY (SELECT unnest([{listed}]) AS order_id, DATE '2026-02-03' AS ordered_on, "
            "'placed' AS status, 5.00::DECIMAL(18, 2) AS amount, "
            "TIMESTAMP '2026-02-03 10:00:00' AS updated_at, '2026-02-03' AS day) "
            f"TO '{folder}' (FORMAT parquet, PARTITION_BY day)"
        )
    found = {p.relative_to(folder).as_posix(): p for p in folder.rglob("*.parquet")}
    return Staged({"orders": found}, vars=dict(given))


@pytest.fixture
def leaving(typed):
    maker = ("VARCHAR*", {"expression": "split_part(order_id, '-', 1)"})
    table(typed, "int_made", {"order_id": "VARCHAR!", "maker": maker}, source="int_orders")
    table(typed, "int_left", {"maker": "VARCHAR!"}, source="int_made", grain=["maker"],
          filter="order_id like '%-left'")  # fmt: skip
    table(typed, "fct_made", {"order_id": "VARCHAR!", "maker": "VARCHAR*"}, source="int_made",
          layer="marts", takenOut=GIVEN | {"on": {"maker": "maker"}, "names": "$may_leave"},
          matching=[{"model": "int_left", "on": {"maker": "maker"}, "rows": "drop"}])  # fmt: skip
    typed.edit("covenant.yaml", lambda d: d.update(settings={"may_leave": {"type": "INTEGER"}}))
    day = "contracts/models/fct_daily_sales.odcs.yaml"
    typed.edit(day, lambda d: custom(d, "mayChange", {"limit": "not judged", "reason": "one day"}))
    typed.sync()
    return typed


def project_says(shop, value: object, scoped: object = None) -> None:
    """The `vars:` of dbt_project.yml: for all, and under the project's own name."""

    def change(d) -> None:
        d["vars"] = {} if value is None else {"may_leave": value}
        if scoped is not None:
            d["vars"][d["name"]] = {"may_leave": scoped}

    shop.edit("transform/dbt_project.yml", change)


@pytest.mark.parametrize(
    ("project", "scoped", "given", "said"),
    [
        (5, None, 0, "where its contract excuses 0 names"),
        (0, None, 1, None),
        (1, None, None, None),
        (None, None, None, "the setting may_leave holds no whole number"),
        (5, None, "1", "the setting may_leave holds no whole number"),
        (5, 0, None, "where its contract excuses 0 names"),
        (0, 1, None, None),
        (None, 0, 1, None),
    ],
    ids=[
        "the-build-says-fewer", "the-build-says-more", "the-build-says-nothing", "nobody-says",
        "the-build-says-a-text", "the-project-scope-says-fewer", "the-project-scope-says-more",
        "the-build-goes-before-the-scope",
    ],
)  # fmt: skip
def test_a_staged_build_is_judged_by_the_value_it_was_given(
    leaving, project, scoped, given, said
) -> None:
    project_says(leaving, project, scoped)
    build(leaving.project, staged=staged(leaving, BEFORE))
    first = served(leaving)
    again = staged(leaving, AFTER, **({} if given is None else {"may_leave": given}))
    if said is None:
        made = build(leaving.project, staged=again)
        assert served(leaving) == made.build_id
        assert f"60 of 200 rows were taken out: {LEFT_ONE}" in log(leaving)[-1]["reason"]
        return
    with pytest.raises(BuildHeld) as held:
        build(leaving.project, staged=again)
    assert said in str(held.value) and served(leaving) == first


def test_what_is_written_down_is_what_dbt_fills_in(leaving) -> None:
    """A model that names the setting holds what var() gave it."""
    asked = ("INTEGER", {"expression": "$may_leave"})
    table(leaving, "int_asked", {"order_id": "VARCHAR!", "asked": asked}, source="int_orders")
    leaving.sync()
    builds = leaving.project.lake() / "builds"

    def both(expected: int, **given: object) -> None:
        made = build(leaving.project, staged=staged(leaving, BEFORE, **given), draft="to look at")
        with duckdb.connect(str(builds / made.build_id / "warehouse.duckdb"), read_only=True) as c:
            held = c.execute("select distinct asked from intermediate.int_asked").fetchall()
        assert (held, made.may_take) == ([(expected,)], {"may_leave": expected})

    project_says(leaving, 5)
    both(5)
    project_says(leaving, 5, 2)
    both(2)
    both(3, may_leave=3)
    leaving.edit("transform/dbt_project.yml", lambda d: d.pop("vars"))
    leaving.write("transform/vars.yml", "vars:\n  may_leave: 7\n")
    both(7)


def test_a_stored_draft_is_judged_by_the_value_it_was_built_with(leaving) -> None:
    project_says(leaving, 1)
    build(leaving.project, staged=staged(leaving, BEFORE))
    first = served(leaving)
    lake = leaving.project.lake()

    def drafted(project: int, later: int) -> str:
        project_says(leaving, project)
        made = build(leaving.project, staged=staged(leaving, AFTER), draft="to look at")
        project_says(leaving, later)
        changes = build_diff(leaving.project, leaving.tables, lake, first, made.build_id)
        assert changes["tables"]["marts.fct_made"]["past"]["taken"]["most"] == project
        return made.build_id

    with pytest.raises(BuildHeld, match="where its contract excuses 0 names"):
        serve(leaving.project, drafted(0, later=5), "looked at")
    assert served(leaving) == first
    kept = drafted(2, later=0)
    serve(leaving.project, kept, "looked at")
    assert served(leaving) == kept


def without_key(d) -> None:
    for column in d["schema"][0]["properties"]:
        column.pop("primaryKey", None), column.pop("primaryKeyPosition", None)
    custom(d, "noKey", "a list of what was sold")


@pytest.mark.parametrize(
    ("given", "why"),
    [
        (lambda d: [c.update(value=None) for c in d["customProperties"]
                    if c["property"] == "takenOut"], "give {list"),
        ({"names": 0}, "give {list"),
        ({"names": True}, "give {list"),
        ({"names": None}, "give {list"),
        ({"names": "2"}, "give {list"),
        ({"names": "$nowhere"}, "names: $nowhere is no setting of this project"),
        ({"reason": " "}, "give {list"),
        ({"on": {}}, "give {list"),
        ({"on": {"maker": "roaster", "day": "bean"}}, "give {list"),
        ({"more": 1}, "give {list"),
        ({"list": "dec_nobody"}, "no contract defines the model dec_nobody"),
        ({"list": "stg_orders", "on": {"status": "roaster"}}, "stg_orders is raw"),
        ({"list": "fct_beans", "on": {"roaster": "roaster"}}, "can't list what was taken out of"),
        ({"on": {"roaster": "maker"}}, "int_left has no column roaster"),
        ({"on": {"maker": "maker"}}, "fct_beans has no column maker"),
        ({"on": {"maker": "bean"}}, "maker is VARCHAR and bean is INTEGER"),
        (without_key, "needs a primary key"),
        (lambda d: custom(d["schema"][0]["properties"][1], "expectedToChange", "it moves"),
         "roaster is expected to change"),
    ],
)  # fmt: skip
def test_a_word_that_could_excuse_the_wrong_rows_is_refused(roasted, given, why) -> None:
    def change(d) -> None:
        if callable(given):
            return given(d)
        (said,) = [c for c in d["customProperties"] if c["property"] == "takenOut"]
        said["value"] = {k: v for k, v in (GIVEN | given).items() if v is not None}

    path = roasted.root / MODEL
    document = yaml.safe_load(path.read_text())
    change(document)
    path.write_text(yaml.safe_dump(document))
    with pytest.raises(ContractError) as refused:
        roasted.tables  # noqa: B018 - reading them is what refuses
    assert f"{MODEL}, fct_beans: takenOut: " in str(refused.value) and why in str(refused.value)


def test_a_list_that_is_never_stored_is_refused(roasted) -> None:
    ephemeral = lambda d: d["layers"]["intermediate"].update(materialized="ephemeral")  # noqa: E731
    roasted.edit("covenant.yaml", ephemeral)
    with pytest.raises(ContractError, match="takenOut: int_left is never stored; name a model"):
        roasted.tables  # noqa: B018


def test_the_word_is_for_a_served_table(roasted) -> None:
    table(roasted, "int_beans", {"bean": "INTEGER!", "roaster": "VARCHAR"}, source="int_orders",
          takenOut=GIVEN)  # fmt: skip
    with pytest.raises(ContractError, match="int_beans: takenOut: it is for a served table"):
        roasted.tables  # noqa: B018


def test_a_build_takes_a_shop_out_and_still_holds_what_was_lost(shop) -> None:
    """The whole way, with dbt: the request and the orders come in as data."""
    maker = ("VARCHAR*", {"expression": "split_part(order_id, '-', 1)"})
    table(shop, "int_made", {"order_id": "VARCHAR!", "maker": maker}, source="int_orders",
          filter="status <> 'cancelled'")  # fmt: skip
    table(shop, "int_left", {"maker": "VARCHAR!"}, source="int_made", grain=["maker"],
          filter="order_id like '%-left'")  # fmt: skip
    table(shop, "fct_made", {"order_id": "VARCHAR!", "maker": "VARCHAR*"}, source="int_made",
          layer="marts", takenOut=GIVEN | {"on": {"maker": "maker"}, "names": "$may_leave"},
          matching=[{"model": "int_left", "on": {"maker": "maker"}, "rows": "drop"}])  # fmt: skip
    # A second table that says it too, as they are counted one after the other.
    table(shop, "fct_orders", {"order_id": "VARCHAR!", "maker": "VARCHAR*"}, source="fct_made",
          layer="marts", takenOut=GIVEN | {"on": {"maker": "maker"}})  # fmt: skip
    shop.edit("covenant.yaml", lambda d: d.update(settings={"may_leave": {"type": "INTEGER"}}))
    may_leave = lambda n: shop.edit(  # noqa: E731
        "transform/dbt_project.yml", lambda d: d.update(vars={"may_leave": n}))  # fmt: skip
    may_leave(1)
    day = "contracts/models/fct_daily_sales.odcs.yaml"
    shop.edit(day, lambda d: custom(d, "mayChange", {"limit": "not judged", "reason": "one day"}))
    for name in ("fct_made", "fct_orders"):
        port = {"name": name, "version": "1.0.0", "contractId": name}
        shop.edit("products/sales.odps.yaml", lambda d, port=port: d["outputPorts"].append(port))
    shop.sync()
    orders = [row(f"{m}-{n}") for m, many in (("big", 60), ("b", 140)) for n in range(many)]
    land(shop, HEADER + b"".join(orders))
    build(shop.project)
    first = served(shop)

    lost = [line.replace(b"placed", b"cancelled") for line in orders[-3:]]
    land(shop, HEADER + b"".join([*orders[:-3], *lost, row("big-left")]))
    with pytest.raises(BuildHeld, match=r"lost 3 of 140 rows \(2.1%\), beside 60 of 1 name"):
        build(shop.project)
    assert served(shop) == first

    land(shop, HEADER + b"".join([*orders, row("big-left")]))
    may_leave(0)
    with pytest.raises(BuildHeld, match="1 name in int_left, where its contract excuses 0 names"):
        build(shop.project)
    may_leave(1)
    made = build(shop.project).build_id
    assert served(shop) == made
    assert ask(shop, "select count(*), count(distinct maker) from marts.fct_made") == [(140, 1)]
    assert (
        "60 of 200 rows were taken out: 1 name in int_left: they asked" in log(shop)[-1]["reason"]
    )
    record = json.loads((shop.project.lake() / "builds" / made / "diff.json").read_text())
    for name in ("marts.fct_made", "marts.fct_orders"):
        taken = record["tables"][name]["past"]["taken"]
        assert (taken["rows"], taken["names"]) == (60, 1)
