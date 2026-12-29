"""`transform`: a function of the project's own package gives a table's rows, and covenant writes
the dbt model that calls it.

    transforms:                                     in covenant.yaml: what may be named
      grade: {row: "shop.grades:grade"}             or batch, group, source: callables.py

    transform: {adapter: python, callable: grade}   in the contract, with
    source: int_answers                             the model whose rows it is given, or
    incremental: {from: int_answers, fingerprint}   that, for a table that keeps rows

    beside: {shops: {model: int_shops, columns: [shop, name]}}       whole tables it reads too
    by: [shop], order: [answered_at, answer_id]                      with a function of a group

A contract names a function by its name in covenant.yaml, so none can have code run that nobody
let in there. The types, what may be empty and the key come from the contract's columns, and the
model reads what the contract names and nothing else.

A row of an incremental table is kept while its input is as it was, and all that it reads
`beside`: each of those tables is part of every fingerprint, as far as its columns are named.
"""

import ast
import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING, Any

from covenant import words
from covenant.contracts import DERIVES, ORDER, ContractError, Table, Tables, model_named
from covenant.project import Function, Project
from covenant.python_reads import beside_input
from covenant.sqltext import directed, quote

if TYPE_CHECKING:
    from pyarrow import DataType

SHAPE = (
    "transform is {adapter: python, callable: <a name under transforms in covenant.yaml>}, with "
    "beside: {<name>: {model: <model>, columns: [...]}} for whole tables that the function reads "
    "too, and by: [columns], order: [columns] for a function of a group"
)
_WORDS = frozenset(("adapter", "callable", "beside", "by", "order"))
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
    function: Function
    input: str | None  # the model whose rows it is given, as the contract names it
    beside: dict[str, tuple[str, tuple[str, ...]]]  # by name: a model, and the columns read of it
    by: tuple[str, ...]
    order: tuple[str, ...]

    @property
    def reads(self) -> list[str]:
        """The models that it reads, by name."""
        given = [self.input] if self.input else []
        return list(dict.fromkeys([*given, *(model for model, _ in self.beside.values())]))


def of(table: Table) -> Transform:
    """As far as the contract and covenant.yaml tell."""
    given = table.custom("transform")
    known = table.project.config.transforms
    if (
        not isinstance(given, dict)
        or not {"adapter", "callable"} <= set(given) <= _WORDS
        or given["adapter"] != "python"
    ):
        raise ContractError(SHAPE)
    if (function := known.get(str(given["callable"]))) is None:
        listed = f"it has {', '.join(known)}" if known else "it has none"
        raise ContractError(
            f"transform: {given['callable']} is no function that covenant.yaml lets a contract "
            f"call. Name it under transforms there, as {{row: <module>:<function>}}; {listed}"
        )
    carried = table.custom("incremental")
    kept = carried.get("from") if isinstance(carried, dict) else None
    found = Transform(
        table,
        function,
        str(kept) if kept else table.source,
        {str(name): _whole(name, one) for name, one in _named(given.get("beside", {})).items()},
        tuple(_columns("by", given.get("by"))),
        tuple(_columns("order", given.get("order"))),
    )
    _check_form(found)
    return found


def _named(given: Any) -> dict[Any, Any]:
    if not isinstance(given, dict):
        raise ContractError(SHAPE)
    return given


def _columns(what: str, given: Any) -> list[str]:
    if given is None:
        return []
    if not isinstance(given, list) or not given or not all(isinstance(c, str) for c in given):
        raise ContractError(f"transform: {what} is a list of columns")
    return given


def _whole(name: Any, given: Any) -> tuple[str, tuple[str, ...]]:
    if (
        not isinstance(name, str)
        or not name.isidentifier()
        or not isinstance(given, dict)
        or set(given) != {"model", "columns"}
        or given["columns"] is None
    ):
        raise ContractError(SHAPE)
    return str(given["model"]), tuple(_columns(f"beside: {name}: columns", given["columns"]))


def _check_form(one: Transform) -> None:
    """That the contract gives a function of this form what it needs."""
    form = one.function.form
    if form == "source" and one.input:
        raise ContractError(
            f"transform: a function of the form source has no input, not {one.input}"
        )
    if form != "source" and one.input is None:
        raise ContractError(
            "transform: say which model's rows the function is given: source: <model>, or "
            "incremental: {from: <model>, fingerprint: <column>} for a table that keeps rows"
        )
    if (form == "group") != bool(one.by and one.order) or bool(one.by) != bool(one.order):
        raise ContractError(
            "transform: by and order go with a function of the form group, which needs both"
        )
    if stray := [item for item in one.order if not ORDER.fullmatch(item)]:
        raise ContractError(
            f'transform: order: "{stray[0]}" is no "<column> [asc|desc] [nulls ...]"'
        )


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
            "the input, or each group, is known by the table's own key"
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
    if one.input is None:
        return
    source, key = model_named(tables, one.input), one.by or tuple(c.name for c in one.table.key)
    if source.is_read_from_files:
        raise ContractError(f"transform: {source.id} is read from its files; give it a model first")
    if stray := [name for name in one.by if not one.table.column(name).is_key]:
        raise ContractError(f"transform: by: {stray[0]} is no part of this table's primary key")
    for name in key:
        _has(source, name, "the key")
        if source.column(name).kind != one.table.column(name).kind:
            raise ContractError(
                f"transform: {name} is {one.table.column(name).kind} here and "
                f"{source.column(name).kind} in {source.id}; give both one type"
            )
    if one.by:
        named = [item.partition(" ")[0] for item in one.order]
        for name in named:
            _has(source, name, "order")
        words.decides("transform", "order", [*one.by, *named], source)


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
    alone where rows are kept. Its module is read and not run."""
    from covenant.build.manifest import package_at  # which reads this module's

    project, target = one.table.project, one.function.target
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
    if one.table.custom("incremental") is None:
        return
    used = dict.fromkeys(beside_input(list(ast.walk(found[-1])), list(ast.walk(tree))))
    if used:
        raise ContractError(
            f"transform: {target} uses {', '.join(used)}. A row is kept while its input is as it "
            "was, so nothing else may decide it"
        )


# ------------------------------------------------------------------------ the model


def python(one: Transform, tables: Tables, header: str) -> str:
    """The dbt model. It is code of the project's in a folder that its own tools read, which have
    a line length of their own."""
    from covenant.incremental import PENDING

    table = one.table
    module, _, name = one.function.target.partition(":")
    key = table.fingerprint
    said = {
        "table": table.model_name,
        "called": one.function.target,
        "form": one.function.form,
        "key": tuple(c.name for c in table.key),
        **({"fingerprint": key} if key else {}),
        **({"by": one.by, "order": tuple(map(_directed, one.order))} if one.by else {}),
    }
    given = []
    if one.input:
        reads = model_named(tables, one.input).model_name
        pending = f'dbt.ref("{table.model_name}{PENDING}")'
        given.append(f"source={pending if key and not one.by else f'dbt.ref({_text(reads)})'}")
        given += [f"pending={pending}"] if key and one.by else []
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


def _directed(item: str) -> str:
    name, _, how = item.partition(" ")
    return f"{quote(name)} {directed(how)}".strip()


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
        con.execute("SET TimeZone = 'UTC'")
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
        return f"pa.decimal128({kind.precision}, {kind.scale})"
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
