"""Contracts of models written in a line for each column, and what their SQL does with rows made by
hand, in DuckDB and without dbt."""

import re

import duckdb
import yaml

from covenant.generate import model_sql
from covenant.joins import Resolver

LOGICAL = {"DATE": "date", "BOOLEAN": "boolean", "VARCHAR": "string", "DOUBLE": "number"}
LOGICAL |= {"INTEGER": "integer", "BIGINT": "integer", "TIMESTAMP": "timestamp"}
LOGICAL["TIMESTAMP WITH TIME ZONE"] = "timestamp"


def _column(name: str, given: str | tuple) -> dict:
    kind, words = (given, {}) if isinstance(given, str) else given
    plain = kind.rstrip("!*")
    whole = "array" if plain.endswith("[]") else "object" if plain.startswith("MAP") else "number"
    logical = LOGICAL.get(plain, whole)
    made = {"name": name, "physicalType": plain, "logicalType": logical, "description": "d"}
    if kind != plain and "keyMayBeEmpty" not in words:
        made["required"] = True
    if logical == "array":
        made["items"] = {"logicalType": LOGICAL[plain[:-2]], "physicalType": plain[:-2]}
    if "enum" in words:
        made["enum"] = [{"value": v, "description": "d"} for v in words["enum"]]
    if "to" in words:
        made["relationships"] = [{"to": words["to"]}]
    listed = [{"property": k, "value": v} for k, v in words.items() if k not in ("enum", "to")]
    return made | ({"customProperties": listed} if listed else {})


def table(shop, name: str, fields: dict[str, str | tuple], **customs) -> None:
    """A model's contract. A field is its type, with ! for one of the primary key and * for another
    that is required, or that and its properties."""
    columns = [_column(*field) for field in fields.items()]
    marked = {c: f if isinstance(f, str) else f[0] for c, f in fields.items()}
    for place, name_ in enumerate((c for c, kind in marked.items() if kind.endswith("!")), 1):
        next(c for c in columns if c["name"] == name_).update(
            primaryKey=True, primaryKeyPosition=place
        )
    listed = {name: v for name, v in ({"layer": "intermediate"} | customs).items() if v is not None}
    document = {
        "apiVersion": "v3.2.0", "kind": "DataContract", "id": name, "version": "1.0.0",
        "status": "active",
        "customProperties": [{"property": k, "value": v} for k, v in listed.items()],
        "schema": [{"name": name, "physicalType": "table", "description": "d",
                    "properties": columns}],
    }  # fmt: skip
    shop.write(f"contracts/models/{name}.odcs.yaml", yaml.safe_dump(document, sort_keys=False))


def seed(shop, text: str | bytes, fields, **customs):
    """A list of words that is kept in Git, with its contract."""
    table(shop, "flavor_lexicon", fields, layer=None, seed="flavor_lexicon.csv", **customs)
    path = shop.root / "seeds/flavor_lexicon.csv"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(text.encode() if isinstance(text, str) else text)
    return shop


def expressed(shop, kind: str, expression: str, **customs) -> None:
    """The contract of int_made, over int_cups, with a column x that an expression works out."""
    key = {"shop": "VARCHAR!"} if "grain" in customs else {"cup": "INTEGER!"}
    fields = {**key, "x": (kind, {"expression": expression})}
    table(shop, "int_made", fields, source="int_cups", **customs)


CUPS = {
    "cup": "INTEGER!",
    "shop": "VARCHAR*",
    "day": "DATE*",
    "grade": "VARCHAR",
    "price": "DECIMAL(9, 2)",
    "is_hot": "BOOLEAN",
    "is_big": "BOOLEAN",
    "notes": "VARCHAR[]",
}
ROWS = {
    "int_cups": """
(1, 'a', date '2026-01-01', 'good', 2.00, true,  true,  ['sour', 'sweet']),
(2, 'a', date '2026-01-01', 'bad',  3.00, true,  false, []),
(3, 'a', date '2026-01-03', null,   null, false, null,  null),
(4, 'b', date '2026-01-02', 'best', 5.00, null,  true,  ['sour', null, 'sour'])
) t(cup, shop, day, grade, price, is_hot, is_big, notes)"""
}


def run(sql: str, rows: dict[str, str]) -> list[tuple]:
    """The model's rows, with each model it reads made of `rows`."""
    con = duckdb.connect()
    for name, values in rows.items():
        con.execute(f"create table {name} as from (values {values}")
    return con.execute(re.sub(r"\{\{ \w+\('(\w+)'\) \}\}", r"\1", sql)).fetchall()


def built(shop, name: str) -> str:
    tables = shop.tables
    return model_sql(tables[name], Resolver(tables))


def made(shop, fields: dict, rows: dict[str, str] | None = None, **customs) -> list[tuple]:
    """The rows of int_made, over int_cups if it names no other source, in the order of their text.
    Its SQL is judged first."""
    table(shop, "int_made", fields, **({"source": "int_cups"} | customs))
    shop.generate()
    return sorted(run(built(shop, "int_made"), ROWS | (rows or {})), key=str)


def rule(name: str, query: str, **more) -> dict:
    """A rule in SQL that has to count nothing."""
    return {"name": name, "type": "sql", "description": "d", "dimension": "accuracy",
            "severity": "error", "mustBe": 0, "query": query} | more  # fmt: skip


def made_and_left(shop) -> None:
    """`int_made`, whose `maker` starts each order's id, and `int_left`, who asked to be left
    out: the makers of the orders whose id ends in -left."""
    maker = ("VARCHAR*", {"expression": "split_part(order_id, '-', 1)"})
    table(shop, "int_made", {"order_id": "VARCHAR!", "maker": maker}, source="int_orders",
          filter="status <> 'cancelled'")  # fmt: skip
    table(shop, "int_left", {"maker": "VARCHAR!"}, source="int_made", grain=["maker"],
          filter="order_id like '%-left'")  # fmt: skip
