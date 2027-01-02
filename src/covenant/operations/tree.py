"""The tree of a formula, and what the formula is read over."""

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field

_WHOLE = r"U?(TINYINT|SMALLINT|INTEGER|BIGINT|HUGEINT)"
_KINDS = (
    ("empty", r'"NULL"|SQLNULL'),
    ("list", r".*\]"),
    ("struct", r"STRUCT\(.*"),
    ("map", r"MAP\(.*"),
    ("whole", _WHOLE),
    ("number", r"DOUBLE|FLOAT|DECIMAL.*"),
    ("text", r"VARCHAR|UUID|ENUM.*"),
    ("bool", r"BOOLEAN"),
    ("zoned", r"TIMESTAMP WITH TIME ZONE"),
    ("date", r"DATE|TIMESTAMP.*"),
    ("time", r"TIME.*"),
    ("interval", r"INTERVAL"),
    ("json", r"JSON"),
    ("blob", r"BLOB"),
)


def kind(type_: str) -> str:
    return next((name for name, like in _KINDS if re.fullmatch(like, type_)), type_)


def family(type_: str) -> str:
    """What may be compared with what: every number with every number, and a list by its items."""
    if kind(type_) == "list":
        return family(item(type_)) + "[]"
    return "number" if kind(type_) == "whole" else kind(type_)


def item(type_: str) -> str:
    """The type of one item of a list."""
    return re.sub(r"\[\d*\]$", "", type_)


class Refused(ValueError):
    """A formula that covenant does not read. `at` is the place in its text, counted from 0."""

    def __init__(self, why: str, at: int = 0, part: str = "") -> None:
        super().__init__(f"{why} (at {at + 1}: `{part}`)" if part else why)
        self.why, self.at, self.part = why, at, part


@dataclass(frozen=True)
class Column:
    type: str
    required: bool = False
    # The SQL that stands for it, where that is not its name: an argument of a macro.
    written: str = ""


@dataclass(frozen=True)
class Rule:
    """A macro of the project that formulas call, by the types it takes and gives. `written` is the
    SQL of the call, with {0}, {1} for what it is given."""

    takes: tuple[str, ...]
    returns: str
    written: str


@dataclass(frozen=True)
class Scope:
    """What a formula may name. `tables` are the columns by the table they are of, "" for those of
    the contract itself; `key` are the columns by which a row of the source is one row."""

    tables: Mapping[str, Mapping[str, Column]]
    key: tuple[str, ...] = ()
    settings: Mapping[str, str] = field(default_factory=dict)  # each with its type
    rules: Mapping[str, Rule] = field(default_factory=dict)
    lists: Mapping[str, tuple[tuple[str, str], ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class Order:
    by: "Node"
    down: bool = False
    empty_first: bool = False


@dataclass(frozen=True)
class Node:
    """One operation on the results of others. `maybe` says whether the value may be empty."""

    op: str
    args: tuple["Node", ...] = ()
    type: str = ""
    maybe: bool = True
    # A column's table and name, a constant's text, a rule's or a lambda's names, a cast's target.
    name: tuple[str, ...] = ()
    distinct: bool = False
    only: "Node | None" = None  # filter (where ...)
    order: tuple[Order, ...] = ()
    over: "tuple[Node, ...] | None" = None  # the partition of a window; None where there is none
    frame: str = ""
    written: str = ""  # what stands for a column that says so

    def walk(self) -> Iterator["Node"]:
        yield self
        inner = [*self.args, *(o.by for o in self.order), *(self.over or ())]
        for node in [*inner, *([self.only] if self.only else [])]:
            yield from node.walk()

    def columns(self) -> set[tuple[str, str]]:
        """Each column it reads, by table and name."""
        return {(n.name[0], n.name[1]) for n in self.walk() if n.op == "column"}
