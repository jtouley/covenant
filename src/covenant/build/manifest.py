"""What a build read and what it wrote, as hashes that repeat.

The pinned part alone decides the build id ("build-" + the sha256 of its
canonical JSON):

    manifest_version  the layout of the pinned part
    inputs            per catalog source, each pinned file with its raw sha256
    contracts         each contract's version and file sha256, by path
    files             path -> sha256 of covenant.yaml, every file of the dbt
                      project, and the folders named under build.pinned
    code              the project's git commit, a hash of any uncommitted change,
                      its uv.lock's hash, the hash of the installed covenant
                      package, and of each package named under `adapters`, which
                      is code that runs. With no git checkout the first two are null
    engines           Python, dbt-core, dbt-duckdb and DuckDB versions

No clock, host, path or random value is in it, so the same inputs give the same
id whenever and wherever the build runs. The output digest is a content hash of
every table the build wrote, equal for equal rows in any order.

From QuantFlux's build_manifest.py, itself ported from health-data-registry's, with the row hash
of coffee-data-tracker's quality.table_hash, which needs no sort of millions of rows.
"""

import hashlib
import json
import platform
from collections.abc import Callable, Mapping, Sequence
from importlib import import_module, metadata
from pathlib import Path
from typing import Any

from covenant.contracts import read_contract
from covenant.project import Project
from covenant.sqltext import quote

MANIFEST_VERSION = 1
OUTPUTS_VERSION = 1
ENGINES = ("dbt-core", "dbt-duckdb", "duckdb")
# dbt's own output and per-user files in its project: never an input.
DBT_SKIP = frozenset({"target", "dbt_packages", "logs", ".user.yml"})
# dbt writes every DBT_ENV_CUSTOM_ENV_<name> variable into its run record's
# metadata.env as <name>: the run's own evidence of the build it belongs to.
BUILD_ID_ENV = "COVENANT_BUILD_ID"


class BuildManifestError(ValueError):
    """A pin or digest can't be made or read; the message says why."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def canonical(doc: Any) -> bytes:
    """The bytes a hash reads: JSON with sorted keys and no spaces."""
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def build_id_of(pinned: Mapping[str, Any]) -> str:
    """The same pinned inputs always give the same id."""
    return "build-" + hashlib.sha256(canonical(pinned)).hexdigest()


# ------------------------------------------------------------- the pinned part


def tree_files(base: Path, skip: frozenset[str] = frozenset()) -> dict[str, str]:
    """path -> sha256 of every file under `base`, compiled Python left out."""
    out: dict[str, str] = {}
    for path in sorted(base.rglob("*")):
        relative = path.relative_to(base)
        if path.is_file() and relative.parts[0] not in skip and "__pycache__" not in relative.parts:
            out[relative.as_posix()] = sha256_file(path)
    return out


def contract_files(project: Project) -> dict[str, dict[str, str]]:
    """Each contract file's version and hash, by path."""
    return {
        project.relative(path): {
            "version": str(read_contract(path)["version"]),
            "sha256": sha256_file(path),
        }
        for path in project.contract_paths()
    }


def project_files(project: Project) -> dict[str, str]:
    """Every other file that decides what a build is."""
    found = {}
    if project.config_path is not None:
        found[project.config_path.name] = sha256_file(project.config_path)
    # The catalog says how a source's files are read, so another delimiter is another build.
    catalog = [project.config.catalog] if project.config.catalog else []
    folders = [
        (project.config.dbt, DBT_SKIP),
        *((f, frozenset()) for f in dict.fromkeys([*catalog, *project.config.build.pinned])),
    ]
    for folder, skip in folders:
        if not (project.root / folder).is_dir():
            raise BuildManifestError(f"there is no folder {folder}")
        found |= {f"{folder}/{k}": v for k, v in tree_files(project.root / folder, skip).items()}
    return found


def _git_state(root: Path, git: Callable[..., bytes]) -> tuple[str | None, str | None]:
    """(commit, hash of uncommitted changes or None); (None, None) without git."""
    try:
        head = git(root, "rev-parse", "HEAD").decode().strip()
        diff = git(root, "diff", "HEAD", "--binary", "--no-ext-diff", "--no-textconv")
        listed = git(root, "ls-files", "--others", "--exclude-standard", "-z")
    except (OSError, RuntimeError):
        return None, None
    untracked = sorted(p for p in listed.split(b"\0") if p)
    if not diff and not untracked:
        return head, None
    digest = hashlib.sha256(diff)
    for relative in untracked:
        path = root / relative.decode()
        content = sha256_file(path).encode() if path.is_file() else b"-"
        digest.update(b"\0" + relative + b"\0" + content)
    return head, digest.hexdigest()


def package_hash(module: str) -> str:
    """The hash of the installed package a module belongs to, whatever git says."""
    found = import_module(module.partition(".")[0])
    if found.__file__ is None:
        raise BuildManifestError(f"{module} is in no package that can be hashed")
    path = Path(found.__file__).resolve()
    if path.name != "__init__.py":
        return sha256_file(path)
    return hashlib.sha256(canonical(tree_files(path.parent))).hexdigest()


def code_state(
    root: Path | None, *, git: Callable[..., bytes], adapters: Sequence[str] = ()
) -> dict[str, Any]:
    """The code a build ran. `git(root, *args)` returns git's output and raises on
    failure. A null commit means there was no git checkout to read."""
    commit, uncommitted = _git_state(root, git) if root else (None, None)
    lock = root / "uv.lock" if root else None
    return {
        "commit": commit,
        "uncommitted_sha256": uncommitted,
        "uv_lock_sha256": sha256_file(lock) if lock and lock.is_file() else None,
        "package_sha256": package_hash("covenant"),
        "adapters_sha256": {
            name: package_hash(name) for name in sorted({m.partition(".")[0] for m in adapters})
        },
    }


def engines() -> dict[str, str | None]:
    """The versions installed here; a package that isn't installed is null."""
    out: dict[str, str | None] = {"python": platform.python_version()}
    for name in ENGINES:
        try:
            out[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            out[name] = None
    return out


def pin(
    project: Project,
    inputs: Mapping[str, list[Any]],
    *,
    code: Mapping[str, Any],
    engine_versions: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The build's pinned part. `inputs` are the lake's loads by source; `code` is code_state's
    record."""
    return {
        "manifest_version": MANIFEST_VERSION,
        "inputs": {
            source: [entry.model_dump(mode="json") for entry in entries]
            for source, entries in inputs.items()
        },
        "contracts": contract_files(project),
        "files": project_files(project),
        "code": dict(code),
        "engines": dict(engine_versions or engines()),
    }


# ----------------------------------------------------------------- the outputs

# The alias each row is read under; a table with a column of this name is
# refused, since DuckDB would read the column instead of the row.
_ROW = "__covenant_digest_row__"
# Named in every table hash, so a change of method is never read as other data.
HASH_METHOD = "md5-of-row-json-summed-v1"


def _table_digest(con: Any, schema: str, table: str) -> dict[str, Any]:
    """One table's row count, its columns, and a hash of its rows that ignores
    their order. Each row is hashed as its JSON (so NULL and the text 'NULL'
    differ) and the hashes are summed, as two 64-bit halves, so every row counts,
    duplicates included."""
    columns = con.execute(
        "SELECT column_name, data_type FROM duckdb_columns() "
        "WHERE database_name = current_database() "
        "AND schema_name = $1 AND table_name = $2 ORDER BY column_index",
        [schema, table],
    ).fetchall()
    if any(name == _ROW for name, _ in columns):
        raise BuildManifestError(
            f"the build's table {schema}.{table} has a column named {_ROW}, "
            "which the digest reads rows by"
        )
    rows, high, low = con.execute(
        "SELECT count(*), "
        "coalesce(sum(('0x' || h[1:16])::UBIGINT::HUGEINT), 0), "
        "coalesce(sum(('0x' || h[17:32])::UBIGINT::HUGEINT), 0) "
        f"FROM (SELECT md5(CAST(to_json({_ROW}) AS VARCHAR)) AS h "
        f"FROM query_table($1) AS {_ROW})",
        [f"{quote(schema)}.{quote(table)}"],
    ).fetchone()
    shape = [[str(name), str(kind)] for name, kind in columns]
    content = canonical([HASH_METHOD, shape, int(rows), str(high), str(low)])
    return {
        "rows": int(rows),
        "columns": shape,
        "sha256": hashlib.sha256(content).hexdigest(),
    }


def output_digest(db: Path, *, build_id: str, memory_limit: str = "6GB") -> dict[str, Any]:
    """A content digest of every table in a build's DuckDB file, and one sha256
    over them all. Views are left out: each is a query over the tables, pinned
    with the transform code."""
    import duckdb

    if not db.is_file():
        raise BuildManifestError(
            f"the build's database {db} is missing, so what it wrote can't be digested"
        )
    try:
        con = duckdb.connect(str(db), read_only=True)
    except duckdb.Error as e:
        raise BuildManifestError(
            f"the build's database {db} can't be opened ({type(e).__name__})"
        ) from e
    try:
        # Timestamps with a time zone are written out in UTC, wherever this runs.
        con.execute("SET TimeZone = 'UTC'")
        con.execute(f"SET memory_limit = '{memory_limit}'")
        names = con.execute(
            "SELECT schema_name, table_name FROM duckdb_tables() "
            "WHERE database_name = current_database() "
            "AND NOT internal AND NOT temporary ORDER BY schema_name, table_name"
        ).fetchall()
        tables = {f"{schema}.{table}": _table_digest(con, schema, table) for schema, table in names}
    except duckdb.Error as e:
        raise BuildManifestError(
            f"the build's database {db} can't be read ({type(e).__name__})"
        ) from e
    finally:
        con.close()
    if not tables:
        raise BuildManifestError(f"the build's database {db} holds no tables, so no build wrote it")
    return {
        "outputs_version": OUTPUTS_VERSION,
        "build_id": build_id,
        "tables": tables,
        "sha256": hashlib.sha256(canonical(tables)).hexdigest(),
    }
