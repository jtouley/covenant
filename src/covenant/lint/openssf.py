"""What OpenSSF Scorecard asks of a repository's files, so each repository on covenant has it.

Scorecard scores a repository on GitHub once a week. This is the part a commit can break: the files
it looks for. What workflows may do is the `workflows` gate's, and what only the owner can set (the
rules of the default branch, a licence, the best-practices badge) is Scorecard's own to report.
"""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from covenant.lint.base import skip
from covenant.project import read_yaml
from covenant.versions import git

GITHUB = ".github"
UPDATES = (f"{GITHUB}/dependabot.yml", f"{GITHUB}/dependabot.yaml", "renovate.json")
POLICIES = ("SECURITY.md", f"{GITHUB}/SECURITY.md", "docs/SECURITY.md")
RUNS = {
    "github/codeql-action/analyze": "static analysis (CodeQL)",
    "ossf/scorecard-action": "OpenSSF Scorecard itself",
}


def _says(path: Path) -> bool:
    """Whether a file is there and holds more than YAML's comments and blank lines."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    comment = "#" if path.suffix in (".yml", ".yaml") else "\0"
    return any(line.strip() and not line.lstrip().startswith(comment) for line in lines)


def _used(flow: Any) -> set[str]:
    """The actions a workflow's steps run, without their versions."""
    jobs = flow.get("jobs") if isinstance(flow, Mapping) else None
    listed = jobs.values() if isinstance(jobs, Mapping) else []
    steps = [step for job in listed if isinstance(job, Mapping) for step in job.get("steps") or []]
    return {
        str(step["uses"]).partition("@")[0]
        for step in steps
        if isinstance(step, Mapping) and "uses" in step
    }


def problems(root: Path) -> list[str]:
    flows = [p for p in (root / GITHUB / "workflows").glob("*") if p.suffix in (".yml", ".yaml")]
    used = {action for path in flows for action in _used(read_yaml(path))}
    found = []
    if not any(_says(root / name) for name in POLICIES):
        found.append("no SECURITY.md, or an empty one: how to report a vulnerability in private")
    if not any(_says(root / name) for name in UPDATES):
        found.append(
            f"no {UPDATES[0]}, or an empty one: nothing raises the versions of what this depends on"
        )
    return found + [
        f"no workflow runs {what}: {use}" for use, what in RUNS.items() if use not in used
    ]


def run(root: Path) -> int:
    if not (root / GITHUB).is_dir() and b"github.com" not in git(root, "remote", "-v"):
        return skip(f"no {GITHUB} folder, and no remote on GitHub")
    found = problems(root)
    if found:
        print("\n".join(found))
        print("\n`covenant init` writes each of these in a new project; copy them from one.")
    return int(bool(found))
