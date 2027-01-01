"""What a dbt run over a warehouse that stays may leave out, since nothing it is made from changed.

For a program that runs dbt itself while somebody waits, into the same file each time. Every model
costs dbt some hundredths of a second, however few rows it has, so the time goes by how many run.
`covenant build` makes a new file each time and has no use for this.

    run = Unchanged(record, warehouse, project_dir, files, variables, project=..., also=...)
    if not run.without_dbt(cwd=...):          the SQL of the last run once more (prepared.py)
        dbt build ... *run.flags()
    run.remember(target)                      once either has ended well

A model is left out where the last run that ended well holds it, and all of these are as they were:

    the warehouse, the versions, each file of the dbt project and of covenant, the environment
    that dbt reads for the whole project, and what `code` and `also` stand for;
    the files that its SQL reads, by the names that `files` gives them;
    the dbt variables that it, its macros and its schema file ask for;
    every model that it reads.

So is a view that reads changed tables, but whose own SQL and types are as they were: the warehouse
has it still, and it shows the new rows. What is made from it runs, and so do its tests.

So is a test, which passed on the same rows. One that ended with a warning runs again, to say so
again. What depends on the moment, on chance or on anything that `files` does not name is never
left out, nor is what names a table that no model makes or calls what may be a macro that reads
one: a function that is none of DuckDB's own, or one in whose name a macro was made. Neither is what
is made from it.

What each of them reads is taken from dbt's own record of the run, as it was compiled. The record is
gone from the start of a run until `remember`, so after one that failed, everything runs.

Where covenant.yaml has `build: {reuse_sql: true}`, `without_dbt` runs the SQL that dbt made of the
rest the last time. It does so only while every variable and environment variable that the project
names is what it was; dbt runs otherwise, and `why` says for what.
"""

import hashlib
import json
import os
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cache, partial
from graphlib import CycleError, TopologicalSorter
from importlib import metadata
from pathlib import Path
from typing import Any

import duckdb

import covenant
from covenant.build import prepared
from covenant.build.manifest import hash_of_read as _hash
from covenant.build.prepared import NeedsDbt
from covenant.project import Project, read_as_dbt
from covenant.sqlread import cursor, query_of
from covenant.sqltext import APART
from covenant.sqltree import Node, ctes, function

VERSIONS = ("dbt-core", "dbt-duckdb", "duckdb", "odcs-covenant")
ANY = "*"  # a variable whose name is worked out
_NODES = ("model", "seed", "snapshot", "test")
_VARIABLE = re.compile(r"\bvar\b(?:\s*\(\s*(?:'(\w+)'|\"(\w+)\")\s*[,)])?")
_ENVIRONMENT = re.compile(r"\benv_var\b(?:\s*\(\s*(?:'(\w+)'|\"(\w+)\")\s*[,)])?")
# Where each text is a number: a call with its first argument, or a file in place of a table.
_QUOTED = re.compile(r'"(\w+)"(\s*\()?')
# A statement that makes a macro is read word by word from `create`, and no further than this. One
# pattern for all of it would take for ever on some lines.
_CREATE = re.compile(r"\bcreate\b", re.IGNORECASE)
_REACH = 4000
# Blanks and comments of one line, and what a text in YAML or Python puts between two words; then
# what has to be closed; then what is read.
_TOKEN = re.compile(
    r"(?P<gap>\s+|--[^\n]*|\\[nrt]?)|(?P<open>/\*|\{#|\{%|\{\{)"
    r"""|(?P<word>\w+|"[^"\n]*"|'[^'\n]*')|(?P<other>.)"""
)
_CLOSES = {"/*": "*/", "{#": "#}", "{%": "%}", "{{": "}}"}
_BEFORE_MACRO = frozenset({"or", "replace", "temp", "temporary", "persistent"})
_CALL = re.compile(r"\b(\w+)\s*\((?:\s*'(\d+)'\s*[,)])?")
_FILE = re.compile(r"\b(?<!distinct )(?:from|join) '", re.IGNORECASE)
_SAMPLE = re.compile(r"\b(?:tablesample|using sample)\b", re.IGNORECASE)
# What DuckDB doesn't call consistent, though the same arguments give the same: the session's time
# zone counts for most of these, and profiles.yml sets it. A function that a later DuckDB brings is
# not among them until somebody has looked.
_STEADY = frozenset(
    "+ - century date_diff date_part date_sub date_trunc datediff datepart datesub datetrunc day "
    "dayname dayofmonth dayofweek dayofyear decade era error generate_series hour isodow isoyear "
    "julian last_day make_timestamptz microsecond millennium millisecond minute month monthname "
    "quarter range second strftime time_bucket timezone timezone_hour timezone_minute week weekday "
    "weekofyear year yearweek".split()
)
# The functions giving rows that read nothing beside their arguments.
_OF_ARGUMENTS = frozenset(
    "generate_series json_each json_tree range repeat repeat_row unnest".split()
)
# An extension that isn't loaded has functions of its own, which DuckDB names only then.
_LIKE_READING = re.compile(r"(?:st_)?read_\w+|st_read|scan_\w+|\w+_(?:scan|query|attach)")
# What dbt asks the warehouse or its surroundings while it compiles: the SQL does not say so.
_AS_IT_COMPILES = re.compile(
    r"\b(?:run_query|statement|env_var)\s*\(|\b(?:run_started_at|invocation_id)\b|"
    # Of Python's modules `re` only computes from its arguments, and covenant's own macros ask it.
    r"\bmodules\b(?!\.re\.)|"
    r"\badapter\.(?:execute|add_query)\b"
)
# Those of the moment that SQL may call without brackets.
_BARE = frozenset(
    "current_catalog current_date current_role current_schema current_time current_timestamp "
    "current_user localtime localtimestamp session_user user".split()
)
# The files of a project in which dbt renders Jinja.
_RENDERED = (".sql", ".yml", ".yaml")
# In place of a file that can't be read here: it may ask for anything.
_ANYTHING = "{{ env_var(anything) }} {{ var(anything) }}"
# What profiles.yml may name that is no file of the project: Python, and other databases.
_FROM_OUTSIDE = re.compile(r"\b(?:plugins|module_paths|attach)\s*:")
# What dbt writes into a project's folder itself.
_WRITTEN = ("target", "logs")
_OF_DBT = ("dbt", "dbt_duckdb")
# What dbt runs a test with. No word of its SQL comes from these.
_OF_A_TEST = ("macro.dbt.statement", "macro.dbt.should_store_failures")


@dataclass
class _Reads:
    """What one model or test depends on beside the project's files."""

    files: set[str] = field(default_factory=set)
    variables: set[str] = field(default_factory=set)
    after: set[str] = field(default_factory=set)
    always: str = ""  # why it runs each time
    is_view: bool = False
    typed: bool = False  # its columns have the types that its contract says
    ended: str = ""  # how it did, where dbt has to say so again
    step: dict[str, str] = field(default_factory=dict)  # what runs it without dbt (prepared.py)

    def record(self) -> dict[str, Any]:
        parts = {name: sorted(getattr(self, name)) for name in ("files", "variables", "after")}
        said = {n: getattr(self, n) for n in ("always", "is_view", "typed", "ended", "step")}
        return {**parts, **said}

    @classmethod
    def of(cls, said: Mapping[str, Any]) -> "_Reads":
        files, variables, after = (set(said[part]) for part in ("files", "variables", "after"))
        rest = {n: said[n] for n in ("always", "is_view", "typed", "ended", "step")}
        return cls(files, variables, after, **rest)


class Unchanged:
    """One dbt run into `warehouse`, and what of it need not be done again.

    `files` gives each file of the lake that the models read, by its name as it stands in their
    SQL. `variables` are those that dbt is given with --vars, `environment` is the one it runs in.
    `code` are files and folders outside the project that decide a row, such as those of a plugin
    or a database that profiles.yml attaches. `also` is anything else that does, as one text.
    `project` is asked whether a run may do without dbt, and may never where it is not given."""

    def __init__(
        self,
        record: Path,
        warehouse: Path,
        project_dir: Path,
        files: Mapping[str, Path],
        variables: Mapping[str, Any],
        *,
        code: Sequence[Path] = (),
        environment: Mapping[str, str] = os.environ,
        also: str = "",
        project: Project | None = None,
    ) -> None:
        self._record, self._warehouse, self._project = record, warehouse, project_dir
        self._code = tuple(code)
        self._environment = dict(environment)
        self._reuse = project is not None and project.config.build.reuse_sql
        self._limit = project.config.build.time_limit_s if project else None
        self._ended: dict[str, str] | None = None  # of a run without dbt
        self.why = ""  # what dbt was needed for, once `without_dbt` was asked
        # Where the warehouse lies decides nothing: a lake may be moved.
        told = {n: v for n, v in environment.items() if v != str(warehouse)}
        self._told = told

        def look() -> dict[str, dict[str, str]]:
            return {
                "rests_on": _rests_on(project_dir, code, told, also),
                "files": {name: _file(path) for name, path in files.items()},
                "variables": {name: _hash(value) for name, value in variables.items()},
            }

        self._look, self._now = look, look()
        self._known: dict[str, _Reads] = {}
        # Each model and test that has the same rows as before: a name for dbt, by its id.
        self.left_out: dict[str, str] = {}
        self.standing: dict[
            str, str
        ] = {}  # each view that need not be made anew, though its rows may
        self._before = last = self._last()
        record.unlink(missing_ok=True)
        if last:
            self._known = {uid: _Reads.of(said) for uid, said in last["nodes"].items()}
            changed = self._changed(last)
            called = {uid: said["called"] for uid, said in last["nodes"].items()}
            self.left_out = {uid: name for uid, name in called.items() if uid not in changed}
            if self.left_out:  # else whoever runs dbt may begin with an empty warehouse
                stands = self._stands(last, changed)
                self.standing = {uid: name for uid, name in called.items() if uid in stands}

    def _last(self) -> dict[str, Any] | None:
        """The record of the last run, if the project and the warehouse still are what they were."""
        try:
            last = json.loads(self._record.read_text(encoding="utf-8"))
            same = (last["rests_on"], last["warehouse"]) == (
                self._now["rests_on"],
                _stamp(self._warehouse),
            )
            # A record of v0.5.0 has no `session`, `ended` or `step`: the next run is dbt's.
            last["session"]
            for said in last["nodes"].values():
                said["ended"], said["step"]
        except (OSError, ValueError, KeyError, TypeError):  # none yet, cut off, or of v0.5.0
            return None
        return last if same else None

    def _changed(self, last: Mapping[str, Any]) -> set[str]:
        """What may come out otherwise now, with all that is made from it."""
        files = _moved(last["files"], self._now["files"])
        variables = _moved(last["variables"], self._now["variables"])
        found = {
            uid
            for uid, reads in self._known.items()
            if reads.always
            or reads.ended
            or reads.files & files
            or reads.variables & variables
            or (variables and ANY in reads.variables)
        }
        while more := {
            uid for uid, reads in self._known.items() if uid not in found and reads.after & found
        }:
            found |= more
        return found

    def _stands(self, last: Mapping[str, Any], changed: set[str]) -> set[str]:
        """The views among them that would be written again word for word, over columns of the same
        types. Where a type did change after all, DuckDB refuses to read the view."""
        files = _moved(last["files"], self._now["files"])
        variables = _moved(last["variables"], self._now["variables"])
        return {
            uid
            for uid in changed
            if (view := self._known[uid]).is_view
            and not (view.always or view.ended or view.files & files or view.variables & variables)
            and not (variables and ANY in view.variables)
            and all(self._known[one].typed for one in view.after & changed)
        }

    def flags(self) -> list[str]:
        """What to tell `dbt build`."""
        if not self.left_out:
            return []
        # Empty: a test is only left out where it is named, and not because its model is.
        names = sorted({*self.left_out.values(), *self.standing.values()})
        return ["--exclude", *names, "--indirect-selection", "empty"]

    def without_dbt(
        self, *, cwd: Path, timeout: float | None = None, pass_fds: Sequence[int] = ()
    ) -> bool:
        """Run what is not left out from the SQL that dbt made of it, in the folder that dbt would
        run in. False where dbt has to: nothing is done then, and `why` and the log say for what.
        `timeout` is in seconds, else the `build.time_limit_s` of covenant.yaml."""
        if not self._reuse:
            return False
        try:
            self._ended = self._run_prepared(cwd, timeout or self._limit, pass_fds)
        except NeedsDbt as exc:
            self.why = str(exc)
            print(f"dbt runs, as {self.why}", file=sys.stderr)
            return False
        for name in sorted(uid.split(".")[2] for uid, how in self._ended.items() if how == "warn"):
            print(f"WARN {name}", file=sys.stderr)
        return True

    def _run_prepared(
        self, cwd: Path, timeout: float | None, pass_fds: Sequence[int]
    ) -> dict[str, str]:
        if (last := self._before) is None:
            raise NeedsDbt(
                "no run that ended well is known of this warehouse with these definitions"
            )
        if why := last["session"].get("dbt"):
            raise NeedsDbt(why)
        moved = _moved(last["variables"], self._now["variables"])
        steps = self._steps(moved)
        self._named_as_before(last["session"]["named"], moved)
        if not steps:
            return {}
        # Read again, not kept: the record holds no setting, which may be a secret.
        said = {**last["session"]["said"], "profiles_dir": str(self._project.resolve())}
        return prepared.run(
            self._warehouse,
            prepared.session(self._project, said),
            steps,
            cwd=cwd,
            environment=self._environment,
            timeout=timeout,
            pass_fds=pass_fds,
        )

    def _named_as_before(self, named: Mapping[str, Any], moved: set[str]) -> None:
        """A model or a test that a variable switched off is in no list of what ran. So dbt runs
        where one that changed is named anywhere in the project. The variables of what is left out
        are as they were, or it would not be."""
        variables = set(named["variables"])
        if asked := sorted(moved if ANY in variables else variables & moved):
            raise NeedsDbt(f"the project names the variable {asked[0]}, which changed")
        before = named["environment"]
        if asked := sorted(_moved(before, self._environment_of(before))):
            name = "whose name is worked out" if asked[0] == ANY else asked[0]
            raise NeedsDbt(f"the project names an environment variable {name}, which changed")

    def _environment_of(self, names: Iterable[str]) -> dict[str, str]:
        """A hash of each of these, and of the whole where a name is worked out."""
        names = set(names)
        if ANY in names:
            return {ANY: _hash(self._told)}
        return {name: _hash(self._told.get(name)) for name in names}

    def _steps(self, moved: set[str]) -> list[tuple[str, dict[str, str]]]:
        """What has to run, each after all that it reads. `moved` are the variables that changed,
        of which the SQL that was kept knows nothing."""
        known, steps = self._known, []
        for uid in _in_order(known):
            if uid in self.left_out or uid in self.standing:
                continue
            reads, name = known[uid], uid.split(".")[2]
            if asked := sorted(moved if ANY in reads.variables else reads.variables & moved):
                raise NeedsDbt(f"{name} asks for {asked[0]}, which changed")
            if why := reads.step.get("dbt", "" if reads.step else "it was never run"):
                raise NeedsDbt(f"{name} is for dbt alone: {why}")
            if reads.step["kind"] != "ephemeral":
                steps.append((uid, reads.step))
        return steps

    def remember(self, target: Path) -> None:
        """Keep what the next run needs to know of this one, which ended well, from dbt's folder.
        Where a file changed while dbt ran, nobody can say which one it read: nothing is kept, and
        the next run does everything."""
        try:
            if self._look() != self._now:
                return
        except FileNotFoundError:
            return
        if self._ended is not None and self._before is not None:
            self._remember_again(self._before, self._ended)
            return
        read = {
            name: json.loads((target / f"{name}.json").read_text(encoding="utf-8"))
            for name in ("manifest", "run_results")
        }
        nodes, macros = read["manifest"]["nodes"], read["manifest"]["macros"]
        ended = {one["unique_id"]: one["status"] for one in read["run_results"]["results"]}
        nodes = {uid: node for uid, node in nodes.items() if node["resource_type"] in _NODES}
        try:
            made = _macros_made(
                [self._project, *_beside(self._project), *self._code], self._warehouse
            )
        except duckdb.Error:  # then nobody can say what a call means: nothing is kept
            return
        sources = read["manifest"].get("sources")
        looking = _Looking(self._project, macros, self._now["files"].keys(), nodes, made, sources)
        self._nothing_missed(nodes, ended)
        steps = target if self._reuse else None
        known = {
            uid: {
                "called": ".".join(node["fqn"]),
                **(
                    self._known[uid]
                    if uid in self.left_out or uid in self.standing
                    else looking.at(node, ended.get(uid), steps)
                ).record(),
            }
            for uid, node in nodes.items()
        }
        hooks = any(uid.startswith("operation.") for uid in read["manifest"]["nodes"])
        self._keep(known, self._session(read["run_results"].get("args") or {}, looking, hooks))

    def _session(self, said: Mapping[str, Any], looking: "_Looking", hooks: bool) -> dict[str, Any]:
        """What a run without dbt starts from, or under `dbt` why there is none."""
        if not self._reuse:
            return {"dbt": "the last run kept no SQL"}
        try:
            if why := prepared.replaced(looking.replaced):
                raise NeedsDbt(why)
            if hooks:
                raise NeedsDbt("dbt_project.yml has on-run-start or on-run-end")
            prepared.session(self._project, said)  # raises where only dbt can connect
        except NeedsDbt as exc:
            return {"dbt": str(exc)}
        variables, environment = _named(self._project)
        return {
            "said": {name: said.get(name) for name in ("profile", "target")},
            "named": {
                "variables": sorted(variables),
                "environment": self._environment_of(environment),
            },
        }

    def _remember_again(self, last: Mapping[str, Any], ended: Mapping[str, str]) -> None:
        """After a run without dbt, which leaves no record: every node is what it was."""
        nodes = {
            uid: said | ({"ended": _again(ended[uid])} if uid in ended else {})
            for uid, said in last["nodes"].items()
        }
        self._keep(nodes, last["session"])

    def _keep(self, nodes: Mapping[str, Any], session: Mapping[str, Any]) -> None:
        stamp = _stamp(self._warehouse)
        kept = {**self._now, "warehouse": stamp, "nodes": nodes, "session": session}
        aside = self._record.with_name(f"{self._record.name}.new")
        aside.write_text(json.dumps(kept), encoding="utf-8")
        aside.replace(self._record)

    def _nothing_missed(self, nodes: Mapping[str, Any], ended: Mapping[str, str]) -> None:
        """dbt picks by name, and one name may stand for more than was meant."""
        missed = [
            node["name"]
            for uid, node in nodes.items()
            if uid not in ended
            and uid not in self.left_out
            and uid not in self.standing
            and node["config"].get("materialized") != "ephemeral"
        ]
        if missed:
            raise ValueError(
                f"dbt did not run {', '.join(sorted(missed))}, which changed or was never built"
            )


class _Looking:
    """What dbt's record of a run says that its nodes read."""

    def __init__(
        self,
        project: Path,
        macros: Mapping[str, Any],
        files: Iterable[str],
        nodes: Mapping[str, Any] | None = None,
        made: frozenset[str] = frozenset(),
        sources: Mapping[str, Any] | None = None,
    ) -> None:
        self._project, self._macros, self._files = project, macros, frozenset(files)
        self._nodes, self._sources = nodes or {}, sources or {}
        # Two tests may have one name. dbt writes one file of SQL for both, and picks both by it.
        called = {
            uid: ".".join(node.get("fqn") or [uid]).lower() for uid, node in self._nodes.items()
        }
        count = Counter(called.values())
        self._shared = {uid for uid, name in called.items() if count[name] > 1}
        self._made = defaultdict[str, list[tuple[str, str, str]]](list)  # by name
        self._sure = _own_functions() - made  # what a call of can mean DuckDB's own alone
        for uid, node in (nodes or {}).items():
            if node["resource_type"] != "test":
                database, schema = (str(node.get(k) or "").lower() for k in ("database", "schema"))
                name = str(node.get("alias") or node["name"]).lower()
                self._made[name].append((uid, database, schema))
        # A project's macro in the place of one of dbt's own, which no node names.
        own = {uid for uid, macro in macros.items() if macro["package_name"] in _OF_DBT}
        names = {tail for uid in own for tail in _tails(macros[uid]["name"])}
        by_dbt = [uid for uid in macros.keys() - own if names & _tails(macros[uid]["name"])]
        self.replaced = {str(macros[uid]["name"]) for uid in by_dbt}
        self._everywhere = [self._text("dbt_project.yml"), *self._called(by_dbt)]

    def _text(self, name: str) -> str:
        """A file of the project. One of a package lies elsewhere, so it may ask for anything."""
        path = self._project / name
        return path.read_text(encoding="utf-8") if path.is_file() else "var"

    def at(self, node: Mapping[str, Any], status: str | None, target: Path | None = None) -> _Reads:
        kind, after = node["resource_type"], set(node["depends_on"].get("nodes") or ())
        written, settings = self._texts(node)
        config = node.get("config") or {}
        reads = _Reads(
            variables=_variables([*written, *settings]),
            after=after,
            is_view=config.get("materialized") == "view",
            typed=bool((config.get("contract") or {}).get("enforced")),
        )
        # None: a model that stands in others' SQL.
        reads.ended = _again(status or "")
        if target:
            unsaid = self._unsaid(node)
            code = self._code(node)
            reads.step = {"dbt": unsaid} if unsaid else prepared.step(node, target, code)
        # Also of one that runs in each build: what it names has to run before it.
        if kind != "seed":
            self._in_sql(node, reads)
        reads.always = _whatever_it_says(node, after, written, settings[1:]) or reads.always
        if node.get("unique_id") in self._shared:  # neither is left out, nor run without dbt
            reads.always = "another has its name"
            reads.step = {"dbt": reads.always} if target else {}
        return reads

    def _unsaid(self, node: Mapping[str, Any]) -> str:
        """Why its SQL may read a table that nothing says it reads. Without dbt the nodes run in the
        order of what they are known to read, which may not be dbt's, so such a table could be read
        before it is made anew. Asked apart from why it always runs, where the first reason hides
        the others."""
        code = str(node.get("compiled_code") or "")
        sql, texts = _searched(code)
        _, reading = _functions()
        for one in _CALL.finditer(sql):
            called = one[1].lower()
            told = called in reading or _LIKE_READING.fullmatch(called)
            if told and (texts[int(one[2])] if one[2] else "") not in self._files:
                return f"what {called} reads is told as it runs"
        if found := _FILE.search(sql):
            return f"its SQL has {found[0]}"
        if (taken := _taken_apart(code)) is None:
            return "DuckDB can't tell what its SQL calls"
        others = taken[1] - self._sure
        return f"it calls {min(others)}, which may be a macro that reads a table" if others else ""

    def _texts(self, node: Mapping[str, Any]) -> tuple[list[str], list[str]]:
        """The code of a node with that of the macros it calls, and the texts that set it up."""
        asked_of = node["depends_on"].get("macros") or ()
        written = [str(node.get("raw_code") or ""), *self._called(asked_of)]
        if node["resource_type"] == "test":
            given = json.dumps((node.get("test_metadata") or {}).get("kwargs"), ensure_ascii=False)
            settings = [*self._everywhere, given.replace('\\"', '"')]
        else:
            schema = str(node.get("patch_path") or "").partition("://")[2]
            settings = [*self._everywhere, self._text(schema) if schema else ""]
        after = node["depends_on"].get("nodes") or ()
        return written, settings + [self._source(uid) for uid in after if uid.startswith("source.")]

    def _source(self, uid: str) -> str:
        """The file that says where a source lies."""
        source = self._sources.get(uid) or {}
        own = read_as_dbt(self._project / "dbt_project.yml") or {}
        if source.get("package_name") != own.get("name"):
            return _ANYTHING  # its path is that of another project
        return self._text(str(source.get("original_file_path")))

    def _code(self, node: Mapping[str, Any]) -> list[str]:
        """All that its SQL was made from, with that of the ephemeral models in it."""
        code: list[str] = []
        for one in (node, *self._inlined(node)):
            written, settings = self._texts(one)
            asked_of = one["depends_on"].get("macros") or ()
            code += [written[0], *settings, *self._called(asked_of, own=True)]
        return code

    def _inlined(self, node: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
        """The ephemeral models that stand in its SQL, also through one another."""
        todo, seen = list(node["depends_on"].get("nodes") or ()), set[str]()
        while todo:
            one = self._nodes.get(uid := todo.pop())
            if one and uid not in seen and one["config"].get("materialized") == "ephemeral":
                seen.add(uid)
                yield one
                todo += one["depends_on"].get("nodes") or ()

    def _called(self, macros: Iterable[str], own: bool = False) -> Iterator[str]:
        """The text of these macros and of those that they call. dbt's `own` ask for nothing that
        `Unchanged` does not know of."""
        todo, seen = list(macros), {*_OF_A_TEST}
        while todo:
            macro = self._macros.get(uid := todo.pop())
            if macro and uid not in seen and (own or macro["package_name"] not in _OF_DBT):
                seen.add(uid)
                yield macro["macro_sql"]
                todo += macro["depends_on"].get("macros") or ()

    def _in_sql(self, node: Mapping[str, Any], reads: _Reads) -> None:
        """What stands in its SQL as dbt ran it."""
        sql, texts = _searched(str(node.get("compiled_code") or ""))
        moment, reading = _functions()
        for one in _CALL.finditer(sql):
            called = one[1].lower()
            name = texts[int(one[2])] if one[2] else ""
            if called in moment:
                reads.always = f"its SQL has {called}"
            elif called not in reading and not _LIKE_READING.fullmatch(called):
                continue
            elif name in self._files:
                reads.files.add(name)
            else:
                reads.always = f"it reads {name or f'what {called} is told as it runs'}"
        if found := _FILE.search(sql) or _SAMPLE.search(sql):
            reads.always = f"its SQL has {found[0]}"
        elif bare := moment & _BARE & {*re.findall(r"\w+", sql.lower())}:
            reads.always = f"its SQL has {min(bare)}"
        if not sql:
            reads.always = "dbt kept no SQL of it"
        self._by_name(node, reads)

    def _by_name(self, node: Mapping[str, Any], reads: _Reads) -> None:
        """Each table that its SQL names, which dbt knows of only where a `ref` wrote it. One that
        nothing here makes may hold other rows by the next run. They are all noted, whatever else
        makes it run: the run without dbt takes its order from them."""
        taken = _taken_apart(str(node.get("compiled_code") or ""))
        if taken is None:
            reads.always = reads.always or "DuckDB can't tell which tables its SQL reads"
            return
        tables, calls = taken
        if others := calls - self._sure:  # a macro may read any table
            why = f"it calls {min(others)}, which may be a macro and not DuckDB's own"
            reads.always = reads.always or why
        for database, schema, name in tables:
            made = [
                uid
                for uid, its_database, its_schema in self._made[name]
                if database in ("", its_database) and schema in ("", its_schema)
            ]
            if not made:
                reads.always = reads.always or f"it reads {name}, which no model makes"
            reads.after.update(uid for uid in made if uid != node["unique_id"])


def _taken_apart(sql: str) -> tuple[set[tuple[str, str, str]], set[str]] | None:
    """The database, the schema and the name of each table that a query reads, as far as it says
    them, and the names of the functions it calls. None where DuckDB can't take the query apart."""
    # Not DuckDB's shared connection: a result left unfinished there stops whoever uses it next.
    with cursor() as connection:
        ((text,),) = connection.execute("SELECT json_serialize_sql(?::VARCHAR)", [sql]).fetchall()
    try:
        told = json.loads(text)
    except RecursionError:
        return None
    if told["error"]:
        return None
    tables, calls = set[tuple[str, str, str]](), set[str]()
    for part, known in _parts(told["statements"]):
        if called := function(part):
            calls.add(called)
        if part.get("type") == "BASE_TABLE":
            at = part["catalog_name"].lower(), part["schema_name"].lower()
            if any(at) or part["table_name"].lower() not in known:
                tables.add((*at, part["table_name"].lower()))
    return tables, calls


def _parts(tree: Any) -> Iterator[tuple[Node, frozenset[str]]]:
    """Each part of a query, with the CTEs that it can read. By a list, since SQL may nest deeper
    than Python calls itself."""
    left: list[tuple[Any, frozenset[str]]] = [(tree, frozenset())]
    while left:
        part, known = left.pop()
        if isinstance(part, list):
            left += [(one, known) for one in part]
        elif isinstance(part, dict):
            yield part, known
            left += _inside(part, known)


def _inside(part: Node, known: frozenset[str]) -> Iterator[tuple[Any, frozenset[str]]]:
    """What a part holds, each with the CTEs that it can read, where `known` are those that the part
    itself can."""
    for name, body in ctes(part):  # each reads those before it, and not itself
        yield body, known
        known |= {name}
    done = {"cte_map"}
    if part.get("type") == "RECURSIVE_CTE_NODE":  # only what follows `union` reads itself
        yield part["left"], known
        known |= {part["cte_name"].lower()}
        done.add("left")
    for key, value in part.items():
        if key not in done:
            yield value, known


def _in_order(known: Mapping[str, "_Reads"]) -> list[str]:
    """Each node after all that it reads. A name without its schema stands for each table of that
    name, so two may seem to read each other, and then only dbt can say which runs first."""
    order = TopologicalSorter({uid: reads.after & known.keys() for uid, reads in known.items()})
    try:
        return [*order.static_order()]
    except CycleError:
        raise NeedsDbt("some of its models read each other by name, so dbt orders them") from None


def _whatever_it_says(
    node: Mapping[str, Any], after: set[str], written: list[str], settings: list[str]
) -> str | None:
    """Why a node runs in each build, whatever its SQL says. `settings` leaves out what the project
    sets, which counts for all."""
    kind, language = node["resource_type"], node.get("language")
    if any(uid.startswith("source.") for uid in after):
        return "it reads a source"
    if kind == "snapshot" or language == "python":
        return f"it is a {language} {kind}"
    if found := _AS_IT_COMPILES.search("\n".join(written)):
        return f"it asks for {found[0].strip('( ')} as it compiles"
    if any("env_var" in text for text in settings):
        return "a file or a macro that sets it up asks for the environment"
    return None


def _again(status: str) -> str:
    """How a node ended, where the next run has to say so again."""
    return "" if status in ("success", "pass", "") else status


def _tails(name: str) -> set[str]:
    """The names that dbt may ask for and find this macro: duckdb__f for f."""
    parts = name.split("__")
    return {"__".join(parts[at:]) for at in range(len(parts))}


def _searched(code: str) -> tuple[str, list[str]]:
    """The SQL as it is searched for what it reads, and its texts by their numbers."""
    texts: list[str] = []
    sql = APART.sub(partial(_numbered, texts), code)
    # A function may be called by its name in quotes; another quoted name is just a name.
    sql = _QUOTED.sub(lambda m: m[1] + m[2] if m[2] else " x ", sql)
    return " ".join(sql.split()), texts


def _numbered(texts: list[str], found: re.Match[str]) -> str:
    """A number in place of a text, and nothing in place of a comment. A quoted name may be that of
    a file too."""
    if found[0][0] == '"':
        if re.fullmatch(r'"\w+"', found[0]):
            return found[0]  # _QUOTED tells a call from a name
        return " glob( " if re.search(r"[./*:]", found[0]) else " x "
    if found[0][0] != "'":
        return " "
    texts.append(found[0][1:-1].replace("''", "'"))
    return f"'{len(texts) - 1}'"


@cache
def _functions() -> tuple[frozenset[str], frozenset[str]]:
    """The names of DuckDB's functions that depend on the moment or on chance, and of those that
    read something."""
    with duckdb.connect() as con:
        rows = con.execute(
            "SELECT lower(function_name), function_type, stability, macro_definition "
            "FROM duckdb_functions() WHERE stability IS DISTINCT FROM 'CONSISTENT'"
        ).fetchall()
    moment = _BARE | {name for name, _, stable, _ in rows if stable and name not in _STEADY}
    macros = [(name, {*re.findall(r"\w+", text.lower())}) for name, _, _, text in rows if text]
    while more := {name for name, words in macros if words & moment} - moment:
        moment |= more
    tables = {name for name, kind, _, _ in rows if kind in ("table", "table_macro")}
    return frozenset(moment), frozenset(tables - _OF_ARGUMENTS)


@cache
def _own_functions() -> frozenset[str]:
    """The names of the functions that DuckDB has by itself."""
    rows = query_of("SELECT lower(function_name) FROM duckdb_functions()")
    return frozenset(name for (name,) in rows) | {"!"}  # `5!` is not listed by that name


def _macros_made(folders: Iterable[Path], warehouse: Path) -> frozenset[str]:
    """The names of the macros that were made: those that the warehouse keeps, and those that a
    file of these folders makes, as a hook may do for one run. Such a macro may stand in the place
    of a function of DuckDB's own.

    Not seen: one whose name is worked out as it is made, one that a plugin gives DuckDB as a
    Python function, one that another database keeps and no file here makes, and one whose name
    stands further than _REACH characters behind its `create`."""
    try:
        connection = duckdb.connect(str(warehouse), read_only=True)
    except duckdb.ConnectionException:  # this process holds it open to write
        connection = duckdb.connect(str(warehouse))
    with connection:
        asked = "SELECT function_name FROM duckdb_functions() WHERE NOT internal"
        found = {name.lower() for (name,) in connection.execute(asked).fetchall()}
    for folder in folders:
        for _, path in _under(folder):
            if path.suffix in (".sql", ".yml", ".yaml", ".py"):
                text = path.read_text(encoding="utf-8", errors="replace")
                found.update(_created(text))
    return frozenset(found)


def _created(text: str) -> Iterator[str]:
    """The name of each macro or function that a text makes, without its database and schema."""
    for found in _CREATE.finditer(text):
        words = _words(text[found.end() : found.end() + _REACH])
        kind = next((word for word in words if word not in _BEFORE_MACRO), "")
        if kind in ("macro", "function") and (name := _name(words)):
            yield name


def _words(text: str) -> Iterator[str]:
    """The words, names and marks of a piece of SQL, without blanks and comments. What Jinja puts
    in the place of a name stands as it opens, `{{`."""
    at = 0
    while found := _TOKEN.match(text, at):
        at = found.end()
        if opens := found["open"]:
            closed = text.find(_CLOSES[opens], at)
            if closed < 0:
                return
            at = closed + 2
            if opens == "{{":
                yield opens
        elif found["gap"] is None:
            yield found[0].lower()


def _name(words: Iterator[str]) -> str:
    """The last part of the name that begins these words, or nothing."""
    name, more = "", True  # whether another part of the name may come
    for word in words:
        if word == ".":
            more = True
        elif not more:
            break
        elif name or word not in ("if", "not", "exists"):
            name, more = word, False
    return name.strip("\\\"'")  # a quote of SQL, or one that a text in quotes escapes


def _variables(texts: Iterable[str]) -> set[str]:
    found = (one for text in texts for one in _VARIABLE.finditer(text))
    return {one[1] or one[2] or ANY for one in found}


def _moved(before: Mapping[str, str], now: Mapping[str, str]) -> set[str]:
    return {name for name in before.keys() | now.keys() if before.get(name) != now.get(name)}


def _rests_on(
    project: Path, code: Sequence[Path], environment: Mapping[str, str], also: str
) -> dict[str, str]:
    """What counts for every model: the versions, the files, and what dbt is told beside them."""
    said = {
        name: path.read_text(encoding="utf-8") if (path := project / name).is_file() else ""
        for name in ("dbt_project.yml", "profiles.yml")
    }
    if not code and (found := _FROM_OUTSIDE.search(said["profiles.yml"])):
        raise ValueError(f"profiles.yml has {found[0]} so say in `code` which files that means")
    asked = {one[1] or one[2] or ANY for one in _ENVIRONMENT.finditer("".join(said.values()))}
    told = {
        name: value
        for name, value in environment.items()
        if name in asked or ANY in asked or name == "TZ" or name.startswith("DBT_")
    }
    folders = [project, *_beside(project), Path(covenant.__file__).parent, *code]
    return {
        **{name: _version(name) for name in VERSIONS},
        "files": _hash([_held(folder) for folder in folders]),
        "environment": _hash(told),
        "also": also,
    }


def _beside(project: Path) -> list[Path]:
    """The folders outside the project that dbt_project.yml names, such as `../macros`."""
    said = read_as_dbt(project / "dbt_project.yml") or {}
    named = [v for k, v in said.items() if k.endswith("-paths") or k == "packages-install-path"]
    folders = {project / n for v in named for n in ([v] if isinstance(v, str) else v or [])}
    return sorted(f for f in folders if not f.resolve().is_relative_to(project.resolve()))


def _named(project: Path) -> tuple[set[str], set[str]]:
    """The variables and the environment variables that any file of the project names, switched off
    or not, with those of its packages."""
    texts = [
        path.read_text(encoding="utf-8", errors="replace")
        for folder in (project, *_beside(project))
        for name, path in _under(folder)
        if name.lower().endswith(_RENDERED)
    ]
    found = (one for text in texts for one in _ENVIRONMENT.finditer(text))
    return _variables(texts), {one[1] or one[2] or ANY for one in found}


def _held(at: Path) -> list[tuple[str, str]]:
    """Every file under a folder, with its hash."""
    return sorted((name, _file(path)) for name, path in _under(at))


def _under(at: Path) -> Iterator[tuple[str, Path]]:
    """Every file under a folder, by where it lies in it; links to folders count as what they lead
    to."""
    if at.is_file():
        yield at.name, at
        return
    for folder, below, files in os.walk(at, followlinks=True):
        here = Path(folder).relative_to(at)
        below[:] = [
            n for n in below if n != "__pycache__" and (here / n).as_posix() not in _WRITTEN
        ]
        for name in files:
            if not name.startswith("."):
                yield (here / name).as_posix(), Path(folder) / name


@cache
def _version(name: str) -> str:
    return metadata.version(name)


def _file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _stamp(warehouse: Path) -> list[list[int]]:
    """Whether the file is the one a run left: nobody wrote in it, or put another in its place.
    What is written last may still lie in the file beside it, which DuckDB takes in later."""
    beside = warehouse.with_name(f"{warehouse.name}.wal")
    held = [warehouse.stat(), *([beside.stat()] if beside.exists() else [])]
    return [[one.st_size, one.st_mtime_ns] for one in held]
