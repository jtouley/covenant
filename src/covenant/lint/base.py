"""What the gates share: the commit a change is compared with, what a gate that passes still says,
and where the tools are."""

import glob
import json
import os
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from covenant.project import CONFIG_FILE, Config, read_yaml
from covenant.scaffold import TEMPLATE
from covenant.versions import GitError, git, listed, merge_base, show, top

BASE_ENV = "COVENANT_BASE"
# Where a change starts, when nothing names it: the first of these that is there.
MAINLINES = ("origin/HEAD", "origin/main", "origin/master", "main", "master")
SKIPPED, NOTE = "skipped: ", "note: "


def skip(why: str) -> int:
    """For a gate with nothing to judge. It passes, and a full run shows the reason, not `ok`."""
    print(f"{SKIPPED}{why}")
    return 0


def note(text: str) -> None:
    """What a full run shows of a gate that passes: what was let through, and not looked at."""
    print(f"{NOTE}{text}")


def configs(root: Path) -> list[Path]:
    """Each covenant.yaml of the repository, the one in its root first. A repository may hold more
    dbt projects than one, and a gate that looked at the first alone would pass for all."""
    first = root / CONFIG_FILE
    own = [first] if first.is_file() else []
    if not (root / ".git").exists():
        return own
    names = ("ls-files", "--cached", "--others", "--exclude-standard", f"*{CONFIG_FILE}")
    found = {root / name for name in listed(root, *names) if Path(name).name == CONFIG_FILE}
    unfilled = (TEMPLATE / CONFIG_FILE).read_bytes()  # covenant's own, which is no project yet
    return own + sorted(
        path for path in found - {first} if path.is_file() and path.read_bytes() != unfilled
    )


def root_of(root: Path, config: Path) -> Path:
    """Where the paths in a covenant.yaml start: the folder of a project that is complete there, or
    the repository's root, which a config in a folder of its own may name them from."""
    home, root = config.resolve().parent, root.resolve()
    if home == root or not config.is_file():
        return root
    said = _paths(config)
    here, there = _present(home, said), _present(root, said)
    first = root / CONFIG_FILE
    if here and there and first.is_file() and _paths(first)[0] == said[0]:
        there = []  # what the config in the root names is that project's
    if here and there:
        raise ValueError(
            f"{config}: its paths can be read from two folders, {home} ({', '.join(here)}) and "
            f"{root} ({', '.join(there)}). Rename one, so that only the project's own are there"
        )
    if not here and not there:
        raise ValueError(
            f"{config}: neither {home} nor {root} has the dbt project or a contract that it names "
            f"({', '.join(said)}). Write its `dbt` and `contracts` from one of the two"
        )
    return home if here else root


def _paths(config: Path) -> list[str]:
    """The dbt project that a covenant.yaml names, and its contracts. What is wrong in it is for
    the gate itself to say."""
    given = read_yaml(config)
    given = given if isinstance(given, dict) else {}
    dbt, contracts = (
        given.get(key, Config.model_fields[key].default) for key in ("dbt", "contracts")
    )
    return [
        f"{glob.escape(str(dbt))}/dbt_project.yml",
        *(map(str, contracts) if isinstance(contracts, list) else []),
    ]


def _present(base: Path, paths: list[str]) -> list[str]:
    return [path for path in paths if any(base.glob(path))]


def program(name: str) -> str:
    """A tool of the dev environment that is no Python module. It sits beside this Python, wherever
    uv keeps the environment."""
    path = Path(sys.executable).parent / name
    if not path.is_file():
        raise ValueError(f"{name} is missing; odcs-covenant[dev] in the dev group brings it")
    return str(path)


def merge_base_or_none(root: Path) -> str | None:
    """COVENANT_BASE names the base, else origin/<the pull request's base>, else MAINLINES.

    A push to main is its own merge base, so CI sets COVENANT_BASE to the commit main was at before:
    two changes that each keep a function under the limit can go over it together. A base has to be
    there. Only before the first commit is there none, and nothing to compare with.
    """
    named, target = os.environ.get(BASE_ENV), os.environ.get("GITHUB_BASE_REF")
    if ref := named or (target and f"origin/{target}"):
        try:
            return merge_base(root, ref)
        except GitError as exc:
            raise ValueError(
                f"no merge base with {ref} (not fetched, or a shallow checkout?): {exc}"
            ) from exc
    for ref in MAINLINES:
        try:
            return merge_base(root, ref)
        except GitError:
            continue
    try:
        git(root, "rev-parse", "--verify", "HEAD^{commit}")
    except GitError:
        return None
    raise ValueError(
        f"no commit to compare with: none of {', '.join(MAINLINES)} is here, or this checkout is a "
        f"shallow one. Set {BASE_ENV} to the branch or commit this change started from"
    )


def base_commit(root: Path) -> str:
    """The commit that a change is held against, for a check that must not guess: a ValueError
    says why there is none."""
    base = merge_base_or_none(root)
    if base is None:
        raise ValueError("there is no commit to compare with (no Git checkout, or no commit yet)")
    # In a checkout one commit deep, as CI's is unless told otherwise, main and this commit are one,
    # and everything would look as old as main.
    shallow = git(root, "rev-parse", "--is-shallow-repository").strip()
    alone = shallow == b"true" and git(root, "rev-parse", "HEAD").decode().strip() == base
    if alone and len(git(root, "rev-list", "--max-count=2", "HEAD").split()) == 1:
        raise ValueError(
            "this checkout is one commit deep. Fetch the history (git fetch --unshallow), or set "
            "COVENANT_BASE to the commit this change started from"
        )
    return base


def at_base(root: Path, base: str | None, path: Path) -> str:
    """A file's text at the merge base; empty when it was not there."""
    if base is None:
        return ""
    checkout = top(root)
    name = path.resolve().relative_to(checkout).as_posix()
    return (show(checkout, base, name) or b"").decode("utf-8")


def json_object(text: str, name: str) -> dict[str, Any]:
    try:
        found = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"{name} is not valid JSON: {exc}") from None
    if not isinstance(found, dict):
        raise ValueError(f"{name} holds no JSON object; take it back from Git")
    return found


def note_accepted(root: Path, baseline: Path, findings: Callable[[str], Counter[str]]) -> None:
    """Say what this change adds to a baseline, however it got there."""
    try:
        before = at_base(root, merge_base_or_none(root), baseline)
        added = findings(baseline.read_text(encoding="utf-8")) - findings(before or "{}")
    except (GitError, ValueError) as exc:
        note(f"can't tell what this change adds to {baseline.name}: {exc}")
        return
    if added:
        note(f"this change adds {added.total()} to {baseline.name}, such as {min(added)}")
