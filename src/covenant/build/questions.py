"""Write the queries that an app asks with (queries.py, ask.py) into the folder of a build.

The SQL is what dbt compiled for this build, so its rules and settings are the build's own. Only the
name of each relation is another. Before a query is written, it is shown to work without the
warehouse, and it is asked once over the build's own rows: it has to give the rows of the table that
the same SQL made. An input that is `empty` in the app has its rows there, as the table was made
from them.

`covenant build` does this once dbt has passed. A project that runs dbt itself calls `write` with
the folder of dbt's target, before it puts its new tables in place, and keeps the query beside them.
Where that run left out a model that nothing changed for (unchanged.py), its SQL is that of the
query in `before`, the folder of the build before.
"""

import json
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

import duckdb

from covenant import queries
from covenant.ask import EMPTY, FOLDER, GIVEN, AskError, Input, Query, described, digest, step
from covenant.contracts import Table, Tables
from covenant.lake.store import atomic_write
from covenant.project import Project, ServedRows
from covenant.sqltext import literal, quote


class QueryRefused(ValueError):
    """What dbt compiled is no query that an app can ask."""


def write(
    project: Project,
    tables: Tables,
    warehouse: Path,
    target: Path,
    folder: Path,
    build_id: str,
    before: Path | None = None,
) -> dict[str, str]:
    """Write each query, and give the digest of its file."""
    models = {t.model_name: t for t in tables.values()}
    found = {}
    if asked := queries.every(tables, project.config.queries):
        compiled = _compiled(target)
        for name, steps in asked.items():
            query = _query(name, build_id, steps, project, models, compiled, before)
            _check_alone(query)
            _check_same(query, models, warehouse, project.config.build.memory_limit)
            text = query.document()
            path = folder / FOLDER / f"{name}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(path, text)
            found[name] = digest(text)
    return found


def _compiled(target: Path) -> dict[str, Mapping[str, Any]]:
    """dbt's node of each model, by the model's name."""
    nodes = json.loads((target / "manifest.json").read_text(encoding="utf-8"))["nodes"].values()
    return {node["name"]: node for node in nodes if node["resource_type"] == "model"}


def _query(
    name: str,
    build_id: str,
    steps: Collection[Table],
    project: Project,
    models: Mapping[str, Table],
    compiled: Mapping[str, Mapping[str, Any]],
    before: Path | None,
) -> Query:
    asked = project.config.queries[name]
    called = {
        str(compiled[model]["relation_name"]): step(model)
        for model in (*asked.inputs, *(table.model_name for table in steps))
    }
    sql = {}
    there = before is not None and (before / FOLDER / f"{name}.json").is_file()
    earlier = Query.open(before, name).steps if before is not None and there else {}
    for table in steps:
        text = compiled[table.model_name].get("compiled_code") or earlier.get(table.model_name)
        if not text:
            raise QueryRefused(
                f"queries: {name}: dbt did not compile {table.model_name} in this run. Run dbt "
                f"compile --select +{asked.model}"
            )
        for relation, own in called.items():
            text = text.replace(relation, own)
        sql[table.model_name] = text.strip()
    inputs = {}
    for model, source in asked.inputs.items():
        columns = models[model].columns
        inputs[model] = Input(
            source=_named(models[source.served]) if isinstance(source, ServedRows) else source,
            columns={column.name: column.kind for column in columns},
            required=[column.name for column in columns if column.required],
        )
    gives = {column.name: column.kind for column in models[asked.model].columns}
    return Query(name, build_id, sql, inputs, gives)


def _named(table: Table) -> str:
    return f"{table.schema}.{table.model_name}"


def _check_alone(query: Query) -> None:
    """Whether it runs where there is nothing but the tables that it names."""
    with duckdb.connect(config={"enable_external_access": "false"}) as con:
        con.execute("SET TimeZone = 'UTC'")
        stands: dict[str, dict[str, str]] = {}
        for one in query.inputs.values():
            if one.source not in (GIVEN, EMPTY):
                stands.setdefault(one.source, {}).update(one.columns)
        relations = {}
        for at, (table, columns) in enumerate(stands.items()):
            _stand_in(con, f"served_{at}", columns)
            relations[table] = f"served_{at}"
        none = {name: f"none_{name}" for name, i in query.inputs.items() if i.source == GIVEN}
        for name, called in none.items():
            _stand_in(con, called, query.inputs[name].columns)
        try:
            found = described(con, query.sql(relations, none))
            query.ask({name: [] for name in none}, con=con, relations=relations)
        except (duckdb.Error, AskError) as exc:
            raise QueryRefused(
                f"queries: {query.name} can't be asked without the warehouse: {exc}"
            ) from None
    for column, kind in query.gives.items():
        if found[column] != kind:
            raise QueryRefused(
                f"queries: {query.name} gives {column} as {found[column]}, and its contract says "
                f"{kind}"
            )


def _stand_in(con: duckdb.DuckDBPyConnection, name: str, columns: Mapping[str, str]) -> None:
    """An empty table with these columns."""
    listed = ", ".join(f"{quote(column)} {kind}" for column, kind in columns.items())
    con.execute(f"create temp table {name} ({listed})")


def _check_same(
    query: Query,
    models: Mapping[str, Table],
    warehouse: Path,
    limit: str,
) -> None:
    """Whether it gives the rows of its model, from the rows that this one was made from."""
    model = [*query.steps][-1]
    with duckdb.connect(str(warehouse), read_only=True) as con:
        con.execute("SET TimeZone = 'UTC'")
        con.execute(f"SET memory_limit = {literal(limit)}")
        relations = {table: ".".join(map(quote, table.split(".", 1))) for table in query.reads}
        own = {
            name: _relation(models[name])
            for name, one in query.inputs.items()
            if one.source in (GIVEN, EMPTY)
        }
        chosen = ", ".join(map(quote, query.gives))
        there = f"select {chosen} from {_relation(models[model])}"
        found = con.execute(
            f"with answered as materialized ({query.sql(relations, own)}), made as ({there}) "
            "select (select count(*) from (from answered except all from made)), "
            "(select count(*) from (from made except all from answered))"
        ).fetchone()
    more, less = found or (0, 0)
    if more or less:
        raise QueryRefused(
            f"queries: {query.name} was asked over the rows of this build and gives {more} rows "
            f"that {model} has not, and lacks {less} that it has. Does a served table that it "
            "reads hold other rows than the model it stands for?"
        )


def _relation(table: Table) -> str:
    return f"{quote(table.schema)}.{quote(table.model_name)}"
