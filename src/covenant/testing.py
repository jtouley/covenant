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

A parsed project is kept while its files, its variables and the warehouse file's name stay the
same. That name is DuckDB's catalog. A parse of `alpha.duckdb` cannot build `warehouse.duckdb`.
A changed model is read again. Leave `reuse` off only for a command that must start from nothing.

From coffee-data-tracker's trial of an in-process runner (covenant#129).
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

# What a parsed project is made of. The rest of a folder is dbt's own leavings.
_READ = {".sql", ".yml", ".yaml", ".py", ".csv", ".md"}
_SKIP = {"target", "logs", "dbt_packages", "__pycache__"}
_REUSE = {"build", "run", "test"}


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
            manifest = self._parsed(asked, env, cwd, warehouse, target_path, log_path)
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
        key = _key(self.project_dir, self.profiles_dir, args, warehouse)
        if self._manifest is not None and self._key == key:
            return copy.deepcopy(self._manifest)
        parse = _with_folders(
            ("parse", "--no-partial-parse"),
            self.project_dir,
            self.profiles_dir,
            target_path,
            log_path,
        )
        result, stdout, stderr = _run(parse, env, cwd or self.project_dir, None)
        if not result.success or result.result is None:
            why = stderr or stdout or str(result.exception or "dbt parse failed")
            raise RuntimeError(why)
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
    if env:
        os.environ.update(env)
    os.chdir(cwd)
    try:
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


def _key(project_dir: Path, profiles_dir: Path, args: Sequence[str], warehouse: Path | None) -> str:
    digest = hashlib.sha256()
    digest.update(str(project_dir.resolve()).encode())
    digest.update(str(profiles_dir.resolve()).encode())
    digest.update((warehouse.name if warehouse else "").encode())
    digest.update(_vars(args).encode())
    for folder in dict.fromkeys((project_dir, profiles_dir)):
        for path in sorted(folder.rglob("*")):
            if not path.is_file() or _skipped(path, folder):
                continue
            digest.update(path.relative_to(folder).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def _skipped(path: Path, folder: Path) -> bool:
    parts = set(path.relative_to(folder).parts)
    return bool(parts & _SKIP) or path.suffix not in _READ


def _vars(args: Sequence[str]) -> str:
    if "--vars" not in args:
        return ""
    place = list(args).index("--vars")
    return args[place + 1] if place + 1 < len(args) else ""
