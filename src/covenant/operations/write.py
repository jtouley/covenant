"""DuckDB's SQL of a tree. Every operation is written here and nowhere else."""

from collections.abc import Callable, Iterable, Mapping

from covenant.operations.tree import Node, Scope, kind
from covenant.sqltext import literal, quote

_INFIX = {
    "equal": "=", "unequal": "<>", "less": "<", "greater": ">", "at_most": "<=", "at_least": ">=",
    "same": "IS NOT DISTINCT FROM", "differs": "IS DISTINCT FROM", "and": "AND", "or": "OR",
    "*": "*", "//": "//", "%": "%", "||": "||", "~~": "LIKE", "!~~": "NOT LIKE",
}  # fmt: skip
_AFTER = {"not": "NOT ({0})", "is_null": "({0}) IS NULL", "is_not_null": "({0}) IS NOT NULL"}


class _Writer:
    """With `free`, what the SQL reads is noted there with its type, which is how DuckDB is asked
    what an operation gives."""

    def __init__(self, scope: Scope, free: dict[str, str] | None = None) -> None:
        self.scope, self.free = scope, free

    def noted(self, name: str, type_: str) -> str:
        if self.free is not None:
            self.free[name] = type_
        return quote(name)

    def write(self, node: Node) -> str:
        if own := _OWN.get(node.op):
            return own(self, node)
        given = [self.write(a) for a in node.args]
        if node.op in _INFIX:
            return "(" + f" {_INFIX[node.op]} ".join(given) + ")"
        if node.op in _AFTER:
            return "(" + _AFTER[node.op].format(*given) + ")"
        return self._call(node, given)

    def _call(self, node: Node, given: list[str]) -> str:
        """A function, with what a group or a window adds to it."""
        inside = ("DISTINCT " if node.distinct else "") + ", ".join(given)
        inside += self._ordered(node) if node.over is None else ""
        sql = "count(*)" if node.op == "count_star" else f"{quote(node.op)}({inside})"
        if node.only is not None:
            sql += f" FILTER (WHERE {self.write(node.only)})"
        if node.over is None:
            return sql
        parts = ", ".join(self.write(p) for p in node.over)
        window = f"PARTITION BY {parts}" if parts else ""
        window += self._ordered(node) + (f" {node.frame}" if node.frame else "")
        return f"{sql} OVER ({window.strip()})"

    def _ordered(self, node: Node) -> str:
        by = ", ".join(
            f"{self.write(o.by)} {'DESC' if o.down else 'ASC'} NULLS "
            f"{'FIRST' if o.empty_first else 'LAST'}"
            for o in node.order
        )
        return f" ORDER BY {by}" if by else ""

    def _column(self, node: Node) -> str:
        table, name = node.name
        if self.free is not None:
            return self.noted(f"{table}.{name}", node.type)
        if node.written:
            return node.written
        return f"{quote(table)}.{quote(name)}" if table else quote(name)

    def _value(self, node: Node) -> str:
        (text,) = node.name
        if node.type == '"NULL"':
            return "NULL"
        return literal(text) if kind(node.type) == "text" else text

    def _setting(self, node: Node) -> str:
        """Left as `$name`, which covenant fills in when it writes the model."""
        if self.free is not None:
            return self.noted(f"${node.name[0]}", node.type)
        return f"${node.name[0]}"

    def _variable(self, node: Node) -> str:
        return self.noted(node.name[0], node.type)

    def _lambda(self, node: Node) -> str:
        names = ", ".join(map(quote, node.name))
        return f"lambda {names}: {self.write(node.args[0])}"

    def _rule(self, node: Node) -> str:
        if self.free is not None:
            return self.noted(f"rule {len(self.free)}", node.type)
        return self.scope.rules[node.name[0]].written.format(*map(self.write, node.args))

    def _case(self, node: Node) -> str:
        *pairs, other = [self.write(a) for a in node.args]
        whens = " ".join(f"WHEN {w} THEN {t}" for w, t in zip(pairs[::2], pairs[1::2], strict=True))
        return f"CASE {whens} ELSE {other} END"

    def _in(self, node: Node) -> str:
        value, *members = map(self.write, node.args)
        return f"({value} IN ({', '.join(members)}))"

    def _between(self, node: Node) -> str:
        value, low, high = map(self.write, node.args)
        return f"({value} BETWEEN {low} AND {high})"

    def _within_open(self, node: Node) -> str:
        value, low, high = map(self.write, node.args)
        return (
            f"CASE WHEN {value} IS NULL THEN NULL ELSE ({low} IS NULL OR {value} >= {low}) "
            f"AND ({high} IS NULL OR {value} <= {high}) END"
        )

    def _coalesce(self, node: Node) -> str:
        return f"coalesce({', '.join(map(self.write, node.args))})"

    def _sign(self, node: Node) -> str:
        """+ and -, of one value or of two."""
        given = list(map(self.write, node.args))
        if len(given) == 1:
            return f"({node.op} {given[0]})"
        return "(" + f" {node.op} ".join(given) + ")"

    def _divide(self, node: Node) -> str:
        top, bottom = node.args
        made = f"({self.write(top)} / {self.write(bottom)})"
        if _never_zero(bottom):
            return made
        why = literal("a divisor is zero: write nullif(<divisor>, 0) for an empty value there")
        return f"CASE WHEN {self.write(bottom)} = 0 THEN error({why}) ELSE {made} END"

    def _cast(self, node: Node) -> str:
        value, (target,) = self.write(node.args[0]), node.name
        made = f"{node.op.upper()}({value} AS {target})"
        source = kind(node.args[0].type)
        if kind(node.type) != "whole" or source not in ("number", "text"):
            return made
        held = value if source == "number" else f"TRY_CAST({value} AS DECIMAL(38, 18))"
        why = literal(f"a cast to {target} would drop a fraction: round or floor it first")
        return f"CASE WHEN {held} <> trunc({held}) THEN error({why}) ELSE {made} END"

    def _join_present(self, node: Node) -> str:
        between, *parts = map(self.write, node.args)
        if len(parts) == 1 and kind(node.args[1].type) == "list":
            there = f"len(list_filter({parts[0]}, lambda v: v IS NOT NULL)) > 0"
            return f"CASE WHEN {there} THEN array_to_string({parts[0]}, {between}) END"
        there = " OR ".join(f"{p} IS NOT NULL" for p in parts)
        return f"CASE WHEN {there} THEN concat_ws({', '.join([between, *parts])}) END"

    def _greatest_present(self, node: Node) -> str:
        return f"greatest({', '.join(map(self.write, node.args))})"

    def _greatest_all(self, node: Node) -> str:
        parts = list(map(self.write, node.args))
        empty = " OR ".join(f"{p} IS NULL" for p in parts)
        return f"CASE WHEN {empty} THEN NULL ELSE greatest({', '.join(parts)}) END"

    def _part(self, node: Node) -> str:
        text, at, nth = map(self.write, node.args)
        there = f"len(string_split({text}, {at})) >= abs({nth})"
        return f"CASE WHEN {there} THEN split_part({text}, {at}, {nth}) END"

    def _capture(self, node: Node) -> str:
        """Empty where nothing matches, or where the match leaves the group out."""
        return f"list_extract(regexp_extract_all({', '.join(map(self.write, node.args))}), 1)"

    def _regexp_replace(self, node: Node) -> str:
        *given, how = node.args
        flags = how.name[0].replace("first", "")
        written = [self.write(a) for a in given] + ([literal(flags)] if flags else [])
        return f"regexp_replace({', '.join(written)})"

    def _replace_listed(self, node: Node) -> str:
        sql = self.write(node.args[0])
        for pattern, new in self.scope.lists[node.args[1].name[0]]:
            sql = f"regexp_replace({sql}, {literal(pattern)}, {literal(new)}, 'g')"
        return sql

    def _item(self, node: Node) -> str:
        return f"({self.write(node.args[0])})[{self.write(node.args[1])}]"

    def _slice(self, node: Node) -> str:
        value, start, end = map(self.write, node.args)
        return f"({value})[{start}:{end}]"

    def _field(self, node: Node) -> str:
        return f"struct_extract({self.write(node.args[0])}, {self.write(node.args[1])})"

    def _struct(self, node: Node) -> str:
        """struct_pack and struct_update, whose arguments have names."""
        plain = len(node.args) - len(node.name)
        given = [self.write(a) for a in node.args[:plain]]
        given += [
            f"{quote(n)} := {self.write(a)}"
            for n, a in zip(node.name, node.args[plain:], strict=True)
        ]
        return f"{node.op}({', '.join(given)})"


def _never_zero(node: Node) -> bool:
    """A constant that is not 0, or nullif(x, 0), which is empty where x is."""
    if node.op == "value":
        return node.type != '"NULL"' and float(node.name[0]) != 0
    if node.op != "nullif":
        return False
    other = node.args[1]
    return other.op == "value" and other.type != '"NULL"' and float(other.name[0]) == 0


def sql(node: Node, scope: Scope) -> str:
    return _Writer(scope).write(node)


def over_nothing(node: Node, scope: Scope) -> str:
    """The SQL of a tree over one empty row of the types it reads."""
    free: dict[str, str] = {}
    written = _Writer(scope, free).write(node)
    rows = ", ".join(f"CAST(NULL AS {kind_}) AS {quote(name)}" for name, kind_ in free.items())
    return f"SELECT {written} FROM (SELECT {rows})" if rows else f"SELECT {written}"


def latest(rows: str, key: Iterable[str], order: Iterable[str], columns: Iterable[str]) -> str:
    """The latest whole row of each key, the greatest by `order` with an empty value last. Rows
    that tie and hold the same in every column taken are one row; rows that tie and differ stop
    the build, whatever order they lie in."""
    by = ", ".join(map(quote, key))
    ranked = ", ".join(f"{quote(c)} DESC NULLS LAST" for c in order)
    taken = ", ".join(map(quote, columns))
    why = literal("two rows tie for the latest and differ: add a column to order that decides")
    return (
        f"SELECT * FROM (SELECT DISTINCT {taken} FROM {rows} "
        f"QUALIFY rank() OVER (PARTITION BY {by} ORDER BY {ranked}) = 1) "
        f"QUALIFY CASE WHEN count(*) OVER (PARTITION BY {by}) > 1 THEN error({why}) ELSE true END"
    )


# The operations that are no plain call or infix.
_OWN: Mapping[str, Callable[[_Writer, Node], str]] = {
    "column": _Writer._column, "setting": _Writer._setting, "value": _Writer._value,
    "variable": _Writer._variable,
    "lambda": _Writer._lambda, "rule": _Writer._rule, "case": _Writer._case, "in": _Writer._in,
    "between": _Writer._between, "within_open": _Writer._within_open,
    "coalesce": _Writer._coalesce, "cast": _Writer._cast, "try_cast": _Writer._cast,
    "/": _Writer._divide, "+": _Writer._sign, "-": _Writer._sign,
    "join_present": _Writer._join_present, "greatest_present": _Writer._greatest_present,
    "greatest_all": _Writer._greatest_all, "part": _Writer._part, "capture": _Writer._capture,
    "regexp_replace": _Writer._regexp_replace, "replace_listed": _Writer._replace_listed,
    "item": _Writer._item, "slice": _Writer._slice, "field": _Writer._field,
    "struct_pack": _Writer._struct, "struct_update": _Writer._struct,
}  # fmt: skip
