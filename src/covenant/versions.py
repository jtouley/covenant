"""The contract-version check (`covenant versions --base <ref>`).

It compares the working tree with the merge base of HEAD and --base, and fails when:

  - a contract file changed without a higher version, or with a bump smaller than its most
    severe change class needs (changes.py, change_classes.yaml), or its version went down;
  - a contract was deleted, renamed (its id now lives in another file), or left out of
    `contracts:` in covenant.yaml;
  - the contracts or data products no longer load, which is how a product port naming a
    contract's old version shows up (products.py).

A contract new since the base passes. What counts as a contract, and the class of each change,
are read from the working tree and from the base, and whatever either finds counts: a change
never relaxes the rules it is judged by.

From QuantFlux's contract_check.py, itself ported from health-data-registry's.
"""

import os
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from glob import translate
from pathlib import Path
from posixpath import normpath
from typing import Any

import yaml

from covenant import handed_on
from covenant.changes import (
    CONFIG,
    PACKAGED,
    ChangeConfig,
    classify,
    load_config,
    parse_config,
    problems,
    with_metadata,
)
from covenant.contracts import load_tables, may_be_metadata
from covenant.products import load_products
from covenant.project import CONFIG_FILE, Config, Project, parse_yaml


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


def listed(root: Path, command: str, *args: str) -> list[str]:
    """What a git command lists. With -z, for without it git quotes and escapes every name that is
    not plain ASCII, and such a name is that of no file."""
    return [os.fsdecode(name) for name in git(root, command, "-z", *args).split(b"\0") if name]


def merge_base(root: Path, ref: str) -> str:
    """Where this tree and `ref` parted. During a merge, where the merge commit will have:
    else a branch that takes in main is blamed for what main changed."""
    try:
        # The ^{commit} suffix means no ref, whatever it starts with, reads as an option.
        commit = git(root, "rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
    except GitError as exc:
        raise GitError(f"no commit here is named {ref} ({exc}); fetch it, or name another") from exc
    merging = Path(git(root, "rev-parse", "--absolute-git-dir").decode().strip()) / "MERGE_HEAD"
    taken_in = merging.read_text().split() if merging.is_file() else []
    try:
        # With more than two commits, git takes the base of the first and a merge of all the others.
        return git(root, "merge-base", commit, "HEAD", *taken_in).decode().strip()
    except GitError as exc:
        raise GitError(
            f"this checkout and {ref} have no commit in common; if it is a shallow one, "
            "git fetch --unshallow brings the rest"
        ) from exc


def show(root: Path, commit: str, path: str) -> bytes | None:
    """A file's bytes at a commit; None when the commit has no such file. A git
    failure raises, so an error is never read as 'not there'."""
    if not git(root, "ls-tree", commit, "--", path).strip():
        return None
    return git(root, "show", f"{commit}:{path}")


def changed_files(root: Path, commit: str) -> list[tuple[str, str]]:
    """(status letter, path) for every file that differs between `commit` and
    the working tree, files git does not track yet included (as added)."""
    out = listed(root, "diff", "--name-status", "--no-renames", commit)
    untracked = listed(root, "ls-files", "--others", "--exclude-standard")
    return [*zip(out[::2], out[1::2], strict=True), *(("A", name) for name in untracked)]


def _doc(data: bytes, name: str) -> dict[str, Any]:
    try:
        doc = parse_yaml(data.decode("utf-8"), name)
    except UnicodeDecodeError as exc:
        raise ValueError(f"{name} is not UTF-8 text: {exc.reason} at byte {exc.start}") from None
    return dict(doc) if isinstance(doc, Mapping) else {}


def _earlier(root: Path, commit: str, path: str) -> dict[str, Any]:
    """A file at the base; empty when it was not there. One that is refused today may have been
    read then, such as one that repeats a key, and it must not stop the change that mends it."""
    data = show(root, commit, path) or b""
    try:
        return _doc(data, path)
    except ValueError:
        try:
            doc = yaml.safe_load(data)
        except (yaml.YAMLError, UnicodeDecodeError):
            doc = None  # nothing was ever built from it
        return dict(doc) if isinstance(doc, Mapping) else {}


Is = Callable[[str], bool]


def _matcher(project: Project, patterns: Iterable[str]) -> Is:
    """Whether a path of the repository is one that the project's patterns name."""
    prefix = project.root.relative_to(top(project.root)).as_posix()
    read = [_glob(normpath(f"{prefix}/{pattern}")) for pattern in patterns]
    return lambda path: any(p.match(path) for p in read)


def _glob(pattern: str) -> re.Pattern[str]:
    """A path pattern as Path.glob reads it: * within one folder, **/ over any."""
    return re.compile(translate(pattern, recursive=True, include_hidden=True, seps="/"))


def _base_settings(project: Project, root: Path, commit: str) -> dict[str, Any]:
    """covenant.yaml at the base; empty when it had none."""
    path = (project.config_path or project.root / CONFIG_FILE).resolve()
    if not path.is_relative_to(root):
        return {}
    return _earlier(root, commit, path.relative_to(root).as_posix())


def _base_patterns(config: Mapping[str, Any]) -> list[str]:
    """What named the contracts at the base; nothing when it had no covenant.yaml."""
    default = Config.model_fields["contracts"].default if config else []
    return [str(pattern) for pattern in config.get("contracts") or default]


def top(root: Path) -> Path:
    """The checkout that holds the project, which need not be its root."""
    return Path(git(root, "rev-parse", "--show-toplevel").decode().strip()).resolve()


def configs(project: Project, base: str) -> list[ChangeConfig]:
    """The change classes of the working tree, and those the base was judged by: its own, or
    covenant's when it had none. Each with the metadata_properties of its own covenant.yaml."""
    root = top(project.root)
    where = (project.root / CONFIG).relative_to(root).as_posix()
    old = show(root, base, where)
    before = load_config(PACKAGED.parent) if old is None else parse_config(_doc(old, where))
    named = _base_settings(project, root, base).get("metadata_properties") or []
    now = load_config(project.root)
    return [
        with_metadata(now, project.config.metadata_properties),
        with_metadata(before, filter(may_be_metadata, map(str, named))),
    ]


def _removed(
    root: Path, base: str, changed: Sequence[tuple[str, str]], is_contract: Is
) -> list[str]:
    """Each contract file the base has and the working tree does not."""
    added = {
        str(_doc((root / p).read_bytes(), p).get("id") or ""): p
        for s, p in changed
        if s == "A" and is_contract(p)
    }
    found = []
    for status, path in changed:
        if status != "D" or not is_contract(path):
            continue
        cid = str(_earlier(root, base, path).get("id") or "")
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


def _links(project: Project) -> list[str]:
    """Each contract that is another file by a link: a change to that one shows under its name."""
    return [
        f"{path.relative_to(project.root)} is a link; make it a file, or its changes go unseen"
        for path in project.contract_paths()
        if Path(normpath(path)) != path.resolve()
    ]


def _left_out(root: Path, commit: str, now: Is, before: Is) -> list[str]:
    """Each contract whose file is still there, though covenant.yaml no longer names it."""
    return [
        f"{path}: {CONFIG_FILE} no longer names this contract under contracts:; everything "
        "built from it loses its contract"
        for path in listed(root, "ls-tree", "-r", "--name-only", commit)
        if before(path) and not now(path) and (root / path).is_file()
    ]


def _loading_problems(project: Project) -> list[str]:
    """Why the contracts or products do not load, a stale product port included."""
    try:
        load_products(project, load_tables(project))
    except (OSError, ValueError, KeyError, yaml.YAMLError) as e:
        return [f"the contracts and data products do not load: {e}"]
    return []


Docs = dict[str, dict[str, Any]]


def _both(project: Project, root: Path, commit: str, changed: Iterable[str]) -> tuple[Docs, Docs]:
    """Every contract at the base and as it is now, by path, each column with what it takes over
    from the table below (handed_on.py). So a type that changes there is a change to each contract
    that hands it on, and to say a thing no longer than needed is none."""
    paths = [path.resolve().relative_to(root).as_posix() for path in project.contract_paths()]
    new = {path: _doc((root / path).read_bytes(), path) for path in paths}
    # One that was no contract at the base changed nothing for those that take from it.
    old = new | {path: _earlier(root, commit, path) or new.get(path, {}) for path in changed}
    prefix = project.config.raw.prefix
    full_old = handed_on.full({path: doc for path, doc in old.items() if doc}, prefix).documents
    full_new = handed_on.full(new, prefix).documents
    for path in full_old.keys() & full_new.keys():
        silent = handed_on.without_description(new[path])
        for documents in (full_old, full_new):
            documents[path] = handed_on.leave_out_description(documents[path], silent)
    return full_old, full_new


def _wrong_bump(
    old: Mapping[str, Any], new: Mapping[str, Any], rules: Sequence[ChangeConfig]
) -> list[str]:
    """What is wrong with one contract's change, by any of the change classes that count."""
    if not old:
        return []  # nothing at the base that was a contract
    said = [line for config in rules for line in problems(classify(old, new, config), config)]
    return list(dict.fromkeys(said))


def new_or_changed(project: Project, base: str) -> set[Path]:
    """The contract files that are new since the merge base with `base`, or say something else
    than they did: another layout or comment is no change. One that covenant.yaml did not name
    then is new."""
    root = top(project.root)
    commit = merge_base(root, base)
    before = _matcher(project, _base_patterns(_base_settings(project, root, commit)))
    differ = {path for status, path in changed_files(root, commit) if status != "D"}
    found = set()
    for path in project.contract_paths():
        name = path.resolve().relative_to(root).as_posix()
        if not before(name) or (
            name in differ and _earlier(root, commit, name) != _doc(path.read_bytes(), name)
        ):
            found.add(path)
    return found


def check(project: Project, base: str) -> list[str]:
    """Every problem with the contract changes since the merge base with `base`."""
    root = top(project.root)
    commit = merge_base(root, base)
    now = _matcher(project, project.config.contracts)
    before = _matcher(project, _base_patterns(_base_settings(project, root, commit)))
    is_contract: Is = lambda path: now(path) or before(path)  # noqa: E731
    rules = configs(project, commit)
    changed = changed_files(root, commit)
    found = _removed(root, commit, changed, is_contract)
    found += _left_out(root, commit, now, before) + _links(project)
    # Every other status is a change: M, and T for a file that became a link, or the other way.
    edited = {path for status, path in changed if status not in "AD" and is_contract(path)}
    gone = {path for status, path in changed if status == "D" and is_contract(path)}
    old, new = _both(project, root, commit, edited | gone)
    # New since the base: its file, or covenant.yaml naming it. _both gives it a base side too, for
    # those that take over from it, with what the tables below it said then.
    added = {path for status, path in changed if status == "A"}
    added |= {path for path in new if path not in edited and not before(path)}
    for path in edited - new.keys():  # covenant.yaml leaves it out now
        new[path] = _doc((root / path).read_bytes(), path)
    for path in sorted((old.keys() & new.keys()) - added):
        found += _wrong_bump(old[path], new[path], rules)
    return found + _loading_problems(project)
