"""What the gates share: the commit a change is compared with, and where the tools are."""

import os
import sys
from pathlib import Path

from covenant.versions import GitError, merge_base

BASE_ENV = "COVENANT_BASE"


def program(name: str) -> str:
    """A tool of the dev environment that is no Python module. It sits beside this Python, wherever
    uv keeps the environment."""
    path = Path(sys.executable).parent / name
    if not path.is_file():
        raise ValueError(f"{name} is missing; odcs-covenant[dev] in the dev group brings it")
    return str(path)


def merge_base_or_none(root: Path) -> str | None:
    """COVENANT_BASE names the base, else origin/<the pull request's base>, else origin/main.

    A push to main is its own merge base, so CI sets COVENANT_BASE to the commit main was at before:
    two changes that each keep a function under the limit can go over it together. A base that was
    named, or a pull request's, has to be there; without one, a checkout with no origin gives None.
    """
    named, target = os.environ.get(BASE_ENV), os.environ.get("GITHUB_BASE_REF")
    ref = named or f"origin/{target or 'main'}"
    try:
        return merge_base(root, ref)
    except GitError as exc:
        if named or target:
            raise ValueError(
                f"no merge base with {ref} (not fetched, or a shallow checkout?): {exc}"
            ) from exc
        return None
