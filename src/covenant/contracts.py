"""ODCS data contracts: the one place each table's shape and meaning is declared.

Any contract that passes the official ODCS v3.2.0 schema can be read, with one or many tables.
A table's customProperties (its own, else its contract's) say what the library builds:

raw tables (no `layer`, or `layer: raw`)
    catalogSource, member   the catalog source and the part of its files the table reads
    latestBy                keep one row per primary key: the last by this column
model tables (`layer` names a layer of covenant.yaml)
    source                  the model it is built from; its SQL is then generated. Without a
                            source the SQL is hand-written, and the contract is enforced on it
    filter, grain           which source rows are kept, and the columns rows are rolled up to
    latest                  {key: [columns], order: ["column desc", ...]}: one row per key
    asofJoin                {model, equal: [columns], after | on_or_after: column, key}: `from`
                            columns of that model come from its first row after a source date
    derivedOutput           {reason, reviewed, minimumRows}: an aggregate from which no source
                            row can be recovered; every row pools at least minimumRows

Columns:
    sourceField             the publisher's field, or the source model's column (default: the
                            column's own name)
    dateFormat, booleanValues, missingCodes, mayBeAbsent, tolerateUnreadable   how text is read
    from                    model.column, reached by a declared foreign key or the asofJoin
    expression              SQL over the source's columns

Any other customProperty must be listed under custom_properties in covenant.yaml, so a typo
cannot silently drop a rule.

Merged from QuantFlux's contracts.py (itself after health-data-registry), wine-registry's nested
types and hand-written marts, and coffee-data-tracker's contracts of several tables.
"""

import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any, Literal

from covenant.column_types import dbt_spelling, duckdb_type, is_nested
from covenant.project import NAME, Project, read_yaml
from covenant.standards import conform

OPERATORS = {
    "mustBe": "=",
    "mustNotBe": "<>",
    "mustBeGreaterThan": ">",
    "mustBeGreaterOrEqualTo": ">=",
    "mustBeLessThan": "<",
    "mustBeLessOrEqualTo": "<=",
    # Both ends are left out, as the standard defines it: quality.py writes these.
    "mustBeBetween": "",
    "mustNotBeBetween": "",
}
METRICS = ("nullValues", "missingValues", "invalidValues", "duplicateValues", "rowCount")
Severity = Literal["error", "warning"]
SEVERITY: dict[str, Severity] = {"error": "error", "warning": "warning", "warn": "warning"}

RAW_ONLY = ("catalogSource", "member", "latestBy")
MODEL_ONLY = ("source", "filter", "grain", "latest", "asofJoin", "derivedOutput")
TABLE_PROPERTIES = frozenset(("layer", *RAW_ONLY, *MODEL_ONLY))
READING = ("dateFormat", "booleanValues", "missingCodes", "mayBeAbsent", "tolerateUnreadable")
COLUMN_PROPERTIES = frozenset(("sourceField", "from", "expression", *READING))
# strptime's year, month, day and time of day only, with plain separators between them.
_DATE_LAYOUT = re.compile(r"(%[YmbdByHMSpI]|[-/., :T])+")
ORDER = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)( (asc|desc))?( nulls (first|last))?")


class ContractError(ValueError):
    """A contract this library cannot carry out as written."""


def _customs(holder: Mapping[str, Any]) -> dict[str, Any]:
    listed = holder.get("customProperties") or []
    found = {c["property"]: c.get("value") for c in listed}
    if len(found) != len(listed):
        raise ContractError("a custom property is given twice")
    return found


def _check_fields(what: str, holder: Mapping[str, Any], fields: Iterable[str]) -> None:
    """Each dotted field is there and says something."""
    for field in fields:
        value: Any = holder
        for step in field.split("."):
            value = value.get(step) if isinstance(value, Mapping) else None
        if value is None or not str(value).strip():
            raise ContractError(f"{what} has no {field}")


def _parent(to: str) -> str:
    """table.column of a reference: that, or <file>#/schema/<table>/properties/<column>."""
    path = to.partition("#")[2] or to
    parts = [p for p in path.replace(".", "/").split("/") if p not in ("", "schema", "properties")]
    return ".".join(parts)


@dataclass(frozen=True)
class Rule:
    """One ODCS quality rule as written."""

    doc: Mapping[str, Any]

    @property
    def name(self) -> str:
        return str(self.doc.get("name") or self.doc.get("id") or "")

    @property
    def kind(self) -> str:
        return str(self.doc.get("type") or "library")

    @property
    def runs_here(self) -> bool:
        """`custom` and `text` rules are another tool's, or a person's, to check."""
        return self.kind in ("library", "sql")

    @property
    def metric(self) -> str | None:
        return self.doc.get("metric")

    @property
    def arguments(self) -> dict[str, Any]:
        return dict(self.doc.get("arguments") or {})

    @property
    def severity(self) -> Severity:
        return SEVERITY[self.doc.get("severity") or "error"]

    @property
    def operator(self) -> str:
        return next(op for op in OPERATORS if self.doc.get(op) is not None)

    @property
    def threshold(self) -> tuple[float, ...]:
        bound = self.doc[self.operator]
        return tuple(map(float, bound if isinstance(bound, list | tuple) else (bound,)))

    def check(self) -> None:
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,80}", self.name):
            raise ContractError(f"quality rule {self.name!r}: give a snake_case name or id")
        if not self.runs_here:
            return
        given = [op for op in OPERATORS if self.doc.get(op) is not None]
        if len(given) != 1:
            raise ContractError(f"{self.name}: give exactly one operator such as mustBe")
        if self.doc.get("severity") not in (None, *SEVERITY):
            raise ContractError(f"{self.name}: severity is error or warning")
        if self.kind == "sql" and "{object}" not in str(self.doc.get("query") or ""):
            raise ContractError(f"{self.name}: the query reads {{object}}")
        if self.kind == "library":
            self._check_metric()
        if len(self.threshold) == 2 and self.threshold[0] >= self.threshold[1]:
            raise ContractError(f"{self.name}: between takes [low, high], low first")

    def _check_metric(self) -> None:
        if self.metric not in METRICS:
            raise ContractError(f"{self.name}: a library rule names one of {', '.join(METRICS)}")
        if self.metric == "missingValues" and "missingValues" not in self.arguments:
            raise ContractError(f"{self.name}: missingValues takes missingValues")
        if self.metric == "rowCount" and self.doc.get("unit") == "percent":
            raise ContractError(f"{self.name}: a row count is in rows")

    def check_on(self, column: "Column") -> None:
        """A library rule, on the column that carries it."""
        if self.metric == "rowCount":
            raise ContractError(f"{self.name}: rowCount is a table rule")
        reads = {"validValues", "pattern"} & set(self.arguments) or column.enum
        if self.metric == "invalidValues" and not reads:
            raise ContractError(
                f"{self.name}: invalidValues takes validValues or pattern, or reads the "
                "column's enum"
            )


@dataclass(frozen=True)
class EnumValue:
    value: Any
    label: str | None


@dataclass(frozen=True)
class Column:
    doc: Mapping[str, Any]

    @property
    def name(self) -> str:
        return str(self.doc["name"])

    @property
    def type(self) -> str:
        """The DuckDB type as the contract writes it, or as its Arrow type reads."""
        physical = str(self.doc.get("physicalType") or "")
        return physical if self._written else self.kind

    @cached_property
    def _written(self) -> bool:
        from covenant.column_types import _ARROW_TIMESTAMP, ARROW

        physical = str(self.doc.get("physicalType") or "")
        arrow = physical in ARROW or _ARROW_TIMESTAMP.fullmatch(physical)
        return not (arrow or physical.startswith(("list<", "large_list<", "struct<")))

    @cached_property
    def kind(self) -> str:
        """DuckDB's own spelling of the type, for comparing."""
        try:
            return duckdb_type(self.doc)
        except (ValueError, KeyError) as exc:
            raise ContractError(f"{self.name}: {exc}") from exc

    @property
    def dbt_type(self) -> str:
        return dbt_spelling(self.type)

    @property
    def logical(self) -> str:
        return str(self.doc.get("logicalType") or "string")

    @property
    def nested(self) -> bool:
        return is_nested(self.kind) or self.kind == "JSON"

    @property
    def required(self) -> bool:
        return bool(self.doc.get("required"))

    @property
    def unique(self) -> bool:
        return bool(self.doc.get("unique"))

    @property
    def is_key(self) -> bool:
        return bool(self.doc.get("primaryKey"))

    @property
    def key_position(self) -> int:
        return int(self.doc.get("primaryKeyPosition") or 1)

    @property
    def description(self) -> str:
        return str(self.doc.get("description") or "")

    @property
    def options(self) -> dict[str, Any]:
        return dict(self.doc.get("logicalTypeOptions") or {})

    @cached_property
    def enum(self) -> tuple[EnumValue, ...]:
        return tuple(
            EnumValue(e["value"], e.get("label", e.get("description")))
            for e in self.doc.get("enum") or []
        )

    @property
    def item_enum(self) -> tuple[Any, ...]:
        """The values an array's items may take."""
        items = self.doc.get("items") or {}
        return tuple(e["value"] for e in items.get("enum") or [])

    @property
    def parents(self) -> tuple[str, ...]:
        """table.column of each declared foreign key."""
        found = []
        for relation in self.doc.get("relationships") or []:
            to = relation.get("to")
            if relation.get("type", "foreignKey") == "foreignKey" and isinstance(to, str):
                found.append(_parent(to))
        return tuple(found)

    @cached_property
    def rules(self) -> tuple[Rule, ...]:
        return tuple(Rule(r) for r in self.doc.get("quality") or [])

    @cached_property
    def customs(self) -> dict[str, Any]:
        return _customs(self.doc)

    def custom(self, key: str) -> Any:
        return self.customs.get(key)

    @property
    def source_field(self) -> str:
        return str(self.custom("sourceField") or self.name)

    def check(self) -> None:
        """Everything about one column that the official schema does not ask."""
        _ = self.kind
        if not self.description:
            raise ContractError(f"{self.name}: no description")
        self._check_enum()
        self._check_date_format()
        self._check_boolean_values()
        self._check_leniency()
        if self.custom("from") and self.custom("expression"):
            raise ContractError(f"{self.name}: a column is taken or derived, not both")

    def _check_enum(self) -> None:
        listed = [e.value for e in self.enum]
        if len(set(map(repr, listed))) != len(listed):
            raise ContractError(f"{self.name}: enum repeats a value")
        wrong = str if self.logical in ("integer", "number") else int | float
        if any(isinstance(value, wrong) for value in listed):
            raise ContractError(f"{self.name}: enum values are not of the column's type")
        if any(str(e.label).strip() == "" for e in self.enum):
            raise ContractError(f"{self.name}: an enum label is empty")

    def _check_date_format(self) -> None:
        layout = self.custom("dateFormat")
        if layout is not None and (
            self.kind != "DATE"
            or not _DATE_LAYOUT.fullmatch(str(layout))
            or not {"%Y", "%y"} & set(re.findall("%.", str(layout)))
        ):
            raise ContractError(
                f"{self.name}: dateFormat applies to DATE columns: a year (%Y, %y), %m, %b or %B "
                "and %d, with plain separators between them, and a time of day if one is sent"
            )

    def _check_boolean_values(self) -> None:
        flags = self.custom("booleanValues")
        if flags is not None and (
            self.kind != "BOOLEAN"
            or set(flags) != {"true", "false"}
            or set(flags["true"]) & set(flags["false"])
        ):
            raise ContractError(
                f"{self.name}: booleanValues gives a BOOLEAN disjoint true and false lists"
            )

    def _check_leniency(self) -> None:
        """A column that may be missing or unreadable says so, and is not required."""
        absent = self.custom("mayBeAbsent")
        if absent not in (None, True) or (absent and self.required):
            raise ContractError(
                f"{self.name}: mayBeAbsent is true, on a column that is not required"
            )
        reason = self.custom("tolerateUnreadable")
        if reason is not None and (self.required or not str(reason).strip() or reason is True):
            raise ContractError(
                f"{self.name}: tolerateUnreadable gives a written reason, on a column that is not "
                "required"
            )


@dataclass(frozen=True, eq=False)
class Table:
    """One table of a contract, with what covenant.yaml says about its layer."""

    doc: Mapping[str, Any]
    contract: Mapping[str, Any]
    path: Path
    relative_path: str
    project: Project

    @property
    def id(self) -> str:
        return str(self.doc["name"])

    @property
    def version(self) -> str:
        return str(self.contract["version"])

    @property
    def contract_id(self) -> str:
        return str(self.contract["id"])

    @property
    def description(self) -> str:
        purpose = (self.contract.get("description") or {}).get("purpose")
        return str(self.doc.get("description") or purpose or self.contract.get("name") or self.id)

    @cached_property
    def columns(self) -> tuple[Column, ...]:
        return tuple(Column(p) for p in self.doc.get("properties") or [])

    @cached_property
    def _by_name(self) -> dict[str, Column]:
        return {c.name: c for c in self.columns}

    def column(self, name: str) -> Column:
        if name not in self._by_name:
            raise ContractError(f"{self.id} has no column {name}")
        return self._by_name[name]

    @cached_property
    def key(self) -> tuple[Column, ...]:
        return tuple(sorted((c for c in self.columns if c.is_key), key=lambda c: c.key_position))

    @cached_property
    def customs(self) -> dict[str, Any]:
        return _customs(self.contract) | _customs(self.doc)

    def custom(self, key: str) -> Any:
        return self.customs.get(key)

    @property
    def layer(self) -> str:
        return str(self.custom("layer") or "raw")

    @property
    def is_raw(self) -> bool:
        return self.layer == "raw"

    @property
    def source(self) -> str | None:
        source = self.custom("source")
        return None if source is None else str(source)

    @property
    def hand_written(self) -> bool:
        return not self.is_raw and self.source is None

    @property
    def model_name(self) -> str:
        return f"{self.project.config.raw.prefix}{self.id}" if self.is_raw else self.id

    @property
    def folder(self) -> str | None:
        """The folder under models/, or None for a layer that dbt does not build."""
        config = self.project.config
        return config.raw.dir if self.is_raw else config.layers[self.layer].dir

    @property
    def schema(self) -> str:
        config = self.project.config
        named = config.raw.schema_ if self.is_raw else config.layers[self.layer].schema_
        return named or "main"

    @property
    def materialized(self) -> str | None:
        config = self.project.config
        return (config.raw if self.is_raw else config.layers[self.layer]).materialized

    @property
    def is_served(self) -> bool:
        return self.layer in self.project.config.build.served_layers

    @property
    def reads_text(self) -> bool:
        raw = self.project.config.raw
        return self.is_raw and raw.read == "text" and raw.dir is not None

    @cached_property
    def table_rules(self) -> tuple[Rule, ...]:
        return tuple(Rule(r) for r in self.doc.get("quality") or [])

    def rules(self) -> list[tuple[Column | None, Rule]]:
        found: list[tuple[Column | None, Rule]] = [(None, r) for r in self.table_rules]
        for column in self.columns:
            found += [(column, r) for r in column.rules]
        return found

    # ------------------------------------------------------------------ checks

    def _check_required(self) -> None:
        """What covenant.yaml's `required` asks of the contract, the table and each rule."""
        required = self.project.config.required
        _check_fields("the contract", self.contract, required.contract)
        _check_fields("the table", self.doc, required.table)
        for _, rule in self.rules():
            _check_fields(rule.name, rule.doc, required.rule)
        for column in self.columns if self.is_raw else ():
            for name in required.raw_column:
                if column.custom(name) is None and not column.doc.get(name):
                    raise ContractError(f"{column.name}: no {name}")

    def _check_one_table(self) -> None:
        names = {self.id, self.contract_id, self.path.name.removesuffix(".odcs.yaml")}
        if len(self.contract["schema"]) != 1 or len(names) != 1:
            raise ContractError(
                "a contract holds one table, and the file, the contract's id and the table "
                "share one name"
            )

    def check(self) -> None:
        """Everything the official schema does not ask that this library needs to hold."""
        config = self.project.config
        if not re.fullmatch(NAME, self.id):
            raise ContractError("a table name is snake_case")
        if not self.columns:
            raise ContractError("the table lists no properties")
        names = [c.name for c in self.columns]
        if len({n.lower() for n in names}) != len(names):
            raise ContractError("two columns share a name")
        if not self.is_raw and self.layer not in config.layers:
            raise ContractError(f"covenant.yaml has no layer {self.layer}")
        if not self.is_raw and not self.id.startswith(config.layers[self.layer].prefix):
            prefix = config.layers[self.layer].prefix
            raise ContractError(f"a {self.layer} table starts {prefix}")
        self._check_required()
        if config.one_table_per_contract:
            self._check_one_table()
        self._check_customs(set(config.custom_properties))
        for column in self.columns:
            column.check()
        self._check_key()
        self._check_rules()
        if self.is_raw:
            self._check_raw()
        else:
            self._check_model(names)

    def _check_customs(self, declared: set[str]) -> None:
        unknown = set(self.customs) - TABLE_PROPERTIES - declared
        for column in self.columns:
            unknown |= set(column.customs) - COLUMN_PROPERTIES - declared
        if unknown:
            raise ContractError(
                f"unknown customProperties {', '.join(sorted(unknown))}; list the ones your own "
                "code reads under custom_properties in covenant.yaml"
            )

    def _check_key(self) -> None:
        positions = [c.key_position for c in self.key]
        if positions != list(range(1, len(positions) + 1)):
            raise ContractError("primaryKeyPosition must run 1, 2, ...")

    def _check_rules(self) -> None:
        rules = self.rules()
        for _, rule in rules:
            rule.check()
        if len({rule.name for _, rule in rules}) != len(rules):
            raise ContractError("quality rule names repeat")
        for column, rule in rules:
            if rule.kind != "library":
                continue
            if column is None:
                self._check_table_metric(rule)
            else:
                rule.check_on(column)

    def _check_table_metric(self, rule: Rule) -> None:
        if rule.metric in ("nullValues", "missingValues", "invalidValues"):
            raise ContractError(f"{rule.name}: {rule.metric} is a column rule")
        listed = rule.arguments.get("properties") or []
        if rule.metric == "duplicateValues" and not (listed and set(listed) <= set(self._by_name)):
            raise ContractError(f"{rule.name}: a table duplicateValues lists properties")

    def _check_raw(self) -> None:
        for name in MODEL_ONLY:
            if self.custom(name) is not None:
                raise ContractError(f"{name} belongs to a model contract, with a layer")
        for column in self.columns:
            if column.custom("from") or column.custom("expression"):
                raise ContractError(f"{column.name}: raw columns are not derived")
        latest = self.custom("latestBy")
        if latest is not None:
            self.column(latest)
            if not self.key:
                raise ContractError("latestBy keeps one row per primary key; declare the key")
        if self.reads_text and not (self.custom("catalogSource") and self.custom("member")):
            raise ContractError("a raw contract names its catalogSource and member")

    def _check_model(self, names: list[str]) -> None:
        for name in RAW_ONLY:
            if self.custom(name) is not None:
                raise ContractError(f"{name} belongs to a raw contract")
        for column in self.columns:
            for name in READING:
                if column.custom(name) is not None:
                    raise ContractError(f"{column.name}: {name} reads raw text, not a model")
        if self.hand_written:
            derivations = [n for n in ("filter", "grain", "latest", "asofJoin") if self.custom(n)]
            derivations += [
                c.name for c in self.columns if c.custom("from") or c.custom("expression")
            ]
            if derivations:
                raise ContractError(
                    f"{', '.join(derivations)}: only a contract with a source is generated"
                )
            return
        grain = self.custom("grain") or []
        if not set(grain) <= set(names):
            raise ContractError("grain names unknown columns")
        self._check_latest()
        self._check_asof()
        self._check_derived(grain)

    def _check_latest(self) -> None:
        latest = self.custom("latest")
        if latest is None:
            return
        if (
            not isinstance(latest, dict)
            or set(latest) != {"key", "order"}
            or not latest["key"]
            or not latest["order"]
            or not all(ORDER.fullmatch(str(o)) for o in latest["order"])
        ):
            raise ContractError(
                'latest gives a key and an order: "<column> [asc|desc] [nulls first|last]"'
            )
        if self.custom("grain"):
            raise ContractError("latest and grain both decide the rows; use two models")

    def _check_asof(self) -> None:
        asof = self.custom("asofJoin")
        if asof is None:
            return
        if (
            not isinstance(asof, dict)
            or set(asof) - {"after", "on_or_after"} != {"model", "equal", "key"}
            or len(set(asof) & {"after", "on_or_after"}) != 1
            or not isinstance(asof["equal"], list)
            or not asof["equal"]
        ):
            raise ContractError(
                "asofJoin names model, equal (columns), key, and one of after and on_or_after"
            )

    def _check_derived(self, grain: list[str]) -> None:
        derived = self.custom("derivedOutput")
        if derived is None:
            return
        if (
            not isinstance(derived, dict)
            or set(derived) != {"reason", "reviewed", "minimumRows"}
            or not str(derived["reason"]).strip()
            or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", str(derived["reviewed"]))
            or not isinstance(derived["minimumRows"], int)
            or derived["minimumRows"] < 10
        ):
            raise ContractError(
                "derivedOutput gives a reason, a reviewed date (YYYY-MM-DD) and minimumRows of "
                "at least 10"
            )
        if not self.is_served or not grain:
            raise ContractError("derived output is a served table with a grain")
        for column in self.columns:
            if column.custom("from") is not None:
                raise ContractError(f"{column.name}: derived output takes nothing")
            if column.name in grain:
                if column.logical == "number":
                    raise ContractError(f"{column.name}: derived output is not grouped by a number")
            elif column.custom("expression") is None:
                raise ContractError(f"{column.name}: every value of derived output is an aggregate")


Tables = dict[str, Table]


def read_contract(path: Path) -> dict[str, Any]:
    document: dict[str, Any] = read_yaml(path)
    conform("odcs", document, path.name)
    return document


def tables_in(document: Mapping[str, Any], path: Path, project: Project) -> list[Table]:
    """The tables a contract declares, not yet checked. A file or a topic is declared too, but is
    no table dbt reads."""
    return [
        Table(doc, document, path, project.relative(path), project)
        for doc in document.get("schema") or []
        if doc.get("physicalType", "table") in ("table", "view")
    ]


def load_tables(project: Project) -> Tables:
    """Every table of every contract by name, raw ones first. Every fault is named at once."""
    found: Tables = {}
    faults: list[str] = []
    paths = project.contract_paths()
    if not paths:
        raise ContractError(f"no contract matches {', '.join(project.config.contracts)}")
    excluded = set(project.config.exclude_tables)
    for table in _declared(project, paths, faults):
        if table.id in excluded:
            excluded.discard(table.id)
            continue
        try:
            table.check()
            if table.id in found:
                raise ContractError("the table is in two contracts")
        except ContractError as exc:
            faults.append(f"{table.relative_path}, {table.id}: {exc}")
        found[table.id] = table
    if excluded:
        faults.append(f"exclude_tables names no table: {', '.join(sorted(excluded))}")
    if faults:
        raise ContractError("\n".join(faults))
    _check_models(found.values())
    return dict(sorted(found.items(), key=lambda item: not item[1].is_raw))


def _declared(project: Project, paths: Iterable[Path], faults: list[str]) -> Iterator[Table]:
    """Each table of each contract. A contract that cannot be read is added to `faults`."""
    for path in paths:
        try:
            yield from tables_in(read_contract(path), path, project)
        except ValueError as exc:
            faults.append(str(exc))


def _check_models(tables: Iterable[Table]) -> None:
    names: dict[str, str] = {}
    for table in tables:
        other = names.setdefault(table.model_name, table.id)
        if other != table.id:
            raise ContractError(f"{table.id} and {other} are both the model {table.model_name}")


def stale(built: Mapping[str, str], needed: Iterable[Table]) -> list[str]:
    """Each table a build made under a contract version that no longer describes its rows.

    Only a change to metadata takes a patch bump (change_classes.yaml, held by `covenant
    versions`), so a build made under another major or minor version, or before the contract
    existed, has to be made again."""
    return [
        f"{t.id} {built.get(t.id, 'none')} is now {t.version}"
        for t in needed
        if built.get(t.id, "").split(".")[:2] != t.version.split(".")[:2]
    ]


def raw_sources(tables: Tables) -> list[str]:
    return sorted({t.custom("catalogSource") for t in tables.values() if t.reads_text})


def not_run(tables: Tables) -> list[str]:
    """Rules a contract holds that this library does not run (types custom and text)."""
    return [f"{t.id}.{r.name}" for t in tables.values() for _, r in t.rules() if not r.runs_here]
