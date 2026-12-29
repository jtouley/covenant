"""The `sql` gate: what sqlfluff finds, and what covenant does (sqlrules.py, sqlforms.py).

One configuration of sqlfluff lies beside this file, and no `.sqlfluff` is read: one layout is
worth more than a good one, and what a repository sets differently would need its reason. dbt is
not asked to compile either, for that takes a warehouse with every seed in it; sqlread.py renders a
model with what only a build knows left standing for itself.

A kind of finding is an error, or a warning up to a day that covenant.yaml gives. There is no
baseline: a model that may break a rule is named there, with the reason.
"""

import datetime as dt
import logging
import os
import re
from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from functools import cache
from multiprocessing import get_context
from pathlib import Path
from typing import Any

from covenant.generate import is_generated
from covenant.lint.base import configs, note, root_of, skip
from covenant.project import SQL_KINDS, Project, SqlKind, WarnUntil
from covenant.sqllayout import said
from covenant.sqlread import Reader
from covenant.sqlrules import Finding, Judge

Fault = tuple[str, str, int, str]  # the model, the rule's code, the line and what sqlfluff says
CONFIG = Path(__file__).with_name("sqlfluff.cfg")
# Rules that write the same query in another way. covenant still compares what DuckDB reads before
# and after, and leaves a file as it was where that differs. A long line is broken by a person.
FIXED = tuple(
    "AL01 AL02 AM03 AM05 CP01 CP03 CP04 CP05 CV01 CV06 CV11 JJ01 LT01 LT02 LT03 LT04 LT06 LT07 "
    "LT10 LT11 LT12 LT13 LT15 ST12".split()
)
# A generated line is as long as its contract's expression.
_NOT_GENERATED = "LT05"
_UNREAD = frozenset({"PRS", "LXR", "TMP"})
_RULES = re.compile(r"^rules = (.*)$", re.MULTILINE)
_DIRECTIVE = re.compile(r"^\s*--\s*sqlfluff:", re.MULTILINE)
_DAYS = 30


@cache
def _linter(
    root: Path, config: Path | None = None, rules: tuple[str, ...] = ()
) -> tuple[Project, Any]:
    """sqlfluff's linter with covenant's rules, and with covenant's reading of a template."""
    project = Project.load(root, config)
    from sqlfluff.core import FluffConfig, Linter, SQLTemplaterError
    from sqlfluff.core.templaters import JinjaTemplater, TemplatedFile

    reader = Reader(project.dbt_dir, project.relative)

    class Templater(JinjaTemplater):
        def construct_render_func(self, fname: Any = None, config: Any = None) -> Any:
            # A function, which a copy holds as it is; a method is copied with the whole reader.
            return reader.env, {}, lambda text: reader.rendered(text)

        def process(
            self, *, in_str: str, fname: str, config: Any = None, formatter: Any = None
        ) -> tuple[Any, list[Any]]:
            try:
                reader.takes(in_str)
                _, _, render = self.construct_render_func()
                raw, sliced, out = self.slice_file(in_str, render_func=render, config=config)
                return TemplatedFile(in_str, fname, out, sliced, raw), []
            except Exception as exc:  # a template may raise what it likes
                raise SQLTemplaterError(str(exc)) from exc

    text = CONFIG.read_text(encoding="utf-8")
    chosen = rules or [*_RULES.findall(text)[0].split(","), *project.config.sql.more_rules]
    settings = FluffConfig.from_string(text, overrides={"rules": ",".join(dict.fromkeys(chosen))})
    linter = Linter(config=settings)
    linter.templater = Templater()
    # It warns of a templater that no configuration names.
    logging.getLogger("sqlfluff.linter").setLevel(logging.ERROR)
    return project, linter


def _lint(root: Path, name: str, config: Path | None = None) -> list[Fault]:
    """The faults of one file. One that sqlfluff breaks on is unread, and the rest are judged."""
    project, linter = _linter(root, config)
    path = project.models_dir / name
    try:
        found = linter.lint_string(path.read_text(encoding="utf-8"), fname=path.name)
    except Exception as exc:  # noqa: BLE001 - whatever sqlfluff raises
        return [(path.stem, "TMP", 1, f"{type(exc).__name__}: {exc}")]
    faults = found.get_violations()
    if found.templated_file is None and not faults:
        return [(path.stem, "TMP", 1, "it was not rendered")]
    return [
        (path.stem, fault.rule_code(), fault.line_no, fault.desc())
        for fault in faults
        if not (fault.rule_code() == _NOT_GENERATED and is_generated(path))
    ]


def _models(project: Project) -> list[str]:
    folder = project.models_dir
    return sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*.sql"))


def _each[T](
    does: Callable[[Path, str, Path | None], T], project: Project, names: list[str]
) -> Iterator[tuple[str, T]]:
    """Files side by side, each process a new one: DuckDB does not outlive a fork."""
    workers = max(min(4, os.cpu_count() or 1, len(names) // 4), 1)
    with ProcessPoolExecutor(workers, mp_context=get_context("spawn")) as pool:
        roots, of = [project.root] * len(names), [project.config_path] * len(names)
        done = pool.map(does, roots, names, of, chunksize=4)
        yield from zip(names, done, strict=True)


def _faults(project: Project) -> Iterator[tuple[str, Fault]]:
    for name, faults in _each(_lint, project, _models(project)):
        for fault in faults:
            yield project.relative(project.models_dir / name), fault


def _sqlfluff(project: Project) -> tuple[list[Finding], set[str]]:
    """What sqlfluff finds, one line for each rule a model breaks, and the files it cannot read."""
    lines: dict[tuple[str, str, str, str], list[int]] = {}
    unread = set()
    for where, (model, code, line, text) in _faults(project):
        if code in _UNREAD:
            unread.add(where)
        else:
            lines.setdefault((where, model, code, _general(code, text)), []).append(line)
    found = [
        Finding("sqlfluff", model, f"{where}:{_listed(at)}: {text} ({code})", code)
        for (where, model, code, text), at in lines.items()
    ]
    return found, unread


def _general(code: str, text: str) -> str:
    """What sqlfluff says, less what is of one line alone."""
    if code == "LT02":
        return "Expected another indent or line break."
    return re.sub(r"\s*\(\d+ > (\d+)\)", "", text)


def _listed(lines: list[int]) -> str:
    at = sorted(set(lines))
    return ",".join(map(str, at[:8])) + (f" and {len(at) - 8} more" if len(at) > 8 else "")


def _directives(project: Project) -> list[str]:
    return [
        f"{project.relative(path)} sets sqlfluff itself: name an exception under sql: exceptions "
        "in covenant.yaml, with the reason"
        for path in sorted(project.models_dir.rglob("*.sql"))
        if _DIRECTIVE.search(path.read_text(encoding="utf-8"))
    ]


def _how_to_warn(kinds: list[SqlKind], today: dt.date) -> str:
    until = today + dt.timedelta(days=_DAYS)
    levels = ", ".join(f"{kind}: {{warn_until: {until}}}" for kind in kinds)
    return (
        "\nA repository that takes this gate up can have these as warnings up to a day, after "
        f"which they are errors. In covenant.yaml:\nsql:\n  levels: {{{levels}}}"
    )


def _notes(judge: Judge, unread: set[str]) -> None:
    """What the gate let through, or could not look at."""
    if judge.faults:
        note("the contracts have faults, so what they say is not judged: see `covenant check`")
    for where in judge.unsaid:
        note(f"{where} is no SQL, and is not judged: see `covenant check`")
    if judge.unknown:
        named = ", ".join(judge.unknown)
        note(f"not judged, for only a build knows what they write: macros {named}")
    for where, lines in judge.unseen.items():
        note(
            f"of {where} nothing reads line {_listed(lines)}: it is in no model, and in no macro "
            "that is SQL by itself or that a model calls, with variables set or without. It is not "
            "judged; if no build needs it, take it out"
        )
    for where in judge.half:
        note(f"of {where} only one reading is SQL: with its variables set, or without them")
    for where in sorted(unread - set(judge.unread)):
        note(f"sqlfluff cannot read all of {where}, which DuckDB can, and judges what it can")


def _say(kind: SqlKind, found: list[Finding], fails: bool, given: object) -> None:
    mark = "FAIL" if fails else "WARN"
    print("".join(f"{mark} {finding}\n" for finding in found), end="")
    if found and not fails:
        note(f"{len(found)} of {kind} are warnings; `covenant lint sql` lists them")
    if not found and isinstance(given, WarnUntil):
        note(f"{kind} finds nothing any more: take it out of sql: levels in covenant.yaml")


def run(root: Path, config: Path | None = None, today: dt.date | None = None) -> int:
    project = Project.load(root, config)
    if not any(project.models_dir.rglob("*.sql")):
        return skip("no dbt model in SQL")
    today = today or dt.datetime.now(dt.UTC).date()
    rules = project.config.sql
    # Side by side, for sqlfluff works in processes of its own.
    with ThreadPoolExecutor(1) as beside:
        asked = beside.submit(_sqlfluff, project)
        judge = Judge(project)
        found = judge.findings()
        by_fluff, unread = asked.result()
    found += judge.excused(by_fluff)
    broken = []
    for kind in SQL_KINDS:
        these = [finding for finding in found if finding.kind == kind]
        fails = not rules.warns(kind, today)
        _say(kind, these, fails, rules.levels.get(kind))
        broken += [kind] if these and fails else []
    problems = [*judge.idle(), *_directives(project)]
    problems += [f"{where} cannot be read as SQL: {why}" for where, why in judge.unread.items()]
    print("".join(f"FAIL {text}\n" for text in problems), end="")
    _notes(judge, unread)
    if broken:
        print(_how_to_warn(broken, today))
    return int(bool(problems or broken))


# ------------------------------------------------------------------------------ --fix


def _gives(project: Project, path: Path) -> list[Any]:
    """What a model says in each reading, however it is laid out."""
    return [said(read.tree) for read in Reader(project.dbt_dir, project.relative).model(path)]


def _fix(root: Path, name: str, config: Path | None = None) -> bool:
    """Lay one file out, or leave it as it was where DuckDB would read another query."""
    project, linter = _linter(root, config, FIXED)
    path = project.models_dir / name
    before = path.read_text(encoding="utf-8")
    try:
        done = linter.lint_string(before, fname=path.name, fix=True)
    except Exception:  # noqa: BLE001 - whatever sqlfluff raises; the gate names the file
        return True
    # Where sqlfluff cannot read the whole of a file, it lays out the rest by guesswork.
    unread = any(fault.rule_code() in _UNREAD for fault in done.get_violations())
    unread = unread or done.templated_file is None
    after = before if unread else done.fix_string()[0]
    if after == before:
        return True
    read = _gives(project, path)
    path.write_text(after, encoding="utf-8")
    if read and _gives(project, path) == read:
        return True
    path.write_text(before, encoding="utf-8")
    return False


def fix(root: Path) -> None:
    """Let sqlfluff lay out the models written by hand. What a query gives stays as it was."""
    for config in configs(root):
        _fix_all(Project.load(root_of(root, config), config))


def _fix_all(project: Project) -> None:
    names = [name for name in _models(project) if not is_generated(project.models_dir / name)]
    for name, done in _each(_fix, project, names):
        if not done:
            note(f"{name} is as it was: laid out anew, DuckDB would read another query")
