"""What `covenant lint sql` finds in a project's SQL, beside sqlfluff's rules.

    repeated_query  the same query in two places: a model of its own, built once
    repeated_rule   the same business rule in two models, their macros or contracts
    stacked         queries that select one from another, deeper than sql.depth
    by_hand         a model written by hand that is no algorithm, and an expression too long to say
                    what a column is
    form            something written in another form than the one covenant keeps (sqlforms.py)

The models covenant writes are judged like the others, but for a rule that its generator writes
into each of them. dbt's tests are left out: a test may say a rule again on purpose.
"""

import ast
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

import yaml

from covenant import byhand, rules
from covenant.contracts import ContractError, Table, Tables, load_tables
from covenant.generate import is_generated
from covenant.incremental import PENDING
from covenant.layers import Medallion
from covenant.project import EARLIER, Project, SqlException, SqlKind
from covenant.sqlforms import CHECKS
from covenant.sqlorigin import Origins
from covenant.sqlread import MACRO, Place, Reader, Rendered, parsed, written
from covenant.sqlrepeat import Group, repeated, rule_shape
from covenant.sqlties import Keys, keys_of
from covenant.sqltree import Model, Node, depth, function, of_type, span, walk

# What one `expression` of a contract may hold, in calls, comparisons and choices.
PARTS = 12
_PARTS = frozenset(
    "FUNCTION CAST OPERATOR CASE COMPARISON CONJUNCTION BETWEEN WINDOW LAMBDA".split()
)
_FILES = ("read_", "glob", "parquet_")
# What takes a text, or a list or a document inside a value, apart.
_APART = re.compile(
    r"regexp_\w+|(str(ing)?_)?split(_\w+)?|str_split_regex|substr(ing)?(_\w+)?|instr|strpos|position"
    r"|(try_)?strptime|(from_)?json(_\w+)?|->>|unnest|(un|from_)hex|parse_\w+|variant_extract\w*"
)
_SAY_IT = (
    "say in a contract what one row is, which tables it comes from, which rows stay and what each "
    "column is. A step no contract can say is a model of its own, named under sql: exceptions with "
    "one of recursive, parsing, files, package"
)

# What the SQL, or the code, has to have for each reason.
_BEARS = {
    "recursive": "it has no recursive query",
    "parsing": "it calls nothing that takes a text, a list or JSON apart",
    "files": "it calls no read_... function",
    "package": "it is no model in Python that imports one of build.packages in covenant.yaml",
}


@dataclass(frozen=True)
class Finding:
    kind: SqlKind
    model: str
    text: str
    what: str | None = None

    def __str__(self) -> str:
        return f"{self.kind}: {self.text}"


@dataclass
class Sources:
    """A project's SQL as it was read."""

    by_hand: list[Model] = field(default_factory=list)
    generated: list[Model] = field(default_factory=list)
    macros: list[Model] = field(default_factory=list)
    contracts: dict[str, Model] = field(default_factory=dict)  # by table and column
    python: list[Path] = field(default_factory=list)
    tests: list[Model] = field(default_factory=list)  # dbt's own, each a query in a file


def _lines(text: str) -> dict[str, list[int]]:
    """The lines each text of a contract begins on."""
    found: dict[str, list[int]] = defaultdict(list)
    left = [yaml.compose(text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))]
    while left:
        node = left.pop()
        if isinstance(node, yaml.ScalarNode):
            found[node.value.strip()].append(node.start_mark.line + 1)
        elif isinstance(node, yaml.SequenceNode):
            left += reversed(node.value)
        elif isinstance(node, yaml.MappingNode):
            left += [value for _, value in reversed(node.value)]
    return found


class Judge:
    def __init__(self, project: Project) -> None:
        self.project = project
        self.rules = project.config.sql
        self.reader = Reader(project.dbt_dir, project.relative)
        self.sources = Sources()
        self.tables: Tables = {}
        self._used: set[int] = set()
        self.faults = False  # in the contracts; `covenant check` names each
        self.unsaid: list[str] = []  # what a contract says in SQL that is none
        self._read()

    # ------------------------------------------------------------------- what is read

    def _read(self) -> None:
        try:
            self.tables = load_tables(self.project)
        except ContractError:
            self.faults = True
        named = {reference.model for reference in self.project.config.references.values()}
        for path in sorted(self.project.models_dir.rglob("*")):
            if path.suffix == ".py" and not is_generated(path):
                self.sources.python.append(path)
            elif path.suffix == ".sql" and path.stem not in named:
                into = self.sources.generated if is_generated(path) else self.sources.by_hand
                into += map(Model, self.reader.model(path))
        for name, path in sorted(self.reader.written_in.items()):
            into = self.sources.generated if is_generated(path) else self.sources.macros
            into += map(Model, self.reader.macro(name))
        for path in sorted((self.project.dbt_dir / "tests").rglob("*.sql")):
            self.sources.tests += map(Model, self.reader.model(path))
        for table in self.tables.values():
            self.sources.contracts |= self._said(table)
        self.unread = self.reader.unread
        self.unknown = self.reader.unknown
        self.half = self.reader.half
        # What covenant writes is held to this in its own tests.
        self.unseen = {
            name: lines
            for name, lines in self.reader.unseen().items()
            if not is_generated(self.project.root / name)
        }

    def _said(self, table: Table) -> dict[str, Model]:
        """The SQL a contract holds, by what it is for."""
        said = rules.sql_of(table)
        if not said:
            return {}
        lines = _lines((self.project.root / table.relative_path).read_text(encoding="utf-8"))
        made = {}
        for name, sql in said.items():
            at = lines.get(str(sql).strip()) or [1]
            line = at.pop(0) if len(at) > 1 else at[0]
            if model := self._fragment(table, str(sql), line):
                made[f"{table.model_name}.{name}"] = model
            else:
                self.unsaid.append(f"{table.relative_path}:{line} ({name})")
        return made

    def _fragment(self, table: Table, sql: str, line: int) -> Model | None:
        """A contract's `expression` or `filter`, as a query of it alone."""
        try:
            text = f"select {self.project.rules.as_macros(sql)}"
        except ContractError:
            return None  # `covenant check` says why
        tree = parsed(text)
        if "error" in tree:
            return None  # guard.py says why
        where = (table.relative_path,)
        return Model(Rendered(table.model_name, text.encode(), tree, where, ((0, 0, line),)))

    @cached_property
    def keys(self) -> Keys:
        """Of each model a contract describes, the columns no two rows share."""
        found: dict[str, list[frozenset[str]]] = {}
        for table in self.tables.values():
            keys = keys_of(table)
            found[table.model_name.lower()] = keys
            found[f"{table.model_name}{PENDING}".lower()] = keys  # the rows it is to work out
        return found

    @cached_property
    def _histories(self) -> set[str]:
        """The models that covenant writes for a contract's `history`. Each reads its source's text
        itself. It stacks queries, for each step needs a window over the one before; the steps are
        tested in covenant, and as tables every build would write them to be read once."""
        return {t.model_name for t in self.tables.values() if t.custom("history")}

    # -------------------------------------------------------------------- exceptions

    def _excused(self, kind: SqlKind, model: str, what: str | None = None) -> bool:
        for n, each in enumerate(self.rules.exceptions):
            if (each.kind, each.model) == (kind, model) and self._names(each, what):
                self._used.add(n)
                return True
        return False

    @staticmethod
    def _names(exception: SqlException, what: str | None) -> bool:
        if exception.kind == "repeated_rule" and exception.what:
            return rule_shape(exception.what) == what
        return exception.what == what

    def excused(self, found: Iterable[Finding]) -> list[Finding]:
        """The findings no exception names."""
        return [f for f in found if not self._excused(f.kind, f.model, f.what)]

    def idle(self) -> list[str]:
        """The exceptions that name nothing any more. Ask when everything else was asked."""
        return [
            f"sql: exceptions names {each.model} ({' '.join(filter(None, [each.kind, each.what]))})"
            ", which breaks no such rule: take it out"
            for n, each in enumerate(self.rules.exceptions)
            if n not in self._used
        ]

    # ----------------------------------------------------------------------- findings

    def findings(self) -> list[Finding]:
        found = [
            *self._repeated(),
            *self.excused(self._named_again()),
            *self.excused(self._stacked()),
            *self._by_hand(),
            *self._long_expressions(),
            *self.excused(self._forms()),
        ]
        return list(dict.fromkeys(found))

    def _repeated(self) -> Iterator[Finding]:
        sources = self.sources
        written = {name for name, kind in self.reader.kinds.items() if kind in ("query", "table")}
        wrote = [*sources.by_hand, *sources.macros, *sources.contracts.values()]
        # Twice in covenant's own macros and nowhere else is nothing that a project can mend.
        ours = {model.name for model in sources.generated if model.name.startswith("macro ")}
        for group in repeated(wrote, sources.generated, written, Origins(self._readings())):
            stands = self._stands(group)
            if set(stands.values()) - ours:
                yield Finding(group.kind, next(iter(stands.values())), _told(group, stands))

    def _readings(self) -> dict[str, list[Model]]:
        found: dict[str, list[Model]] = defaultdict(list)
        for model in [*self.sources.by_hand, *self.sources.generated]:
            found[model.name.lower()].append(model)
        return found

    def _named_again(self) -> Iterator[Finding]:
        """What a rule of covenant.yaml says, written out where it could be called."""
        sources = self.sources
        wrote = [*sources.by_hand, *sources.macros, *sources.contracts.values()]
        for name, rule in self.project.rules.named.items():
            if rule.macro not in self.reader.bodies:
                continue
            given = self.reader.bodies[rule.macro].arguments
            if not (read := self.reader.reading(rule.macro, True, len(rule.arguments))):
                continue
            for model, part in _saying(read, given, wrote):
                text = model.read.text(*span(part))
                said = (
                    f"{_where(model, part)}: `{written(text)}` is the rule {name} of "
                    f"covenant.yaml. Call it: {name}(...) in a contract, "
                    f"{{{{ {rule.macro}(...) }}}} in a model by hand"
                )
                yield Finding("repeated_rule", model.name, said, rule_shape(text))

    def _stands(self, group: Group) -> dict[Place, str]:
        """Where a group stands, but for the models excused; nothing when that is one place."""
        query = _is_query(group)
        places = {place: site.model.name for place, site in group.places().items()}
        shape = None if query else group.shape
        excused = {name for name in set(places.values()) if self._excused(group.kind, name, shape)}
        left = {place: name for place, name in places.items() if name not in excused}
        return left if (len(left) if query else len(set(left.values()))) > 1 else {}

    def _every(self) -> list[Model]:
        return [*self.sources.by_hand, *self.sources.macros, *self.sources.generated]

    def _stacked(self) -> Iterator[Finding]:
        limit = self.rules.depth
        deepest: dict[str, tuple[str, ...]] = {}
        for model in [*self._every(), *self.sources.tests]:
            below = depth(model.read.tree)
            deepest[model.name] = max(below, deepest.get(model.name, ()), key=len)
        for name, below in deepest.items():
            if len(below) > limit and name not in self._histories:
                yield Finding(
                    "stacked",
                    name,
                    f"{name} stacks {len(below)} queries, and {limit} may stand below the last "
                    f"one: {' < '.join(below)}. Make each of the lower ones a model, by contract",
                )

    def _by_hand(self) -> Iterator[Finding]:
        read: dict[str, list[Model]] = defaultdict(list)
        for model in self.sources.by_hand:
            read[model.name].append(model)
        for name, models in read.items():
            where = models[0].read.files[models[0].read.marks[0][1]]
            yield from self._hand(name, where, self._algorithms(models))
        for path in self.sources.python:
            does = {"package"} if self._runs_own_code(path) else set()
            yield from self._hand(path.stem, self.project.relative(path), does)

    def _runs_own_code(self, path: Path) -> bool:
        """Whether a model in Python calls one of the project's own packages (`build.packages`):
        what it would write out itself is no rule that other code shares, and no build pins it."""
        named: set[str] = set()
        for part in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(part, ast.Import):
                named |= {each.name.partition(".")[0] for each in part.names}
            elif isinstance(part, ast.ImportFrom) and part.module and not part.level:
                named.add(part.module.partition(".")[0])
        return not named.isdisjoint(self.project.config.build.packages)

    def _hand(self, name: str, where: str, does: set[str]) -> Iterator[Finding]:
        for n, each in enumerate(self.rules.exceptions):
            if each.kind == "by_hand" and each.model == name:
                self._used.add(n)
                if each.what not in does:
                    text = (
                        f"{name} is excused as {each.what}, and nothing in {where} is: "
                        f"{_BEARS[str(each.what)]}"
                    )
                    yield Finding("by_hand", name, text, each.what)
                return
        if name not in {path.stem for path in byhand.recorded(self.project)}:
            yield Finding("by_hand", name, f"{where} is written by hand: {_SAY_IT}")

    def _algorithms(self, models: list[Model]) -> set[str]:
        """Which reasons a model's SQL, or that of a macro it calls, can bear. Whether a contract
        could say it as well is for a reader."""
        parts = self._with_macros(part for model in models for part in model.parts)
        does = {"parsing"} if any(map(_takes_apart, parts)) else set()
        if any(part.get("type") == "RECURSIVE_CTE_NODE" for part in parts):
            does.add("recursive")
        if any(function(part).startswith(_FILES) for part in parts):
            does.add("files")
        return does

    def _with_macros(self, given: Iterable[Node]) -> list[Node]:
        """Parts of a query, and those of each macro they call, and that one calls."""
        parts, seen = list(given), set[str]()
        for part in parts:  # which grows as it goes
            name = function(part)
            if name.startswith(MACRO) and name not in seen:
                seen.add(name)
                parts += self._of_macro.get(name.removeprefix(MACRO), ())
        return parts

    @cached_property
    def _of_macro(self) -> dict[str, list[Node]]:
        found: dict[str, list[Node]] = defaultdict(list)
        for macro in self.sources.macros:
            found[macro.name.removeprefix("macro ").lower()] += macro.parts
        return found

    def _long_expressions(self) -> Iterator[Finding]:
        """An exception for `parsing` lets a contract's longer expressions through as well, those
        that do take a value apart."""
        for name, model in self.sources.contracts.items():
            said = list(_too_much(model.read.tree["select_list"][0]))
            apart = said and any(map(_takes_apart, self._with_macros(model.parts)))
            if said and not (apart and self._excused("by_hand", model.name, "parsing")):
                yield Finding(
                    "by_hand",
                    model.name,
                    f"{model.read.place(0)}: {name} holds {' and '.join(said)}. Say part of it in "
                    "a column of its own, or in a model before",
                )

    def _forms(self) -> Iterator[Finding]:
        typed, told = self._typed_first(), self._told_by_key()
        for model in self._every():
            for form, check in CHECKS.items():
                if form == "type" and model.name in typed:
                    continue
                for part, said in check(model, self.keys):
                    if id(model) in told and part.get("left", {}).get("type") == "WINDOW_RANK":
                        continue
                    text = f"{_where(model, part)}: {said} ({form})"
                    yield Finding("form", model.name, text, form)

    def _told_by_key(self) -> set[int]:
        """The models where covenant keeps the rows that tie for `latest` on purpose: the primary
        key of the table, which `latest` asks for, stops the build at them."""
        picks = {t.model_name for t in self.tables.values() if t.custom("latest")}
        return {id(model) for model in self.sources.generated if model.name in picks}

    def _typed_first(self) -> set[str]:
        """The models that give what was read its types, where a cast may fail and is counted."""
        config = self.project.config
        medallion = Medallion(self.project, self.tables)
        first = {
            "raw",
            "seed",
            EARLIER.dir,
            "staging",
            *(n for n, layer in config.layers.items() if layer.reads_lake),
        }
        return self._histories | {
            path.stem
            for path in self.project.models_dir.rglob("*.sql")
            if medallion.layer_of(path) in first
        }


def _takes_apart(part: Node) -> bool:
    """`doc -> 'name'` is read as a lambda, whose right side is a text only there."""
    if part.get("class") == "LAMBDA":
        return bool(part["expr"].get("class") == "CONSTANT")
    return _APART.fullmatch(function(part)) is not None


def _saying(
    read: Rendered, given: Iterable[str], wrote: list[Model]
) -> Iterator[tuple[Model, Node]]:
    """Where models say what a macro does, whatever stands for its arguments there. One that calls
    it says nothing again, and one that only calls another says nothing of its own."""
    (said, *_) = read.tree["select_list"]
    if function(said).startswith(MACRO):
        return
    for model in wrote:
        if model.name != read.name:
            yield from ((model, p) for p in model.parts if rules.match(said, p, given) is not None)


def _is_query(group: Group) -> bool:
    return group.kind == "repeated_query"


def _where(model: Model, part: Node) -> Place:
    return model.read.place(span(part)[0])


def _told(group: Group, stands: dict[Place, str]) -> str:
    text = written(group.sites[0].text)
    text = text if len(text) <= 160 else f"{text[:157]}..."
    places = ", ".join(f"{name} ({place})" for place, name in sorted(stands.items()))
    if not _is_query(group):
        fix = (
            "Make it a column of the model they read, or a model of its own; a macro only where it "
            "can be neither"
        )
    elif " from " in text or group.sites[0].text.startswith(MACRO):
        fix = "Make it a model of its own, built once, and read that"
    else:
        fix = "It reads nothing: make it a variable or a macro"
    return f"`{text}` stands in {places}. {fix}"


def _nested(tree: object, kind: str) -> int:
    if isinstance(tree, list):
        return max((_nested(part, kind) for part in tree), default=0)
    if not isinstance(tree, dict):
        return 0
    inside = max((_nested(part, kind) for part in tree.values()), default=0)
    return inside + (tree.get("type") == kind)


def _too_much(expression: Node) -> Iterator[str]:
    if of_type(expression, "SUBQUERY"):
        yield "a query"
    if _nested(expression, "CASE_EXPR") > 1:
        yield "a case inside a case"
    if (parts := sum(part.get("class") in _PARTS for part in walk(expression))) > PARTS:
        yield f"{parts} calls, comparisons and choices, and {PARTS} is the most"
