"""The odcs-skills this library was tested with, copied into a project (`covenant skills`).

The skills are jtouley/odcs-skills at the commit below, packaged unchanged with their licence.
One copy lives here and every project's is checked against it, so four repositories cannot each
drift to their own. A project's own skills, under other names, are left alone.
"""

from pathlib import Path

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
    root, drift, wanted = project.root / TARGET, [], files()
    for name, content in wanted.items():
        path = root / name
        if not path.is_file() or path.read_bytes() != content:
            drift.append(f"{TARGET}/{name}")
            if write:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
    # A file left in one of the packaged skills' folders, from an earlier version.
    for skill in {name.split("/")[0] for name in wanted if "/" in name}:
        for path in sorted((root / skill).rglob("*")):
            name = path.relative_to(root).as_posix()
            if path.is_file() and name not in wanted and "__pycache__" not in path.parts:
                drift.append(f"{TARGET}/{name}")
                if write:
                    path.unlink()
    return drift
