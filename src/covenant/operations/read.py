"""The strict reading of a formula: every part of it becomes an operation of `table`, or the whole
of it is refused, naming the place and what to write."""

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import replace
from functools import cache
from typing import Any

import duckdb

from covenant.column_types import canonical, holds_every
from covenant.operations.frames import frame
from covenant.operations.table import ANY_ROW, OPERATIONS, ORDERED, Operation
from covenant.operations.tree import Column, Node, Order, Refused, Scope, family, item, kind
from covenant.operations.write import over_nothing
from covenant.sqltext import APART

# A protection against a text that grows without end, and no rule of style: a cast and a division
# write their value more than once, so SQL can double with each level of nesting.
MOST = 100_000

Parsed = Mapping[str, Any]
Names = Mapping[str, str]  # the names of a lambda, with their types

_COMPARISONS = {
    "COMPARE_EQUAL": "equal", "COMPARE_NOTEQUAL": "unequal", "COMPARE_LESSTHAN": "less",
    "COMPARE_GREATERTHAN": "greater", "COMPARE_LESSTHANOREQUALTO": "at_most",
    "COMPARE_GREATERTHANOREQUALTO": "at_least", "COMPARE_NOT_DISTINCT_FROM": "same",
    "COMPARE_DISTINCT_FROM": "differs",
}  # fmt: skip
_OPERATORS = {
    "OPERATOR_COALESCE": "coalesce", "OPERATOR_IS_NULL": "is_null",
    "OPERATOR_IS_NOT_NULL": "is_not_null", "OPERATOR_NOT": "not", "COMPARE_IN": "in",
    "ARRAY_EXTRACT": "item", "ARRAY_SLICE": "slice", "STRUCT_EXTRACT": "field",
}  # fmt: skip
# What a letter of the table takes. An empty constant goes anywhere.
_TAKES = {
    "T": {"text"}, "N": {"whole", "number"}, "I": {"whole"}, "B": {"bool"}, "L": {"list"},
    "D": {"date", "zoned"}, "S": {"struct"}, "M": {"map"}, "J": {"json", "text"},
}  # fmt: skip
_LETTERS = {"T": "a text", "N": "a number", "I": "a whole number", "B": "true or false",
            "L": "a list", "D": "a date or timestamp", "S": "a structure", "M": "a map",
            "J": "JSON or a text", "F": "a lambda", "K": "a constant"}  # fmt: skip
_EMPTY: Mapping[str, Callable[[tuple[Node, ...]], bool]] = {
    "any": lambda a: any(n.maybe for n in a),
    "all": lambda a: all(n.maybe for n in a),
    "first": lambda a: a[0].maybe,
    "branches": lambda a: any(n.maybe for n in (*a[1::2], a[-1])),
    "never": lambda a: False,
    "maybe": lambda a: True,
}
# Their '' for "no such part" is not empty. Each is read inside nullif(..., '') alone.
_PARTS = {"split_part": "part()", "regexp_extract": "capture()"}
_KEEPS_EMPTY = {"lower", "upper", "trim", "ltrim", "rtrim", "strip_accents", "nfc_normalize"}
_NOT_READ = {
    "SUBQUERY": "a formula reads its own row or group. Put this query in a model of its own",
    "STAR": "a formula names each column it reads",
    "COLLATE": "covenant has no operation for COLLATE. Write lower() on both sides",
}
_MODIFIERS = {"distinct": False, "export_state": False, "ignore_nulls": False, "catalog": "",
              "offset_expr": None, "default_expr": None, "exclude_clause": "NO_OTHER",
              "arg_orders": []}  # fmt: skip


@cache
def _database() -> duckdb.DuckDBPyConnection:
    return duckdb.connect(config={"enable_external_access": "false"})


def _asked(statement: str) -> Parsed:
    """DuckDB's own tree of a text."""
    with _database().cursor() as cursor:
        ((told,),) = cursor.execute("SELECT json_serialize_sql(?)", [statement]).fetchall()
    read: Parsed = json.loads(told)
    return read


def _without_places(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _without_places(v) for k, v in node.items() if k != "query_location"}
    return [_without_places(v) for v in node] if isinstance(node, list) else node


class _Reader:
    def __init__(self, text: str, scope: Scope) -> None:
        self.text, self.scope = text, scope

    def part(self, node: Parsed) -> str:
        start, length = node.get("query_location", 0) - 7, node.get("query_location_length", 0)
        if not 0 <= start < len(self.text.encode()):
            return self.text
        return self.text.encode()[start : start + length].decode(errors="ignore")

    def refuse(self, node: Parsed, why: str) -> Refused:
        part = self.part(node)
        return Refused(why, max(self.text.find(part), 0), part)

    def whole(self) -> Node:
        if len(self.text) > MOST:
            raise Refused("it is longer than covenant reads")
        if re.search(r"\{[{%#]", APART.sub("", self.text)):
            raise Refused("a formula is no template: name a rule of the project, or a $setting")
        read = _asked(f"SELECT {self.text}")
        if read["error"] or len(read["statements"]) != 1:
            why = str(read.get("error_message", "it is more than one statement"))
            raise Refused(why.splitlines()[0])
        statement = read["statements"][0]["node"]
        alone = _asked("SELECT 1")["statements"][0]["node"]
        given = statement.get("select_list") or []
        rest = {**statement, "select_list": alone["select_list"]}
        if len(given) != 1 or _without_places(rest) != _without_places(alone) or given[0]["alias"]:
            raise Refused("it is not one expression")
        return self.read(given[0], {})

    def read(self, node: Parsed, names: Names, wrapped: bool = False) -> Node:
        """`wrapped` is inside nullif(..., ''), where a '' for "no such part" is made empty."""
        how = _CLASSES.get(node["class"])
        if how is None:
            why = _NOT_READ.get(node["class"], f"covenant has no operation for {node['type']}")
            raise self.refuse(node, why)
        made = how(self, node, names, wrapped)
        return made

    # Leaves.

    def _constant(self, node: Parsed, names: Names, wrapped: bool) -> Node:
        held, text = node["literal"]["kind"], str(node["literal"]["text"])
        if held == "STRING":
            return Node("value", type="VARCHAR", maybe=False, name=(text,))
        if held == "NULL_LITERAL":
            return Node("value", type='"NULL"', name=("",))
        if not re.fullmatch(r"true|false|\d+(\.\d+)?([eE][+-]?\d+)?", text):
            raise self.refuse(node, f"covenant does not read this constant ({held})")
        return self.plain_value(node, text)

    def plain_value(self, node: Parsed, text: str) -> Node:
        """A number, true or false, as it is written; DuckDB says its type."""
        made = Node("value", maybe=False, name=(text,))
        return replace(made, type=self.bind(node, made))

    def _parameter(self, node: Parsed, names: Names, wrapped: bool) -> Node:
        name = node["identifier"]
        if name not in self.scope.settings:
            raise self.refuse(node, f"covenant.yaml has no setting {name}")
        value = self.scope.settings[name]
        if isinstance(value, str):
            return Node("value", type="VARCHAR", maybe=False, name=(value,))
        text = str(value).lower()
        if not re.fullmatch(r"true|false|-?\d+(\.\d+)?", text):
            raise self.refuse(node, f"setting {name} is no text, number, true or false")
        return self.plain_value(node, text)

    def _column_ref(self, node: Parsed, names: Names, wrapped: bool) -> Node:
        given = [str(n) for n in node["column_names"]]
        if given[0] in names:
            made = Node("variable", type=names[given[0]], name=(given[0],))
            return self.fields(node, made, given[1:])
        found = self.columns(given)
        if len(found) > 1:
            tables = " and ".join(table or "this contract" for table, *_ in found)
            write = f"{found[0][0]}.{given[-1]}"
            raise self.refuse(node, f"{given[-1]} is a column of both {tables}. Write {write}")
        if not found:
            raise self.refuse(node, f"no table here has a column {'.'.join(given)}")
        ((table, name, column, rest),) = found
        made = Node(
            "column",
            type=column.type,
            maybe=not column.required,
            name=(table, name),
            written=column.written,
        )
        return self.fields(node, made, rest)

    def columns(self, given: list[str]) -> list[tuple[str, str, Column, list[str]]]:
        """Each column that a dotted name may start with, and the fields after it."""
        found = []
        for table, columns in self.scope.tables.items():
            own = {name.lower(): (name, column) for name, column in columns.items()}
            if given[0].lower() in own:
                found.append((table, *own[given[0].lower()], given[1:]))
            if len(given) > 1 and table.lower() == given[0].lower() and given[1].lower() in own:
                found.append((table, *own[given[1].lower()], given[2:]))
        return found

    def fields(self, node: Parsed, made: Node, rest: list[str]) -> Node:
        for name in rest:
            key = Node("value", type="VARCHAR", maybe=False, name=(name,))
            made = self.operation(node, "field", (made, key))
        return made

    # Operations that are syntax of their own.

    def _comparison(self, node: Parsed, names: Names, wrapped: bool) -> Node:
        given = (self.read(node["left"], names), self.read(node["right"], names))
        return self.operation(node, _COMPARISONS[node["type"]], given)

    def _conjunction(self, node: Parsed, names: Names, wrapped: bool) -> Node:
        given = tuple(self.read(c, names) for c in node["children"])
        return self.operation(node, node["type"].removeprefix("CONJUNCTION_").lower(), given)

    def _operator(self, node: Parsed, names: Names, wrapped: bool) -> Node:
        held, children = node["type"], node["children"]
        given = tuple(self.read(c, names) for c in children)
        if held == "COMPARE_NOT_IN":
            return self.operation(node, "not", (self.operation(node, "in", given),))
        if held not in _OPERATORS:
            raise self.refuse(node, f"covenant has no operation for {held}")
        return self.operation(node, _OPERATORS[held], given)

    def _between(self, node: Parsed, names: Names, wrapped: bool) -> Node:
        given = tuple(self.read(node[k], names) for k in ("input", "lower", "upper"))
        return self.operation(node, "between", given)

    def _case(self, node: Parsed, names: Names, wrapped: bool) -> Node:
        given = []
        for check in node["case_checks"]:
            given += [self.read(check["when_expr"], names), self.read(check["then_expr"], names)]
        given.append(self.read(node["else_expr"], names))
        if any(kind(w.type) not in ("bool", "empty") for w in given[:-1:2]):
            raise self.refuse(node, "each when of a case asks something true or false")
        values = {family(v.type) for v in (*given[1::2], given[-1])} - {"empty"}
        if len(values) > 1:
            held = " and ".join(sorted(values))
            raise self.refuse(node, f"its branches give {held}. Write a cast() to one type")
        return self.operation(node, "case", tuple(given))

    def _cast(self, node: Parsed, names: Names, wrapped: bool) -> Node:
        child = self.read(node["child"], names)
        target = self.target(node)
        op = "try_cast" if node["try_cast"] else "cast"
        maybe = child.maybe or node["try_cast"]
        made = Node(op, (child,), maybe=maybe, name=(target,))
        return Node(op, (child,), self.bind(node, made), maybe, (target,))

    def target(self, node: Parsed) -> str:
        """The type that a cast names, in DuckDB's spelling."""
        statement = _asked("SELECT NULL")["statements"][0]
        (nothing,) = statement["node"]["select_list"]
        statement["node"]["select_list"] = [{**node, "child": nothing}]
        alone = json.dumps({"error": False, "statements": [statement]})
        with _database().cursor() as cursor:
            asked = "SELECT json_deserialize_sql(?::JSON)"
            ((written,),) = cursor.execute(asked, [alone]).fetchall()
        found = re.fullmatch(r"SELECT (?:TRY_)?CAST\(NULL AS (.*)\)", written)
        try:
            return canonical(found[1] if found else written)
        except ValueError:
            raise self.refuse(node, "covenant does not read this type") from None

    # Functions.

    def _function(self, node: Parsed, names: Names, wrapped: bool) -> Node:
        name = str(node["function_name"]).lower()
        self.plain(node, name)
        if name in self.scope.rules:
            return self.rule(node, name, names)
        operation = self.known(node, name)
        if name == "nullif":
            wrapped = self.is_nothing(node["arguments"][-1]["expression"])
        elif name not in _KEEPS_EMPTY:
            if name in _PARTS and not wrapped:
                why = f"{name} gives '' where there is no such part. Write {_PARTS[name]}"
                raise self.refuse(node, why)
            wrapped = False
        given, labels = self.arguments(node, name, names, wrapped)
        order = tuple(self.order(o, names) for o in node["order_bys"]["orders"])
        only = self.read(node["filter"], names) if node["filter"] else None
        if (order or only or node["distinct"]) and operation.of != "group":
            raise self.refuse(node, f"{name} is no figure of a group: leave out its modifiers")
        made = Node(name, given, name=labels, distinct=node["distinct"], only=only, order=order)
        return self.finished(node, made)

    def known(self, node: Parsed, name: str) -> Operation:
        if name in ANY_ROW:
            why = f"{name} takes any row of several. Write the word latest, or measure: last"
            raise self.refuse(node, why)
        if name == "array_to_string":
            why = "array_to_string gives '' for nothing. Write join_present(<between>, <list>)"
            raise self.refuse(node, why)
        if name not in OPERATIONS or node.get("schema") not in ("", "main"):
            why = (
                f"covenant has no operation for {name}(). Write it from the operations it has, "
                "or raise the gap with covenant"
            )
            raise self.refuse(node, why)
        return OPERATIONS[name]

    def plain(self, node: Parsed, name: str) -> None:
        """Nothing that a window or a group adds is passed over."""
        for key, usual in _MODIFIERS.items():
            if key != "distinct" and node.get(key, usual) != usual:
                raise self.refuse(node, f"covenant does not read {key} of {name}()")

    def is_nothing(self, node: Parsed) -> bool:
        return bool(node.get("literal") == {"kind": "STRING", "text": ""})

    def arguments(
        self, node: Parsed, name: str, names: Names, wrapped: bool
    ) -> tuple[tuple[Node, ...], tuple[str, ...]]:
        given: list[Node] = []
        labels = []
        for argument in node["arguments"]:
            part = argument["expression"]
            if label := argument["name"]:
                if name not in ("struct_pack", "struct_update"):
                    raise self.refuse(node, f"{name}() names no argument")
                labels.append(str(label))
            if part["class"] == "LAMBDA":
                given.append(self.lambda_(part, names, given))
            else:
                given.append(self.read(part, names, wrapped and not given))
        return tuple(given), tuple(labels)

    def lambda_(self, node: Parsed, names: Names, before: list[Node]) -> Node:
        lhs = node["lhs"]
        many = [a["expression"] for a in lhs["arguments"]] if lhs["class"] == "FUNCTION" else [lhs]
        if not before or kind(before[0].type) != "list" or len(many) > 2:
            raise self.refuse(node, "a lambda runs over the items of the list before it")
        own = tuple(str(m["column_names"][-1]) for m in many)
        types = dict(zip(own, (item(before[0].type), "BIGINT"), strict=False))
        body = self.read(node["expr"], {**names, **types})
        return Node("lambda", (body,), body.type, body.maybe, own)

    def rule(self, node: Parsed, name: str, names: Names) -> Node:
        rule = self.scope.rules[name]
        given = tuple(self.read(a["expression"], names) for a in node["arguments"])
        if len(given) != len(rule.takes):
            raise self.refuse(node, f"{name} takes {len(rule.takes)} values")
        for value, asked in zip(given, rule.takes, strict=True):
            if kind(value.type) != "empty" and not holds_every(value.type, asked):
                why = f"{name} takes a {asked}, and this is {value.type}. Write a cast()"
                raise self.refuse(node, why)
        return Node("rule", given, rule.returns, True, (name,))

    def order(self, given: Parsed, names: Names) -> Order:
        return Order(
            self.read(given["expression"], names),
            given["type"] == "DESCENDING",
            given["null_order"] == "NULLS FIRST",
        )

    def _window(self, node: Parsed, names: Names, wrapped: bool) -> Node:
        name = str(node["function_name"]).lower()
        self.plain(node, name)
        operation = self.known(node, name)
        if operation.of == "row":
            raise self.refuse(node, f"{name} is no figure of a window")
        given = tuple(self.read(a["expression"], names) for a in node["arguments"])
        framed, why = frame(node, self.part(node), name, operation.of)
        if why:
            raise self.refuse(node, why)
        made = Node(
            name,
            given,
            distinct=node["distinct"],
            only=self.read(node["filter_expr"], names) if node["filter_expr"] else None,
            order=tuple(self.order(o, names) for o in node["orders"]),
            over=tuple(self.read(p, names) for p in node["partitions"]),
            frame=framed,
        )
        return self.finished(node, made)

    # What every operation is held to.

    def operation(self, node: Parsed, op: str, given: tuple[Node, ...]) -> Node:
        return self.finished(node, Node(op, given))

    def finished(self, node: Parsed, made: Node) -> Node:
        operation = OPERATIONS[made.op]
        self.takes(node, made, operation)
        if (check := _CHECKS.get(made.op)) and (why := check(made, self.scope)):
            raise self.refuse(node, why)
        if why := _ties(made, self.scope):
            raise self.refuse(node, why)
        type_ = self.bind(node, made)
        if (gives := _TAKES.get(operation.gives)) and kind(type_) not in gives | {"empty"}:
            why = f"{made.op}() gives {type_} here, not {_LETTERS[operation.gives]}"
            raise self.refuse(node, why)
        maybe = _EMPTY[operation.empty](made.args)
        return replace(made, type=type_, maybe=maybe)

    def takes(self, node: Parsed, made: Node, operation: Operation) -> None:
        letters = re.findall(r"([A-Z])([?*]*)", operation.takes)
        if letters and letters[-1][1] == "*":
            letters += [letters[-1]] * (len(made.args) - len(letters))
        needed = sum(not mark for _, mark in letters)
        if not needed <= len(made.args) <= len(letters):
            raise self.refuse(node, f"{made.op}() takes another number of values")
        for value, (letter, _) in zip(made.args, letters, strict=False):
            if why := _wrong(value, letter):
                raise self.refuse(node, f"{made.op}() takes {why}")
        same = {
            family(value.type)
            for value, (letter, _) in zip(made.args, letters, strict=False)
            if letter == "X"
        }
        same = {f for f in same if not f.startswith("empty")}
        if len(same) > 1:
            held = " and ".join(sorted(same))
            raise self.refuse(node, f"{made.op} meets {held}. Write a cast() to one type")

    def bind(self, node: Parsed, made: Node) -> str:
        """The type DuckDB gives the operation for values of these types."""
        with _database().cursor() as cursor:
            try:
                asked = f"DESCRIBE {over_nothing(made, self.scope)}"
                if len(asked) > MOST:
                    why = "it writes more SQL than covenant takes. Put a part in a column before"
                    raise self.refuse(node, why)
                ((_, type_, *_),) = cursor.execute(asked).fetchall()
            except duckdb.Error as exc:
                raise self.refuse(node, str(exc).splitlines()[0]) from exc
        return str(type_)


_CLASSES: Mapping[str, Callable[[_Reader, Parsed, Names, bool], Node]] = {
    "CONSTANT": _Reader._constant, "PARAMETER": _Reader._parameter,
    "COLUMN_REF": _Reader._column_ref, "COMPARISON": _Reader._comparison,
    "CONJUNCTION": _Reader._conjunction, "OPERATOR": _Reader._operator,
    "BETWEEN": _Reader._between, "CASE": _Reader._case, "CAST": _Reader._cast,
    "FUNCTION": _Reader._function, "WINDOW": _Reader._window,
}  # fmt: skip


def _wrong(value: Node, letter: str) -> str:
    """Why a value does not go where this letter stands, or ""."""
    if letter == "K" and value.op not in ("value", "list_value"):
        return "a constant there"
    if letter == "F" and value.op != "lambda":
        return "a lambda there"
    held = _TAKES.get(letter)
    if held is None or kind(value.type) in held | {"empty"}:
        return ""
    return f"{_LETTERS[letter]} there, and it is given {value.type}. Write a cast()"


def _arithmetic(made: Node, scope: Scope) -> str:
    held = [family(a.type) for a in made.args]
    numbers = all(h in ("number", "empty") for h in held)
    moved = "date" in held or "zoned" in held
    if numbers or (moved and set(held) <= {"date", "zoned", "number", "interval", "empty"}):
        return ""
    return f"{made.op} takes numbers, or a date and a number of days, not {' and '.join(held)}"


def _joined(made: Node, scope: Scope) -> str:
    parts = made.args[1:] if made.op == "concat_ws" else made.args
    if any(kind(p.type) not in ("text", "list", "empty") for p in parts):
        return "only texts are joined. Write cast(<value> as VARCHAR)"
    if made.op != "||" and all(p.maybe for p in parts):
        return f"{made.op} gives '' where nothing is there. Write join_present()"
    return ""


def _extreme(made: Node, scope: Scope) -> str:
    if not any(a.maybe for a in made.args):
        return ""
    if made.op == "least":
        return "a value may be empty, and least passes over it. Write coalesce() around each"
    return (
        "a value may be empty. Write greatest_present() to pass over it, or greatest_all() to "
        "give no value"
    )


def _replaced(made: Node, scope: Scope) -> str:
    how = made.args[3].name if len(made.args) == 4 else ()
    if how and how[0] in ("g", "gi", "ig", "first", "firsti"):
        return ""
    return "say which matches regexp_replace takes: a fourth value, 'g' for all or 'first'"


def _rounded(made: Node, scope: Scope) -> str:
    places = made.args[1:]
    if not places or places[0].name == ("0",) or made.args[0].type not in ("DOUBLE", "FLOAT"):
        return ""
    return (
        "it rounds a DOUBLE, where a half goes up or down by its last bit. Write "
        "round(cast(cast(<value> as VARCHAR) as DECIMAL(38, 8)), <places>)"
    )


def _listed(made: Node, scope: Scope) -> str:
    name = made.args[1].name[0]
    return "" if name in scope.lists else f"no rule declares a list of replacements {name}"


_CHECKS: Mapping[str, Callable[[Node, Scope], str]] = {
    "+": _arithmetic, "-": _arithmetic, "||": _joined, "concat": _joined, "concat_ws": _joined,
    "greatest": _extreme, "least": _extreme, "regexp_replace": _replaced, "round": _rounded,
    "replace_listed": _listed,
}  # fmt: skip


def _ties(made: Node, scope: Scope) -> str:
    """Why rows may lie either way in an order that changes the result, or ""."""
    rows_counted = made.frame.startswith("ROWS") and bool(made.order)
    if made.op not in ORDERED and not rows_counted:
        return ""
    if not made.order:
        return f"say the order of {made.op}(): order by ..."
    by = [o.by for o in made.order]
    value = made.args[0] if made.args and made.op != "row_number" else None
    if value is not None and value in by:
        return ""
    held = {n.name[1] for n in (*by, *(made.over or ())) if n.op == "column"}
    if scope.key and set(scope.key) <= held:
        return ""
    key = ", ".join(scope.key) or "a column that tells the rows apart"
    return f"two rows can tie in this order. Add {key} to order by"


def read(text: str, scope: Scope) -> Node:
    """The tree of a formula, or `Refused`."""
    return _Reader(text, scope).whole()
