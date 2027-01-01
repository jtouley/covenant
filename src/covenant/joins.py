"""How a table reaches the models that its columns are taken from.

    from: int_shops.city                      by a foreign key that a contract declares, or the
                                              whole key where the source has all of it
    joins:                                    by a key that no contract declares:
      of_bean:
        model: int_styles
        on: {scope: {value: bean}, scope_id: bean_id, roast: roast}
    from: of_bean.body

    expression: case of_bean.body when 'full' then 3 end      SQL may read it too (joined.py)

A table with `grain: []` is one row, and `on: {}` reaches it. A join that says `before`, `after` or
one of their kin in place of `on` takes the nearest row (asof.py).

`on` gives each part of that model's primary key: a column of the source, or a fixed value. So a
row finds one row there or none, and stays as it is. One model may be reached by two keys, under two
names, and the source itself by another key than its own.
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from covenant import asof, joined, pairs, words
from covenant.contracts import (
    Column,
    ContractError,
    Table,
    Tables,
    model_named,
    one_row_per_key,
    same_kind,
)
from covenant.project import NAME
from covenant.sqltext import quote

BOOL = "BOOLEAN"
EMPTY = "null"  # a part of a key that may be empty, and is
SHAPE = (
    "joins is {<name>: {model: <model>, on: {<its key column>: <the source's column, or {value: "
    "<fixed value>}>}}}, or for the nearest row {<name>: {<what asofJoin takes>}}"
)


class Resolver:
    """Find the join for a `from: model.column` reference."""

    def __init__(self, tables: Tables) -> None:
        self.tables = tables

    def model(self, name: str) -> Table:
        """The table of a dbt model, named by the model or by its contract."""
        return model_named(self.tables, name)

    def join_columns(
        self, source: Table, target: Table, via: str | None = None, table: Table | None = None
    ) -> list[tuple[str, str]]:
        """(source column, target key column) pairs for a many-to-one join.

        A one-column target key is reached by a source column that names it as its foreign key,
        or names the same parent key the target's key names (two children of one parent, joined
        one to one). Where several do, `via` says which. A key of several columns is reached when
        the source has every key column by name with the same type, as daily events join daily
        bars on (symbol, day).

        A foreign key counts on the source's contract, and on that of `table`, which is made of the
        source, for a column that it hands on.
        """
        if source.id == target.id:
            raise ContractError(
                f"from {target.id}: each row of it would be joined to itself. To take another row, "
                f"say which with joins: {{<name>: {{model: {target.id}, on: {{<its key column>: "
                "<the column that holds the other row's key>}}}"
            )
        if target.custom("grain") == []:
            raise ContractError(
                f"{target.id} is one row, which each row reaches: name it, with joins: {{<name>: "
                f"{{model: {target.id}, on: {{}}}}}}, and take <name>.<column>"
            )
        if not target.key:
            raise ContractError(f"{target.id} has no key to be joined to")
        one_row_per_key(target)
        if len(target.key) == 1:
            pair = _foreign_key(source, target, via, table), target.key[0].name
            same_kind(source, pair[0], target, pair[1])
            return [pair]
        if via is not None:
            raise ContractError(f"{target.id} is joined by its whole key, so via says nothing")
        columns = {c.name: c for c in source.columns}
        for key in target.key:
            own = columns.get(key.name)
            if own is None or own.kind != key.kind:
                raise ContractError(f"{source.id} lacks key column {key.name} of {target.id}")
        return [(key.name, key.name) for key in target.key]


def _foreign_key(source: Table, target: Table, via: str | None, table: Table | None) -> str:
    """The source's column that reaches the target's key of one column."""
    key = target.key[0]
    # The column itself may be the parent the target's key names.
    wanted = {f"{target.id}.{key.name}", *key.parents}
    reaching = [c.name for c in source.columns if wanted & {f"{source.id}.{c.name}", *c.parents}]
    theirs = {c.name for c in source.columns}
    # What elements gives has a message of its own, from the caller.
    given = {*((table.custom("elements") or {}).values())} if table else set()
    declared = (
        [c for c in table.columns if wanted & {*c.parents} and c.name not in given] if table else []
    )
    handed_on = {
        c.name: c.source_field
        for c in declared
        if c.is_handed_on and c.custom("default") is None and c.source_field in theirs
    }
    reaching += [name for name in dict.fromkeys(handed_on.values()) if name not in reaching]
    if via not in reaching:
        via = handed_on.get(str(via), via)
    if not reaching and declared:
        raise ContractError(
            f"{declared[0].name} is the foreign key to {target.id}, and this table works it out. A "
            f"key is taken from the source as it is: work it out in a model before, and declare "
            "the key there"
        )
    if not reaching:
        raise ContractError(f"{source.id} declares no foreign key that reaches {target.id}")
    if via is not None and via not in reaching:
        raise ContractError(f"via {via} is no foreign key of {source.id} to {target.id}")
    if via is None and len(reaching) > 1:
        raise ContractError(
            f"{', '.join(reaching)} of {source.id} all reach {target.id}: say which with a "
            "custom property via"
        )
    return via or reaching[0]


@dataclass
class _Join:
    """One model a table takes columns from: how it is reached, and what is read of it."""

    alias: str
    model: str
    kind: str
    pairs: list[tuple[str, str]]  # the SQL of the row's value, and the key's column
    empty: frozenset[str]  # the parts of the model's key that may be empty, which is a value too
    last: str | None = None  # how the last pair of an ASOF join compares, its date
    columns: list[str] = field(default_factory=list)
    where: tuple[str, ...] = ()  # which of its rows count
    there: str = ""  # where all that is asked is whether there is such a row: "one" or "several"

    def hidden(self, column: str) -> str:
        """The column's name inside the join, where it can clash with nothing."""
        return f"__{self.alias}_{column}"

    def take(self, column: str) -> str:
        if column not in self.columns:
            self.columns.append(column)
        return f"{self.alias}.{quote(self.hidden(column))}"

    def sql(self) -> str:
        keys = [
            f"{quote(right)} AS {quote(f'__key{i}')}" for i, (_, right) in enumerate(self.pairs, 1)
        ]
        taken = [f"{quote(c)} AS {quote(self.hidden(c))}" for c in self.columns]
        taken += [f"true AS {quote(self.hidden('there'))}"] if self.there else []
        read = ("distinct " if self.there == "several" else "") + ", ".join(keys + taken)
        compared = [
            " is not distinct from " if right in self.empty else " = " for _, right in self.pairs
        ]
        compared[-1:] = [self.last or compared[-1]] if compared else []
        conditions = [
            _compared(left, sign, f"{self.alias}.{quote(f'__key{i}')}")
            for i, ((left, _), sign) in enumerate(zip(self.pairs, compared, strict=True), 1)
        ]
        asked = f" where {' and '.join(self.where)}" if self.where else ""
        return (
            f"{self.kind} (select {read} from {{{{ ref('{self.model}') }}}}{asked}) "
            f"AS {self.alias} on {' and '.join(conditions) or 'true'}"
        )

    @property
    def takes_an_element(self) -> bool:
        return any(left.startswith("item.") for left, _ in self.pairs)


def _compared(left: str, sign: str, key: str) -> str:
    if left.startswith(("src.", "item.")):
        return f"{left}{sign}{key}"
    return f"{key} is null" if left == EMPTY else f"{key} = {left}"


class Joins:
    """The joins one table's `from` columns ask for, in the order they are first needed."""

    def __init__(self, row: words.Row, table: Table, resolver: Resolver) -> None:
        self.row, self.table, self.source, self.resolver = row, table, row.source, resolver
        self.asof = table.custom("asofJoin") or {}
        self.named = {name: self._named(name, one) for name, one in given(table).items()}
        self.named |= {name: self._paired(name, one) for name, one in pairs.given(table).items()}
        self.made: dict[tuple[str, str | None], _Join] = {}
        self.matched: list[_Join] = []
        self._check_names()

    def take(self, reference: str, via: str | None) -> str:
        model, column = reference.split(".", 1)
        if (named := self.named.get(model)) and via is not None:
            raise ContractError(f"joins: {model} says by which key, so via {via} says nothing")
        target = named.target if named else self.resolver.model(model)
        target.column(column)
        if (model, via) not in self.made:
            self._check_one_way(model, target, via)
            self.made[model, via] = self._join(model, target, via)
        return self.made[model, via].take(column)

    def keys(self) -> dict[tuple[str, str | None], list[str]]:
        """For each join that was asked for, and its `via`, what a row finds the other one by."""
        made = self.made.items()
        return {(of.lower(), via): [left for left, _ in one.pairs] for (of, via), one in made}

    def read_for(self, column: Column) -> Callable[[str], str]:
        """What stands in the SQL of a column for each `join.column` that it names."""
        given = column.custom("measure")
        given = given if isinstance(given, dict) else {}
        for name, held in words.equals(given).items():
            self._check_equal(f"{column.name}: measure: where", name, held)
        for how, rule in words.rules(given):
            of, _, name = rule.partition(".")
            kind = self.named[of].target.column(name).kind if name and of in self.named else None
            if name and kind != BOOL and (kind is None or how != words.HAS):
                raise ContractError(
                    f"{column.name}: measure: where names true or false columns, of the source or "
                    f"of a join of this table, as <join>.<column>, and {rule} is none"
                )
        return lambda reference: self.take(reference, None)

    def _check_equal(self, where: str, name: str, held: Any) -> None:
        """What `where` asks of a column of a join. words.py knows one of the source."""
        join, _, own = name.partition(".")
        if not own:
            return
        if join not in self.named:
            raise ContractError(f"{where}: this table has no join {join}, which {name} names")
        of = self.named[join].target.column(own)
        words.check_equal(where, of, held, self.table.project.config.settings)

    def matches(self, given: Mapping[str, Any]) -> str:
        """Whether a row of another model has the same values, where that is read again: DuckDB
        reads no `exists` by its name, and works out twice what is written twice."""
        words.matches(given, self.row, self.resolver.model, 0)  # which says what is wrong with it
        target = self.resolver.model(given["model"])
        pairs = [
            (self.row.value(own)[1], target.column(theirs).name)
            for theirs, own in given["on"].items()
        ]
        empty = frozenset(c.name for c in target.columns if c.may_be_empty)
        alias, named = self._alias(), {theirs for _, theirs in pairs}
        sure = bool(target.key) and target.severity("primaryKey") == "error"
        there = "one" if sure and named >= {c.name for c in target.key} else "several"
        where = tuple(words.that_count(given, target))
        join = _Join(alias, target.model_name, "left join", pairs, empty, where=where, there=there)
        self.matched.append(join)
        return f"{alias}.{quote(join.hidden('there'))} is not null"

    def _alias(self) -> str:
        return f"j{len(self.made) + len(self.matched) + 1}"

    def _join(self, model: str, target: Table, via: str | None) -> _Join:
        alias = self._alias()
        empty = frozenset(c.name for c in target.key if c.may_be_empty)
        if named := self.named.get(model):
            if named.every_match:  # and an empty value matches nothing
                return _Join(alias, target.model_name, "inner join", named.pairs, frozenset())
            return _Join(alias, target.model_name, named.kind, named.pairs, empty, named.last)
        if model != self.asof.get("model"):
            pairs = [(self.row.value(own)[1], key) for own, key in self._declared(target, via)]
            return _Join(alias, target.model_name, "left join", pairs, empty)
        kind, sign = asof.kind(self.asof)
        pairs = self._nearest(self.asof, target, "asofJoin")
        return _Join(alias, target.model_name, kind, pairs, empty, sign)

    def _declared(self, target: Table, via: str | None) -> list[tuple[str, str]]:
        """The pairs that a declared foreign key gives, of the source or of an element."""
        if via is not None and self.row.element(via) is not None:
            if (key := self._reached_by(via, target)) is None:
                raise ContractError(
                    f"via {via}: no foreign key on {self.table.id}.{via} reaches the primary key "
                    f"of {target.id}. Declare it there, as relationships: [{{to: {target.id}.<its "
                    "key>}]"
                )
            _check_one_type(f"via {via}", self.row.value(via), target.key[0])
            return [(via, key)]
        try:
            return self.resolver.join_columns(self.source, target, via, self.table)
        except ContractError as exc:
            by = [name for name in self.row.elements if via is None]
            if reaching := [name for name in by if self._reached_by(name, target)]:
                raise ContractError(f"{exc}. {reaching[0]} does: say via: {reaching[0]}") from exc
            raise

    def _reached_by(self, element: str, target: Table) -> str | None:
        """The key of one column that the element's own foreign key names."""
        one_row_per_key(target)
        if len(target.key) != 1:
            return None
        key, named = target.key[0], {*self.table.column(element).parents}
        return key.name if named & {f"{target.id}.{key.name}", *key.parents} else None

    def sql(self, elements: list[str]) -> list[str]:
        """Each join, and the one that gives the elements before those that take one."""
        used = {model for model, _ in self.made}
        if self.asof and self.asof["model"] not in used:
            raise ContractError(f"{self.table.id}: no column is taken from the asofJoin's model")
        if idle := [name for name in self.named if name not in used]:
            raise ContractError(f"joins: no column is taken from {idle[0]}; take it out")
        joins = [*self.made.values(), *self.matched]
        return [
            *(join.sql() for join in joins if not join.takes_an_element),
            *elements,
            *(join.sql() for join in joins if join.takes_an_element),
        ]

    # ------------------------------------------------------- the joins that the table names

    def _nearest(self, one: dict[str, Any], target: Table, where: str) -> list[tuple[str, str]]:
        found = asof.pairs(one, self.source, target, where)
        return [(words.src(own), key) for own, key in found]

    def _named(self, name: str, one: dict[str, Any]) -> "_Named":
        if asof.is_one(one):
            target, (kind, sign) = self.resolver.model(one["model"]), asof.kind(one)
            pairs = self._nearest(one, target, f"joins: {name}")
            return _Named(target, pairs, kind=kind, last=sign)
        where, on = f"joins: {name}", one["on"]
        target = self.resolver.model(one["model"])
        key = {c.name for c in target.key}
        if (one_row := target.custom("grain") == []) or not on:
            if on or not one_row:
                raise ContractError(
                    f"{where}: on is {{}} for a table that is one row, with grain: [], and "
                    f"{target.id} is {'one' if one_row else 'none'}"
                )
            return _Named(target, [])
        if not key:
            raise ContractError(f"{where}: {target.id} has no primary key to be joined by")
        if missing := [c.name for c in target.key if c.name not in on]:
            raise ContractError(
                f"{where}: on lacks {', '.join(missing)}, and without the whole primary key of "
                f"{target.id} a row could come out several times. Give its column or its value"
            )
        if stray := [column for column in on if column not in key]:
            raise ContractError(
                f"{where}: {stray[0]} is no part of the primary key of {target.id}, which alone "
                "says which row it is"
            )
        one_row_per_key(target)
        if target.id == self.source.id and all(on[name] == name for name in key):
            raise ContractError(
                f"{where}: each row of {target.id} would be joined to itself. Give the column that "
                "holds the other row's key"
            )
        pairs = [(self._own(where, on[c.name], c), c.name) for c in target.key]
        self._check_not_declared(name, target, on)
        return _Named(target, pairs)

    def _paired(self, name: str, one: Mapping[str, Any]) -> "_Named":
        target = self.resolver.model(one["model"])
        compared = pairs.on(self.table, self.source, name, target)
        by = [(words.src(own), theirs) for own, theirs in compared]
        return _Named(target, by, every_match=True)

    def _own(self, where: str, asked: Any, key: Column) -> str:
        """The value of a row that a part of the key is compared with, as SQL."""
        if isinstance(asked, dict):
            if asked["value"] is None and key.may_be_empty:
                return EMPTY
            known = self.source.project.config.settings
            return words.fixed(asked["value"], key.kind, f"{where}: {key.name}", known)
        if asked not in {*self.row.elements, *(c.name for c in self.source.columns)}:
            raise ContractError(
                f"{where}: {self.source.id} has no column {asked}. A key is taken from the source "
                f"as it is; one that is worked out belongs in a model before. A fixed value is "
                f"{{value: {asked}}}"
            )
        own = self.row.value(asked)
        _check_one_type(where, own, key)
        return own[1]

    def _check_one_way(self, model: str, target: Table, via: str | None) -> None:
        """A key that has a name in this table is reached by it."""
        if model in self.named or not self.named or model == self.asof.get("model"):
            return
        pairs = [(self.row.value(own)[1], key) for own, key in self._declared(target, via)]
        same = [
            name
            for name, one in self.named.items()
            if one.last is None and (one.target, one.pairs) == (target, pairs)
        ]
        if same:
            raise ContractError(
                f"joins: {same[0]} is that key of {target.id}, so put {same[0]}.<column> in place "
                f"of {model}.<column>"
            )

    def _check_not_declared(self, name: str, target: Table, on: Mapping[str, Any]) -> None:
        """A key that a contract declares is said once, there, unless SQL has to name the join."""
        if name in {read.partition(".")[0] for read in joined.every(self.table)}:
            return
        single = str(on[target.key[0].name]) if len(target.key) == 1 else None
        for via in (None, single) if single else (None,):
            try:
                pairs = self._declared(target, via)
            except ContractError:
                continue
            if {key: own for own, key in pairs} == on:
                more = f", with via: {via}" if via else ""
                raise ContractError(
                    f"joins: {name}: the contracts declare that key, and no SQL reads the join. "
                    f"Take it out, and put from: {target.id}.<column>{more}"
                )

    def _check_names(self) -> None:
        tables = self.resolver.tables.values()
        if taken := {*self.named} & {name for t in tables for name in (t.id, t.model_name)}:
            raise ContractError(f"joins: {min(taken)} is a model; give the join another name")
        theirs = {c.name for c in self.source.columns} | {"src", "item", "made", "given"}
        read = {name.partition(".")[0] for name in joined.every(self.table)}
        if both := read & theirs:
            raise ContractError(
                f"joins: SQL would read {min(both)} as something else; give the join another name"
            )
        seen: dict[tuple[str, str, tuple[tuple[str, str], ...]], str] = {}
        for name, one in self.named.items():
            by = (one.target.model_name, f"{one.kind}{one.last}", tuple(one.pairs))
            other = seen.setdefault(by, name)
            if other != name:
                raise ContractError(f"joins: {other} and {name} are one join; keep one of them")


def _check_one_type(where: str, own: tuple[str, str, str], key: Column) -> None:
    kind, _, column = own
    if kind != key.kind:
        raise ContractError(
            f"{where} compares {column}, a {kind}, with {key.name}, a {key.kind}; give both one "
            "type"
        )


@dataclass(frozen=True)
class _Named:
    target: Table
    pairs: list[tuple[str, str]]
    every_match: bool = False  # as for `pairs`
    kind: str = "left join"
    last: str | None = None  # how the last pair of an ASOF join compares


def given(table: Table) -> dict[str, dict[str, Any]]:
    """The joins that a contract names."""
    found = table.custom("joins")
    if found is None:
        return {}
    if not isinstance(found, dict) or not found or not all(map(_is_join, found.values())):
        raise ContractError(SHAPE)
    if odd := [name for name in found if not re.fullmatch(NAME, str(name))]:
        raise ContractError(f"joins: {odd[0]} is no snake_case name")
    for name, one in found.items():
        if asof.is_one(one):
            asof.check_shape(one, f"joins: {name}")
    return found


def _is_join(one: Any) -> bool:
    if asof.is_one(one):
        return True
    if not isinstance(one, dict) or set(one) != {"model", "on"}:
        return False
    on = one["on"]
    if not isinstance(one["model"], str) or not isinstance(on, dict):
        return False
    return all(isinstance(asked, str) or _is_value(asked) for asked in on.values())


def _is_value(asked: Any) -> bool:
    return isinstance(asked, dict) and set(asked) == {"value"}


def check(table: Table) -> None:
    """What the contract alone tells."""
    named, grain = given(table), table.custom("grain")
    if not named and not pairs.given(table):
        return
    if table.custom("derivedOutput"):
        raise ContractError("joins: a derived output takes nothing from another table")
    if grain is not None and (taken := [c.name for c in table.columns if c.custom("from")]):
        raise ContractError(
            f"{taken[0]}: a row is joined before rows are grouped, so in a table with a grain a "
            "join is read by an expression or by the where of a measure. Take the column in a "
            "model before, or join the groups in one after"
        )
    for column in table.columns:
        text = str(column.custom("expression") or "")
        if text and not joined.put(table, text, lambda _: "").strip():
            raise ContractError(f"{column.name}: {text} is a column as it stands; put from: {text}")
