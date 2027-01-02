"""What a column takes over from the contract of the table below: a column that is handed on needs
only its name.

    properties:
    - {name: roaster_id, primaryKey: true, primaryKeyPosition: 1, required: true}
    - {name: country}

Its type, with its scale and inner fields, its description, its allowed values and its
classification are said once, where the column is first made. That goes for a column that the table
takes as it is, by its name, `sourceField` or a plain `from`. One that is worked out, mapped,
rounded or given a default says its own, and what is said here is never written over. Of a `source`
of several models, all parts have to agree.

A column with the reason for a missing value (`reasonFor`, reasons.py) keeps saying whose reason it
is, where the table takes that value too, under the name that it has here.

`required` is not taken over, since a join can leave a column empty. Neither are keys,
relationships, quality rules and limits such as a minimum: each is a check of the table it is on. A
column with a limit says its type too, by which ODCS reads the limit.

Everything else in covenant reads the full contracts that this makes. They work on the documents
as they were read, so that `covenant versions` can fill those of an earlier commit too.
"""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from covenant import served
from covenant.column_types import duckdb_type

Doc = Mapping[str, Any]
TYPE = ("physicalType", "logicalType", "items", "properties")
GROUPS = {
    "type": TYPE,
    "description": ("description",),
    "enum": ("enum",),
    "classification": ("classification",),
}
# What an inner field says of itself. Its own promises are checks of the table it stands in.
_INNER = (*TYPE, "name", "description", "enum", "classification")
_MAKES = (
    "expression",
    "measure",
    "previous",
    "next",
    "mapped",
    "matching",
    "default",
    "rounded",
    "capture",
    "found",
    "key",
    "carry",
    "span",
)


def _mappings(listed: Any) -> list[Doc]:
    """The mappings of a list. A contract that is malformed is refused where it is checked."""
    return [one for one in listed if isinstance(one, Mapping)] if isinstance(listed, list) else []


def _customs(holder: Doc) -> dict[str, Any]:
    listed = _mappings(holder.get("customProperties"))
    return {str(one["property"]): one.get("value") for one in listed if "property" in one}


def _named(value: Any) -> Doc:
    return value if isinstance(value, Mapping) else {}


@dataclass(eq=False)
class _Table:
    path: str
    contract: Doc
    doc: Doc
    said: dict[str, Any] = field(init=False)
    columns: dict[str, Doc] = field(init=False)

    def __post_init__(self) -> None:
        self.said = _customs(self.contract) | _customs(self.doc)
        self.columns = {str(one.get("name")): one for one in _mappings(self.doc.get("properties"))}

    @property
    def id(self) -> str:
        return str(self.doc.get("name"))

    @property
    def given(self) -> set[str]:
        """The columns that a word of the table fills."""
        filled, carried = _named(self.said.get("elements")), _named(self.said.get("incremental"))
        return {str(v) for k, v in filled.items() if k != "of"} | {str(carried.get("fingerprint"))}


@dataclass
class Full:
    """Every contract with what its columns take over, and why one could not."""

    documents: dict[str, dict[str, Any]]
    faults: dict[str, list[str]]  # by path


class _Reader:
    def __init__(self, documents: Mapping[str, Doc], raw_prefix: str) -> None:
        self.tables = [
            _Table(path, contract, doc)
            for path, contract in documents.items()
            for doc in _mappings(contract.get("schema"))
        ]
        self.by_name: dict[str, _Table] = {}
        for table in self.tables:
            if table.said.get("exportOf") is None:
                self.by_name.setdefault(table.id, table)
        for table in self.tables:  # a model's name comes before a contract's
            if table.said.get("exportOf") is None:
                raw = str(table.said.get("layer") or "raw") == "raw" and "seed" not in table.said
                model = table.said.get("dbtModel") or f"{raw_prefix if raw else ''}{table.id}"
                self.by_name[str(model)] = table
        if any(served.asked(table.said.get("source")) for table in self.tables):
            state = served.state_document()
            self.by_name[served.STATE] = _Table("", state, state["schema"][0])
        self.made: dict[tuple[int, str], dict[str, Any]] = {}
        self.reasons: dict[tuple[int, str], tuple[str, ...]] = {}
        self.open: list[tuple[int, str]] = []  # the columns whose own source is being read
        self.faults: dict[str, list[str]] = {}

    def column(self, table: _Table, name: str) -> dict[str, Any]:
        """The column with what it takes over."""
        at = (id(table), name)
        if at in self.made:
            return self.made[at]
        own = dict(table.columns[name])
        self.made[at], self.open = own, [*self.open, at]
        taken = self._taken(
            table, name, own, [g for g, words in GROUPS.items() if not {*words} & {*own}]
        )
        self.made[at], self.open = {**own, **taken}, self.open[:-1]
        if "enum" in taken:
            self._fits(table, name, taken["enum"])
        return self.made[at]

    def _fits(self, table: _Table, name: str, enum: Any) -> None:
        """A value that a part of the source writes itself is one of those that are allowed."""
        allowed = [one.get("value") for one in _mappings(enum)]
        for part in _mappings(table.said.get("source")):
            fixed = _named(part.get("values")).get(name)
            if fixed is not None and fixed not in allowed:
                self._fault(table, name, f"{fixed!r} is not among the values below, so list them")

    def _fault(self, table: _Table, name: str, why: str) -> None:
        said = f"{table.id}.{name}: {why} here"
        self.faults.setdefault(table.path, []).append(said)

    def _taken(self, table: _Table, name: str, own: Doc, lacks: Sequence[str]) -> dict[str, Any]:
        found: dict[str, Any] = {}
        below, absent = self.below(table, name, own) if lacks else ([], [])
        if {"type", "description"} & {*lacks}:
            listed = self.faults.setdefault(table.path, []) if absent else []
            listed += [why for one in absent if (why := f"{table.id}: {one}") not in listed]
        for group in lacks if below else ():
            held = [_part(column, group) for column in below]
            if any(not _alike(group, held[0], other) for other in held[1:]):
                why = f"the parts of the source do not agree on its {group}, so say it"
                self._fault(table, name, why)
            else:
                found |= held[0]
        return found

    def reason_for(self, table: _Table, name: str) -> tuple[str, ...]:
        """The columns of the table whose missing values this one explains, by its own word or, of
        one that is taken as it is, by that of the table below."""
        if (at := (id(table), name)) in self.reasons:
            return self.reasons[at]
        own = table.columns[name]
        if (of := _customs(own).get("reasonFor")) is not None:
            return tuple(map(str, of if isinstance(of, list) else [of]))
        self.reasons[at] = ()  # where the tables go round in a circle
        below = {}
        for place, model, column in _targets(table, name, own):
            held = self.by_name.get(model)
            there = held is not None and column in held.columns
            below[place] = self.reason_for(held, column) if held and there else ()
        if below and all(below.values()):
            self.reasons[at] = tuple(_taken_as(table, below))
        return self.reasons[at]

    def below(self, table: _Table, name: str, own: Doc) -> tuple[list[dict[str, Any]], list[str]]:
        """The columns that it is taken from as it is: one, or one of each part of the source. And
        what the contracts do not hold of them."""
        found, absent = [], []
        for _, model, column in _targets(table, name, own):
            if (held := self.by_name.get(model)) is None:
                absent.append(f"No contract defines model {model}")
            elif column not in held.columns:
                absent.append(f"{model} has no column {column}, which {name} is taken from")
            elif (id(held), column) in self.open:
                absent.append(f"{name} is taken from {model}, which takes it from this table")
            else:
                found.append(self.column(held, column))
        return found, absent


def _taken_as(table: _Table, below: Mapping[int | str, tuple[str, ...]]) -> Iterator[str]:
    """The columns here that are taken, in each place, from one of these of the table there."""
    for name, own in table.columns.items():
        theirs = {place: column for place, _, column in _targets(table, name, own)}
        if all(theirs.get(place) in of for place, of in below.items()):
            yield name


def _targets(table: _Table, name: str, own: Doc) -> Iterator[tuple[int | str, str, str]]:
    """The model and the column that a column is taken from, where it is taken as it is, and before
    them which part of the source or which join that is: two may be of one model."""
    said, source = _customs(own), table.said.get("source")
    made = "transform" in table.said  # by a function, which gives every column
    if source is None or made or name in table.given or {*said} & {*_MAKES}:
        return
    if isinstance(source, list):
        for at, part in enumerate(_mappings(source)):
            if name not in _named(part.get("values")):
                yield at, str(part.get("model")), str(_named(part.get("columns")).get(name, name))
    elif taken := said.get("from"):
        model, _, column = str(taken).partition(".")
        named = {**_named(table.said.get("joins")), **_named(table.said.get("pairs"))}
        join = _named(named.get(model))
        yield model, str(join.get("model") or model), column
    else:
        yield "", served.asked(source) or str(source), str(said.get("sourceField") or name)


def _part(column: Doc, group: str) -> dict[str, Any]:
    found = {word: column[word] for word in GROUPS[group] if word in column}
    return {word: _inner(value) for word, value in found.items()} if group == "type" else found


def _inner(value: Any) -> Any:
    if isinstance(value, list):
        return [_inner(one) for one in value]
    if isinstance(value, Mapping):
        return {word: _inner(one) for word, one in value.items() if word in _INNER}
    return value


def _alike(group: str, one: Doc, other: Doc) -> bool:
    """Whether two columns say the same. A type may be spelled in two ways."""
    if group != "type":
        return dict(one) == dict(other)
    try:
        return one.get("logicalType") == other.get("logicalType") and duckdb_type(
            one
        ) == duckdb_type(other)
    except (ValueError, KeyError):
        return dict(one) == dict(other)


def full(documents: Mapping[str, Doc], raw_prefix: str) -> Full:
    """The contracts by their paths, each column with what it takes over."""
    reader = _Reader(documents, raw_prefix)
    made: dict[str, dict[str, Any]] = {}
    filled = {id(table.doc): _filled(reader, table) for table in reader.tables}
    for path, contract in documents.items():
        made[path] = dict(contract)
        if isinstance(schema := contract.get("schema"), list):
            made[path]["schema"] = [filled.get(id(doc), doc) for doc in schema]
    return Full(made, reader.faults)


def _filled(reader: _Reader, table: _Table) -> Doc:
    listed = table.doc.get("properties")
    if not isinstance(listed, list) or len(table.columns) != len(listed):
        return table.doc  # two of one name, or no mappings
    made = [reader.column(table, name) for name in table.columns]
    for column in made:
        if (of := reader.reason_for(table, str(column["name"]))) and "reasonFor" not in _customs(
            column
        ):
            said = {"property": "reasonFor", "value": of[0] if len(of) == 1 else [*of]}
            column["customProperties"] = [*_mappings(column.get("customProperties")), said]
    return {**table.doc, "properties": made}


Place = tuple[str, str, str]  # the path of a contract, a table and a column


def repeated(documents: Mapping[str, Doc], raw_prefix: str) -> dict[Place, list[str]]:
    """The properties of a column that say word for word what it would take over."""
    reader = _Reader(documents, raw_prefix)
    found = {
        (table.path, table.id, name): _again(own, reader.below(table, name, own)[0])
        for table in reader.tables
        for name, own in table.columns.items()
    }
    return {place: again for place, again in found.items() if again}


def _again(own: Doc, below: Sequence[Doc]) -> list[str]:
    again: list[str] = []
    for group, words in GROUPS.items() if below else ():
        if group == "type" and own.get("logicalTypeOptions"):
            continue  # ODCS reads the one by the other
        said = {word: own[word] for word in words if word in own}
        if said and all(said == _part(one, group) for one in below):
            again += said
    return again


def limits_without_type(document: Doc) -> list[str]:
    """The columns that have limits, and leave to the table below what these are limits of."""
    return [
        str(column.get("name"))
        for doc in _mappings(document.get("schema"))
        for column in _mappings(doc.get("properties"))
        if column.get("logicalTypeOptions") and "logicalType" not in column
    ]


def without_description(document: Doc) -> set[tuple[str, str]]:
    """The columns, by table, that leave their description to the table below."""
    return {
        (str(doc.get("name")), str(column.get("name")))
        for doc in _mappings(document.get("schema"))
        for column in _mappings(doc.get("properties"))
        if "description" not in column
    }


def leave_out_description(document: Doc, silent: set[tuple[str, str]]) -> dict[str, Any]:
    """The contract without what those columns took over. A description that is corrected below is
    the change of that table alone."""
    if not isinstance(document.get("schema"), list):
        return dict(document)
    schema = []
    for doc in document["schema"]:
        columns = _mappings(_named(doc).get("properties"))
        kept = [
            {k: v for k, v in one.items() if k != "description"}
            if (str(doc.get("name")), str(one.get("name"))) in silent
            else one
            for one in columns
        ]
        schema.append({**doc, "properties": kept} if columns else doc)
    return {**document, "schema": schema}
