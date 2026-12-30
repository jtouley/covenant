"""Models that are never stored: a layer with `materialized: ephemeral` in covenant.yaml.

dbt writes the SQL of such a model into each one that reads it. So what must not be kept, such as an
address that is looked up once, has a contract like any other table and no table. What a contract
promises of it still holds:

- its types, because covenant writes each column as a cast to its contract's type. dbt itself holds
  only a model that it builds to a contract, so one written by hand is refused;
- its rules, which dbt asks of its SQL. Each has a test of its own, as covenant can't measure one
  again on the finished warehouse, and that test is the only one to say how it ended.

And nothing of its rows is left behind by a build:

- a test that reads one keeps no table of the rows that break it, whatever dbt was told
  (macros/store_failures.sql);
- DuckDB's words are cut to the kind of error and the column before dbt has them, as they may
  repeat a value, and those of a model in Python to the class and the line (build/wordless.py);
- no value and no key is written into a record of the build (quality.hides_values).

What another model takes from it is stored there: that one's contract names each column.
"""

from collections.abc import Iterable

from covenant.contracts import ContractError, Table, Tables, model_named


def every(tables: Tables) -> list[Table]:
    return [table for table in tables.values() if table.is_ephemeral]


def readers(tables: Tables, names: Iterable[str]) -> set[str]:
    """Those of the named models that a warehouse has no table or view of."""
    return {*names} & {table.model_name for table in every(tables)}


def check(table: Table, tables: Tables, reads: Iterable[str]) -> None:
    """Refuse what would need the rows of a model that has none, or would keep something of them.
    `reads` are the models that the table is made from."""
    if table.is_ephemeral:
        _check_itself(table)
        return
    kept = next((w for w in ("incremental", "history") if table.custom(w) is not None), None)
    if not (kept or table.is_python):
        return
    for name in sorted(readers(tables, reads)):
        source = model_named(tables, name)
        said = f"{source.layer} is `materialized: ephemeral` in covenant.yaml"
        if kept:
            raise ContractError(
                f"{kept} keeps rows, and a hash of what each was made from, and {name} is not to "
                f"be stored ({said}). Build this table in full"
            )
        raise ContractError(
            f"a model in Python is given tables, and dbt builds none for {name} ({said}). Read it "
            "in a model of SQL"
        )


def _check_itself(table: Table) -> None:
    where = f"{table.layer} is `materialized: ephemeral` in covenant.yaml, so it is never stored"
    if table.is_served:
        raise ContractError(f"{where}, and people read the tables of that layer. Say table there")
    if table.hand_written:
        raise ContractError(
            f"{where}. dbt then holds no model to its contract's types, and covenant only those "
            "that it writes. Give the contract a `source`, or put the model in another layer"
        )
    if table.is_python:
        raise ContractError(
            f"{where}, and dbt can write only SQL into the models that read it. Say table there, "
            "or put this one in another layer"
        )
    for word in ("incremental", "history"):
        if table.custom(word) is not None:
            raise ContractError(f"{where}, and {word} goes on from the rows of the build before")
