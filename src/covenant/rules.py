"""A rule that the project names once, as a macro of its dbt project, and that contracts call.

    rules:
      normalise:
        arguments: [VARCHAR]
        returns: VARCHAR
        macro: normalise
        variables: [name_steps]        # the dbt variables that the macro asks for, where it does
        description: A name in the form names are matched in

    expression: normalise(producer)

The model that covenant writes calls the macro, and dbt puts its text there: nothing has to stand in
the database before the model, the text stays in one place, and a build knows which models use it
(build/decided.py). So what is judged here is that text, by the guard that judges an expression,
with a column for each argument.

A variable's value is known only to a build. Each stands here for a text with a quote in it, and it
has to come out as one text of the SQL: then no value can be anything else.
"""

import hashlib
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import jinja2
import jinja2.sandbox

from covenant import guard, stacked
from covenant.column_types import canonical
from covenant.contracts import ContractError, Table, Tables
from covenant.project import NamedRule, Project, read_yaml
from covenant.settings import Settings, in_jinja
from covenant.sqlread import Reader, Word, macro_files, parsed, query_of
from covenant.sqltext import APART, uncommented
from covenant.sqltree import Node, arguments, function, walk

_VARIABLE = "covenant_variable"
_ARGUMENT = "argument_"  # what stands for an argument where the macro's text is judged
_MARKS = re.compile(f"(?:{APART.pattern})|([()\\[\\]{{}},])", re.DOTALL)
_BEFORE = len("select ")
_REF = re.compile(r"\{\{ ref\('(\w+)'\) \}\}")


@dataclass(frozen=True)
class Call:
    """A rule that some SQL calls, and where."""

    name: str
    first: int
    last: int
    arguments: tuple[str, ...]
    apart: bool  # nothing beside it can take a part of its text


class _Refused(Exception):
    """What a macro asks for that no rule may."""


class _Unsure(Word):
    """The value of a variable, in part or as a whole: a text with a quote in it."""

    __slots__ = ()

    def _more(self, part: object) -> "Word":
        return _Unsure(f"{self} {part}", self.state)

    def __iter__(self) -> Iterator[Any]:
        return iter([_UnsureItem(f"{self} item", self.state)] if self.state.on else [])


class _UnsureItem(_Unsure):
    """What a loop gives: one thing, or two in a pair."""

    __slots__ = ()

    def __iter__(self) -> Iterator[Any]:
        return iter([self._more("first"), self._more("second")])


class _Writer(Reader):
    """Writes out what a macro gives, and those it calls, as dbt does."""

    asked: tuple[str, ...] = ()  # the variables that the rule declares

    def _undefined(self) -> type[jinja2.Undefined]:
        return jinja2.StrictUndefined

    def _marked(self, path: Path) -> str:
        """As it was written: nobody asks here from which line a text came."""
        return path.read_text(encoding="utf-8")

    def _opaque(self, name: str) -> Callable[..., Any]:
        return lambda *args, **named: self._body(name, args, named)

    def _body(self, name: str, args: tuple[object, ...], named: dict[str, object]) -> Any:
        try:
            return str(self.bodies[name](*args, **named))
        except _Returned as found:
            return found.value

    def _context(self) -> dict[str, Any]:
        def returns(value: Any) -> None:
            raise _Returned(value)

        def refused(why: str) -> Callable[..., Any]:
            def call(*args: object, **_: object) -> Any:
                raise _Refused(why.format(args[-1] if args else ""))

            return call

        def var(name: str, *_: object) -> Word:
            if name not in self.asked:
                raise _Refused(
                    f"it asks for the dbt variable {name}. Declare it, as variables: [{name}], or "
                    "take a value as an argument, which a contract gives as a $setting"
                )
            return _Unsure(f"{_VARIABLE} {name}'", self.state)

        table = refused("it reads the table {}, and a rule reads its arguments")
        return {
            "return": returns,
            "ref": table,
            "source": table,
            "var": var,
            "env_var": refused("it asks for the environment variable {}"),
            "exceptions": SimpleNamespace(raise_compiler_error=refused("it stops: {}")),
        }


class _Returned(Exception):
    def __init__(self, value: Any) -> None:
        super().__init__()
        self.value = value


def _some(kind: str) -> str:
    """A number where one is asked for, since a quantile takes no empty one."""
    return "0.5" if kind.startswith(("DECIMAL", "DOUBLE", "FLOAT")) else "null"


class Rules:
    """The rules of one project."""

    def __init__(self, project: Project) -> None:
        self.project = project
        self.named: Mapping[str, NamedRule] = project.config.rules
        self._texts: dict[tuple[object, ...], str] = {}
        self._writer: _Writer | None = None
        self._read = ""  # the hash of the files that the writer has read

    # ------------------------------------------------------------------- the calls

    def calls(self, sql: str) -> list[Call]:
        """The rules that an expression calls, but for those in what it gives another."""
        if not self.named or not any(name in sql.lower() for name in self.named):
            return []
        text = f"select {sql}".encode()
        nodes = [part for part in walk(parsed(text.decode())) if function(part) in self.named]
        found: list[Call] = []
        for node in sorted(nodes, key=lambda n: int(n.get("query_location", 0))):
            first = int(node.get("query_location", 0))
            if not found or first - _BEFORE >= found[-1].last:
                last = first + int(node.get("query_location_length", 0))
                found.append(self._call(text, node, first, last))
        return found

    def _call(self, text: bytes, node: Node, first: int, last: int) -> Call:
        name, said = function(node), text[first:last].decode()
        opened = re.match(rf'(?:{name}|"{name}")\s*\(', said, re.IGNORECASE)
        more = node.get("distinct") or node.get("filter") or (node.get("order_bys") or {}).get(
            "orders"
        )  # fmt: skip
        if node.get("class") != "FUNCTION" or not opened or more:
            raise ContractError(f"{said}: a rule is called as {name}(<value>), and nothing more")
        given = _apart(said[opened.end() : -1])
        wanted = self.named[name].arguments
        if len(given) != len(wanted) or len(arguments(node)) != len(wanted):
            raise ContractError(
                f"{said}: {name} takes {', '.join(wanted)}, and is given {len(arguments(node))} "
                "values"
            )
        before, after = text[_BEFORE:first].strip(), text[last:].strip()
        inside = before[-1:] in (b"(", b",") and after[:1] in (b")", b",")
        return Call(name, first - _BEFORE, last - _BEFORE, given, inside or not before + after)

    def _pieces(self, sql: str) -> Iterator[str | Call]:
        raw, at, shut = sql.encode(), 0, ""
        for call in self.calls(sql):
            yield shut + raw[at : call.first].decode() + ("" if call.apart else "(")
            yield call
            at, shut = call.last, "" if call.apart else ")"
        yield shut + raw[at:].decode()

    def _alone(self, sql: str) -> str:
        """An argument, in brackets unless nothing beside it can take a part of it."""
        (tree,) = parsed(f"select {sql}")["select_list"]
        if tree.get("class") in ("COLUMN_REF", "CONSTANT", "PARAMETER"):
            return f"({sql})" if sql.startswith("-") else sql
        called = tree.get("class") == "FUNCTION" and not tree.get("is_operator")
        called = called or tree.get("type") in ("OPERATOR_COALESCE", "OPERATOR_CAST")
        return sql if called and function(tree) not in self.named and _is_call(sql) else f"({sql})"

    def every_call(self, sql: str) -> Iterator[Call]:
        for call in self.calls(sql):
            yield call
            for given in call.arguments:
                yield from self.every_call(given)

    def called_in(self, sql: str) -> str:
        """A rule that a whole query or an expression calls, if there is one."""
        trees = [parsed(sql), parsed(f"select {sql}")] if self.named else []
        found = {function(part) for tree in trees for part in walk(tree)}
        return min(found & self.named.keys(), default="")

    # ------------------------------------------------------------- what is written

    def asked_of_dbt(self, sql: str) -> str:
        """A contract's SQL with each rule as the call of its macro."""
        settings = self.project.config.settings
        return "".join(
            piece if isinstance(piece, str) else f"{{{{ {self._in_jinja(piece, settings)} }}}}"
            for piece in self._pieces(sql)
        )

    def _in_jinja(self, call: Call, settings: Settings) -> str:
        given = []
        for argument in call.arguments:
            parts: list[str] = []
            for piece in self._pieces(self._alone(argument)):
                if isinstance(piece, Call):
                    parts.append(self._in_jinja(piece, settings))
                else:
                    parts += in_jinja(piece, settings)
            given.append(" ~ ".join(parts))
        return f"{self.named[call.name].macro}({', '.join(given)})"

    def expanded(self, sql: str) -> str:
        """The same with the text of each macro in its place, as DuckDB will get it."""
        return "".join(
            piece
            if isinstance(piece, str)
            else self.text(piece.name, [self.expanded(self._alone(a)) for a in piece.arguments])
            for piece in self._pieces(sql)
        )

    def rendered(self, sql: str) -> str:
        """A model as DuckDB gets it, with some value for each setting."""
        if "{{" not in (sql := _REF.sub(r"\1", sql)):
            return sql
        env = self.writer.env if self.named else jinja2.sandbox.SandboxedEnvironment()
        self.writer.asked = tuple(v for rule in self.named.values() for v in rule.variables)
        try:

            def setting(_: object, name: str, kind: str) -> str:
                return f"cast({_some(kind)} as {kind})"

            return env.from_string(sql).render(
                var=lambda _: jinja2.ChainableUndefined(),  # `var("a")["b"]` asks inside one
                covenant_build_id=lambda: "cast(null as varchar)",
                covenant_setting=setting,
                covenant_setting_list=setting,
                covenant_setting_or_null=setting,
            )
        finally:
            self.writer.asked = ()

    def as_macros(self, sql: str) -> str:
        """The same with the names that the sql gate has for a call of a macro."""
        raw, at, made = sql.encode(), 0, ""
        for call in self.calls(sql):
            given = ", ".join(map(self.as_macros, call.arguments))
            made += f"{raw[at : call.first].decode()}macro__{self.named[call.name].macro}({given})"
            at = call.last
        return made + raw[at:].decode()

    # ------------------------------------------------------------- the macro's text

    @property
    def writer(self) -> _Writer:
        if self._writer is None:
            self._read = self.macros()
            self._writer = _Writer(self.project.dbt_dir, self.project.relative)
        return self._writer

    def macros(self) -> str:
        """The hash of every file that decides what a macro writes: as they were read, once they
        have been, and else as they are."""
        if self._writer is not None:
            return self._read
        said = self.project.dbt_dir / "dbt_project.yml"
        if not said.is_file():
            return ""
        found = hashlib.sha256()
        for path in [said, *macro_files(self.project.dbt_dir, read_yaml(said) or {})]:
            found.update(f"{path}\0{hashlib.sha256(path.read_bytes()).hexdigest()}\0".encode())
        return found.hexdigest()

    def text(self, name: str, given: Iterable[str], on: bool = True) -> str:
        """What the macro writes for these arguments. `on` is whether a variable holds anything."""
        values = tuple(given)
        if (found := self._texts.get((name, on, values))) is None:
            found = self._texts[name, on, values] = self._written(name, values, on)
        return found

    def _written(self, name: str, given: tuple[str, ...], on: bool) -> str:
        rule, writer = self.named[name], self.writer
        if rule.macro not in writer.bodies:
            unread = "".join(
                f" {file} could not be read: {why}." for file, why in writer.unread.items()
            )
            raise self.fault(
                name, f"no macro {rule.macro} stands under the dbt project's macros.{unread}"
            )
        writer.asked, writer.state.on = tuple(rule.variables), on
        try:
            return str(writer._body(rule.macro, given, {})).strip()
        except _Refused as exc:
            raise self.fault(name, str(exc)) from exc
        except Exception as exc:  # a template may raise what it likes
            why = f"it can't be written out without dbt or a value of its variables ({exc})"
            raise self.fault(name, why) from exc
        finally:
            writer.asked, writer.state.on = (), True

    def fault(self, name: str, why: str) -> ContractError:
        macro = self.named[name].macro
        path = self.writer.written_in.get(macro)
        at = f" (macro {macro} in {self.project.relative(path)})" if path else ""
        return ContractError(f"covenant.yaml, rules: {name}{at}: {why}")

    def parameters(self, name: str) -> frozenset[str]:
        """What the lambdas in the macro's text call the values they run on."""
        rule = self.named[name]
        tree = parsed(f"select {self.text(name, stand_ins(rule))}")
        return frozenset(
            str(part["column_names"][-1]).lower()
            for each in walk(tree)
            if each.get("class") == "LAMBDA"
            for part in walk(each.get("lhs"))
            if part.get("class") == "COLUMN_REF"
        )


def stand_ins(rule: NamedRule) -> list[str]:
    """What the arguments are called where the text of the macro is read by itself."""
    return [f"{_ARGUMENT}{at}" for at, _ in enumerate(rule.arguments, 1)]


def _is_call(sql: str) -> bool:
    """Whether all of it is a name and what stands in the brackets behind it."""
    opened = re.match(r'[\w."]+\s*\(', sql)
    depth = 0
    for found in _MARKS.finditer(sql):
        if found[1] and found[1] != ",":
            depth += 1 if found[1] in "([{" else -1
            if opened and depth == 0:
                return found.end() == len(sql)
    return False


def _apart(text: str) -> tuple[str, ...]:
    """What stands between the commas, less its comments."""
    text = uncommented(text)
    cuts, depth = [-1], 0
    for found in _MARKS.finditer(text):
        mark = found[1]
        if mark == "," and depth == 0:
            cuts.append(found.start())
        elif mark and mark != ",":
            depth += 1 if mark in "([{" else -1
    parts = [text[a + 1 : b].strip() for a, b in zip(cuts, [*cuts[1:], len(text)], strict=True)]
    return tuple(parts) if parts != [""] else ()


# --------------------------------------------------------------------- the check


def check(rules: Rules) -> None:
    """Refuse a rule that does more than compute from its arguments."""
    for name in rules.named:
        _check_name(rules, name)
        for on in (True, False):
            _check_text(rules, name, on)


def check_called(rules: Rules, tables: Tables) -> None:
    """Refuse a rule that no contract calls."""
    if not rules.named:
        return
    called = {
        call.name
        for table in tables.values()
        for sql in sql_of(table).values()
        for call in rules.every_call(sql)
    }
    if idle := [name for name in rules.named if name not in called]:
        raise rules.fault(idle[0], "no contract calls it; take it out")


def sql_of(table: Table) -> dict[str, str]:
    """The SQL that a contract holds, by what it is for."""
    said = {c.name: str(c.custom("expression")) for c in table.columns if c.custom("expression")}
    said |= {"filter": str(table.custom("filter"))} if table.custom("filter") else {}
    return said | stacked.expressions(table)


@cache
def _taken() -> frozenset[str]:
    """The names that DuckDB reads as its own."""
    asked = (
        "select function_name from duckdb_functions() union select keyword_name from "
        "duckdb_keywords() where keyword_category <> 'unreserved'"
    )
    return frozenset(str(name).lower() for (name,) in query_of(asked))


def _check_name(rules: Rules, name: str) -> None:
    if name in _taken() | {each.lower() for each in rules.project.config.sql_functions}:
        raise rules.fault(name, "DuckDB has a function or a word of that name; give it another")
    rule = rules.named[name]
    body = rules.writer.bodies.get(rule.macro)
    if body is None:
        return  # its text says so
    if len(rule.arguments) > len(body.arguments):
        raise rules.fault(
            name,
            f"the macro takes {', '.join(body.arguments) or 'nothing'}, and arguments lists "
            f"{len(rule.arguments)} types; give one for each",
        )


# A rule is a macro, so it may call covenant's own, which a contract can't.
_ROUND = (
    " In place of round(<value>, 2) write {{ covenant_round('<value>', 2) }} in the macro, which "
    "rounds the number as it is written out and gives a DOUBLE; or round a decimal: "
    "round(cast(cast(<value> as varchar) as decimal(38, 8)), 2)"
)


def _check_text(rules: Rules, name: str, on: bool) -> None:
    rule = rules.named[name]
    given = dict(zip(stand_ins(rule), rule.arguments, strict=True))
    text = rules.text(name, given, on)
    if not on and "error" in parsed(f"select ({text})"):
        return  # as `case end`, where a loop has nothing to go over: no build gets past that
    if why := _refusal(text):
        raise rules.fault(name, why)
    try:
        held = guard.type_of(text, given, rules.project.config.sql_functions)
    except guard.ContractSqlRefused as exc:
        why = str(exc)
        for at, called in enumerate(rules.writer.bodies[rule.macro].arguments, 1):
            why = why.replace(f"{_ARGUMENT}{at}", str(called))
        if why.startswith("it rounds a "):
            why = why.partition(" Round a decimal")[0] + _ROUND
        raise rules.fault(name, f"a rule computes from its arguments alone ({why})") from exc
    if held != canonical(rule.returns):
        raise rules.fault(name, f"it gives a {held}; write returns: {held}, or cast it there")


def _refusal(text: str) -> str | None:
    tree = parsed(f"select ({text})")
    listed = tree.get("select_list") or []
    if "error" in tree and (bare := _unquoted(text)):
        return _bare_variable(bare)
    if "error" in tree or len(listed) != 1 or tree["from_table"].get("type") != "EMPTY":
        return "its text is not one expression. A rule gives one value, and takes values, no names"
    if listed[0].get("class") in ("COLUMN_REF", "CONSTANT"):
        return "it computes nothing"
    held = {str(part.get("class")) for part in walk(tree)}
    for group, what in (("SUBQUERY", "a query"), ("WINDOW", "a window")):
        if group in held:
            return f"it holds {what}, and a rule computes from the values of one row or group"
    return _misplaced(tree)


def _misplaced(tree: Node) -> str | None:
    """A variable that is more than a text, or an argument that is one."""
    # DuckDB leaves out the `text` of an empty one.
    texts = [str(part.get("text", "")) for part in walk(tree) if part.get("kind") == "STRING"]
    names = [str(name) for part in walk(tree) for name in part.get("column_names") or []]
    names += [function(part) for part in walk(tree)]
    for said in [*(text for text in texts if "'" not in text), *names]:
        if _VARIABLE in said:
            return _bare_variable(said.partition(_VARIABLE)[2].strip(" _").split()[0])
    if any(_ARGUMENT in text for text in texts):
        return "it puts an argument inside a text, where it is no value"
    return None


def _unquoted(text: str) -> str:
    """A variable that is no text in quotes, or whose own quote ends one."""
    quoted = [found[0] for found in APART.finditer(text) if "''" not in found[0]]
    if found := re.search(rf"{_VARIABLE} (\w+)", " ".join([*quoted, APART.sub(" ", text)])):
        return found[1]
    # Its quote and the one that closes the text read as one that is doubled, and the text runs on.
    for name in re.findall(rf"{_VARIABLE} (\w+)'", text):
        if "error" not in parsed(f"select ({text.replace(f"{_VARIABLE} {name}'", name)})"):
            return str(name)
    return ""


def _bare_variable(name: str) -> str:
    return (
        f"what the variable {name} holds becomes SQL. Put it in quotes, with each quote in it "
        f"doubled, '{{{{ var('{name}') | replace(\"'\", \"''\") }}}}', or take it as an argument, "
        f"which a contract gives as a $setting: settings: {{{name}: {{type: DOUBLE}}}}, or "
        "VARCHAR[] for a list of texts"
    )


# ----------------------------------------------------------- the same text by hand


def match(pattern: Any, part: Any, names: Iterable[str]) -> dict[str, Any] | None:
    """What stands for each name, if a part of some SQL says what the pattern says."""
    found: dict[str, Any] = {}
    return found if _alike(pattern, part, frozenset(names), found) else None


_ASIDE = ("query_location", "query_location_length", "alias", "qualified_name")


def _alike(one: Any, other: Any, names: frozenset[str], found: dict[str, Any]) -> bool:
    if isinstance(one, list):
        return (
            isinstance(other, list)
            and len(one) == len(other)
            and all(_alike(a, b, names, found) for a, b in zip(one, other, strict=True))
        )
    if not isinstance(one, dict) or not isinstance(other, dict):
        return bool(one == other)
    if one.get("class") == "COLUMN_REF":
        name = str(one["column_names"][-1])
        if name in names:
            held = found.setdefault(name, other)
            return held is other or _alike(held, other, frozenset(), {})
        same = other.get("class") == "COLUMN_REF"
        return same and name.lower() == str(other["column_names"][-1]).lower()
    keys = {*one, *other} - {*_ASIDE}
    return all(_alike(one.get(key), other.get(key), names, found) for key in keys)
