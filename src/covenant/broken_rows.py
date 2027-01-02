"""Which rows break a rule, by their keys, for whoever has to mend them.

A refused build says how many rows break a rule. `broken_rows.json` in its folder names the first
20 of each, in the order of their keys. covenant's own checks list theirs, and so does an SQL rule
that selects keys and says so:

    query: select coffee_id from {object} where price_per_100g <= 0
    mustBe: 0
    customProperties:
    - {property: listsBroken, value: true}

The keys are of rows, so they stay in that file: in no log, no record of the build and nothing that
is pushed. A table whose values are not shown is not in it (quality.hides_values), nor is a rule
that reads one, nor a table of derived output.
"""

import json
from collections.abc import Iterable
from pathlib import Path

import duckdb

from covenant.contracts import Table, Tables
from covenant.lake.store import atomic_write
from covenant.placed import relation
from covenant.quality import TABLE, Check, hiding, relations
from covenant.sqltext import IN_UTC, quote
from covenant.yaml_json import register

FILE = "broken_rows.json"
MOST = 20


def write(
    directory: Path, tables: Tables, broken: Iterable[tuple[Table, Check]], warehouse: Path
) -> Path | None:
    """The file, if a rule that lists its rows is broken, of tables whose values may be shown."""
    hides = hiding(tables)
    asked = [
        (table, check)
        for table, check in broken
        if check.rows is not None
        and table.custom("derivedOutput") is None
        and not hides(table.model_name, *check.reads.values())
    ]
    if not asked:
        return None
    known = relations(tables)
    found = {}
    with duckdb.connect(str(warehouse), read_only=True) as connection:
        connection.execute(IN_UTC)
        register(connection)  # a check of `read: yaml` calls it
        for table, check in asked:
            rows = check.rows_sql({**known, TABLE: relation(table)})
            names = [column.name for column in table.key]
            key = ", ".join(map(quote, names))
            listed = f"select {key}, count(*) over () from ({rows}) order by {key} limit {MOST}"
            try:
                held = connection.execute(listed).fetchall()
            except duckdb.Error:  # its text may hold a value of a row
                found[f"{table.id}.{check.name}"] = {"rule": check.description, "unread": True}
                continue
            if held:
                found[f"{table.id}.{check.name}"] = {
                    "rule": check.description,
                    "rows": held[0][-1],
                    "first": [dict(zip(names, row, strict=False)) for row in held],
                }
    if not found:
        return None
    path = directory / FILE
    atomic_write(path, json.dumps(found, indent=1, ensure_ascii=False, default=str) + "\n")
    return path
