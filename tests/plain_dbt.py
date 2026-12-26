"""A dbt project of a few files with no covenant.yaml, and dbt over it."""

import json
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import duckdb

PROJECT = """\
name: small
profile: small
model-paths: [models]
macro-paths: [macros]
test-paths: [tests]
seed-paths: [seeds]
flags: {send_anonymous_usage_stats: false}
models: {+materialized: table}
"""
PROFILE = """\
small:
  target: here
  outputs:
    here: {type: duckdb, path: "{{ env_var('SMALL_DB') }}", threads: 4}
"""


class Plain:
    """The project in `root/dbt`, its warehouse beside it, and what dbt left in `target`."""

    def __init__(self, root: Path, files: Mapping[str, str]) -> None:
        self.root, self.dbt, self.target = root, root / "dbt", root / "target"
        self.warehouse, self.said = root / "small.duckdb", ""
        for name, text in {"dbt_project.yml": PROJECT, "profiles.yml": PROFILE, **files}.items():
            self.write(name, text)

    def write(self, name: str, text: str) -> None:
        path = self.dbt / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def build(
        self, *flags: str, variables: Mapping[str, Any] | None = None, **env: str
    ) -> dict[str, str]:
        """How each node ended, by its name. Empty where dbt ran none."""
        results = self.target / "run_results.json"
        results.unlink(missing_ok=True)
        command = [sys.executable, "-m", "dbt.cli.main", "build", "--no-use-colors"]
        command += ["--project-dir", str(self.dbt), "--profiles-dir", str(self.dbt)]
        command += ["--target-path", str(self.target), "--log-path", str(self.root / "logs")]
        command += ["--vars", json.dumps(variables or {}), *flags]
        env = {**os.environ, "SMALL_DB": str(self.warehouse), **env}
        self.said = subprocess.run(
            command, cwd=self.root, env=env, capture_output=True, text=True
        ).stdout
        if not results.exists():
            return {}
        ended = json.loads(results.read_text())["results"]
        return {one["unique_id"].split(".")[2]: one["status"] for one in ended}

    def asked(self, *queries: str) -> list[Sequence[Any]]:
        with duckdb.connect(str(self.warehouse), read_only=True) as con:
            return [row for query in queries for row in con.execute(query).fetchall()]
