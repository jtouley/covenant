"""How a publisher's text is read into each type, run in DuckDB on text good and bad."""

import datetime as dt
import re
import time
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest
from builds import HEADER, ask, land, row
from conftest import columns, custom

from covenant.build import run
from covenant.build.run import BuildFailed
from covenant.project import parse_yaml
from covenant.staging import _keeps_the_time, problem_select, typed

GROUPED = {"thousandsSeparator": ","}
_BOTH = [("1,005", 1005), ("1,000,000", 1000000), ("-1,005", -1005), ("+1,005", 1005),
         ("1005", 1005), ("5", 5), ("  1,005 ", 1005)]  # fmt: skip
WHOLE_GROUPED = [*_BOTH, ("1,614.0", 1614), ("1,005.5", None)]
NUMBERS_GROUPED = [*_BOTH, ("1,614.0", 1614.0), ("1,005.5", 1005.5)]
NOT_GROUPED = [
    *("1,00", "12,34", ",005", "1005,000", "0,005", "01,005", "-0,005", "1,0000", "1,000,00"),
    *("1,005.", "1,005e3", "1,005%", "(1,005)", "<1,000", "1 005", "1.005,5", "1,,005"),
    *("1, 005", "1,005,", "$1,005", "\uff11,005"),
]

READS = [
    ("INTEGER", "integer", {}, " 12 ", 12),
    ("INTEGER", "integer", {}, "12.0", 12),
    ("INTEGER", "integer", {}, "12.5", None),
    ("DOUBLE", "number", {}, "1e3", 1000.0),
    ("DOUBLE", "number", {}, "n/a", None),
    ("DECIMAL(38, 6)", "number", {}, "1.234567", Decimal("1.234567")),
    ("DECIMAL(38, 6)", "number", {}, "123456789012345678901.5", Decimal("123456789012345678901.5")),
    ("BOOLEAN", "boolean", {"booleanValues": {"true": ["Y"], "false": ["N"]}}, "N", False),
    ("BOOLEAN", "boolean", {"booleanValues": {"true": ["Y"], "false": ["N"]}}, "true", None),
    ("DATE", "date", {"dateFormat": "%d.%m.%Y"}, "03.02.2026", dt.date(2026, 2, 3)),
    ("DATE", "date", {}, "2026-02-30", None),
    ("INTEGER", "integer", {"missingCodes": ["-99"]}, "-99", None),
    ("JSON", "object", {}, '{"a": 1}', '{"a": 1}'),
    ("DOUBLE", None, {}, "nan", None),
    ("DOUBLE", None, {}, "1_000", None),
    ("DOUBLE", "number", {}, "2e+120", 2e120),
    ("DOUBLE", "number", {}, "1.5e+005", 150000.0),
    ("DOUBLE", "number", {}, "9e308", None),
    ("DOUBLE", "number", {}, "1e-400", None),
    ("HUGEINT", "integer", {}, str(2**126), 2**126),
    ("DECIMAL(38, 0)", "number", {}, "9" * 38, Decimal("9" * 38)),
    ("FLOAT", "number", {}, "1e39", None),
    ("FLOAT", "number", {}, "1.5", 1.5),
    # A year has four digits where its layout says %Y, and no word is a date.
    ("DATE", "date", {}, "26-01-02", None),
    ("DATE", "date", {}, "epoch", None),
    ("DATE", "date", {"dateFormat": "%d/%m/%Y"}, "02/01/26", None),
    ("DATE", "date", {"dateFormat": "%d/%m/%y"}, "02/01/26", dt.date(2026, 1, 2)),
    # A filer's slip is what the publisher sent: a rule may judge it, and it is no text to refuse.
    ("DATE", "date", {"dateFormat": "%d-%b-%Y"}, "02-JAN-0024", dt.date(24, 1, 2)),
    ("DATE", "date", {"dateFormat": "%Y%m%d"}, "00240102", dt.date(24, 1, 2)),
    ("DATE", "date", {"dateFormat": "%Y%m%d"}, "2026011", None),  # was the first of January
    ("DATE", "date", {"dateFormat": "%Y-%m%d"}, "2026-0111", dt.date(2026, 1, 11)),
    ("DATE", "date", {"dateFormat": "%d-%b-%Y"}, "02-JAN-024", None),
    ("DATE", "date", {"dateFormat": "%d-%b-%Y"}, "02-JAN-0000", None),
    ("DATE", "date", {"dateFormat": "%d/%m/%Y %H%M"}, "02/01/26 0026", None),
    ("DATE", "date", {"dateFormat": "%d%m%Y"}, "020126", None),
    ("DATE", "date", {"dateFormat": "%d%m%Y"}, "02010024", dt.date(24, 1, 2)),
    # 10, 09 and 99, though 0999 stands at its end and 0099 in it.
    ("DATE", "date", {"dateFormat": "%d%m%Y"}, "100999", None),
    ("DATE", "date", {"dateFormat": "%d%Y%m"}, "02002401", dt.date(24, 1, 2)),
    ("DATE", "date", {"dateFormat": "%d/%m/%Y"}, "2/1/0024", dt.date(24, 1, 2)),
    ("DATE", "date", {"dateFormat": "%d/%m/%Y"}, "2/1/24", None),
    # A DATE takes a time only as midnight: nothing of a moment is cut off.
    (
        "DATE",
        "date",
        {"dateFormat": "%Y-%m-%dT%H:%M:%S.000"},
        "2026-01-02T00:00:00.000",
        dt.date(2026, 1, 2),
    ),
    ("DATE", "date", {"dateFormat": "%Y-%m-%dT%H:%M:%S.000"}, "2026-01-02T00:00:00.500", None),
    (
        "DATE",
        "date",
        {"dateFormat": "%Y-%m-%dT%H:%M:%S.%f"},
        "2026-01-02T00:00:00.000000",
        dt.date(2026, 1, 2),
    ),
    ("DATE", "date", {"dateFormat": "%Y-%m-%dT%H:%M:%S.%f"}, "2026-01-02T00:00:00.000001", None),
    ("DATE", "date", {"dateFormat": "%Y-%m-%dT%H:%M:%S.%f"}, "2026-01-02T00:00:00.0000001", None),
    (
        "DATE",
        "date",
        {"dateFormat": "%Y-%m-%dT%H:%M:%S.%g"},
        "2026-01-02T00:00:00.000",
        dt.date(2026, 1, 2),
    ),
    ("DATE", "date", {"dateFormat": "%d/%m/%Y %H:%M"}, "02/01/2026 00:00", dt.date(2026, 1, 2)),
    ("DATE", "date", {"dateFormat": "%d/%m/%Y %H:%M"}, "02/01/2026 13:45", None),
    (
        "DATE",
        "date",
        {"dateFormat": "%d/%m/%Y %I:%M %p"},
        "02/01/2026 12:00 AM",
        dt.date(2026, 1, 2),
    ),
    ("DATE", "date", {"dateFormat": "%d/%m/%Y %I:%M %p"}, "02/01/2026 12:00 PM", None),
    ("DATE", "date", {}, "2026-01-02T00:00:00.000", None),  # a contract says dateFormat
    ("TIMESTAMP", "timestamp", {}, "2026-01-02 10:00", dt.datetime(2026, 1, 2, 10)),
    ("TIMESTAMP", "timestamp", {}, "2026-01-02T10:00:00Z", dt.datetime(2026, 1, 2, 10)),
    ("TIMESTAMP", "timestamp", {}, "2026-01-02T10:00:00+02:00", None),
    ("TIMESTAMP", "timestamp", {}, "2026-01-02 10:00 PM", None),
    ("TIMESTAMP", "timestamp", {}, "infinity", None),
    ("TIME", "time", {}, "10:00:00", dt.time(10)),
    ("TIME", "time", {}, "10:00:00+02", None),
    # Every part of a list or an object is read as a value of its own would be.
    ("INTEGER[]", "array", {}, "[1, 2.0, null]", [1, 2, None]),
    ("INTEGER[]", "array", {}, "[1, 1.5]", None),
    ("INTEGER[]", "array", {}, '[1, "n/a"]', None),
    ("INTEGER[2]", "array", {}, "[1, 2, 3]", None),
    ("STRUCT(w INTEGER, d DATE[])", "object", {}, '{"w": 3}', {"w": 3, "d": None}),
    ("STRUCT(w INTEGER, d DATE[])", "object", {}, '{"d": ["26-01-02"]}', None),
    ("STRUCT(w INTEGER, d DATE[])", "object", {}, '{"w": 3, "h": 7}', None),
    ("STRUCT(w INTEGER, d DATE[])", "object", {}, "[1]", None),
    ("MAP(VARCHAR, BOOLEAN)", "object", {}, '{"a": true}', {"a": True}),
    ("MAP(VARCHAR, BOOLEAN)", "object", {}, '{"a": "yes"}', None),
    # The names in an object are values too, where the type gives them one.
    ("MAP(DATE, INTEGER)", "object", {}, '{"2026-01-02": 1}', {dt.date(2026, 1, 2): 1}),
    ("MAP(DATE, INTEGER)", "object", {}, '{"26-01-02": 1}', None),
    ("MAP(INTEGER, INTEGER)", "object", {}, '{"1.5": 1}', None),
    # A number in quotes that DuckDB takes for none was an empty item.
    ("BIGINT[]", "array", {}, '["8"]', [8]),
    ("BIGINT[]", "array", {}, '["007", "8"]', None),
    # A DOUBLE is written with 17 digits. An exact number beside it is not to be rounded by one.
    (
        "STRUCT(lat DOUBLE, name VARCHAR)",
        "object",
        {},
        '{"lat": 51.50735123456789, "name": "x"}',
        {"lat": 51.50735123456789, "name": "x"},
    ),
    (
        "MAP(VARCHAR, DOUBLE)",
        "object",
        {},
        '{"a": 0.30000000000000004}',
        {"a": 0.30000000000000004},
    ),
    (
        "STRUCT(lat DOUBLE, n INTEGER)",
        "object",
        {},
        '{"lat": 0.30000000000000004, "n": 3}',
        {"lat": 0.30000000000000004, "n": 3},
    ),
    ("STRUCT(lat DOUBLE, n INTEGER)", "object", {}, '{"lat": 0.5, "n": 1.00000000000000001}', None),
    ("STRUCT(lat DOUBLE, name VARCHAR)", "object", {}, '{"name": 0.10000000000000001}', None),
    ("BIGINT[]", "array", {}, "[123456789012345000.0]", None),
    ("STRUCT(n BIGINT)", "object", {}, '{"n": 123456789012345000.0}', None),
    ("INTEGER[]", "array", {}, "[1.0000000000000000000]", [1]),
    ("STRUCT(lat DOUBLE, more JSON)", "object", {}, '{"more": {"a": 0.10000000000000001}}', None),
    ("STRUCT(lat DOUBLE, more VARCHAR)", "object", {}, '{"more": [12345678901234.567890]}', None),
    (
        "STRUCT(lat DOUBLE, more JSON)",
        "object",
        {},
        '{"lat": 0.30000000000000004, "more": {"a": 0.1}}',
        {"lat": 0.30000000000000004, "more": '{"a":0.1}'},
    ),
    # Sixteen digits that DuckDB gives back as they came, and more that it doesn't.
    (
        "STRUCT(lat DOUBLE, more JSON)",
        "object",
        {},
        '{"lat": 0.5, "more": {"a": 0.8461538461538461}}',
        {"lat": 0.5, "more": '{"a":0.8461538461538461}'},
    ),
    ("JSON[]", "array", {}, "[51.50735123456789]", ["51.50735123456789"]),
    ("JSON[]", "array", {}, "[12345678901234567.89]", None),
    ("STRUCT(n BIGINT, more JSON)", "object", {}, '{"more": 12345678901234567.89}', None),
    ("MAP(BOOLEAN, INTEGER)", "object", {}, '{"true": 3, "false": 4}', {True: 3, False: 4}),
    ("MAP(BOOLEAN, INTEGER)", "object", {}, '{"yes": 3}', None),
    # Bytes are kept as they are sent, blanks too.
    ("BLOB", "string", {}, " a ", b" a "),
    # BST is British to one reader and Bangladesh to DuckDB, and no place is 99 hours off.
    ("TIMESTAMP WITH TIME ZONE", "timestamp", {}, "2026-01-01 10:00:00 BST", None),
    ("TIMESTAMP WITH TIME ZONE", "timestamp", {}, "2026-01-01 10:00:00+99", None),
    # thousandsSeparator: whole groups of three, and a number is never read as another one.
    *(("BIGINT", "integer", GROUPED, sent, value) for sent, value in WHOLE_GROUPED),
    *(("DOUBLE", "number", GROUPED, sent, value) for sent, value in NUMBERS_GROUPED),
    *(
        (kind, logical, GROUPED, sent, None)
        for kind, logical in (("BIGINT", "integer"), ("DOUBLE", "number"))
        for sent in NOT_GROUPED
    ),
    ("DECIMAL(18, 2)", "number", GROUPED, "1,005.567", Decimal("1005.57")),
    ("DECIMAL(38, 6)", "number", GROUPED, "1,005.5", Decimal("1005.5")),
    ("FLOAT", "number", GROUPED, "1,005.5", 1005.5),
    ("UINTEGER", "integer", GROUPED, "+1,005", 1005),
    # More digits than a DOUBLE holds stay as they are.
    ("BIGINT", "integer", GROUPED, "9,223,372,036,854,775,807", 2**63 - 1),
    ("BIGINT", "integer", GROUPED, "12,345,678,901,234,567.0", 12345678901234567),
    ("BIGINT", "integer", GROUPED, "9,223,372,036,854,775,808", None),
    ("HUGEINT", "integer", GROUPED, "12,345,678,901,234,567,890,123", 12345678901234567890123),
    (
        "DECIMAL(38, 6)",
        "number",
        GROUPED,
        "123,456,789,012,345,678,901.5",
        Decimal("123456789012345678901.5"),
    ),
    # A code is compared first, with the text as the publisher sends it.
    ("BIGINT", "integer", GROUPED | {"missingCodes": ["9,999"]}, " 9,999 ", None),
    ("BIGINT", "integer", GROUPED | {"missingCodes": ["9,999"]}, "9999", 9999),
    # Without the word, a comma is read in no number.
    ("BIGINT", "integer", {}, "1,005", None),
]


@pytest.mark.parametrize(("type_", "logical", "says", "text", "want"), READS)
def test_text_is_read_as_its_type_or_left_empty(shop, type_, logical, says, text, want) -> None:
    def change(d):
        amount = columns(d)["amount"]
        amount.update(physicalType=type_, logicalType=logical, required=False)
        amount.pop("logicalTypeOptions")
        if logical is None:
            amount.pop("logicalType")
        for key, value in says.items():
            custom(amount, key, value)

    shop.edit("contracts/orders.odcs.yaml", change)
    table = shop.tables["orders"]
    con = duckdb.connect()
    con.execute("CREATE SCHEMA raw")
    row = {c.name: "x" for c in table.columns if c.name != "amount"}
    names = ", ".join(f"'{value}' AS {name}" for name, value in row.items())
    con.execute(
        f"CREATE TABLE raw.orders AS SELECT {names}, ?::VARCHAR AS amount, "
        "'sha' AS _raw_sha256, '2026-01' AS _period",
        [text],
    )
    found = con.execute(f"SELECT {typed(table.column('amount'))} FROM raw.orders").fetchone()
    assert found == (want,)
    # Text that could not be read is reported as sent; a declared missing code is not a problem.
    unread = con.execute(problem_select(table, tolerated=False) or "").fetchall()
    said = [sent for name, _, sent, *_ in unread if name == "amount"]
    assert said == ([text] if want is None and "missingCodes" not in says else [])


def test_a_long_list_takes_no_longer_an_item_than_a_short_one(shop) -> None:
    """The text of the whole list was read again for each of its items: half a minute for this."""

    def change(d):
        columns(d)["amount"].update(
            physicalType="STRUCT(lat DOUBLE, seen DATE)[]", logicalType="array", required=False
        )
        columns(d)["amount"].pop("logicalTypeOptions")

    shop.edit("contracts/orders.odcs.yaml", change)
    read = typed(shop.tables["orders"].column("amount"))
    point = """'{"lat": ' || (i / 7.0)::double || ', "seen": "2026-01-01"}'"""
    track = f"(SELECT '[' || string_agg({point}, ',') || ']' AS amount FROM range(4000) t(i))"
    began = time.perf_counter()
    assert duckdb.sql(f"SELECT len({read}) FROM {track}").fetchall() == [(4000,)]
    assert time.perf_counter() - began < 10


@pytest.mark.parametrize("name", ["whole", "Whole", "json", "text", "n", "k", "v1", "v2"])
def test_a_column_may_have_a_name_that_its_own_sql_uses(shop, name) -> None:
    def change(d):
        kind = "STRUCT(lat DOUBLE, tags VARCHAR[], sold MAP(DATE, INTEGER))"
        amount = columns(d)["amount"]
        amount.pop("logicalTypeOptions")
        amount.update(name=name, physicalType=kind, logicalType="object", required=False)

    shop.edit("contracts/orders.odcs.yaml", change)
    shop.edit(
        "contracts/models/int_orders.odcs.yaml", lambda d: columns(d)["amount"].update(name=name)
    )
    read = typed(shop.tables["orders"].column(name))
    given = '{"lat": 0.5, "tags": ["a"], "sold": {"2026-01-01": 1}}'
    found = duckdb.sql(f"SELECT ({read}).tags FROM (SELECT '{given}' AS \"{name}\")").fetchall()
    assert found == [(["a"],)]


def test_a_value_is_missed_only_where_its_promise_holds(shop) -> None:
    # One that only warns has a check of its own. What is there has to be read all the same.
    soft = {"required": {"severity": "warning", "reason": "the shop leaves it out at times"}}
    con = duckdb.connect()
    con.execute(
        "CREATE SCHEMA raw; CREATE TABLE raw.orders AS SELECT 'x' AS order_id, "
        "'2026-01-01 00:00:00' AS updated_at, '2026-01-01' AS ordered_on, 'placed' AS status, "
        "unnest([NULL, 'about 5']) AS amount, 'sha' AS _raw_sha256, '2026-01' AS _period"
    )

    def unread() -> list:
        listing = problem_select(shop.tables["orders"], tolerated=False) or ""
        return sorted(row[2] or "" for row in con.execute(listing).fetchall())

    assert unread() == ["", "about 5"]
    shop.edit(
        "contracts/orders.odcs.yaml", lambda d: custom(columns(d)["amount"], "promises", soft)
    )
    assert unread() == ["about 5"]


def test_a_moment_that_is_too_fine_is_told_as_that(shop) -> None:
    shop.edit("contracts/orders.odcs.yaml",
              lambda d: columns(d)["updated_at"].update(physicalType="TIMESTAMP"))  # fmt: skip
    said = problem_select(shop.tables["orders"], tolerated=False)
    assert "a date and time without a zone and with 6 decimals of a second at most" in said


def sent_at(kind: str, layout: str | None) -> Callable:
    """The orders' contract with a column for when each was paid."""

    def change(d) -> None:
        paid = {"name": "paid", "physicalType": kind, "description": "When it was paid."}
        paid["logicalType"] = {"DATE": "date", "TIMESTAMP": "timestamp", "VARCHAR": "string"}[kind]
        if layout:
            paid["customProperties"] = [{"property": "dateFormat", "value": layout}]
        d["schema"][0]["properties"].append(paid)

    return change


@pytest.mark.parametrize(
    ("layout", "sent", "told"),
    [
        ("%Y-%m-%d %H:%M:%S", "2026-01-02 13:45:00", "TIMESTAMP"),
        ("%d/%m/%Y %H:%M", "02/01/2026 13:45", "VARCHAR"),
        ("%m/%d/%Y %I:%M:%S %p", "01/02/2026 01:45:00 PM", "VARCHAR"),
        ("%Y%m%d%H%M%S", "20260102134500", "VARCHAR"),
    ],
)
def test_what_a_refused_time_of_day_says_to_do_leads_to_a_build(shop, layout, sent, told) -> None:
    header = HEADER.replace(b"\n", b",paid\n")
    land(shop, header + row("A1").replace(b"\n", f",{sent}\n".encode()))
    original = (shop.root / "contracts/orders.odcs.yaml").read_text()
    shop.edit("contracts/orders.odcs.yaml", sent_at("DATE", layout)).sync()
    with pytest.raises(BuildFailed) as failed:
        run.build(shop.project)
    said = str(failed.value)
    assert f"make the column a {told} without a dateFormat" in said
    shop.write("contracts/orders.odcs.yaml", original)
    shop.edit("contracts/orders.odcs.yaml", sent_at(told, None)).sync()
    run.build(shop.project)
    kept = sent if told == "VARCHAR" else dt.datetime(2026, 1, 2, 13, 45)
    assert ask(shop, "select paid from staging.stg_orders") == [(kept,)]


def documented(heading: str) -> list:
    """The YAML blocks under a heading of docs/contracts.md."""
    text = (Path(__file__).parents[2] / "docs/contracts.md").read_text()
    part = text.split(f"\n### {heading}\n", 1)[1].split("\n### ", 1)[0]
    return [
        parse_yaml(block, "docs/contracts.md")
        for block in re.findall(r"(?s)```yaml\n(.*?)```", part)
    ]


@pytest.mark.parametrize(
    ("sent", "day"),
    [
        ("02/01/2026 13:45", dt.date(2026, 1, 2)),
        ("02/01/26 13:45", None),
        ("epoch", None),
        ("", None),
        ("31/02/2026 13:45", None),
    ],
    ids=["a good one", "a year of two digits", "a word", "empty", "a day that does not exist"],
)
def test_the_documented_day_of_a_time_is_the_day_or_no_build(shop, sent, day) -> None:
    heading = "A day that is sent with a time"
    assert f"docs/contracts.md shows under '{heading}'" in _keeps_the_time("%d/%m/%Y %H:%M")
    allowed, columns_of_the_next = documented(heading)
    header = HEADER.replace(b"\n", b",paid\n")
    land(shop, header + row("A1").replace(b"\n", f",{sent}\n".encode()))
    shop.edit("covenant.yaml", lambda d: d.update(allowed))
    shop.edit("contracts/orders.odcs.yaml", sent_at("VARCHAR", None))
    next_table = "contracts/models/int_orders.odcs.yaml"
    shop.edit(next_table, lambda d: d["schema"][0]["properties"].extend(columns_of_the_next)).sync()
    if day is None:
        with pytest.raises(BuildFailed):
            run.build(shop.project)
    else:
        run.build(shop.project)
        assert ask(shop, "select paid_on from intermediate.int_orders") == [(day,)]
