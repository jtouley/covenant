"""The odcs-skills this library was tested with, copied into a project (`covenant skills`).

The skills are jtouley/odcs-skills at the commit below, packaged unchanged with their licence.
One copy lives here and every project's is checked against it, so four repositories cannot each
drift to their own. A project's own skills, under other names, are left alone.
"""

from pathlib import Path

from covenant.files import mirror
from covenant.project import Project

COMMIT = "982d99bca70db96dbebb86f850f53e1b0f80c51a"
REPOSITORY = "https://github.com/jtouley/odcs-skills"
FOLDER = Path(__file__).parent / "skills"
TARGET = ".claude/skills"
SOURCE = f"""# Where these skills come from

Copied unchanged from {REPOSITORY} at commit `{COMMIT}` by `covenant skills --write`; their
licence is `LICENSE-odcs-skills`. Do not edit them here: change odcs-skills, then covenant.
Skills this list does not name are the project's own.

"""


def files() -> dict[str, bytes]:
    """Path under .claude/skills to content."""
    found = {
        path.relative_to(FOLDER).as_posix(): path.read_bytes()
        for path in sorted(FOLDER.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }
    names = sorted({name.split("/")[0] for name in found if "/" in name})
    found["SOURCE.md"] = (SOURCE + "".join(f"- {name}\n" for name in names)).encode()
    return found


def sync(project: Project, write: bool) -> list[str]:
    """The skill files that differ from the packaged ones. With write, make them match."""
    root, wanted = project.root / TARGET, files()
    # A file left in one of the packaged skills' folders, from an earlier version, is ours too.
    skills = sorted({name.split("/")[0] for name in wanted if "/" in name})
    ours = [
        path
        for skill in skills
        for path in sorted((root / skill).rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    ]
    return [f"{TARGET}/{name}" for name in mirror(root, wanted, ours, write)]
