"""How a publisher's text is read into each type, run in DuckDB on text good and bad."""

import datetime as dt
from decimal import Decimal

import duckdb
import pytest
from conftest import columns, custom

from covenant.staging import problem_select, typed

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
]


@pytest.mark.parametrize(("type_", "logical", "says", "text", "want"), READS)
def test_text_is_read_as_its_type_or_left_empty(shop, type_, logical, says, text, want) -> None:
    def change(d):
        amount = columns(d)["amount"]
        amount.update(physicalType=type_, logicalType=logical, required=False)
        amount.pop("logicalTypeOptions")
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
