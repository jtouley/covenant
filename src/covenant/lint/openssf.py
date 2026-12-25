"""What OpenSSF Scorecard asks of a repository's files, so each repository on covenant has it.

Scorecard scores a repository on GitHub once a week. This is the part a commit can break: the files
it looks for. What workflows may do is the `workflows` gate's, and what only the owner can set (the
rules of the default branch, a licence, the best-practices badge) is Scorecard's own to report.
"""

import re
from pathlib import Path

GITHUB = ".github"
UPDATES = (f"{GITHUB}/dependabot.yml", f"{GITHUB}/dependabot.yaml", "renovate.json")
POLICIES = ("SECURITY.md", f"{GITHUB}/SECURITY.md", "docs/SECURITY.md")
RUNS = {
    "github/codeql-action/analyze": "static analysis (CodeQL)",
    "ossf/scorecard-action": "OpenSSF Scorecard itself",
}


def problems(root: Path) -> list[str]:
    flows = [p for p in (root / GITHUB / "workflows").glob("*") if p.suffix in (".yml", ".yaml")]
    used = set(re.findall(r"uses:\s*([^\s@]+)@", "\n".join(p.read_text("utf-8") for p in flows)))
    found = []
    if not any((root / name).is_file() for name in POLICIES):
        found.append("no SECURITY.md: how to report a vulnerability in private")
    if not any((root / name).is_file() for name in UPDATES):
        found.append(f"no {UPDATES[0]}: nothing raises the versions of what this depends on")
    return found + [
        f"no workflow runs {what}: {use}" for use, what in RUNS.items() if use not in used
    ]


def run(root: Path) -> int:
    if not (root / GITHUB / "workflows").is_dir():
        print(f"no {GITHUB}/workflows")
        return 0
    found = problems(root)
    if found:
        print("\n".join(found))
        print("\n`covenant init` writes each of these in a new project; copy them from one.")
    return int(bool(found))
