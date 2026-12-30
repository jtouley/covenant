"""What the tests of builds share: files that land in a shop's lake, and what a build made of it."""

import duckdb
from conftest import Api, Shop

from covenant.build import release, run
from covenant.lake import ingest, remote
from covenant.lake.huggingface import HuggingFace
from covenant.lake.sources import context, load_catalog
from covenant.project import Dataset


def land(shop: Shop, content: bytes, period: str = "2026-01", source: str = "shop-orders"):
    path = shop.root / "by-hand.csv"
    path.write_bytes(content)
    project = shop.project
    ctx = context(project, load_catalog(project)[source], shop.tables)
    entry = ingest.load_file(ctx, period, path)
    path.unlink()
    return entry


def served(shop: Shop) -> str | None:
    return release.latest_id(shop.project.lake() / "builds")


def ask(shop: Shop, sql: str):
    _, warehouse = run.latest_build(shop.project.lake())
    with duckdb.connect(str(warehouse), read_only=True) as con:
        return con.execute(sql).fetchall()


def row(order, day="2026-02-03", status="placed", amount="5.00"):
    return f"{order},{day},{status},{amount},{day} 10:00:00\n".encode()


HEADER = b"order_id,order_date,status,amount,updated_at\n"


SERVED = Dataset(served=True)
KEPT = "owner/shop-lake-served"


def pushed(shop: Shop, there=None):
    """The store, once the served tables of the build in use went to it."""
    there = there or HuggingFace(Api())
    run.keep_served(shop.project, shop.project.lake())
    remote.push(there, shop.project.lake(), KEPT, SERVED)
    return there


def tables_there(held, build_id: str) -> list[str]:
    """The files of a build's tables among those that a dataset holds."""
    return sorted(name for name in held if f"/build={build_id}/" in name)


def copy_there(there, tmp_path, sql) -> None:
    """Change the copy of the served table that a dataset holds, of its newest build."""
    held = there.api.repos[KEPT]
    latest = held["builds/LATEST"].decode().strip()
    (name,) = tables_there(held, latest)
    old, new = tmp_path / "old.parquet", tmp_path / "new.parquet"
    old.write_bytes(held[name])
    duckdb.sql(f"COPY ({sql} from read_parquet('{old}')) TO '{new}' (FORMAT parquet)")
    held[name] = new.read_bytes()


def with_a_note(shop: Shop, sql: str, may_empty: str | None = None, **more) -> None:
    """Have the shop's mart hold a text that may be missing, worked out by `sql`. `more` is what
    else its contract says of it."""

    def change(d) -> None:
        held = [c for c in d["schema"][0]["properties"] if c["name"] != "note"]
        note = {"name": "note", "physicalType": "VARCHAR", "logicalType": "string"}
        note |= {"description": "A text of the day."}
        note |= {"customProperties": [{"property": "expression", "value": sql}]} | more
        if may_empty:
            note["customProperties"].append({"property": "mayEmpty", "value": may_empty})
        d["schema"][0]["properties"] = [*held, note]

    shop.edit("contracts/models/fct_daily_sales.odcs.yaml", change).sync()


def settings(shop: Shop, **given) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(build={**d.get("build", {}), **given}))


def singular(shop: Shop, name: str, sql: str) -> None:
    shop.write(f"transform/tests/{name}.sql", sql)


def log(shop: Shop) -> list[dict]:
    return release.serving_log(shop.project.lake() / "builds")
