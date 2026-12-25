"""`covenant init NAME`: a small project that ingests, builds and passes its checks as written."""

import filecmp
import re
import shutil
from collections.abc import Iterable
from pathlib import Path
from tempfile import TemporaryDirectory

from covenant.files import refuse_links
from covenant.project import CONFIG_FILE, NAME, Project

TEMPLATE = Path(__file__).parent / "template"
# Written under another name in the package, where a real .gitignore would act on it.
RENAMED = {
    "gitignore": ".gitignore",
    "python-version": ".python-version",
    "CLAUDE.md": "CLAUDE.md",
    "workflow.yml": ".github/workflows/covenant.yml",
    "codeql.yml": ".github/workflows/codeql.yml",
    "scorecard.yml": ".github/workflows/scorecard.yml",
    "dependabot.yml": ".github/dependabot.yml",
    "pre-commit-config.yaml": ".pre-commit-config.yaml",
    "jscpd.json": ".jscpd.json",
    "jscpd-baseline.json": ".jscpd-baseline.json",
}
# A repository often has these already; its own are kept.
KEPT = {
    ".github/dependabot.yml",
    ".github/workflows/codeql.yml",
    ".github/workflows/scorecard.yml",
    ".gitignore",
    ".jscpd-baseline.json",
    ".jscpd.json",
    ".pre-commit-config.yaml",
    ".python-version",
    "CLAUDE.md",
    "README.md",
    "SECURITY.md",
    "pyproject.toml",
}


def scaffold(root: Path, name: str) -> list[str]:
    """Write a new project into `root`; the files it wrote. Nothing that is there is replaced or
    deleted: a README, .gitignore or pyproject.toml of the repository's own is kept, and any other
    file in the way stops this. It is made in a folder aside first, beside a copy of what is there,
    and moves over only once it generates. So `root` gets all of it or nothing."""
    if not re.fullmatch(NAME, name):
        raise ValueError(f"{name!r}: a project's name is snake_case")
    if (root / CONFIG_FILE).exists():
        raise ValueError(f"{root} already has a {CONFIG_FILE}")
    wanted = {file: text for file, text in _template(name).items() if not _kept(root, file)}
    with TemporaryDirectory(prefix="covenant-init-") as folder:
        aside = Path(folder).resolve()
        _copy_there(root, aside, {file.split("/")[0] for file in [*wanted, *KEPT]})
        try:
            for file, text in wanted.items():
                (aside / file).parent.mkdir(parents=True, exist_ok=True)
                (aside / file).write_text(text, encoding="utf-8")
            _refuse_replaced(root, aside, wanted)
            made = [*wanted, *_generated(aside)]
            _refuse_replaced(root, aside, made)
        except (OSError, ValueError) as exc:
            said = str(exc).replace(str(aside), str(root))
            raise ValueError(f"{said}\nNothing was written. Mend that and run it again.") from exc
        new = [file for file in made if not (root / file).exists()]
        refuse_links(root, new)
        for file in new:
            (root / file).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(aside / file, root / file)
    return new


def _template(name: str) -> dict[str, str]:
    """Each file the package brings, by its path in a project."""
    from covenant import environment

    found = {}
    pin, actions = environment.pinned()
    for path in sorted(p for p in TEMPLATE.rglob("*") if p.is_file()):
        relative = path.relative_to(TEMPLATE).as_posix()
        text = path.read_text(encoding="utf-8").replace("__NAME__", name)
        text = text.replace('tag = "__TAG__"', pin).replace("__COVENANT__", actions)
        found[RENAMED.get(relative, relative)] = text
    return found


def _kept(root: Path, file: str) -> bool:
    return file in KEPT and (root / file).exists()


def _copy_there(root: Path, aside: Path, names: set[str]) -> None:
    """What the repository has where a project's files go, as it can be in their way."""
    for name in names:
        if (root / name).is_dir():
            made_by_dbt = shutil.ignore_patterns("target", "logs", "dbt_packages")
            shutil.copytree(
                root / name, aside / name, ignore=made_by_dbt, ignore_dangling_symlinks=True
            )
        elif (root / name).is_file():
            shutil.copyfile(root / name, aside / name)


def _generated(root: Path) -> list[str]:
    """Write what follows from the template: the dbt files, the skills and an empty baseline."""
    from covenant import skills_sync
    from covenant.contracts import load_tables
    from covenant.generate import generate, sync
    from covenant.lint.sprawl import write_empty_baseline

    project = Project.load(root)
    tables = load_tables(project)
    files = sync(project, tables, generate(project, tables), write=True)
    skills = skills_sync.sync(root, write=True)
    return [
        *(f"{project.config.dbt}/{file}" for file in files),
        *skills,
        write_empty_baseline(root),
    ]


def _refuse_replaced(root: Path, aside: Path, files: Iterable[str]) -> None:
    """Refuse a file that is there and would be another one, or none."""
    clash = [
        file
        for file in files
        if (root / file).exists()
        and not ((aside / file).is_file() and filecmp.cmp(root / file, aside / file, shallow=False))
    ]
    if clash:
        raise ValueError(f"already there, and not overwritten: {', '.join(clash)}")
