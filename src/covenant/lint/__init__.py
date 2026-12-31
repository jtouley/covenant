"""`covenant lint`: the code gates every repository on covenant passes, kept in one place.

Each came from the four repositories' own hooks and CI. A commit hook and CI run the same command,
so they cannot disagree. A repository's settings stay in its pyproject.toml, under each tool's name.

lock            uv.lock matches pyproject.toml
ruff, format    lint and formatting
types           mypy
complexity      no new or worsened function over LIMIT in cognitive complexity
sprawl          no new test-to-test imports, duplicate fixtures or dead code
numbers         contract numbers are rendered by the shared threshold policy
copies          no new copy-pasted blocks
workflows       actionlint, with shellcheck on every `run:` block, and zizmor: actions pinned to a
                commit, least permissions, no untrusted input in a script
openssf         the files OpenSSF Scorecard looks for: security policy, updates, static analysis,
                in a repository on GitHub
boundary        nothing built here that belongs in covenant, unless an issue there asks for it
contracts       `covenant check`, where there is a covenant.yaml. This gate, sql and versions judge
                each covenant.yaml of the repository, one for each dbt project. Its paths start in
                its own folder where they are there, or else in the repository's root
sql             dbt's models in SQL: one layout (sqlfluff), one form for each thing, no query or
                rule in two places, no queries stacked (in dbt's tests either), none by hand that
                is no algorithm
versions        every changed contract carries the version bump it needs
dead-fixtures   every fixture is used. It collects the whole test suite, so only when named

A gate with nothing to judge is `skipped`, with the reason, and not `ok`. What a gate lets through
because someone said so (an ignore comment, a finding added to a baseline) is noted under its `ok`.
"""

import os
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

from covenant.lint import boundary, complexity, copies, numbers, openssf, sprawl, sql
from covenant.lint.base import (
    NOTE,
    SKIPPED,
    configs,
    merge_base_or_none,
    program,
    root_of,
    skip,
)
from covenant.project import CONFIG_FILE
from covenant.skills_sync import TARGET as SKILLS
from covenant.versions import listed

WORKFLOWS = ".github/workflows"
Gate = Callable[[Path], int]


def _module(*command: str) -> Gate:
    """A tool of the dev environment, by module, so the one in uv.lock is the one that runs."""

    def run(root: Path) -> int:
        return subprocess.run([sys.executable, "-m", *command], cwd=root, check=False).returncode

    return run


def _lock(root: Path) -> int:
    uv = os.environ.get("UV", "uv")
    return subprocess.run([uv, "lock", "--check"], cwd=root, check=False).returncode


def _types(root: Path) -> int:
    """mypy, which fails when its settings leave it no file: where the only Python is tests, say."""
    command = [sys.executable, "-m", "mypy"]
    done = subprocess.run(command, cwd=root, capture_output=True, text=True, check=False)
    said = done.stdout + done.stderr
    if done.returncode and "There are no .py[i] files" in said:
        return skip("[tool.mypy] leaves no file to check")
    print(said, end="")
    return done.returncode


def _workflows(root: Path) -> int:
    if not (root / WORKFLOWS).is_dir():
        return skip(f"no {WORKFLOWS}")
    # actionlint skips its shell checks without a word when it cannot find shellcheck, so that is
    # looked for here, and a missing one fails.
    correct = [program("actionlint"), "-shellcheck", program("shellcheck")]
    # Offline: what it finds depends on the commit alone, not on the day. The default persona lets
    # `permissions: write-all` pass; the pedantic one does not, and below low there is only style.
    safe = [program("zizmor"), "--offline", "--quiet", "--format=plain"]
    safe += ["--persona=pedantic", "--min-severity=low"]
    done = [
        subprocess.run(command, cwd=root, check=False).returncode
        for command in (correct, [*safe, ".github"])
    ]
    return max(map(abs, done))


def _on_covenant(gate: Gate) -> Gate:
    def run(root: Path) -> int:
        return gate(root) if (root / CONFIG_FILE).is_file() else skip(f"no {CONFIG_FILE}")

    return run


def _check(root: Path, config: Path) -> int:
    return _module("covenant", "--config", str(config), "check")(root)


def _versions(root: Path, config: Path) -> int:
    base = merge_base_or_none(root)
    if base is None:
        return skip("no earlier commit to compare with")
    return _module("covenant", "--config", str(config), "versions", "--base", base)(root)


# The gates that judge one dbt project, by its covenant.yaml.
OF_PROJECT: dict[str, Callable[[Path, Path], int]] = {
    "contracts": _check,
    "sql": sql.run,
    "versions": _versions,
}


def _told(where: str, result: subprocess.CompletedProcess[str]) -> str:
    """What a gate says of one project of several, each line that a full run shows with its name."""
    said = []
    for line in (result.stdout + result.stderr).splitlines():
        if line.startswith(SKIPPED):
            said.append(f"{NOTE}{where}: skipped, {line.removeprefix(SKIPPED)}")
        elif line.startswith(NOTE):
            said.append(f"{NOTE}{where}: {line.removeprefix(NOTE)}")
        else:
            said.append(line)
    if result.returncode:
        said.insert(0, f"{where}:")
    return "\n".join(said)


def _each_project(name: str) -> Gate:
    """The gate on every dbt project of the repository, each in a process of its own."""

    def run(root: Path) -> int:
        found = configs(root)
        if len(found) < 2:
            return run_on(root, found[0], [name]) if found else skip(f"no {CONFIG_FILE}")

        def one(config: Path) -> subprocess.CompletedProcess[str]:
            command = [sys.executable, "-m", "covenant", "--root", str(root)]
            command += ["--config", str(config), "lint", name]
            return subprocess.run(command, capture_output=True, text=True, check=False)

        with ThreadPoolExecutor(max_workers=2) as pool:
            done = list(zip(found, pool.map(one, found), strict=True))
        for config, result in done:
            if said := _told(config.relative_to(root).as_posix(), result):
                print(said)
        return int(any(result.returncode for _, result in done))

    return run


def _holds_python(root: Path) -> bool:
    """Whether Git has any Python here that is the project's own."""
    found = listed(root, "ls-files", "--cached", "--others", "--exclude-standard", "*.py")
    return any(not name.startswith(SKILLS) for name in found)


def _python(gate: Gate) -> Gate:
    """A project can be contracts alone; mypy and jscpd fail on having nothing to read."""

    def run(root: Path) -> int:
        return gate(root) if _holds_python(root) else skip("no Python")

    return run


GATES: dict[str, Gate] = {
    "lock": _lock,
    "ruff": _module("ruff", "check", "."),
    "format": _module("ruff", "format", "--check", "."),
    "types": _python(_types),
    "complexity": _python(complexity.run),
    "sprawl": _python(sprawl.run),
    "numbers": numbers.run,
    "copies": _python(copies.run),
    "workflows": _workflows,
    "openssf": openssf.run,
    "boundary": _on_covenant(boundary.run),
    **{name: _each_project(name) for name in OF_PROJECT},
    "dead-fixtures": sprawl.run_dead_fixtures,
}
ON_REQUEST = {"dead-fixtures"}


def _ruff(*command: str) -> Callable[[Path], None]:
    def run(root: Path) -> None:
        subprocess.run([sys.executable, "-m", "ruff", *command], cwd=root, check=False)

    return run


def _words(root: Path) -> None:
    from covenant import roads

    for config in configs(root):
        roads.fix(root_of(root, config), config)


# What --fix does for a gate and needs no thought: ruff's own fixes, sqlfluff's that leave a query
# as it was, and baseline entries that are fixed already. A contract that says a thing otherwise
# needs its new version, so `contracts` is fixed only when it is named.
FIXES: dict[str, Callable[[Path], None]] = {
    "ruff": _ruff("check", "--fix", "--quiet", "."),
    "format": _ruff("format", "--quiet", "."),
    "sprawl": partial(sprawl.update, accept_new=False, only=sprawl.FAST),
    "dead-fixtures": partial(sprawl.update, accept_new=False, only=sprawl.SLOW),
    "copies": partial(copies.update, accept_new=False),
    "contracts": _words,
    "sql": sql.fix,
}
# What --accept-new does: add today's findings to a baseline, printing each. Say why in the pull
# request.
ACCEPTS: dict[str, Callable[[Path], None]] = {
    "sprawl": partial(sprawl.update, accept_new=True, only=sprawl.FAST),
    "dead-fixtures": partial(sprawl.update, accept_new=True, only=sprawl.SLOW),
    "copies": partial(copies.update, accept_new=True),
}


def prepare(root: Path, names: list[str], fix: bool, accept_new: bool) -> None:
    """--fix and --accept-new, for the gates named or for all. The fixes go first, so what is
    accepted is only what they leave."""
    _known(names)
    asked = {"--fix": FIXES} if fix else {}
    asked |= {"--accept-new": ACCEPTS} if accept_new else {}
    for option, does in asked.items():
        if names and not set(names) & set(does):
            raise ValueError(
                f"{option} does nothing for {', '.join(names)}; it is for {', '.join(does)}"
            )
    for does in asked.values():
        for name in names or does.keys() - {"contracts"}:
            if name in does:
                does[name](root)


def _known(names: list[str]) -> None:
    if unknown := set(names) - set(GATES):
        raise ValueError(
            f"no gate is named {', '.join(sorted(unknown))}; there are {', '.join(GATES)}"
        )


def _said(name: str, result: subprocess.CompletedProcess[str]) -> str:
    """A gate's lines in a full run: all it said when it failed, else its reason or its notes."""
    if result.returncode:
        return f"FAIL {name}\n{(result.stdout + result.stderr).rstrip()}"
    lines = result.stdout.splitlines()
    for line in lines:
        if line.startswith(SKIPPED):
            return f"skipped {name}: {line.removeprefix(SKIPPED)}"
    notes = [f"     {line}" for line in lines if line.startswith(NOTE)]
    return "\n".join([f"ok   {name}", *notes])


def run_on(root: Path, config: Path, names: list[str]) -> int:
    """The gates named, on one dbt project alone."""
    if not names or set(names) - set(OF_PROJECT):
        raise ValueError(f"--config goes with these gates, by name: {', '.join(OF_PROJECT)}")
    own = root_of(root, config)
    return max([OF_PROJECT[name](own, config.resolve()) for name in names])


def run(root: Path, names: list[str]) -> int:
    """Run the gates side by side, each in a process of its own, and print them in order."""
    _known(names)
    if len(names) == 1:
        return GATES[names[0]](root)
    chosen = names or [name for name in GATES if name not in ON_REQUEST]

    def one(name: str) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, "-m", "covenant", "--root", str(root), "lint", name]
        return subprocess.run(command, capture_output=True, text=True, check=False)

    with ThreadPoolExecutor(max_workers=os.cpu_count()) as pool:
        done = dict(zip(chosen, pool.map(one, chosen), strict=True))
    print("\n".join(_said(name, result) for name, result in done.items()))
    failed = [name for name, result in done.items() if result.returncode]
    if failed:
        print(f"\n{len(failed)} of {len(done)} gates failed: {', '.join(failed)}")
    return int(bool(failed))
