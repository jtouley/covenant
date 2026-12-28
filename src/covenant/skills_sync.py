"""The skills for coding agents that covenant comes with, copied into a project (`covenant skills`).

covenant-review is covenant's own. The others are jtouley/odcs-skills at the commit below, packaged
unchanged with their licence. One copy lives here and every project's is checked against it, so four
repositories cannot each drift to their own. A project's own skills, under other names, are left
alone.
"""

from pathlib import Path

from covenant.files import mirror

COMMIT = "982d99bca70db96dbebb86f850f53e1b0f80c51a"
REPOSITORY = "https://github.com/jtouley/odcs-skills"
FOLDER = Path(__file__).parent / "skills"
TARGET = ".claude/skills"
SOURCE = f"""# Where these skills come from

Copied by `covenant skills --write`. `covenant-review` is covenant's own, under covenant's licence.
The others come unchanged from {REPOSITORY} at commit `{COMMIT}`, under
`LICENSE-odcs-skills`. Do not edit them here: open an issue in covenant or in odcs-skills. Skills
this list does not name are the project's own.

"""


def files() -> dict[str, bytes]:
    """Each file by its path in a project."""
    found = {
        path.relative_to(FOLDER).as_posix(): path.read_bytes()
        for path in sorted(FOLDER.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }
    names = sorted({name.split("/")[0] for name in found if "/" in name})
    found["SOURCE.md"] = (SOURCE + "".join(f"- {name}\n" for name in names)).encode()
    return {f"{TARGET}/{name}": content for name, content in found.items()}


def _ours(root: Path) -> list[Path]:
    """The packaged skills' folders and the files beside them, as far as this project has them."""
    depth = TARGET.count("/") + 2
    names = {"/".join(name.split("/")[:depth]) for name in files()}
    return [root / name for name in sorted(names) if (root / name).exists()]


def installed(root: Path) -> bool:
    """Whether a project took the skills. One that has none of them has chosen to go without."""
    return bool(_ours(root))


def sync(root: Path, write: bool) -> list[str]:
    """The skill files that differ from the packaged ones. With write, make them match. A file left
    in one of the packaged skills' folders, from an earlier version, is ours too."""
    there = [
        path
        for skill in _ours(root)
        for path in sorted(skill.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    ]
    return mirror(root, files(), there, write)
