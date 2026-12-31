"""`slaProperties` says how old the newest row may be, and every build holds it to that."""

import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import duckdb
import pytest
from builds import HEADER, land, row
from models import table

from covenant import cli, latency
from covenant.build.run import BuildFailed, build, latest_build
from covenant.cli import main
from covenant.contracts import ContractError
from covenant.quality import checks

RAW = "contracts/orders.odcs.yaml"
FIELDS = {
    "cup": "INTEGER!",
    "day": "DATE",
    "at": ("TIMESTAMP", {"expression": "cast(src.day as timestamp)"}),
    "said": ("TIMESTAMP WITH TIME ZONE", {"expression": "cast(src.day as timestamptz)"}),
}


def promise(column: str = "day", value: object = 3, unit: str | None = "d", **more) -> dict:
    entry = {"property": "latency", "element": f"int_made.{column}", "value": value, **more}
    return entry | ({"unit": unit} if unit else {})


def with_latency(shop, *entries: dict) -> list:
    table(shop, "int_made", FIELDS, source="int_cups")
    shop.edit("contracts/models/int_made.odcs.yaml", lambda d: d.update(slaProperties=[*entries]))
    tables = shop.tables
    return [c for c in checks(tables["int_made"], tables) if c.name.startswith("latency_")]


def age(check, kind: str, *values: timedelta | None):
    """What a check measures on rows of that age."""
    con, now = duckdb.connect(), datetime.now(UTC)
    con.execute(f"create table made ({check.column} {kind})")
    for value in values:
        at = None if value is None else now - value
        con.execute("insert into made values (?)", [at if kind != "DATE" else at and at.date()])
    return con.execute(check.query.replace("{object}", "made")).fetchone()[0]


def test_the_age_of_the_newest_row_is_measured(cups) -> None:
    (check,) = with_latency(cups, promise())
    assert (check.name, check.severity, check.condition) == (
        "latency_day",
        "warning",
        "value <= 3.0",
    )
    days = [timedelta(days=n) for n in (0, 3, 4, 90, -1)]
    assert [age(check, "DATE", day, days[3]) for day in days[:3]] == [0, 3, 4]
    assert [check.judged(n) for n in (0, 3, 4)] == ["pass", "pass", "warn"]
    # A date that is still to come makes nothing fresh.
    assert age(check, "DATE", days[-1], days[3]) == 90
    # No row has a date up to now: that is no pass, and a warning holds no build.
    held = replace(check, severity="error", warns_without=False)
    for without in ([None], [days[-1]]):
        assert check.judged(age(check, "DATE", *without)) == "warn"
        assert held.judged(age(held, "DATE", *without)) == "not_evaluated"
    # A table without a row, as a new source gives, is not late.
    assert check.judged(age(check, "DATE")) == "pass"


@pytest.mark.parametrize(("column", "kind"), [("at", "TIMESTAMP"), ("said", "TIMESTAMPTZ")])
@pytest.mark.parametrize("zone", ["UTC", "America/Los_Angeles"])
def test_a_time_is_read_in_utc_wherever_the_build_runs(cups, column, kind, zone) -> None:
    (check,) = with_latency(cups, promise(column, 6, "h"))
    con = duckdb.connect()
    con.execute(f"set timezone = '{zone}'")
    utc = "cast((now() - interval 5 hour) at time zone 'UTC' as timestamp)"
    held = utc if kind == "TIMESTAMP" else f"({utc}) at time zone 'UTC'"
    con.execute(f'create table made as select {held} as "{column}"')
    found = con.execute(check.query.replace("{object}", "made")).fetchone()[0]
    assert found == pytest.approx(5, abs=0.01)


@pytest.mark.parametrize(
    ("entry", "said"),
    [
        (promise("cup"), "a INTEGER has no age"),
        (promise(unit="h"), "a date has no hours"),
        (promise(unit="fortnight"), "unit d for days or h for hours"),
        (promise(value="soon"), "value is a number"),
        (promise(value=-1), "value is a number"),
        (promise("dy"), "int_made has no column dy"),
        (promise(customProperties=[{"property": "severity", "value": "fatal"}]), "severity is"),
    ],
)
def test_a_latency_that_cannot_be_measured_is_refused(cups, entry, said) -> None:
    with pytest.raises(ContractError, match=said):
        with_latency(cups, entry)


HOLDS = [{"property": "severity", "value": "error"}]


@pytest.mark.parametrize(
    ("element", "said"),
    [
        ("int_mde.day", "int_mde.day is no <table>.<column>"),
        ("int_made", "int_made is no <table>.<column>"),
        # Each is judged by itself, though the first is checked.
        ("int_made.day, made", "latency: made is no <table>.<column>"),
        ("int_made.day,", "an empty element is no <table>.<column>"),
        # A column of another contract is that one's to promise.
        ("int_cups.day", "int_cups.day is no <table>.<column>"),
    ],
)
@pytest.mark.parametrize("customs", [{}, {"customProperties": HOLDS}])
def test_a_latency_of_no_known_column_is_refused(cups, element, said, customs) -> None:
    with_latency(cups, promise() | {"element": element} | customs)
    with pytest.raises(ContractError, match=re.escape(said)) as refused:
        latency.check(cups.tables)
    assert "contracts/models/int_made.odcs.yaml" in str(refused.value)


def test_a_latency_that_holds_a_build_names_what_it_measures(cups) -> None:
    for_all = {"property": "latency", "value": 1}
    with_latency(cups, for_all)
    latency.check(cups.tables)  # a statement for people
    with_latency(cups, for_all | {"customProperties": HOLDS})
    with pytest.raises(ContractError, match="severity goes with an element"):
        latency.check(cups.tables)


def test_a_latency_of_what_is_no_table_here_is_for_people(cups) -> None:
    def beside(entry: dict) -> None:
        table(cups, "int_made", {"cup": "INTEGER!", "day": "DATE"})
        topic = {"name": "sales", "physicalType": "topic",
                 "properties": [{"name": "at", "logicalType": "timestamp"}]}  # fmt: skip
        cups.edit("contracts/models/int_made.odcs.yaml", lambda d: d["schema"].append(topic))
        cups.edit("contracts/models/int_made.odcs.yaml", lambda d: d.update(slaProperties=[entry]))

    both = promise() | {"element": "int_made.day, sales.at"}
    beside(both)
    latency.check(cups.tables)
    assert latency.for_people(cups.tables) == ["int_made: latency of sales.at"]
    beside(both | {"customProperties": HOLDS})
    with pytest.raises(ContractError, match="sales.at is of no table that a build checks"):
        latency.check(cups.tables)


def test_a_check_refuses_a_latency_of_a_table_misspelt(shop, capsys) -> None:
    entry = {"property": "latency", "element": "order.ordered_on", "value": 3, "unit": "d"}
    shop.edit(RAW, lambda d: d.update(slaProperties=[entry | {"customProperties": HOLDS}]))
    assert main(["--root", str(shop.root), "check"]) == 1
    assert "order.ordered_on is no <table>.<column>" in capsys.readouterr().err


def test_what_no_check_holds_is_told(cups, capsys) -> None:
    others = [{"property": "retention", "value": 4}, {"property": "latency", "value": 1}]
    assert len(with_latency(cups, promise(unit=None), *others)) == 1
    assert latency.for_people(cups.tables) == ["int_made: retention", "int_made: latency"]
    cups.write("transform/models/intermediate/int_cups.sql", "select 1")
    cups.edit("covenant.yaml", lambda d: d.update(handwritten="allow"))
    main(["--root", str(cups.root), "generate"])
    said = "No check holds these levels of service (slaProperties): int_made: retention, int_made: "
    assert said in capsys.readouterr().out


def test_a_source_that_stopped_is_told_though_nothing_is_built_again(shop, capsys) -> None:
    entry = {"property": "latency", "element": "orders.ordered_on", "value": 36500, "unit": "d"}
    shop.edit(RAW, lambda d: d.update(slaProperties=[entry])).sync()
    land(shop, shop.sample)
    build = ["--root", str(shop.root), "build"]
    assert main(build) == 0
    assert "LATE" not in capsys.readouterr().err
    # The files stay as they are and the clock goes on, which a shorter limit stands for here.
    hours = [{"property": "severity", "value": "error"}]
    shop.edit(RAW, lambda d: d["slaProperties"][0].update(value=1, customProperties=hours))
    made, _ = latest_build(shop.project.lake())
    assert cli._late(shop.project, made, made.built_at) == 0  # it has just been asked
    assert cli._late(shop.project, made, made.built_at + timedelta(seconds=1)) == 1
    said = "LATE orders: The newest ordered_on is at most 1 day old. It is "
    assert said in capsys.readouterr().err
    main(["--root", str(shop.root), "status"])
    assert said in capsys.readouterr().out
    # A build that is made holds it to the same, and is not served.
    shop.sync()
    assert main(build) == 1
    assert "latency_ordered_on" in capsys.readouterr().err


@pytest.mark.parametrize("tests_per", ["rule", "table"])
def test_rows_without_a_date_up_to_now_hold_a_build_only_if_the_contract_says_so(
    shop, tests_per
) -> None:
    entry = {"property": "latency", "element": "orders.ordered_on", "value": 3, "unit": "d"}
    shop.edit("covenant.yaml", lambda d: d.update(tests_per=tests_per))
    shop.edit(RAW, lambda d: d.update(slaProperties=[entry])).sync()
    land(shop, HEADER + row("Z1", day="2099-01-01"))
    (told,) = [r for r in build(shop.project).quality if r.rule == "latency_ordered_on"]
    assert (told.status, told.value) == ("warn", None)
    holds = [{"property": "severity", "value": "error"}]
    shop.edit(RAW, lambda d: d["slaProperties"][0].update(customProperties=holds)).sync()
    with pytest.raises(BuildFailed, match="no row has a value in ordered_on up to now"):
        build(shop.project)


def test_latency_keeps_a_whole_limit_above_double_precision(cups) -> None:
    limit = 2**53 + 1
    (check,) = with_latency(cups, promise(value=limit))
    assert check.condition == f"value <= {limit}"
    assert [check.judged(n) for n in (limit, limit + 1)] == ["pass", "warn"]
