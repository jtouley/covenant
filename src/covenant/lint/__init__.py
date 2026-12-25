"""`covenant lint`: the code gates every repository on covenant passes, kept in one place.

Each came from the four repositories' own hooks and CI. A commit hook and CI run the same command,
so they cannot disagree. A repository's settings stay in its pyproject.toml, under each tool's name.

lock            uv.lock matches pyproject.toml
ruff, format    lint and formatting
types           mypy
complexity      no new or worsened function over LIMIT in cognitive complexity
sprawl          no new test-to-test imports, duplicate fixtures or dead code
copies          no new copy-pasted blocks
workflows       actionlint, with shellcheck on every `run:` block, and zizmor: actions pinned to a
                commit, least permissions, no untrusted input in a script
openssf         the files OpenSSF Scorecard looks for: security policy, updates, static analysis
boundary        nothing built here that belongs in covenant, unless an issue there asks for it
contracts       `covenant check`, where there is a covenant.yaml
versions        every changed contract carries the version bump it needs
dead-fixtures   every fixture is used. It collects the whole test suite, so only when named
"""

import os
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from covenant.lint import boundary, complexity, copies, openssf, sprawl
from covenant.lint.base import merge_base_or_none, program
from covenant.project import CONFIG_FILE
from covenant.skills_sync import TARGET as SKILLS
from covenant.versions import git

WORKFLOWS = ".github/workflows"


def _module(*command: str) -> Callable[[Path], int]:
    """A tool of the dev environment, by module, so the one in uv.lock is the one that runs."""

    def run(root: Path) -> int:
        return subprocess.run([sys.executable, "-m", *command], cwd=root, check=False).returncode

    return run


def _lock(root: Path) -> int:
    uv = os.environ.get("UV", "uv")
    return subprocess.run([uv, "lock", "--check"], cwd=root, check=False).returncode


def _workflows(root: Path) -> int:
    if not (root / WORKFLOWS).is_dir():
        print(f"no {WORKFLOWS}")
        return 0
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


def _on_covenant(gate: Callable[[Path], int]) -> Callable[[Path], int]:
    def run(root: Path) -> int:
        if (root / CONFIG_FILE).is_file():
            return gate(root)
        print(f"no {CONFIG_FILE}")
        return 0

    return run


def _versions(root: Path) -> int:
    base = merge_base_or_none(root)
    if base is None:
        print("no earlier commit to compare with")
        return 0
    return _module("covenant", "versions", "--base", base)(root)


def _holds_python(root: Path) -> bool:
    """Whether Git has any Python here that is the project's own."""
    listed = git(root, "ls-files", "--cached", "--others", "--exclude-standard", "*.py")
    return any(not name.startswith(SKILLS) for name in listed.decode().splitlines())


def _python(gate: Callable[[Path], int]) -> Callable[[Path], int]:
    """A project can be contracts alone; mypy and jscpd fail on having nothing to read."""

    def run(root: Path) -> int:
        if _holds_python(root):
            return gate(root)
        print("no Python")
        return 0

    return run


GATES: dict[str, Callable[[Path], int]] = {
    "lock": _lock,
    "ruff": _module("ruff", "check", "."),
    "format": _module("ruff", "format", "--check", "."),
    "types": _python(_module("mypy")),
    "complexity": _python(complexity.run),
    "sprawl": _python(sprawl.run),
    "copies": _python(copies.run),
    "workflows": _workflows,
    "openssf": openssf.run,
    "boundary": _on_covenant(boundary.run),
    "contracts": _on_covenant(_module("covenant", "check")),
    "versions": _on_covenant(_versions),
    "dead-fixtures": sprawl.run_dead_fixtures,
}
ON_REQUEST = {"dead-fixtures"}


def fix(root: Path) -> None:
    """What needs no thought: ruff's own fixes, and baseline entries that are fixed already."""
    for command in (("check", "--fix", "--quiet", "."), ("format", "--quiet", ".")):
        subprocess.run([sys.executable, "-m", "ruff", *command], cwd=root, check=False)
    sprawl.update(root, accept_new=False)
    copies.update(root, accept_new=False)


def accept_new(root: Path) -> None:
    """Add today's findings to the baselines, printing each: say why in the pull request."""
    sprawl.update(root, accept_new=True)
    copies.update(root, accept_new=True)


def run(root: Path, names: list[str]) -> int:
    """Run the gates side by side, each in a process of its own, and print them in order."""
    if unknown := set(names) - set(GATES):
        raise ValueError(
            f"no gate is named {', '.join(sorted(unknown))}; there are {', '.join(GATES)}"
        )
    if len(names) == 1:
        return GATES[names[0]](root)
    chosen = names or [name for name in GATES if name not in ON_REQUEST]

    def one(name: str) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, "-m", "covenant", "--root", str(root), "lint", name]
        return subprocess.run(command, capture_output=True, text=True, check=False)

    with ThreadPoolExecutor(max_workers=os.cpu_count()) as pool:
        done = dict(zip(chosen, pool.map(one, chosen), strict=True))
    for name, result in done.items():
        print(f"{'ok  ' if result.returncode == 0 else 'FAIL'} {name}")
        if result.returncode:
            print((result.stdout + result.stderr).rstrip())
    failed = [name for name, result in done.items() if result.returncode]
    if failed:
        print(f"\n{len(failed)} of {len(done)} gates failed: {', '.join(failed)}")
    return int(bool(failed))
