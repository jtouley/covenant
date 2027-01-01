"""`source: {served: <table>}`: a build compares its rows with what people read when it began."""

import shutil

import duckdb
import pytest
from builds import HEADER, ask, land, row, served
from conftest import columns
from models import table

from covenant.build import earlier, kept, release, run
from covenant.contracts import ContractError, load_tables
from covenant.lint import sql as gate

MART = "contracts/models/mart_orders.odcs.yaml"
BEFORE = {"order_id": "VARCHAR!", "was": ("INTEGER", {"sourceField": "amount"})}
ORDERS = {"order_id": "VARCHAR!", "status": "VARCHAR*", "amount": ("INTEGER", {"expression": "1"})}
FROM_BEFORE = {"before": {"model": "int_before", "on": {"order_id": "order_id"}}}
CHANGES = {
    "order_id": "VARCHAR!",
    "is_new": ("BOOLEAN", {"expression": "before.order_id is null"}),
    "was": ("INTEGER", {"from": "before.was"}),
}
DAY = "2026-02-01"
STATE = "select item, state, build_id from covenant_served.covenant_served order by item"


def worked_out(amount: str) -> dict:
    return ORDERS | {"amount": ("INTEGER", {"expression": amount})}


def amounts(shop, amount: str) -> None:
    """Another way to work out the figure, so that a build is another one."""
    table(shop, "mart_orders", worked_out(amount), source="int_orders", layer="marts")


def before(shop, fields=BEFORE, **given) -> None:
    table(shop, "int_before", fields, source={"served": "mart_orders"} | given)


@pytest.fixture
def compared(shop):
    """A served table, and a model that says which of its orders people have not seen yet."""
    shop.edit("covenant.yaml", lambda d: d.pop("products"))
    amounts(shop, "1")
    before(shop)
    table(shop, "int_changes", CHANGES, source="int_orders", joins=FROM_BEFORE)
    return shop


@pytest.fixture
def built_twice(compared):
    """A first build, and one more once an order came in."""
    land(compared, HEADER + row("A", DAY) + row("B", "2026-02-02"))
    compared.sync()
    run.build(compared.project)
    first = served(compared)
    land(compared, HEADER + row("C", "2026-02-04"), "2026-02")
    run.build(compared.project)
    return compared, first


def new(shop) -> list[str]:
    asked = "select order_id from intermediate.int_changes where is_new order by all"
    return [order for (order,) in ask(shop, asked)]


def states(shop) -> dict[str, tuple[str, str | None]]:
    return {item: (state, build_id) for item, state, build_id in ask(shop, STATE)}


def test_a_build_reads_what_was_served_before_it(built_twice) -> None:
    shop, first = built_twice
    assert new(shop) == ["C"]
    # What was read of the earlier build differs each time, and says nothing of this one.
    changed = run.build_diff(shop.project, shop.tables, shop.project.lake())["tables"]
    assert "marts.mart_orders" in changed
    assert not [name for name in changed if name.startswith("covenant_served.")]
    assert ask(shop, "select distinct was from intermediate.int_changes order by all") == [
        (1,),
        (None,),
    ]
    assert states(shop)["mart_orders"] == states(shop)["mart_orders.amount"] == ("there", first)
    folder = shop.project.lake() / "builds" / served(shop)
    assert not (folder / earlier.FOLDER).exists()
    # Not a contract of the project's, so no diff says that one was added.
    made = run.read_manifest(shop.project.lake(), served(shop))
    assert not [name for name in made.contracts if name.startswith("covenant_served")]


def test_nothing_was_served_before_a_first_build(compared) -> None:
    land(compared, HEADER + row("A", DAY))
    compared.sync()
    run.build(compared.project)
    assert new(compared) == ["A"]
    assert set(states(compared).values()) == {("first build", None)}


def test_the_same_inputs_keep_the_build_in_use(built_twice) -> None:
    shop, first = built_twice
    second = served(shop)
    log = len(release.serving_log(shop.project.lake() / "builds"))
    assert run.build(shop.project).build_id == second != first
    assert len(release.serving_log(shop.project.lake() / "builds")) == log
    # A second build of them reads the first one, and not the one it repeats.
    assert run.build(shop.project, rebuild=True).build_id == second


def test_a_build_whose_earlier_one_is_gone_is_kept_and_cannot_be_repeated(built_twice) -> None:
    shop, first = built_twice
    shutil.rmtree(shop.project.lake() / "builds" / first)
    assert run.build(shop.project).build_id == served(shop)
    with pytest.raises(run.BuildFailed, match=f"compared with {first}, which is not here"):
        run.build(shop.project, rebuild=True)


def test_a_copy_that_was_pulled_is_compared_with(built_twice, capsys) -> None:
    shop, first = built_twice
    lake, second = shop.project.lake(), served(shop)
    run.keep_served(shop.project, lake)
    shutil.rmtree(lake / "builds" / first)
    directory = lake / "builds" / second
    kept.take(directory, "1GB")
    (directory / "warehouse.duckdb").unlink()
    assert run.build(shop.project).build_id == second
    assert "nothing changed. Here it was compared with" in capsys.readouterr().err
    land(shop, HEADER + row("D", "2026-02-05"), "2026-03")
    run.build(shop.project)
    assert new(shop) == ["D"]
    assert states(shop)["mart_orders"] == ("there", second)


def test_a_copy_that_is_gone_is_no_first_build(built_twice) -> None:
    shop, _ = built_twice
    second = served(shop)
    (shop.project.lake() / "builds" / second / "warehouse.duckdb").unlink()
    land(shop, HEADER + row("D", "2026-02-05"), "2026-03")
    with pytest.raises(run.BuildFailed, match=f"{second} served, and no copy of it is here"):
        run.build(shop.project)
    before(shop, mayBeGone="a comparison is no reason to hold a build")
    shop.sync()
    with pytest.raises(run.BuildHeld, match="which is gone, so nothing could be compared") as held:
        run.build(shop.project)
    asked = shop.project.lake() / "builds" / held.value.build_id
    run.rollback(shop.project.lake(), held.value.build_id, "looked at it")
    assert asked.name == served(shop)
    assert states(shop)["mart_orders"] == ("gone", second)
    assert new(shop) == ["A", "B", "C", "D"]


def test_an_earlier_copy_that_was_changed_is_refused(built_twice) -> None:
    shop, _ = built_twice
    file = shop.project.lake() / "builds" / served(shop) / "warehouse.duckdb"
    file.chmod(0o644)
    with duckdb.connect(str(file)) as con:
        con.execute("update marts.mart_orders set amount = 7")
    land(shop, HEADER + row("D", "2026-02-05"), "2026-03")
    with pytest.raises(run.BuildFailed, match="is not what build-.* served"):
        run.build(shop.project)


def test_a_column_the_earlier_build_lacks_is_empty_and_named(built_twice) -> None:
    shop, _ = built_twice
    second = served(shop)
    fields = ORDERS | {"note": ("VARCHAR", {"expression": "'x'"})}
    table(shop, "mart_orders", fields, source="int_orders", layer="marts")
    before(shop, BEFORE | {"note": "VARCHAR"})
    shop.sync()
    run.build(shop.project)
    assert ask(shop, "select distinct note from intermediate.int_before") == [(None,)]
    assert states(shop)["mart_orders.note"] == ("missing", second)
    assert states(shop)["mart_orders.amount"] == ("there", second)


def test_a_table_the_earlier_build_lacks_is_missing(shop) -> None:
    shop.edit("covenant.yaml", lambda d: d.pop("products"))
    land(shop, HEADER + row("A", DAY))
    shop.sync()
    run.build(shop.project)
    amounts(shop, "1")
    before(shop)
    shop.sync()
    run.build(shop.project)
    assert {state for state, _ in states(shop).values()} == {"missing"}
    assert ask(shop, "select count(*) from intermediate.int_before") == [(0,)]


def test_a_type_that_does_not_hold_the_earlier_values_stops_the_build(built_twice) -> None:
    shop, _ = built_twice
    amounts(shop, "1000")
    shop.sync()
    run.build(shop.project)
    fields = ORDERS | {"amount": ("TINYINT", {"expression": "1"})}
    table(shop, "mart_orders", fields, source="int_orders", layer="marts")
    before(shop, BEFORE | {"was": ("TINYINT", {"sourceField": "amount"})})
    table(
        shop, "int_changes", CHANGES | {"was": ("TINYINT", {"from": "before.was"})},
        source="int_orders", joins=FROM_BEFORE,
    )  # fmt: skip
    shop.sync()
    with pytest.raises(run.BuildFailed, match="amount is a TINYINT now and was a INTEGER in .* 3 "):
        run.build(shop.project)


def test_a_key_the_earlier_build_lacks_stops_the_build(built_twice) -> None:
    shop, _ = built_twice
    fields = {"order": ("VARCHAR!", {"sourceField": "order_id"}), "status": "VARCHAR*"}
    table(shop, "mart_orders", fields, source="int_orders", layer="marts")
    before(shop, {"order": "VARCHAR!"})
    (shop.root / "contracts/models/int_changes.odcs.yaml").unlink()
    shop.sync()
    with pytest.raises(run.BuildFailed, match="has no order, a column of its key"):
        run.build(shop.project)


def test_a_table_is_compared_with_itself(shop) -> None:
    """It is a later table than the one that reads it, and that is no ring."""
    shop.edit("covenant.yaml", lambda d: d.pop("products"))
    fields = {
        "order_id": "VARCHAR!",
        "builds_seen": (
            "INTEGER",
            {"expression": "cast(coalesce(before.builds_seen, 0) + 1 as integer)"},
        ),
    }
    before(shop, {"order_id": "VARCHAR!", "builds_seen": "INTEGER"})
    table(
        shop, "mart_orders", fields, source="int_orders", layer="marts", joins=FROM_BEFORE,
        mayChange={"limit": "100%", "reason": "it counts the builds"},
    )  # fmt: skip
    land(shop, HEADER + row("A", DAY))
    shop.sync()
    run.build(shop.project)
    land(shop, HEADER + row("B", "2026-02-02"), "2026-02")
    run.build(shop.project)
    asked = "select order_id, builds_seen from marts.mart_orders order by all"
    assert ask(shop, asked) == [("A", 2), ("B", 1)]


def test_a_column_needs_only_its_name(compared) -> None:
    shop = compared
    shop.edit(
        "contracts/models/int_before.odcs.yaml",
        lambda d: [columns(d)["was"].pop(w) for w in ("physicalType", "logicalType")],
    )
    assert shop.tables["int_before"].column("was").type == "INTEGER"


def test_a_type_that_goes_round_has_to_be_said(shop) -> None:
    before(shop, {"order_id": "VARCHAR!", "status": "VARCHAR"})
    fields = {"order_id": "VARCHAR!", "status": ("VARCHAR", {"from": "before.status"})}
    table(shop, "mart_orders", fields, source="int_orders", layer="marts", joins=FROM_BEFORE)
    for file, column in (("int_before", "status"), ("mart_orders", "status")):
        shop.edit(
            f"contracts/models/{file}.odcs.yaml",
            lambda d, column=column: [
                columns(d)[column].pop(w) for w in ("physicalType", "logicalType")
            ],
        )
    with pytest.raises(ContractError, match="which takes it from this table"):
        load_tables(shop.project)


def test_the_state_is_a_table_that_a_contract_reads(compared) -> None:
    fields = {"item": "VARCHAR!", "state": "VARCHAR"}
    table(compared, "int_gaps", fields, source="covenant_served", filter="state = 'missing'")
    files = compared.generate()
    assert "covenant_served.sql" in {path.rpartition("/")[2] for path in files}
    (compared.root / "contracts/models/int_before.odcs.yaml").unlink()
    (compared.root / "contracts/models/int_changes.odcs.yaml").unlink()
    with pytest.raises(ContractError, match="No contract defines model covenant_served"):
        compared.generate()


@pytest.mark.parametrize(
    ("source", "said"),
    [
        ({"served": "int_orders"}, "in the layer intermediate, which is not served"),
        ({"served": "nothing"}, "no contract defines the model nothing"),
        ({"served": ["mart_orders"]}, "source is a model, a list of parts, or {served"),
        ({"served": "mart_orders", "mayBeGone": True}, "mayBeGone: <why>"),
        ({"served": "mart_orders", "maybeGone": "x"}, "source is a model"),
        ({"model": "mart_orders"}, "source is a model"),
    ],
)
def test_only_a_served_table_has_an_earlier_one(compared, source, said) -> None:
    table(compared, "int_before", BEFORE, source=source)
    with pytest.raises(ContractError, match=said):
        load_tables(compared.project)


def test_a_table_of_which_no_copy_is_kept_cannot_be_compared_with(compared) -> None:
    private = {"keepNoCopy": "a person may ask for it to be deleted"}
    table(compared, "mart_orders", ORDERS, source="int_orders", layer="marts", **private)
    with pytest.raises(ContractError, match="mart_orders says keepNoCopy, so no copy"):
        load_tables(compared.project)


def test_nothing_made_from_it_is_incremental(compared) -> None:
    fields = {"order_id": "VARCHAR!", "print": "VARCHAR*"}
    given = {"from": "int_before", "key": ["order_id"], "fingerprint": "print"}
    table(compared, "int_kept", fields, incremental=given)
    with pytest.raises(ContractError, match="incremental, and made from covenant_served__mart"):
        compared.generate()


def test_its_sql_passes_the_sql_gate(compared, capsys) -> None:
    compared.sync()
    code = gate.run(compared.root)
    assert (capsys.readouterr().out, code) == ("", 0)


def test_a_project_that_compares_with_nothing_gets_no_macro_for_it(shop) -> None:
    assert not [path for path in shop.generate() if "served" in path]


def test_what_is_kept_for_others_leaves_out_what_was_read(built_twice) -> None:
    shop, _ = built_twice
    run.keep_served(shop.project, shop.project.lake())
    names = kept.names(shop.project.lake() / "builds" / served(shop))
    assert not [name for name in names if "covenant_served" in name]


def test_replay_uses_the_original_previous_warehouse(built_twice, tmp_path):
    from covenant.build import replay, replay_inputs

    shop, first = built_twice
    source = shop.project.lake()
    anchor = served(shop)
    pin = replay._pin(run.read_manifest(source, anchor))
    lake = tmp_path / "isolated"
    replay_inputs.previous(source, lake, pin)
    assert release.latest_id(lake / "builds") == first
    assert release.latest_id(source / "builds") == anchor
    assert run.read_manifest(lake, first) == run.read_manifest(source, first)
    assert earlier.pin(shop.tables, lake, {k: v for k, v in pin.items() if k != "served"}) == {
        "served": pin["served"]
    }
    warehouse = lake / "builds" / first / "warehouse.duckdb"
    warehouse.write_bytes(b"changed")
    with pytest.raises(ValueError, match="previous warehouse"):
        replay_inputs.previous(lake, tmp_path / "retry", pin)
