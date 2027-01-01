"""Run dbt in this process, for a test that builds a lake again and again.

`covenant build` still starts dbt in a process of its own. DuckDB then closes and checkpoints
the warehouse before the file is hashed, and a stopped build cannot leave this process holding
the lock. A test may opt in here. Production builds stay as they are.

    from covenant.testing import Runner

    dbt = Runner(project.dbt_dir)
    done = dbt.invoke("build", env=env, warehouse=path, cwd=project.root)
    assert done.returncode == 0, done.stdout

Close every handle on `warehouse` before the next invoke that writes that file. DuckDB refuses
a rebuild while a read-only handle is still open. After each invoke this module closes the
connections dbt-duckdb itself held.

The words of a run are the ones the console would have shown, once. dbt also hands each event
to a callback; joining the two would count one error twice.

A parsed project is kept while its files, its `--vars`, its `--target` or `-t`, the
environment and the warehouse file's name stay the same. That name is DuckDB's catalog.
A parse of `alpha.duckdb` cannot build `warehouse.duckdb`. A changed model is read again,
including one under a folder `dbt_project.yml` names outside the project. Leave `reuse`
off only for a command that must start from nothing.

From the trial of an in-process runner (covenant#129).
"""

from __future__ import annotations

import copy
import hashlib
import io
import os
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any

import yaml

# What a parsed project is made of. The rest of a folder is dbt's own leavings.
_READ = {".sql", ".yml", ".yaml", ".py", ".csv", ".md"}
_SKIP = {"target", "logs", "dbt_packages", "__pycache__"}
_REUSE = {"build", "run", "test"}
_PARSE = ("--vars", "--target", "--profile", "-t")


class Runner:
    """dbt over one project. One runner belongs to one pytest worker."""

    def __init__(self, project_dir: Path, profiles_dir: Path | None = None) -> None:
        self.project_dir = Path(project_dir)
        self.profiles_dir = Path(profiles_dir) if profiles_dir else self.project_dir
        self._manifest: Any = None
        self._key: str | None = None

    def invoke(
        self,
        *args: str,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        warehouse: Path | None = None,
        target_path: Path | None = None,
        log_path: Path | None = None,
        reuse: bool = True,
    ) -> CompletedProcess[str]:
        """Run dbt with `args`. `env` is added to this process's environment for the invoke only."""
        asked = _with_folders(args, self.project_dir, self.profiles_dir, target_path, log_path)
        command = asked[0] if asked else ""
        manifest = None
        if reuse and command in _REUSE:
            parsed = self._parsed(asked, env, cwd, warehouse, target_path, log_path)
            if isinstance(parsed, CompletedProcess):
                return parsed
            manifest = parsed
        result, stdout, stderr = _run(asked, env, cwd or self.project_dir, manifest)
        code = 0 if result.success else 1
        return CompletedProcess(["dbt", *asked], code, stdout, stderr)

    def _parsed(
        self,
        args: Sequence[str],
        env: Mapping[str, str] | None,
        cwd: Path | None,
        warehouse: Path | None,
        target_path: Path | None,
        log_path: Path | None,
    ) -> Any:
        where = cwd or self.project_dir
        key = _key(self.project_dir, self.profiles_dir, args, warehouse, env, where)
        if self._manifest is not None and self._key == key:
            return copy.deepcopy(self._manifest)
        parse = _with_folders(
            ("parse", "--no-partial-parse", *_parse_flags(args)),
            self.project_dir,
            self.profiles_dir,
            target_path,
            log_path,
        )
        result, stdout, stderr = _run(parse, env, where, None)
        if not result.success or result.result is None:
            return CompletedProcess(["dbt", *args], 1, stdout, stderr)
        self._manifest, self._key = result.result, key
        return copy.deepcopy(self._manifest)


def invoke(
    *args: str,
    project_dir: Path,
    env: Mapping[str, str] | None = None,
    warehouse: Path | None = None,
    profiles_dir: Path | None = None,
    cwd: Path | None = None,
    log_path: Path | None = None,
    target_path: Path | None = None,
) -> CompletedProcess[str]:
    """One run, with no parsed project kept for the next."""
    runner = Runner(project_dir, profiles_dir)
    return runner.invoke(
        *args,
        reuse=False,
        env=env,
        cwd=cwd,
        warehouse=warehouse,
        target_path=target_path,
        log_path=log_path,
    )


def _with_folders(
    args: Sequence[str],
    project_dir: Path,
    profiles_dir: Path,
    target_path: Path | None,
    log_path: Path | None,
) -> list[str]:
    asked = list(args)
    if "--project-dir" not in asked:
        asked += ["--project-dir", str(project_dir)]
    if "--profiles-dir" not in asked:
        asked += ["--profiles-dir", str(profiles_dir)]
    if target_path is not None and "--target-path" not in asked:
        asked += ["--target-path", str(target_path)]
    if log_path is not None and "--log-path" not in asked:
        asked += ["--log-path", str(log_path)]
    if "--no-use-colors" not in asked:
        asked.append("--no-use-colors")
    return asked


def _run(
    args: Sequence[str],
    env: Mapping[str, str] | None,
    cwd: Path,
    manifest: Any,
) -> tuple[Any, str, str]:
    from dbt.adapters.duckdb.connections import DuckDBConnectionManager
    from dbt.cli.main import dbtRunner

    lines: list[str] = []

    def capture(event: Any) -> None:
        msg = getattr(getattr(event, "info", None), "msg", "")
        if msg:
            lines.append(str(msg))

    buf_out, buf_err = io.StringIO(), io.StringIO()
    old_env = os.environ.copy()
    old_cwd = Path.cwd()
    result: Any = None
    try:
        if env:
            os.environ.update(env)
        os.chdir(cwd)
        with redirect_stdout(buf_out), redirect_stderr(buf_err):
            result = dbtRunner(manifest=manifest, callbacks=[capture]).invoke(list(args))
    finally:
        os.chdir(old_cwd)
        os.environ.clear()
        os.environ.update(old_env)
        DuckDBConnectionManager.close_all_connections()  # type: ignore[no-untyped-call]
    stdout = buf_out.getvalue() or "\n".join(lines)
    stderr = buf_err.getvalue()
    if result.exception:
        stderr = f"{stderr}\n{result.exception}".strip()
    return result, stdout, stderr


def _key(
    project_dir: Path,
    profiles_dir: Path,
    args: Sequence[str],
    warehouse: Path | None,
    env: Mapping[str, str] | None,
    cwd: Path,
) -> str:
    digest = hashlib.sha256()
    digest.update(str(project_dir.resolve()).encode())
    digest.update(str(profiles_dir.resolve()).encode())
    digest.update(str(cwd.resolve()).encode())
    digest.update((warehouse.name if warehouse else "").encode())
    digest.update(_flag(args, "--vars").encode())
    digest.update(_flag(args, "--target", "-t").encode())
    digest.update(_flag(args, "--profile").encode())
    told = {**os.environ, **(env or {})}
    for name in sorted(told):
        digest.update(name.encode())
        digest.update(b"=")
        digest.update(told[name].encode())
        digest.update(b"\0")
    folders = [project_dir, profiles_dir, *_beside(project_dir)]
    for folder in dict.fromkeys(path.resolve() for path in folders):
        _hash_folder(digest, folder)
    return digest.hexdigest()


def _beside(project_dir: Path) -> list[Path]:
    """The folders outside the project that dbt_project.yml names, such as `../macros`."""
    said = _project_yaml(project_dir)
    names = [
        name
        for key, value in said.items()
        if str(key).endswith("-paths") or key == "packages-install-path"
        for name in _path_names(value)
    ]
    root = project_dir.resolve()
    return [
        project_dir / name for name in names if not (root / name).resolve().is_relative_to(root)
    ]


def _project_yaml(project_dir: Path) -> dict[str, Any]:
    path = project_dir / "dbt_project.yml"
    if not path.is_file():
        return {}
    try:
        said = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        return {}
    return said if isinstance(said, dict) else {}


def _path_names(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [one for one in value if isinstance(one, str)]
    return []


def _hash_folder(digest: Any, folder: Path) -> None:
    digest.update(str(folder).encode())
    if folder.is_file():
        if folder.suffix in _READ:
            digest.update(folder.read_bytes())
        return
    if not folder.is_dir():
        return
    for path in sorted(folder.rglob("*")):
        if not path.is_file() or _skipped(path, folder):
            continue
        digest.update(path.relative_to(folder).as_posix().encode())
        digest.update(path.read_bytes())


def _skipped(path: Path, folder: Path) -> bool:
    parts = set(path.relative_to(folder).parts)
    return bool(parts & _SKIP) or path.suffix not in _READ


def _flag(args: Sequence[str], *names: str) -> str:
    asked = list(args)
    for name in names:
        if name in asked:
            place = asked.index(name)
            return asked[place + 1] if place + 1 < len(asked) else ""
        prefix = f"{name}="
        for one in asked:
            if one.startswith(prefix):
                return one[len(prefix) :]
    return ""


def _parse_flags(args: Sequence[str]) -> list[str]:
    found: list[str] = []
    asked = list(args)
    i = 0
    while i < len(asked):
        one = asked[i]
        if one in _PARSE:
            found.append(one)
            if i + 1 < len(asked) and not asked[i + 1].startswith("-"):
                found.append(asked[i + 1])
                i += 2
                continue
        elif any(one.startswith(f"{flag}=") for flag in _PARSE):
            found.append(one)
        i += 1
    return found
