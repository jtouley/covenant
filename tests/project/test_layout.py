"""The lists that name test files by path, and the folders those files stand in."""

import fnmatch
import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[2]


def test_every_test_that_a_list_names_is_there() -> None:
    """A path under `--ignore` or `--deselect` that no file has is passed over in silence."""
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    parts = ci["jobs"]["test"]["env"]
    mutmut = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["mutmut"]
    named = " ".join(parts[part] for part in ("BUILDS", "KEPT", "STEPS")).split()
    named += mutmut["pytest_add_cli_args_test_selection"]
    named += [argument.removeprefix("--deselect=") for argument in mutmut["pytest_add_cli_args"]]
    gone = []
    for name in named:
        file, _, test = name.partition("::")
        path = ROOT / file
        if not path.is_file() or (test and f"def {test}(" not in path.read_text()):
            gone.append(name)
    assert named and not gone


def test_no_test_file_stands_in_a_folder_that_pytest_passes_over(pytestconfig) -> None:
    """pytest looks in no folder called build or dist, so its tests would never run."""
    passed_over = pytestconfig.getini("norecursedirs")
    hidden = [
        path.relative_to(ROOT).as_posix()
        for pattern in ("test_*.py", "*_test.py")
        for path in (ROOT / "tests").rglob(pattern)
        for folder in path.relative_to(ROOT).parts[:-1]
        if any(fnmatch.fnmatch(folder, pattern) for pattern in passed_over)
    ]
    assert not hidden
