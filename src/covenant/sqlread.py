"""A project's dbt SQL as DuckDB reads it: a syntax tree, with the file and line of each part.

dbt is not run, so what only a build knows stands for itself. `ref('orders')` is a table named
ref__orders and `var('limit')` a column named var__limit. A call of a project's macro is a call of
macro__name with its arguments, so that a macro is one place whoever calls it. One that writes a
whole query is read as `select * from macro__name(...)`, and one that writes a piece of SQL that
stands for nothing by itself is written out.

A template is rendered twice, once with every variable set and once with none, so that both sides
of an `{% if %}` are read. A loop over what only a build knows runs once.
"""

import bisect
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import duckdb
import jinja2
import jinja2.sandbox
import yaml
from dbt_common.clients.jinja import (
    DocumentationExtension,
    MaterializationExtension,
    TestExtension,
)

from covenant.sqltext import uncommented

REF, SOURCE, VAR, MACRO = "ref__", "source__", "var__", "macro__"
_MARK = re.compile(rb"/\*@(\d+):(\d+)\*/")
_MARK_TEXT = re.compile(r"/\*@\d+:\d+\*/")
_NO_WORD = re.compile(r"\W+")
_MACRO_ALONE = re.compile(rf"(?:select \* from )?{MACRO}\w+\(.*\)", re.DOTALL)
_PARSE = (
    "select json_serialize_sql(?::varchar, skip_default := true, skip_empty := true, "
    "skip_null := true)"
)


@dataclass(frozen=True, order=True)
class Place:
    file: str
    line: int

    def __str__(self) -> str:
        return f"{self.file}:{self.line}"


@dataclass(frozen=True)
class Rendered:
    """One reading of a file: its SQL, marked with where each line stood, and the tree of it."""

    name: str
    sql: bytes
    tree: dict[str, Any]
    files: tuple[str, ...]
    marks: tuple[tuple[int, int, int], ...]  # after which byte which line of which file begins

    def place(self, at: int) -> Place:
        n = bisect.bisect_right(self.marks, (at, len(self.files), 0)) - 1
        _, file, line = self.marks[max(n, 0)]
        return Place(self.files[file], line)

    def text(self, start: int, end: int) -> str:
        return " ".join(unmarked(self.sql[start:end].decode()).split())


def unmarked(sql: str) -> str:
    return _MARK_TEXT.sub("", sql)


def written(sql: str) -> str:
    """SQL with the names this gives put back as they were, near enough to be found."""
    sql = re.sub(rf"\b{VAR}(\w+)", r"{{ var('\1') }}", sql)
    return re.sub(rf"\b(?:{REF}|{SOURCE}|{MACRO})(?=\w)", "", sql)


@cache
def _connection() -> duckdb.DuckDBPyConnection:
    return duckdb.connect(config={"enable_external_access": "false"})


def query_of(sql: str) -> list[tuple[Any, ...]]:
    """What DuckDB answers, of itself: there is no data here."""
    return _connection().execute(sql).fetchall()


@cache
def parsed(sql: str) -> dict[str, Any]:
    """The tree of one query, or {"error": ...}."""
    row = _connection().execute(_PARSE, [sql]).fetchone()
    found: dict[str, Any] = json.loads(row[0]) if row else {"error": True}
    if found.get("error"):
        return {"error": str(found.get("error_message") or "no query")}
    if len(found["statements"]) != 1:
        return {"error": "more than one statement"}
    tree: dict[str, Any] = _without_marks(found["statements"][0]["node"])
    return tree


def _without_marks(tree: Any) -> Any:
    """A text over several lines has a mark in it. The `type` of a node is a word; where DuckDB puts
    a type's own tree under that name, as for a sample's size, it gets another."""
    if isinstance(tree, list):
        return [_without_marks(part) for part in tree]
    if isinstance(tree, dict):
        return {
            "of_type" if key == "type" and isinstance(part, dict) else key: _without_marks(part)
            for key, part in tree.items()
        }
    return unmarked(tree) if isinstance(tree, str) else tree


def _alone(sql: str) -> re.Match[str] | None:
    return _MACRO_ALONE.fullmatch(unmarked(uncommented(sql)).strip())


class _Returned(Exception):
    def __init__(self, value: Any) -> None:
        super().__init__()
        self.value = value


class _State:
    on = True
    alone = False  # a model that is one call of a macro, written as SQL that can be laid out


class Word(str):
    """What only a build knows, under a name of its own. It has whatever is asked of it."""

    __slots__ = ("state",)
    unsafe_callable = alters_data = False  # what jinja's sandbox asks before a call
    state: _State

    def __new__(cls, name: str, state: _State) -> "Word":
        word = super().__new__(cls, name)
        word.state = state
        return word

    def __copy__(self) -> "Word":
        return self

    def __deepcopy__(self, memo: object) -> "Word":
        """The same one: sqlfluff copies what a template is given, and both readings share `on`."""
        return self

    def _more(self, part: object) -> "Word":
        return Word(_NO_WORD.sub("_", f"{self}_{part}").strip("_"), self.state)

    def __bool__(self) -> bool:
        return self.state.on

    def __iter__(self) -> Iterator[Any]:
        return iter([_Item(self._more("item"), self.state)] if self.state.on else [])

    def __len__(self) -> int:
        return int(self.state.on)

    def __contains__(self, part: object) -> bool:
        return self.state.on

    def __getitem__(self, key: object) -> "Word":
        return self._more(key)

    def __getattr__(self, name: str) -> "Word":
        if name.startswith("__"):
            raise AttributeError(name)
        return self._more(name)

    def __call__(self, *args: object, **named: object) -> "Word":
        return Word(_call(str(self), args, named), self.state)

    def get(self, key: object, default: object = None) -> "Word":
        return self._more(key)

    def items(self) -> list[tuple["Word", "Word"]]:
        return [(self._more("key"), self._more("value"))] if self.state.on else []

    def keys(self) -> list["Word"]:
        return [key for key, _ in self.items()]

    def values(self) -> list["Word"]:
        return [value for _, value in self.items()]

    def _with(self, sign: str, other: object) -> "Word":
        return Word(f"{self} {sign} {other}", self.state)

    def __add__(self, other: object) -> "Word":
        return self._with("+", other)

    def __sub__(self, other: object) -> "Word":
        return self._with("-", other)

    def __mul__(self, other: object) -> "Word":
        return self._with("*", other)

    def __truediv__(self, other: object) -> "Word":
        return self._with("/", other)

    def _compared(self, other: object) -> bool:
        return self.state.on

    def __eq__(self, other: object) -> bool:
        """Both sides of an `{% if x == ... %}` are read, but a name is only itself."""
        return str(self) == str(other) if isinstance(other, Word) else self.state.on

    def __ne__(self, other: object) -> bool:
        return not self == other

    def __radd__(self, other: object) -> Any:
        """Something more in a list, else in a text."""
        return [*other, self] if isinstance(other, list) else Word(f"{other}{self}", self.state)

    __lt__ = __le__ = __gt__ = __ge__ = _compared
    __hash__ = str.__hash__


class _Item(Word):
    """What a loop gives of a list only a build knows: one thing, or two in a pair."""

    __slots__ = ()

    def __iter__(self) -> Iterator[Any]:
        return iter([self._more("first"), self._more("second")])


def _expression(value: object) -> str:
    """An argument as SQL: itself where it is some, else a text."""
    if value is None or isinstance(value, bool):
        return {None: "null", True: "true", False: "false"}[value]
    if isinstance(value, int | float):
        return repr(value)
    text = str(value) if isinstance(value, str) else json.dumps(value, default=str)
    if "error" not in parsed(f"select f({text})"):
        return text
    return "'" + unmarked(text).replace("'", "''") + "'"


def _call(name: str, args: tuple[object, ...], named: dict[str, object]) -> str:
    given = [*args, *(named[key] for key in sorted(named))]
    return f"{name}({', '.join(map(_expression, given))})"


def _written(text: str) -> str:
    """What a macro writes: a whole `query`, an `expression` or a list of some, or `pieces`."""
    tree = parsed(f"select {text}")
    whole = "error" not in parsed(text)
    if "error" in tree or not unmarked(text).strip():
        return "query" if whole else "pieces"
    items = tree.get("select_list") or []
    alone = tree.get("from_table", {}).get("type") == "EMPTY" and len(items) == 1
    # A query in brackets.
    if alone and items[0].get("class") == "SUBQUERY" and items[0].get("subquery_type") == "SCALAR":
        return "table"
    if whole:
        return "query"
    return "expression" if tree.get("from_table", {}).get("type") == "EMPTY" else "pieces"


def _given(dbt_dir: Path) -> dict[str, Any]:
    """The project's variables that hold more than one value."""
    said = yaml.safe_load((dbt_dir / "dbt_project.yml").read_text(encoding="utf-8")) or {}
    return {k: v for k, v in (said.get("vars") or {}).items() if v and isinstance(v, dict | list)}


class Reader:
    """Renders the templates of one project. `name` says what a file is called."""

    def __init__(self, dbt_dir: Path, name: Callable[[Path], str]) -> None:
        self.name = name
        self.state = _State()
        self.given = _given(dbt_dir)
        self.files: list[str] = []
        self.kinds: dict[str, str] = {}
        self.bodies: dict[str, Any] = {}
        self.written_in: dict[str, Path] = {}  # each macro's file
        self.unread: dict[str, str] = {}
        self.unknown: list[str] = []  # macros that write what only a build knows
        self.half: list[str] = []  # files of which only one reading is SQL
        extensions = [TestExtension, MaterializationExtension, DocumentationExtension]
        self.env = jinja2.sandbox.SandboxedEnvironment(  # as in dbt, a template reaches no Python
            extensions=["jinja2.ext.do", "jinja2.ext.loopcontrols", *extensions],
            undefined=self._undefined(),
            keep_trailing_newline=True,
        )
        self.env.globals.update(self._context())
        for path in sorted((dbt_dir / "macros").rglob("*.sql")):
            self._load(path)

    def _undefined(self) -> type[jinja2.Undefined]:
        state = self.state

        class Unknown(jinja2.ChainableUndefined):
            unsafe_callable = alters_data = False

            def __str__(self) -> str:
                return str(self._undefined_name or "unknown")

            def __call__(self, *args: object, **named: object) -> Word:  # type: ignore[override]
                return Word(_call(MACRO + str(self), args, named), state)

            def __getattr__(self, name: str) -> Any:
                if name.startswith("__"):
                    raise AttributeError(name)
                return Word(f"{self}_{name}", state)

        return Unknown

    def _word(self, prefix: str) -> Callable[..., Word]:
        def named(*args: object, **_: object) -> Word:
            return Word(prefix + _NO_WORD.sub("_", "__".join(map(str, args))), self.state)

        return named

    def _context(self) -> dict[str, Any]:
        def returns(value: Any) -> None:
            raise _Returned(value)

        def nothing(*_: object, **__: object) -> str:
            return ""

        # The last argument of a ref is the model; the first of a var or a variable its name.
        def ref(*args: str, **_: object) -> Word:
            return self._word(REF)(args[-1])

        # A list or a mapping is what the project says, so that a loop over it is read whole.
        def var(name: str, *_: object) -> Any:
            return self.given.get(name) or self._word(VAR)(name)

        return {
            "ref": ref,
            "source": self._word(SOURCE),
            "var": var,
            "env_var": self._word(VAR),
            "this": Word("this__", self.state),
            "target": Word("target__", self.state),
            "is_incremental": lambda: self.state.on,
            "execute": False,
            "return": returns,
            "config": nothing,
            "log": nothing,
            "print": nothing,
            "exceptions": SimpleNamespace(raise_compiler_error=nothing, warn=nothing),
        }

    def _load(self, path: Path) -> None:
        name = self.name(path)
        try:
            module = self.env.from_string(self._marked(path)).module
        except Exception as exc:  # a template may raise what it likes
            self.unread[name] = _why(exc)
            return
        for made, body in vars(module).items():
            if isinstance(body, jinja2.runtime.Macro):
                self.written_in[made] = path
                self.bodies[made] = body
                self.env.globals[made] = self._opaque(made)

    def _marked(self, path: Path) -> str:
        """The template with a comment where each line of its SQL begins."""
        source = path.read_text(encoding="utf-8")
        self.files.append(self.name(path))
        n, out, before, tag = len(self.files) - 1, [], "", ""
        for line, kind, value in self.env.lex(source):
            if kind == "data":
                parts = value.split("\n")
                marked = [f"/*@{n}:{line + i}*/{part}" for i, part in enumerate(parts)]
                # A word may go on where a tag ends.
                if before and not re.match(r"\w", value):
                    parts[0] = marked[0]
                value = "\n".join([parts[0], *marked[1:]])
            elif kind == "name" and before == "block_begin":
                tag = value
            elif kind == "block_end" and tag == "macro":
                value = f"{value}/*@{n}:{line}*/"
            out.append(value)
            before = before if kind == "whitespace" else kind
        return f"/*@{n}:1*/" + "".join(out)

    def _body(self, name: str, args: tuple[object, ...], named: dict[str, object]) -> Any:
        """What a macro gives: its text, or what it returns."""
        try:
            return str(self.bodies[name](*args, **named)).strip()
        except _Returned as found:
            return found.value
        except RecursionError:
            return None
        except Exception:  # it asks dbt or the database, or a variable for what it is
            return None

    def _opaque(self, name: str) -> Callable[..., Any]:
        def call(*args: object, **named: object) -> Any:
            given = self._body(name, args, named)
            if isinstance(given, bool):  # what it asks dbt may be so in a build, or not
                given = None
            if given is not None and not isinstance(given, str):
                return given
            if name not in self.kinds:
                self.kinds[name] = "expression" if given is None else _written(given)
            kind = self.kinds[name]
            if kind == "pieces":
                return given
            text = Word(_call(MACRO + name, args, named), self.state)
            if self.state.alone:
                return f"select {text}"
            return f"select * from {text}" if kind == "query" else text

        return call

    def takes(self, template: str) -> None:
        """Say which template `rendered` is given from now on: whether all of it is one call of a
        macro is told by it as it was written. sqlfluff renders it again with marks of its own in
        it, and says nothing at all of a file where the two differ."""
        self.state.alone = False
        self.state.alone = bool(_alone(self.rendered(template)))

    def rendered(self, text: str) -> str:
        """A template as sqlfluff reads it: SQL, also where all of it is one call of a macro."""
        return str(self.env.from_string(text).render())

    def _tree(self, name: str, sql: str) -> Rendered | str:
        tree = parsed(sql)
        if "error" in tree and _alone(sql):
            sql = f"select * from {sql}"
            tree = parsed(sql)
        if "error" in tree:
            return str(tree["error"])
        raw = sql.encode()
        marks = tuple((m.end(), int(m[1]), int(m[2])) for m in _MARK.finditer(raw))
        return Rendered(name, raw, tree, tuple(self.files), marks)

    def model(self, path: Path) -> list[Rendered]:
        """Both readings of a model, or one where they are the same."""
        name = self.name(path)
        found: dict[str, Rendered] = {}
        for on in (True, False):
            self.state.on = on
            try:
                sql = self.env.from_string(self._marked(path)).render().strip().rstrip(";")
                got = self._tree(path.stem, sql)
            except Exception as exc:  # a template may raise what it likes
                got = _why(exc)
            if isinstance(got, Rendered):
                found[unmarked(got.sql.decode())] = got
            else:
                self.unread[name] = got
        self.state.on = True
        if found and self.unread.pop(name, ""):
            self.half.append(name)
        return list(found.values())

    def macro(self, name: str, given: int | None = None) -> list[Rendered]:
        """A macro's own SQL, each argument named as the macro names it, or as many as are `given`.
        What writes a piece of SQL is read where it is called, and what gives a list or asks the
        database is none."""
        body = self.bodies[name]
        args = (Word(each, self.state) for each in body.arguments[: given or _asked(body)])
        text = self._body(name, tuple(args), {})
        if text is None:
            self.unknown.append(name)
        if not isinstance(text, str) or not text:
            return []
        kind = self.kinds.setdefault(name, _written(text))
        if kind == "pieces":
            return []
        got = self._tree(f"macro {name}", text if kind == "query" else f"select {text}")
        if isinstance(got, Rendered):
            return [got]
        self.unknown.append(name)
        return []


def _asked(body: Any) -> int:
    """How many arguments a macro has no default for."""
    return len(body.arguments) - len(getattr(body, "defaults", ()) or ())


def _why(exc: Exception) -> str:
    return " ".join(f"{type(exc).__name__}: {exc}".split())[:200]
