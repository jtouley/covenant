"""`queries` in covenant.yaml: an app asks with the SQL of a model, over rows that are in no table.

    queries:
      wine_portrait:
        model: int_portraits
        inputs:
          int_portrait_subjects: given
          int_review_words: {served: mart_review_words}
          int_page_evidence: empty

The query is `model` and every model between it and its inputs. An input is a model too, and its
contract says which columns it has. Its rows come from the app (`given`), from a served table, or
there are none (`empty`). A build puts the SQL together from what dbt compiled (build/questions.py),
and the app asks with it (ask.py).

What can't work in an app is refused here: a model on the way that is no plain query, one that
reads a table the app has not, and an input that nothing reads.
"""

from collections.abc import Mapping

from covenant.contracts import ContractError, Table, Tables
from covenant.layers import reads
from covenant.products import refs
from covenant.project import Query, ServedRows


def every(tables: Tables, queries: Mapping[str, Query]) -> dict[str, list[Table]]:
    """The models that each query runs, each one after those it reads."""
    found = {}
    for name, query in queries.items():
        try:
            found[name] = _steps(query, {t.model_name: t for t in tables.values()})
        except ContractError as exc:
            raise ContractError(f"covenant.yaml: queries: {name}: {exc}") from exc
    return found


def _check_inputs(query: Query, models: Mapping[str, Table]) -> None:
    for name in (query.model, *query.inputs):
        if name not in models:
            raise ContractError(f"no contract defines the model {name}")
    if query.model in query.inputs:
        raise ContractError(f"{query.model} is what it asks for, and an input too")
    if "given" not in query.inputs.values():
        raise ContractError("no input is given, so each question has one answer: read the table")
    for name, given in query.inputs.items():
        if isinstance(given, ServedRows):
            _check_served(models[name], given.served, models)


def _steps(query: Query, models: Mapping[str, Table]) -> list[Table]:
    _check_inputs(query, models)
    steps: dict[str, Table] = {}
    reached: set[str] = set()

    def add(name: str, way: tuple[str, ...]) -> None:
        if name in query.inputs:
            reached.add(name)
        elif name not in steps:
            for above in _read_by(name, models.get(name), way):
                add(above, (*way, name))
            steps[name] = models[name]

    add(query.model, ())
    if idle := [name for name in query.inputs if name not in reached]:
        raise ContractError(f"{query.model} reads no {', '.join(idle)}. Take it out of inputs")
    return list(steps.values())


def _read_by(name: str, table: Table | None, way: tuple[str, ...]) -> list[str]:
    """What one model on the way reads, or why an app can't run it."""
    named = f"{name} ({' < '.join((*way, name))})" if way else name
    if table is None:
        raise ContractError(f"{named} has no contract, so nothing says what it holds")
    if table.is_raw or table.is_seed or table.is_earlier:
        raise ContractError(
            f"{named} is a table that an app has not. Name it, or a model after it, under inputs: "
            "{served: <a served table with its columns>}, given or empty"
        )
    if table.is_ephemeral:
        raise ContractError(
            f"{named} is never stored ({table.layer} is `materialized: ephemeral`), so dbt has no "
            "query of its own for it. Name it under inputs"
        )
    for word in ("incremental", "history"):
        if table.custom(word):
            raise ContractError(
                f"{named} is {word}, so what it holds depends on the builds before. Name it under "
                "inputs"
            )
    if not table.hand_written and not table.is_python:
        return reads(table)
    if table.calls_python or [*table.project.models_dir.rglob(f"{name}.py")]:
        raise ContractError(f"{named} is Python, which no query can run. Name it under inputs")
    return refs(table)


def _check_served(table: Table, name: str, models: Mapping[str, Table]) -> None:
    """An input's rows can come from a served table that has its columns, under the same names."""
    served = models.get(name)
    if served is None:
        raise ContractError(f"{table.model_name}: no contract defines the model {name}")
    if not served.is_served or served.custom("keepNoCopy"):
        why = "says keepNoCopy" if served.is_served else f"is in the layer {served.layer}"
        raise ContractError(f"{table.model_name}: {name} {why}, so an app may not have it")
    theirs = {column.name: column.kind for column in served.columns}
    for column in table.columns:
        if theirs.get(column.name) != column.kind:
            there = theirs.get(column.name, "not there")
            raise ContractError(
                f"{table.model_name}.{column.name} is {column.kind}, and in {name} it is {there}. "
                "Both need the same columns"
            )
