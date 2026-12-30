"""`transform`: a function of the project's own package gives a table's rows, and covenant writes
the dbt model that calls it.

    transforms:                                     in covenant.yaml: what may be named
      grade: "shop.grades:grade"                    given a row, it gives a row (callables.py)

    transform: {callable: grade}                    in the contract, with
    source: int_answers                             the model whose rows it is given, or
    incremental: {from: int_answers, fingerprint}   that, for a table that keeps rows

    beside: {shops: {model: int_shops, columns: [shop, name]}}       whole tables it reads too

A contract names a function by its name in covenant.yaml, so none can have code run that nobody
let in there. The types, what may be empty and the key come from the contract's columns, and the
model reads what the contract names and nothing else.

A row of an incremental table is kept while its input is as it was, and all that it reads
`beside`: each of those tables is part of every fingerprint, as far as its columns are named.
"""

import ast
import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING, Any

from covenant.contracts import DERIVES, ContractError, Table, Tables, model_named
from covenant.project import Project
from covenant.python_reads import bound
from covenant.sqltext import IN_UTC, quote

if TYPE_CHECKING:
    from pyarrow import DataType

SHAPE = (
    "transform is {callable: <a name under transforms in covenant.yaml>}, with beside: "
    "{<name>: {model: <model>, columns: [...]}} for whole tables that the function reads too"
)
_PLAIN = {
    "string": "string()", "bool": "bool_()", "binary": "binary()", "date32[day]": "date32()",
    "float": "float32()", "double": "float64()", "time64[us]": 'time64("us")',
    "month_day_nano_interval": "month_day_nano_interval()",
    **{f"{sign}int{size}": f"{sign}int{size}()" for sign in ("", "u") for size in (8, 16, 32, 64)},
}  # fmt: skip


@dataclass(frozen=True)
class Transform:
    """What a contract's `transform` asks for."""

    table: Table
    function: str  # <module>:<function>
    input: str  # the model whose rows it is given, as the contract names it
    beside: dict[str, tuple[str, tuple[str, ...]]]  # by name: a model, and the columns read of it

    @property
    def reads(self) -> list[str]:
        """The models that it reads, by name."""
        return list(dict.fromkeys([self.input, *(model for model, _ in self.beside.values())]))


def of(table: Table) -> Transform:
    """As far as the contract and covenant.yaml tell."""
    given = table.custom("transform")
    known = table.project.config.transforms
    if not isinstance(given, dict) or not {"callable"} <= set(given) <= {"callable", "beside"}:
        raise ContractError(SHAPE)
    if (function := known.get(str(given["callable"]))) is None:
        listed = f"it has {', '.join(known)}" if known else "it has none"
        raise ContractError(
            f"transform: {given['callable']} is no function that covenant.yaml lets a contract "
            f"call. Name it under transforms there, as <module>:<function>; {listed}"
        )
    carried = table.custom("incremental")
    kept = carried.get("from") if isinstance(carried, dict) else None
    if (source := str(kept) if kept else table.source) is None:
        raise ContractError(
            "transform: say which model's rows the function is given: source: <model>, or "
            "incremental: {from: <model>, fingerprint: <column>} for a table that keeps rows"
        )
    beside = given.get("beside")
    if "beside" in given and (not isinstance(beside, dict) or not beside):
        raise ContractError(SHAPE)
    whole = {str(name): _whole(name, one) for name, one in (beside or {}).items()}
    return Transform(table, function, source, whole)


def _whole(name: Any, given: Any) -> tuple[str, tuple[str, ...]]:
    if (
        not isinstance(name, str)
        or not name.isidentifier()
        or not isinstance(given, dict)
        or set(given) != {"model", "columns"}
    ):
        raise ContractError(SHAPE)
    columns = given["columns"]
    if not isinstance(columns, list) or not columns or not all(isinstance(c, str) for c in columns):
        raise ContractError(f"transform: beside: {name}: columns is a list of columns")
    return str(given["model"]), tuple(columns)


def check(table: Table) -> None:
    """What the contract alone tells."""
    of(table)
    source, carried = table.custom("source"), table.custom("incremental")
    if source is not None and (carried is not None or not isinstance(source, str)):
        raise ContractError(
            "transform: its input is one model, named once: by source, or by from under incremental"
        )
    if carried is not None and (not isinstance(carried, dict) or "key" in carried):
        raise ContractError(
            "transform: incremental is {from: <model>, fingerprint: <column>}, since each row of "
            "the input is known by the table's own key"
        )
    if not table.key:
        raise ContractError("transform: a primary key says which row is made from which")
    idle = [
        name for name in (*DERIVES, "derivedOutput", "leavesOut") if table.custom(name) is not None
    ]
    idle += [column.name for column in table.columns if column.says]
    if idle:
        raise ContractError(
            f"{', '.join(idle)}: with transform the function gives every column. Do that in the "
            "model that it reads, or in one that reads this table"
        )


def check_read(one: Transform, tables: Tables) -> None:
    """What the models that it reads have to have."""
    for name, (model, columns) in one.beside.items():
        for column in columns:
            _has(model_named(tables, model), column, f"beside: {name}")
            _handed(model_named(tables, model), column)
    for read in (model_named(tables, name) for name in one.reads):
        if read.is_read_from_files:
            raise ContractError(
                f"transform: {read.id} is read from its files; give it a model first"
            )
    source = model_named(tables, one.input)
    for given in source.columns:
        _handed(source, given.name)
    for name in (column.name for column in one.table.key):
        _has(source, name, "the key")
        if source.column(name).kind != one.table.column(name).kind:
            raise ContractError(
                f"transform: {name} is {one.table.column(name).kind} here and "
                f"{source.column(name).kind} in {source.id}; give both one type"
            )


def _handed(model: Table, column: str) -> None:
    """That a function is given a column's values as they are, as Arrow has a type for them."""
    kind = model.column(column).kind
    if found := re.search(r"UHUGEINT|TIME WITH TIME ZONE|\bBIT\b", kind.replace("STAMP WITH", "")):
        raise ContractError(
            f"transform: {model.id}.{column} is {kind}, and Arrow hands on another value than its "
            f"{found[0]}, so the function would not see it. Cast it in a model before"
        )


def _has(model: Table, column: str, what: str) -> None:
    if column not in [c.name for c in model.columns]:
        raise ContractError(f"transform: {what}: {model.id} has no column {column}")


def check_called(project: Project, tables: Tables) -> None:
    """Refuse a function that no contract calls."""
    made = (t.custom("transform") for t in tables.values())
    called = {str(given.get("callable")) for given in made if isinstance(given, Mapping)}
    if idle := [name for name in project.config.transforms if name not in called]:
        raise ContractError(
            f"transforms: no contract calls {idle[0]}; take it out of covenant.yaml"
        )


# --------------------------------------------------------------------- the function


def check_function(one: Transform) -> None:
    """That the function is there, in a package that a build hashes, and works from its input
    alone where rows are kept, as a model by hand has to. Its module is read and not run."""
    from covenant.build.manifest import package_at  # which reads this module's
    from covenant.incremental_files import of_a_function

    project, target = one.table.project, one.function
    module, _, name = target.partition(":")
    top, *rest = module.split(".")
    if top not in {each.partition(".")[0] for each in project.config.build.packages}:
        raise ContractError(
            f"transform: {target}: no build would say which code {top} was. Name it under "
            "build.packages in covenant.yaml"
        )
    try:
        home = package_at(top)
    except (ImportError, ValueError) as exc:
        raise ContractError(f"transform: {target}: {top} can't be loaded: {exc}") from None
    places = [home.joinpath(*rest, "__init__.py"), home.joinpath(*rest).with_suffix(".py")]
    path = next((p for p in places if p.is_file()), None) if home.is_dir() else home
    if path is None or (home.is_file() and rest):
        raise ContractError(f"transform: {target}: {top} has no module {module}")
    tree = ast.parse(path.read_bytes())
    found = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name]
    if not found:
        raise ContractError(f"transform: {target}: {module} defines no function {name}")
    if [n for n in tree.body if name in _given_by(n)] != found[:1]:
        raise ContractError(
            f"transform: {target}: {module} gives {name} more than one meaning, so another one may "
            "run than the one that is read here. Define it once"
        )
    if one.table.custom("incremental") is None:
        return
    if found_beside := [*of_a_function(target, tree, project)]:
        raise ContractError(f"transform: {'; '.join(found_beside)}")


def _given_by(node: ast.stmt) -> set[str]:
    """The names that one statement of a module gives something."""
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return {node.name}
    inside = list(ast.walk(node))
    return bound(inside) | {n.asname or n.name for n in inside if isinstance(n, ast.alias)}


# ------------------------------------------------------------------------ the model


def python(one: Transform, tables: Tables, header: str) -> str:
    """The dbt model. It is code of the project's in a folder that its own tools read, which have
    a line length of their own."""
    from covenant.incremental import PENDING

    table = one.table
    module, _, name = one.function.partition(":")
    key = table.fingerprint
    said = {
        "table": table.model_name,
        "called": one.function,
        "key": tuple(c.name for c in table.key),
        **({"fingerprint": key} if key else {}),
    }
    reads = f"{table.model_name}{PENDING}" if key else model_named(tables, one.input).model_name
    given = [f"source=dbt.ref({_text(reads)})"]
    if one.beside:
        given.append("beside={")
        for own, (model, columns) in one.beside.items():
            taken = _text(", ".join(map(quote, columns)))
            read = model_named(tables, model).model_name
            given.append(f"    {_text(own)}: dbt.ref({_text(read)}).project({taken}),")
        given.append("}")
    lines = [
        header.format(path=table.relative_path).replace("--", "#", 1),
        "# ruff: noqa",
        "# fmt: off",
        "import pyarrow as pa",
        "",
        "from covenant.callables import Transform",
        f"from {module} import {name} as function",
        "",
        "TRANSFORM = Transform(",
        *(f"    {word}={_text(value)}," for word, value in said.items()),
        "    schema=pa.schema([",
        *(f"        {arrow_field(c.name, c.kind, c.doc, c.never_empty)}," for c in table.columns),
        "    ]),",
        ")",
        "",
        "",
        "def model(dbt, session):",
        "    return TRANSFORM.run(",
        "        function,",
        *(f"        {line}" + ("" if line.endswith(("{", ",")) else ",") for line in given),
        "    )",
        "",
    ]
    return "\n".join(lines)


def _text(value: Any) -> str:
    if isinstance(value, tuple):
        return f"({', '.join(map(_text, value))}{',' if len(value) == 1 else ''})"
    return json.dumps(value, ensure_ascii=False)


@cache
def _arrow(kind: str) -> "DataType":
    """The Arrow type in which DuckDB hands on a type, if it takes it back as the same one."""
    import duckdb

    from covenant.arrow import as_read

    with duckdb.connect() as con:
        con.execute(IN_UTC)
        given = con.sql(f"SELECT CAST(NULL AS {kind}) AS c").to_arrow_table().schema.field(0).type
    if as_read(given) != kind and not kind.startswith(("TIMESTAMP_S", "TIMESTAMP_MS")):
        raise ContractError(
            f"{kind} comes back from Arrow as {as_read(given)}, so a function can't give it. Give "
            "it as a text, and its type in a model that reads this table"
        )
    return given


def arrow_field(name: str, kind: str, doc: Mapping[str, Any], filled: bool) -> str:
    try:
        spelled = _spelled(_arrow(kind), doc)
    except ContractError as exc:
        raise ContractError(f"transform: {name}: {exc}") from None
    return f"pa.field({_text(name)}, {spelled}{', nullable=False' if filled else ''})"


def _part(name: str, kind: "DataType", doc: Mapping[str, Any]) -> str:
    empty = ", nullable=False" if doc.get("required") else ""
    return f"pa.field({_text(name)}, {_spelled(kind, doc)}{empty})"


def _spelled(kind: "DataType", doc: Mapping[str, Any]) -> str:
    """An Arrow type as code, with what the contract says of the parts inside it."""
    from pyarrow import types

    if types.is_list(kind) or types.is_fixed_size_list(kind):
        size = f", {kind.list_size}" if types.is_fixed_size_list(kind) else ""
        return f"pa.list_({_part('item', kind.value_type, doc.get('items') or {})}{size})"
    if types.is_struct(kind):
        said = {str(one.get("name")): one for one in doc.get("properties") or []}
        parts = (_part(field.name, field.type, said.get(field.name, {})) for field in kind)
        return f"pa.struct([{', '.join(parts)}])"
    if types.is_decimal(kind):
        return f"pa.decimal{kind.bit_width}({kind.precision}, {kind.scale})"
    if types.is_timestamp(kind):
        zone = f', tz="{kind.tz}"' if kind.tz else ""
        return f'pa.timestamp("{kind.unit}"{zone})'
    if (plain := _PLAIN.get(str(kind))) is None:
        raise ContractError(f"a function can't give a value of the kind {kind}")
    return f"pa.{plain}"


def models(table: Table) -> Iterator[str]:
    """The models that a table with a transform reads, as far as its contract says."""
    if table.calls_python:
        yield from of(table).reads
