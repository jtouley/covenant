"""`covenant init NAME`: a small project that ingests, builds and passes its checks as written."""

import re
from pathlib import Path

from covenant.project import CONFIG_FILE, NAME, Project

TEMPLATE = Path(__file__).parent / "template"
# Written under another name in the package, where a real .gitignore would act on it.
RENAMED = {
    "gitignore": ".gitignore",
    "python-version": ".python-version",
    "workflow.yml": ".github/workflows/covenant.yml",
}
# A repository often has these already; its own are kept.
KEPT = {".gitignore", ".python-version", "README.md", "pyproject.toml"}


def scaffold(root: Path, name: str) -> list[str]:
    """Write the template into `root`, then generate its dbt files and install the skills.
    Nothing that exists is overwritten: a README, .gitignore, .python-version or pyproject.toml
    is kept as it is, and any other file in the way stops this before it writes one."""
    from covenant import skills_sync
    from covenant.contracts import load_tables
    from covenant.generate import generate, sync

    if not re.fullmatch(NAME, name):
        raise ValueError(f"{name!r}: a project's name is snake_case")
    wanted = {}
    for path in sorted(p for p in TEMPLATE.rglob("*") if p.is_file()):
        relative = path.relative_to(TEMPLATE).as_posix()
        text = path.read_text(encoding="utf-8").replace("__NAME__", name)
        wanted[RENAMED.get(relative, relative)] = text
    kept = {name for name in KEPT if (root / name).exists()}
    wanted = {name: text for name, text in wanted.items() if name not in kept}
    present = [relative for relative in wanted if (root / relative).exists()]
    if CONFIG_FILE in present:
        raise ValueError(f"{root} already has a {CONFIG_FILE}")
    if present:
        raise ValueError(f"already there, and not overwritten: {', '.join(present)}")
    for relative, text in wanted.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    project = Project.load(root)
    tables = load_tables(project)
    generated = sync(project, tables, generate(project, tables), write=True)
    skills = skills_sync.sync(project, write=True)
    return [*wanted, *(f"{project.config.dbt}/{g}" for g in generated), *skills]
