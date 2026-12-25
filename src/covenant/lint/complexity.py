"""Cognitive complexity: a new or worsened function stays at or under LIMIT.

complexipy matches a function by path and name, so a moved file or a renamed function counts as new.
What was over the limit before the gate came in is let be until someone touches it.
"""

import subprocess
from pathlib import Path

from covenant.lint.base import merge_base_or_none, program

LIMIT = 15


def run(root: Path) -> int:
    command = [program("complexipy"), "--diff", merge_base_or_none(root) or "HEAD"]
    command += ["--max-complexity-allowed", str(LIMIT), "--failed", "."]
    return subprocess.run(command, cwd=root, check=False).returncode
