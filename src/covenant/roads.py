"""One way to say a thing: an `expression` that is only what a word of the contract says.

Two ways to say one thing are two things to read, to check and to change. So `covenant check`
refuses the SQL where a word says it (words.py), and gives the lines to put. It is an error, or a
warning up to a day that covenant.yaml gives:

    sql: {levels: {expression: {warn_until: 2027-03-31}}}

An expression is read as DuckDB reads it, and is left alone if a word would say another thing. So
is one whose word would be refused, such as a figure `where` a condition that no column holds.

`covenant lint --fix contracts` writes the words only where no figure can change. A word that is
worked out another way, such as an average or a median that is rounded from the exact figure, is
told and left for a person to put.
"""

import datetime as dt
import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any

import duckdb
import yaml

from covenant import rules, words
from covenant.column_types import holds_every
from covenant.contracts import (
    AFTER,
    WAYS,
    Column,
    ContractError,
    Table,
    Tables,
    load_tables,
    model_named,
)
from covenant.guard import takes_rules
from covenant.handed_on import repeated
from covenant.project import Project, read_yaml
from covenant.respell import end
from covenant.respell import fix as respelled
from covenant.settings import named, typed
from covenant.sqlread import cursor
from covenant.sqltext import quote

Node = Mapping[str, Any]
Said = dict[str, Any]  # custom properties, by name
_FIGURES = {
    "sum": "sum",
    "min": "min",
    "max": "max",
    "avg": "average",
    "median": "median",
    "bool_or": "any",
    "bool_and": "every",
    "count": "count",
}
# The word, and whether the function passes over a row whose value is empty.
_ENDS = {"arg_max": ("last", True), "max_by": ("last", True), "arg_max_null": ("last", False)}
_ENDS |= {"arg_min": ("first", True), "min_by": ("first", True), "arg_min_null": ("first", False)}
_ENDS |= {"last": ("last", False), "first": ("first", False)}


@dataclass(frozen=True)
class Road:
    """A property that says what another one says."""

    table: Table
    column: Column
    why: str
    instead: Said | None = field(default=None)  # what to put for `expression`
    changes: str = ""  # what may be another value then, so that no program puts it

    def __str__(self) -> str:
        where = f"{self.table.relative_path}, {self.table.id}.{self.column.name}"
        if self.instead is None:
            return f"{where}: {self.why}"
        said = f"{where}: {self.why}. Instead of expression, put: {_written(self.instead)}"
        return f"{said}. {self.changes}, so --fix leaves it to you" if self.changes else said


def is_taken_whole(column: Column, source: Table) -> bool:
    """Whether a column of a grain is the source's column, with nothing lost on the way."""
    if not column.is_handed_on:
        return False
    return holds_every(source.column(column.source_field).kind, column.kind)


def found(tables: Tables) -> list[Road]:
    return [
        road
        for table in tables.values()
        if table.source is not None and table.custom("history") is None and not table.calls_python
        for road in _of(table, model_named(tables, table.source))
    ]


def told(project: Project, tables: Tables) -> tuple[list[str], list[str]]:
    """What is refused, and what is only a warning so far."""
    listed = [str(road) for road in found(tables)] + _said_again(project)
    return ([], listed) if project.config.sql.warns("expression", dt.date.today()) else (listed, [])


def _said_again(project: Project) -> list[str]:
    """Each table with columns that say what they would take from the table below."""
    documents = {project.relative(path): read_yaml(path) for path in project.contract_paths()}
    again: dict[tuple[str, str], list[str]] = {}
    for (path, table, column), same in repeated(documents, project.config.raw.prefix).items():
        again.setdefault((path, table), []).append(f"{column} ({', '.join(same)})")
    return [
        f"{path}, {table}: these columns are taken from the table below as they are, and say again "
        f"what it says: {'; '.join(columns)}. Leave that out; `covenant lint --fix contracts` does"
        for (path, table), columns in again.items()
    ]


def _of(table: Table, source: Table) -> Iterator[Road]:
    grain = table.custom("grain") or []
    for column in table.columns:
        text = str(column.custom("expression") or "").strip()
        if column.name in grain:
            if not is_taken_whole(column, source):
                yield _in_a_grain(table, column, source)
        elif text and (said := (reader := _Reader(table, source)).of(column)) is not None:
            why = f"{text!r} is what a word says"
            yield Road(table, column, why, said, reader.changes(said, column))
        elif text and (called := _named(table, source, text)) is not None:
            rule = called.partition("(")[0]
            why = f"{text!r} is what the rule {rule} of covenant.yaml says"
            yield Road(table, column, why, {"expression": called})


def _in_a_grain(table: Table, column: Column, source: Table) -> Road:
    if (renamed := _renamed(column, source)) is not None:
        return Road(table, column, f"{column.custom('expression')!r} is a name", renamed)
    why = (
        f"a grain is made of the source's own columns, and {column.name} is worked out on the "
        "way. Work it out in a model before, and take it as it is"
    )
    return Road(table, column, why)


def _renamed(column: Column, source: Table) -> Said | None:
    """What an expression says that is only the name of a source's column of the same type."""
    names = {c.name.lower(): c for c in source.columns}
    text = str(column.custom("expression") or "").strip().lower()
    of = names.get(text.removeprefix("src.").strip('"'))
    if of is None or not holds_every(of.kind, column.kind):
        return None
    return {} if of.name == column.name else {"sourceField": of.name}


def _named(table: Table, source: Table, text: str) -> str | None:
    """The call of a rule that the project names, if an expression is the text of one."""
    named, tree = table.project.rules, _tree(text)
    for name, rule in named.named.items() if tree else ():
        given = rules.stand_ins(rule)
        if (found := rules.match(_tree(named.text(name, given)), tree, given)) is None:
            continue
        values = [_part(text, found[one]) if one in found else None for one in given]
        called = f"{name}({', '.join(map(str, values))})"
        if None not in values and _fits(called, table, source):
            return called
    return None


def _fits(called: str, table: Table, source: Table) -> bool:
    """Whether generate takes this call of a rule here."""
    columns = {c.name: c.type for c in reversed([*source.columns, *table.columns])}
    known = table.project.config
    return takes_rules(
        typed(called, known.settings), columns, known.sql_functions, table.project.rules
    )


# ---------------------------------------------------------------- what SQL says


@cache
def _tree(sql: str) -> Node | None:
    ((told,),) = duckdb.execute("SELECT json_serialize_sql(?)", [f"SELECT {sql}"]).fetchall()
    parsed = json.loads(told)
    if parsed.get("error") or len(parsed["statements"]) != 1:
        return None
    listed = parsed["statements"][0]["node"]["select_list"]
    return listed[0] if len(listed) == 1 else None


def _arguments(node: Node) -> list[Node]:
    return [given["expression"] for given in node["arguments"]]


def _order_of(node: Node) -> list[Node]:
    """What `arg_max(x, (a, b))` or `last(x order by a, b)` goes by, from the least to the most."""
    listed, given = node["order_bys"]["orders"], _arguments(node)
    if listed:
        plain = all(one["type"] in ("ORDER_DEFAULT", "ASCENDING") for one in listed)
        usual = all(one["null_order"] == "ORDER_DEFAULT" for one in listed)
        return [o["expression"] for o in listed] if plain and usual and len(given) == 1 else []
    if len(given) != 2:
        return []
    together = str(given[1].get("function_name")).lower() == "row"
    return _arguments(given[1]) if together else [given[1]]


def _part(sql: str, node: Node) -> str | None:
    """A part of an expression as its author wrote it."""
    start = int(node["query_location"]) - len("SELECT ")
    text = sql.encode()[start : start + int(node["query_location_length"])].decode(errors="ignore")
    tree = _tree(text) if text else None
    return text if tree and _alike(tree, node) else None


def _rounded(sql: str, node: Node) -> tuple[Node, int] | None:
    """What an expression rounds just as the word does (macros/round.sql), and to how many
    decimals. It may give the result as a DOUBLE, as that macro does."""
    if node["type"] == "OPERATOR_CAST" and _alike(node, _tree(_double(_part(sql, node["child"])))):
        node = node["child"]
    if str(node.get("function_name")).lower() != "round" or len(_arguments(node)) != 2:
        return None
    value, places = _arguments(node)[0], _value(_arguments(node)[1])
    for _ in range(2):  # the cast to a decimal, and to a text
        value = value.get("child") or {}
    if not value or type(places) is not int or places < 0:
        return None
    given = _part(sql, value)
    same = given is not None and _alike(node, _tree(words.rounding(given, places)))
    return (value, places) if same else None


def _double(text: str | None) -> str:
    return f"cast({text or 'null'} as double)"


def _keeps(default: Any, places: int) -> bool:
    """Whether what a default gives is the same once it is rounded."""
    if isinstance(default, bool) or not isinstance(default, int | float):
        return False
    return round(Decimal(repr(default)), places) == Decimal(repr(default))


def _alike(one: Any, other: Any) -> bool:
    """Whether two trees say the same, wherever their parts stand in the text."""
    return bool(_bare(one) == _bare(other))


def _bare(node: Any) -> Any:
    if isinstance(node, list):
        return [_bare(one) for one in node]
    if not isinstance(node, dict):
        return node
    if node.get("class") == "COLUMN_REF":
        return str(node["column_names"][-1]).lower()
    left_out = ("query_location", "query_location_length", "alias")
    return {
        k: "ORDER_DEFAULT" if v == "ASCENDING" else _bare(v)
        for k, v in node.items()
        if k not in left_out
    }


def _rounds(figure: str, of: Column, column: Column) -> str:
    """How a word and the plain aggregate come to another last digit, if they can."""
    if figure != "average" and of.kind.startswith("DECIMAL"):
        return (
            f"{figure} keeps every digit between two values, and the expression cuts off what "
            f"a {of.kind} can't hold"
        )
    if not column.kind.startswith("DECIMAL"):
        return ""
    exact = "mean" if figure == "average" else figure
    return f"{figure} rounds from the exact {exact}, and the expression from the nearest DOUBLE"


class _Reader:
    """Reads an expression over one source as the words that say it."""

    def __init__(self, table: Table, source: Table) -> None:
        self.table, self.source = table, source
        self.grouped = table.custom("grain") is not None
        self.columns = {c.name.lower(): c for c in source.columns}

    def of(self, column: Column) -> Said | None:
        if column.custom("sourceField") is not None:
            return None
        tree = _tree(str(column.custom("expression")))
        said = self._said(tree, column) if tree else None
        if tree is None or said is None:
            return None
        if any(column.custom(word) is not None for word in AFTER if word in said):
            return None  # the word stands there already, with another value
        if self._rounds_a_default(said, column, tree):
            return None
        return said if self._holds(said, column, tree) else None

    def _rounds_a_default(self, said: Said, column: Column, tree: Node) -> bool:
        """Whether the word would round a default that the expression leaves as it is."""
        default = said.get("default", column.custom("default"))
        if "rounded" not in said or default is None:
            return False
        rounds_it = "default" in said and _rounded(self._sql(column), tree) is not None
        return not rounds_it and not _keeps(default, said["rounded"])

    @staticmethod
    def _sql(column: Column) -> str:
        return str(column.custom("expression"))

    def _core(self, said: Said, column: Column, tree: Node) -> Node:
        """The part of an expression without the default and the decimals that `said` gives it."""
        for _ in {*said} & {*AFTER}:
            if "rounded" in said and (found := _rounded(self._sql(column), tree)):
                tree = found[0]
            elif "default" in said and tree["type"] == "OPERATOR_COALESCE":
                tree = tree["children"][0]
        return tree

    def _holds(self, said: Said, column: Column, tree: Node) -> bool:
        """Whether covenant takes the words, and works out what the expression did."""
        kept = [
            c for c in column.doc.get("customProperties") or [] if c["property"] != "expression"
        ]
        listed = [*kept, *({"property": word, "value": value} for word, value in said.items())]
        there = Column({**column.doc, "customProperties": listed})
        try:
            there.check()
            made = words.value(there, self.source)
            words.with_default(there, made or "null", self.source, lambda *_: "null")
        except ContractError:
            return False
        if {"last", "first"} & {*(said.get("measure") or {})}:
            return True  # written another way (_last), and `changes` says where it differs
        if there.custom("measure") or there.custom("previous") or there.custom("next"):
            text = words.text(there)
            return text is not None and _alike(_tree(text), self._core(said, column, tree))
        return True

    def changes(self, said: Said, column: Column) -> str:
        """What the words may give another value of than the expression, or nothing."""
        measure = said.get("measure") or {}
        if "by" in measure and not self._settled(measure, column):
            return (
                "Where rows tie the expression takes any of them, and the word the greatest value "
                f"for last and the smallest for first, so {column.name} can change"
            )
        figure = next((word for word in words.MADE_EXACT if word in measure), None)
        if figure and (why := _rounds(figure, self.source.column(measure[figure]), column)):
            return f"{why}, so the last digit of {column.name} can change"
        if "default" in said and not self._keeps_types(column):
            return (
                "The expression gives all its parts one type first, which may round them, and "
                f"default does not, so {column.name} can change"
            )
        return ""

    def _settled(self, measure: Mapping[str, Any], column: Column) -> bool:
        """Whether an arg_max has one answer: its order holds the key of the rows, or the value."""
        key = {c.name.lower() for c in self.source.key}
        if key and key <= {name.lower() for name in measure["by"]} | self._of_the_group():
            return True
        if (tree := _tree(self._sql(column))) is None:
            return False
        taken = self._core({"default": 0, "rounded": 0}, column, tree)
        return self._column(_order_of(taken)[-1]) == self._column(_arguments(taken)[0])

    def _of_the_group(self) -> set[str]:
        """The source's columns that hold one value in all rows of a group."""
        grain = self.table.custom("grain") or []
        own = [column for column in self.table.columns if column.name in grain]
        return {c.source_field.lower() for c in own if is_taken_whole(c, self.source)}

    def _keeps_types(self, column: Column) -> bool:
        """Whether no part of a coalesce is another value once DuckDB gave them all one type."""
        text = self._sql(column)
        tree = _tree(text) or {}
        if tree and (found := _rounded(text, tree)):
            tree = found[0]
        parts = tree.get("children") or [None]
        written = [part and _part(text, part) for part in parts]
        if None in written:
            return False
        if (shared := self._type(str(_part(text, tree)))) is None:
            return False

        def keeps(part: Node, sql: str) -> bool:
            if shared in (self._type(sql), column.kind):
                return True
            if column.kind == "VARCHAR" or shared == "FLOAT":
                return False
            return shared != "DOUBLE" or bool(_kind(part))  # a DOUBLE holds 15 digits of a decimal

        return all(map(keeps, parts, map(str, written)))

    def _type(self, text: str) -> str | None:
        """The type of a part, over the source's columns without a row, or None where it can't be
        told. The guard has not judged it yet, so it is asked where it reaches nothing else."""
        columns = [f"CAST(NULL AS {c.type}) AS {quote(c.name)}" for c in self.source.columns]
        by = ", ".join(f"src.{quote(c.name)}" for c in self.source.columns)
        sql = f"SELECT {typed(text, self.table.project.config.settings)} FROM "
        sql += f"(SELECT {', '.join(columns)}) AS src"
        with cursor() as connection:
            try:
                asked = connection.execute(f"{sql} GROUP BY {by}" if self.grouped else sql)
            except duckdb.Error:
                return None
            return str(asked.description[0][1])

    def _said(self, tree: Node, column: Column) -> Said | None:
        if name := self._column(tree):
            return self._taken(name, column)
        if column.kind == "DOUBLE" and (found := _rounded(self._sql(column), tree)):
            return self._rounding(*found, column)
        if tree["type"] == "OPERATOR_COALESCE":
            return self._default(tree, column)
        if tree["class"] == "CASE":
            return self._mapped(tree, column)
        if tree["class"] == "WINDOW":
            return self._neighbour(tree)
        if tree["class"] == "FUNCTION" and self.grouped:
            ends = str(tree["function_name"]).lower() in _ENDS
            return self._last(tree) if ends else self._measure(tree)
        return None

    def _column(self, node: Any) -> str | None:
        """The source's column that a part is, with nothing done to it."""
        if not isinstance(node, dict) or node.get("class") != "COLUMN_REF":
            return None
        *of, name = node["column_names"]
        found = self.columns.get(str(name).lower()) if of in ([], ["src"]) else None
        return found.name if found else None

    def _taken(self, name: str, column: Column) -> Said | None:
        if self.grouped:
            return None  # it stands alone only in a group, where DuckDB refuses it
        return {} if name == column.name else {"sourceField": name}

    def _rounding(self, tree: Node, places: int, column: Column) -> Said | None:
        said = self._said(tree, column) or {}
        if "rounded" in said:
            return None
        if not {*said} & {*WAYS}:  # `rounded` goes with a word that works the value out
            said = {"expression": _part(self._sql(column), tree)}
        return {**said, "rounded": places}

    def _default(self, tree: Node, column: Column) -> Said | None:
        first, *rest = tree["children"]
        sql = self._sql(column)
        parts: list[Any] = []
        for at, part in enumerate(rest, 1):
            name = self._column(part)
            if name and self.source.column(name).kind == column.kind:
                parts.append({"column": name})
            elif at == len(rest) and (held := _value(part)) is not None:
                parts.append(held)
            else:
                return None
        said = self._said(first, column)
        if said and "default" in said:
            return None  # a coalesce in a coalesce: the first default would be lost
        if said is None:
            if (written := _part(sql, first)) is None:
                return None
            said = {"expression": written}
        return {**said, "default": parts[0] if len(parts) == 1 else parts}

    def _measure(self, tree: Node) -> Said | None:
        name, given = str(tree["function_name"]).lower(), _arguments(tree)
        where = self._where(tree)
        if where is None or tree["order_bys"]["orders"]:
            return None
        only = {"where": where} if where else {}
        if name in ("count_star", "count") and not given:
            return {"measure": {"count": words.ROWS, **only}}
        of = self._column(given[0]) if given else None
        if of is None:
            return None
        if name == "quantile_cont" and len(given) == 2:
            return {"measure": {"quantile": of, "at": _value(given[1]), **only}}
        figure = _FIGURES.get(name)
        if tree["distinct"]:
            figure = "count_distinct" if name == "count" else None
        return {"measure": {figure: of, **only}} if figure and len(given) == 1 else None

    def _last(self, tree: Node) -> Said | None:
        """`arg_max(x, y)` is the last that is there: it passes over a row without a value, and so
        does the word if `where` says it."""
        word, passes = _ENDS[str(tree["function_name"]).lower()]
        equal = self._equals(tree["filter"])
        where = self._rules(tree["filter"]) if tree["filter"] and not equal else []
        given, terms = _arguments(tree), _order_of(tree)
        if len(given) > 2 or not terms or where is None or tree["distinct"]:
            return None
        of, *by = [self._column(part) for part in (given[0], *terms)]
        if of is None or None in by:
            return None
        if by[1:] and by[-1] == of:
            by.pop()  # the word ends with it anyway
        has = f"{words.HAS}{of}"
        if passes and not self.source.column(of).never_empty and has not in where:
            if equal:
                return None  # a value and `has` are two forms, and `where` takes one
            where = [*where, has]
        only = equal or where
        return {"measure": {word: of, "by": by, **({"where": only} if only else {})}}

    def _where(self, tree: Node) -> list[str] | dict[str, Any] | None:
        """The rows that a figure is of. `filter (where x is not null)` is no worse than `has x`,
        and may stay."""
        if equal := self._equals(tree["filter"]):
            return equal
        where = self._rules(tree["filter"]) if tree["filter"] else []
        return None if any(rule.startswith(words.HAS) for rule in where or []) else where

    def _equals(self, node: Node | None) -> dict[str, Any]:
        """The column and the value of each part of `a = 'x' and b = 2`, or nothing where a part is
        something else, or a column stands there twice."""
        if not node:
            return {}
        parts = node["children"] if node["type"] == "CONJUNCTION_AND" else [node]
        if any(part["type"] != "COMPARE_EQUAL" for part in parts):
            return {}
        found = {self._column(part["left"]): _value(part["right"]) for part in parts}
        if len(found) < len(parts) or None in (*found, *found.values()):
            return {}
        return {str(of): held for of, held in found.items()}

    def _rules(self, node: Node) -> list[str] | None:
        """The names in `a and not b`."""
        if node["type"] == "CONJUNCTION_AND":
            parts = [self._rules(part) for part in node["children"]]
            return None if None in parts else [name for part in parts for name in part or []]
        if node["type"] == "OPERATOR_NOT":
            name = self._column(node["children"][0])
            return [f"not {name}"] if name else None
        if node["type"] == "OPERATOR_IS_NOT_NULL":
            name = self._column(node["children"][0])
            return [f"{words.HAS}{name}"] if name else None
        name = self._column(node)
        return [name] if name else None

    def _neighbour(self, tree: Node) -> Said | None:
        word = {"lag": "previous", "lead": "next"}.get(str(tree["function_name"]).lower())
        given = _arguments(tree)
        if word is None or not 0 < len(given) < 3:
            return None
        of = self._column(given[0])
        per = [self._column(part) for part in tree["partitions"]]
        by = [self._column(order["expression"]) for order in tree["orders"]]
        if None in (of, *per, *by):
            return None
        steps = _value(given[1]) if len(given) == 2 else 1
        said: Said = {"column": of, **({"per": per} if per else {}), "by": by}
        return {word: said if steps == 1 else {**said, "steps": steps}}

    def _mapped(self, tree: Node, column: Column) -> Said | None:
        """`case x when 'a' then 'b' ... else 'c' end`, of one column and fixed values."""
        pairs: dict[Any, Any] = {}
        of = set()
        for check in tree["case_checks"]:
            when = check["when_expr"]
            if when["type"] != "COMPARE_EQUAL":
                return None
            of.add(self._column(when["left"]))
            then = _value(check["then_expr"])
            if then is None and not _is_null(check["then_expr"]):
                return None
            # Of two that are alike SQL takes the first.
            pairs.setdefault(_value(when["right"]), then)
        rest = tree["else_expr"]
        otherwise = None if _is_null(rest) else _value(rest)
        if len(of) != 1 or None in (*of, *pairs):
            return None
        (name,) = of
        taken = {} if name == column.name else {"sourceField": name}
        sure = self.source.column(str(name)).never_empty
        if sure and str(rest.get("function_name")).lower() == "error":
            return {**taken, "mapped": {"map": pairs}}
        # `else` takes a value that is empty too, and mapped leaves that one empty.
        if not _is_null(rest) and (otherwise is None or not sure):
            return None
        return {**taken, "mapped": {"map": pairs, "otherwise": otherwise}}


def _kind(node: Any) -> str:
    """What fixed value a part is: STRING, INTEGER, NUMERIC, BOOLEAN, NULL_LITERAL or none."""
    fixed = isinstance(node, dict) and node.get("class") == "CONSTANT"
    return str(node["literal"]["kind"]) if fixed else ""


def _is_null(node: Node) -> bool:
    return _kind(node) == "NULL_LITERAL"


def _number(text: str) -> float | None:
    """A number as YAML holds it, if none of its digits is lost there."""
    held = float(text)
    return held if Decimal(repr(held)) == Decimal(text) else None


_READ: dict[str, Callable[[str], Any]] = {
    "STRING": str,
    "INTEGER": int,
    "NUMERIC": _number,
    "BOOLEAN": "true".__eq__,
}


def _value(node: Any) -> Any:
    """The fixed value that a part is, as YAML has it, or None."""
    if isinstance(node, dict) and node.get("class") == "PARAMETER":
        return f"${node['identifier']}"  # a setting
    read = _READ.get(_kind(node))
    # DuckDB leaves out the `text` of an empty one.
    held = read(node["literal"].get("text", "")) if read else None
    return None if named(held) else held  # as a value, that text would be a setting


# ------------------------------------------------------------------- the fix


def _written(said: Said) -> str:
    listed = [{"property": word, "value": value} for word, value in said.items()]
    if not listed:
        return "nothing, since the source's column of that name is taken anyway"
    return ", ".join(map(_line, listed))


def _line(one: Said) -> str:
    text = yaml.safe_dump(one, default_flow_style=True, sort_keys=False, width=10**6)
    return str(text).strip()


def fix(root: Path, config: Path | None = None) -> None:
    """Put the words where the expressions stand, and leave the rest of each file as it is."""
    project = Project.load(root, config)
    older = respelled(project)
    by_file: dict[Path, list[Road]] = {}
    for road in found(load_tables(project)):
        if road.changes:
            print(f"left as it is: {road}")
        elif road.instead is not None:
            by_file.setdefault(root / road.table.relative_path, []).append(road)
    for path, listed in by_file.items():
        text = path.read_text(encoding="utf-8")
        spans = [_span(text, road) for road in listed]
        for start, stop, put in sorted(spans, reverse=True):
            text = text[:start] + put + text[stop:]
        path.write_text(text, encoding="utf-8")
        print(f"{project.relative(path)}: {len(listed)} expressions are words now")
    if by_file or older:
        print("`covenant versions` says which need a new version. Then run covenant generate")


def _span(text: str, road: Road) -> tuple[int, int, str]:
    """Where the property stands in the file, and what to put there."""
    tables = _entry(yaml.compose(text, Loader=yaml.SafeLoader), "schema").value
    names = [_entry(table, "name").value for table in tables]
    table = tables[names.index(road.table.doc["name"])]
    columns = _entry(table, "properties").value
    column = next(c for c in columns if _entry(c, "name").value == road.column.name)
    listed = _entry(column, "customProperties")
    at = [_entry(one, "property").value for one in listed.value].index("expression")
    old, instead = listed.value[at], road.instead or {}
    lines = [_line({"property": word, "value": value}) for word, value in instead.items()]
    if not lines:
        return _without(text, column, listed, at)
    between = ", " if listed.flow_style else "\n" + " " * (old.start_mark.column - 2) + "- "
    return old.start_mark.index, end(text, old), between.join(lines)


def _without(text: str, column: Any, listed: Any, at: int) -> tuple[int, int, str]:
    """Take the property out, and its list where nothing else is in it."""
    if len(listed.value) == 1:
        # An empty list says the same, whatever the file's layout is.
        name = next(key for key, value in column.value if value is listed)
        return name.end_mark.index, end(text, listed), ": []"
    old = listed.value[at]
    if listed.flow_style:
        if at:
            return end(text, listed.value[at - 1]), end(text, old), ""
        return old.start_mark.index, listed.value[1].start_mark.index, ""
    start = text.rindex("\n", 0, old.start_mark.index)
    return start, end(text, old), ""


def _entry(node: Any, name: str) -> Any:
    return next(value for key, value in node.value if key.value == name)
