"""The contract-version check (`covenant versions --base <ref>`).

It compares the working tree with the merge base of HEAD and --base, and fails when:

  - a contract file changed without a higher version, or with a bump smaller than its most
    severe change class allows (changes.py, change_classes.yaml);
  - a contract was deleted, or renamed (its id now lives in another file);
  - the contracts or data products no longer load, which is how a product port naming a
    contract's old version shows up (products.py).

A contract new since the base passes. Every change is classified with the working tree's
change-class config and the base's, so a change to the config never relaxes the rules it is
judged by.

From QuantFlux's contract_check.py, itself ported from health-data-registry's.
"""

import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from covenant.changes import (
    CONFIG,
    ChangeConfig,
    classify,
    load_config,
    parse_config,
    problems,
)
from covenant.contracts import load_tables
from covenant.products import load_products
from covenant.project import Project


class GitError(RuntimeError):
    """git failed; the check fails closed."""


def git(root: Path, *args: str) -> bytes:
    """git's output, without git's own variables: inside a hook GIT_DIR and the
    like would override `git -C <root>`."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(  # noqa: S603 - fixed commands; a ref is resolved first
        ["git", "-C", str(root), *args],  # noqa: S607 - git is wherever PATH has it
        capture_output=True,
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        error = proc.stderr.decode("utf-8", "replace").strip()[:300]
        raise GitError(f"git {args[0]} failed: {error}")
    return proc.stdout


def merge_base(root: Path, ref: str) -> str:
    """Where this tree and `ref` parted. During a merge, where the merge commit will have:
    else a branch that takes in main is blamed for what main changed."""
    # The ^{commit} suffix means no ref, whatever it starts with, reads as an option.
    commit = git(root, "rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
    merging = Path(git(root, "rev-parse", "--absolute-git-dir").decode().strip()) / "MERGE_HEAD"
    taken_in = merging.read_text().split() if merging.is_file() else []
    # With more than two commits, git takes the base of the first and a merge of all the others.
    return git(root, "merge-base", commit, "HEAD", *taken_in).decode().strip()


def show(root: Path, commit: str, path: str) -> bytes | None:
    """A file's bytes at a commit; None when the commit has no such file. A git
    failure raises, so an error is never read as 'not there'."""
    if not git(root, "ls-tree", commit, "--", path).strip():
        return None
    return git(root, "show", f"{commit}:{path}")


def changed_files(root: Path, commit: str) -> list[tuple[str, str]]:
    """(status letter, path) for every file that differs between `commit` and
    the working tree, files git does not track yet included (as added)."""
    out = git(root, "diff", "--name-status", "--no-renames", commit).decode()
    found = []
    for line in out.splitlines():
        status, _, name = line.partition("\t")
        if name:
            found.append((status[:1], name))
    untracked = git(root, "ls-files", "--others", "--exclude-standard").decode()
    return found + [("A", name) for name in untracked.splitlines() if name]


def _doc(data: bytes | None) -> dict[str, Any]:
    doc = yaml.safe_load(data.decode("utf-8")) if data else None
    return dict(doc) if isinstance(doc, Mapping) else {}


Is = Callable[[str], bool]


def contract_matcher(project: Project) -> Is:
    """Whether a path of the repository is one of the project's contracts."""
    prefix = PurePosixPath(project.root.relative_to(top(project.root)).as_posix())
    patterns = [_glob((prefix / pattern).as_posix()) for pattern in project.config.contracts]
    return lambda path: any(p.fullmatch(path) for p in patterns)


def _glob(pattern: str) -> re.Pattern[str]:
    """A path pattern as Path.glob reads it: * within one folder, **/ over any."""
    parts = re.split(r"(\*\*/|\*|\?)", pattern)
    means = {"**/": "(?:.*/)?", "*": "[^/]*", "?": "[^/]"}
    return re.compile("".join(means.get(p, re.escape(p)) for p in parts))


def top(root: Path) -> Path:
    """The checkout that holds the project, which need not be its root."""
    return Path(git(root, "rev-parse", "--show-toplevel").decode().strip()).resolve()


def configs(project: Project, base: str) -> list[ChangeConfig]:
    """The working tree's change-class config, and the base's when it has one."""
    out = [load_config(project.root)]
    root = top(project.root)
    where = (project.root / CONFIG).relative_to(root).as_posix()
    old = show(root, base, where)
    if old is not None:
        out.append(parse_config(yaml.safe_load(old.decode("utf-8"))))
    return out


def _removed(
    root: Path, base: str, changed: Sequence[tuple[str, str]], is_contract: Is
) -> list[str]:
    """Each contract file the base has and the working tree does not."""
    added = {
        str(_doc((root / p).read_bytes()).get("id") or ""): p
        for s, p in changed
        if s == "A" and is_contract(p)
    }
    found = []
    for status, path in changed:
        if status != "D" or not is_contract(path):
            continue
        cid = str(_doc(show(root, base, path)).get("id") or "")
        if cid and cid in added:
            found.append(
                f"{cid}: the contract was renamed from {path} to {added[cid]}; "
                "a contract keeps its file, so its history and version stay with it"
            )
        else:
            found.append(
                f"{cid or path}: the contract was deleted ({path}); everything "
                "built from it loses its contract"
            )
    return found


def _loading_problems(project: Project) -> list[str]:
    """Why the contracts or products do not load, a stale product port included."""
    try:
        load_products(project, load_tables(project))
    except (OSError, ValueError, KeyError, yaml.YAMLError) as e:
        return [f"the contracts and data products do not load: {e}"]
    return []


def check(project: Project, base: str) -> list[str]:
    """Every problem with the contract changes since the merge base with `base`."""
    root, is_contract = top(project.root), contract_matcher(project)
    commit = merge_base(root, base)
    rules = configs(project, commit)
    changed = changed_files(root, commit)
    found = _removed(root, commit, changed, is_contract)
    for status, path in sorted(changed):
        if status != "M" or not is_contract(path):
            continue
        old, new = _doc(show(root, commit, path)), _doc((root / path).read_bytes())
        for config in rules:
            for line in problems(classify(old, new, config), config):
                if line not in found:
                    found.append(line)
    return found + _loading_problems(project)
