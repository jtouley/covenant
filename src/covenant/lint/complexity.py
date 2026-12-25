"""Cognitive complexity: a new or worsened function stays at or under LIMIT.

complexipy matches a function by path and name, so a moved file or a renamed function counts as new.
What was over the limit before the gate came in is let be until someone touches it. A function that
`# complexipy: ignore` hides is not counted. That can be right, so the gate passes and names it.
"""

import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from covenant.lint.base import at_base, merge_base_or_none, note, program

LIMIT = 15
# The table lists every function a change touches: a rule between two lines, and one with nothing
# under Gate, which passes.
_PASSES = re.compile(r"[|+][-=+|]+|\|.*\|\s+\|")
_HIDDEN = re.compile(r"^Hidden by an ignore comment now .*\n((?:  .+\n?)+)", re.MULTILINE)


def _settings(text: str) -> Any:
    return tomllib.loads(text).get("tool", {}).get("complexipy", {})


def run(root: Path) -> int:
    base = merge_base_or_none(root)
    command = [program("complexipy"), "--diff", base or "HEAD"]
    command += ["--max-complexity-allowed", str(LIMIT), "--failed", "."]
    done = subprocess.run(command, cwd=root, capture_output=True, text=True, check=False)
    said = (done.stdout + done.stderr).splitlines()
    print("\n".join(line for line in said if not _PASSES.fullmatch(line)))
    for found in _HIDDEN.findall(done.stdout):
        for line in found.splitlines():
            note(f"not judged, for this change adds an ignore comment: {line.strip()}")
    project = root / "pyproject.toml"
    before = at_base(root, base, project)
    if before and _settings(before) != _settings(project.read_text(encoding="utf-8")):
        note("this change alters [tool.complexipy], which says what is judged")
    return done.returncode
