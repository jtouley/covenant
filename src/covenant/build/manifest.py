"""What a build read and what it wrote, as hashes that repeat.

The pinned part alone decides the build id ("build-" + the sha256 of its
canonical JSON):

    manifest_version  the layout of the pinned part
    inputs            per catalog source, each pinned file with its raw sha256
    contracts         each contract's version and file sha256, by path
    files             path -> sha256 of covenant.yaml, the catalog, the project's
                      own lists (seeds.py), every file of the dbt project, its
                      installed packages and the folders outside
                      it that dbt_project.yml names, and the folders named
                      under build.pinned. Links are followed, as dbt does
    environment       the sha256 of each variable the dbt project asks for with
                      env_var('NAME'), or null where it is not set. Not those
                      named COVENANT_..., which the build sets itself
    code              the project's git commit, a hash of any uncommitted change,
                      its uv.lock's hash, the hash of the installed covenant
                      package, and of each package named under `adapters`, which
                      is code that runs. With no git checkout the first two are null
    engines           Python, dbt-core, dbt-duckdb and DuckDB versions
    staged            only where the repository loads its own files (staged.py): the dbt
                      variables, the sha256 of each file behind one, and the models left out
    queries           only where covenant.yaml has some: what it says of each
    served            only where a contract reads what is served now (build/earlier.py): the id of
                      the build in use, when it was made, and the state and digest of
                      each table read from it

No clock, host, path or random value is in it, so the same inputs give the same
id whenever and wherever the build runs. The output digest is a content hash of
every table the build wrote and of each view it serves, equal for equal rows in
any order.

The id is worked out before dbt runs, so afterwards `unpinned` reads dbt's own
record of the files it parsed: a file it read otherwise than the pin names it, or
that the pin does not name, holds the build.

From QuantFlux's build_manifest.py, itself ported from health-data-registry's, with the row hash
of coffee-data-tracker's quality.table_hash, which needs no sort of millions of rows.
"""

import hashlib
import json
import os
import platform
import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from importlib import import_module, metadata
from pathlib import Path
from typing import Any

from covenant.contracts import read_contract
from covenant.project import Project, read_yaml
from covenant.promises import there
from covenant.sqltext import IN_UTC, literal, quote

MANIFEST_VERSION = 3
OUTPUTS_VERSION = 1
ENGINES = ("dbt-core", "dbt-duckdb", "duckdb")
# dbt's own output and per-user files in its project: never an input.
DBT_SKIP = frozenset({"target", "logs", ".user.yml"})
# What dbt parses as text, and where env_var may stand.
DBT_TEXT = frozenset({".sql", ".yml", ".yaml", ".md", ".py"})
DBT_ENV_VAR = re.compile(r"""env_var\s*\(\s*['"]([^'"]+)['"]""")
# The variables a build sets for dbt itself: folders of this machine, and covenant.yaml's settings.
# Any other is the project's own, whatever its name begins with.
OWN_ENV = frozenset(
    f"COVENANT_{name}"
    for name in (
        *("PROJECT", "CONFIG", "LAKE", "MEMORY_LIMIT", "WAREHOUSE", "BUILD_PIN", "BUILD_ID"),
        *("STAGED", "STAGED_FILES", "CARRIED", "SEEDS", "SERVED"),
    )
)
# dbt's record of every file a run parsed, packed with msgpack.
DBT_PARSED = "partial_parse.msgpack"
# The packages that come with the engines, whose versions are pinned.
DBT_OWN = ("dbt", "dbt_duckdb")
FILES_SHOWN = 5
# dbt writes every DBT_ENV_CUSTOM_ENV_<name> variable into its run record's
# metadata.env as <name>: the run's own evidence of the build it belongs to.
BUILD_ID_ENV = "COVENANT_BUILD_ID"


def node_name(uid: str) -> str:
    """The name in dbt's <type>.<package>.<name>, to which a generic test adds .<hash>. A name
    may hold dots: a rule bears its column's."""
    name = uid.split(".", 2)[-1]
    return re.sub(r"\.[0-9a-f]+$", "", name) if uid.startswith("test.") else name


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


def hash_of(doc: Any) -> str:
    return hashlib.sha256(canonical(doc)).hexdigest()


def hash_of_read(held: Any) -> str:
    """The hash of what a file of the project's holds, or a program gives, which may be what JSON
    can't write, as a date or keys of several types. One hash means one thing held. Where what is
    held has no order, as a set has none, it may differ from run to run, and what reads it counts
    as changed."""
    try:
        found = hash_of(held)
    except (TypeError, ValueError):
        found = ""
    if found and keyed_by_text(held):
        return found
    return hashlib.sha256(repr(held).encode()).hexdigest()


def keyed_by_text(held: Any) -> bool:
    """Whether each key in it is text. JSON writes the keys `1` and `"1"` alike, as `true` and
    `"true"`, and Jinja tells them apart. Not for what holds itself, which JSON refuses first."""
    if isinstance(held, dict):
        return all(isinstance(key, str) for key in held) and keyed_by_text([*held.values()])
    return not isinstance(held, list | tuple) or all(map(keyed_by_text, held))


def build_id_of(pinned: Mapping[str, Any]) -> str:
    """The same pinned inputs always give the same id."""
    return "build-" + hash_of(pinned)


# ------------------------------------------------------------- the pinned part


def _tree(base: Path, skip: frozenset[str] = frozenset()) -> Iterator[tuple[str, Path]]:
    """Every file under `base` by its path there, links followed. Compiled Python and a
    package's own .git are left out."""
    for path in sorted(base.rglob("*", recurse_symlinks=True)):
        parts = path.relative_to(base).parts
        if path.is_file() and parts[0] not in skip and not {"__pycache__", ".git"} & set(parts):
            yield "/".join(parts), path


def tree_files(base: Path) -> dict[str, str]:
    """path -> sha256 of every file under `base`."""
    return {name: sha256_file(path) for name, path in _tree(base)}


def text_hash(text: str) -> str:
    """The hash dbt keeps of a file it parsed: how its white space is laid out does not count."""
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()


@dataclass(frozen=True)
class DbtProject:
    """The files dbt may read, by their path from the project's root."""

    files: dict[str, str] = field(default_factory=dict)  # the sha256 of each
    texts: dict[str, str] = field(default_factory=dict)  # of those dbt parses, dbt's own hash
    variables: set[str] = field(default_factory=set)  # what they ask env_var for


def _dbt_folders(project: Project) -> list[Path]:
    """The dbt project's folder, and those outside it that dbt_project.yml names."""
    config = project.dbt_dir / "dbt_project.yml"
    if not config.is_file():
        raise BuildManifestError(f"there is no {project.config.dbt}/dbt_project.yml")
    named: list[str] = []
    for key, value in (read_yaml(config) or {}).items():
        if key.endswith("-paths") or key == "packages-install-path":
            named += [value] if isinstance(value, str) else value or []
    given = {Path(os.path.normpath(project.dbt_dir / name)) for name in named}
    return [
        project.dbt_dir,
        *sorted(p for p in given if not p.is_relative_to(project.dbt_dir) and p.is_dir()),
    ]


def read_dbt(project: Project) -> DbtProject:
    """The dbt project as it is now, each file read once."""
    found = DbtProject()
    for folder in _dbt_folders(project):
        at = os.path.relpath(folder, project.root)
        for name, path in _tree(folder, DBT_SKIP if folder == project.dbt_dir else frozenset()):
            name = os.path.normpath(f"{at}/{name}")
            if path.suffix not in DBT_TEXT:
                found.files[name] = sha256_file(path)
                continue
            content = path.read_bytes()
            text = content.decode(errors="replace")
            found.files[name] = hashlib.sha256(content).hexdigest()
            found.texts[name] = text_hash(text)
            found.variables.update(DBT_ENV_VAR.findall(text))
    return found


def _variables(names: Iterable[str]) -> dict[str, str | None]:
    """The hash of what each variable holds, so that no pin tells a secret."""
    out: dict[str, str | None] = {}
    for name in sorted(names):
        if name not in OWN_ENV:
            held = os.environ.get(name)
            out[name] = None if held is None else hashlib.sha256(held.encode()).hexdigest()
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


def _folder(project: Project, folder: str) -> dict[str, str]:
    if not (project.root / folder).is_dir():
        raise BuildManifestError(f"there is no folder {folder}")
    found = tree_files(project.root / folder)
    return {os.path.normpath(f"{folder}/{name}"): held for name, held in found.items()}


def _settings(project: Project) -> dict[str, str]:
    """covenant.yaml, the catalog, which says how a source's files are read, so that another
    delimiter is another build, and the project's own lists."""
    found = {}
    if project.config_path is not None:
        found[project.config_path.name] = sha256_file(project.config_path)
    found |= _folder(project, project.config.catalog) if project.config.catalog else {}
    lists = project.config.seeds.files  # the project's own lists (seeds.py)
    return found | (_folder(project, lists) if (project.root / lists).is_dir() else {})


def project_files(project: Project, dbt: DbtProject | None = None) -> dict[str, str]:
    """Every other file that decides what a build is."""
    found = _settings(project) | (dbt or read_dbt(project)).files
    for folder in project.config.build.pinned:
        found |= _folder(project, folder)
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


def _named_commit(variable: str) -> str | None:
    given = os.environ.get(variable, "").strip()
    if given and not re.fullmatch("[0-9a-f]{40}([0-9a-f]{24})?", given):
        raise BuildManifestError(
            f"{variable}, the build.commit_from of covenant.yaml, holds no full git commit id"
        )
    return given or None


def package_at(module: str) -> Path:
    """The folder of the installed package a module belongs to, or the file it is alone in."""
    found = import_module(module.partition(".")[0])
    if found.__file__ is None:
        raise BuildManifestError(f"{module} is in no package that can be hashed")
    path = Path(found.__file__).resolve()
    return path.parent if path.name == "__init__.py" else path


def package_hash(module: str) -> str:
    """The hash of that package, whatever git says."""
    path = package_at(module)
    return hash_of(tree_files(path)) if path.is_dir() else sha256_file(path)


def code_state(
    root: Path | None,
    *,
    git: Callable[..., bytes],
    adapters: Sequence[str] = (),
    packages: Sequence[str] = (),
    commit_from: str | None = None,
) -> dict[str, Any]:
    """The code a build ran. `git(root, *args)` returns git's output and raises on
    failure. Where there is no checkout to read, as in an image, the environment variable
    `commit_from` names the commit; a null one means that nothing does. `packages` are the
    project's own, hashed as they are installed."""
    commit, uncommitted = _git_state(root, git) if root else (None, None)
    named = _named_commit(commit_from) if commit_from else None
    if commit and named and commit != named:
        raise BuildManifestError(
            f"{commit_from} names the commit {named}, and the checkout here is at {commit}, so "
            "which code this is can't be told"
        )
    commit = commit or named
    lock = root / "uv.lock" if root else None
    return {
        "packages_sha256": {name: package_hash(name) for name in sorted(packages)},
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
    inputs: Mapping[str, Sequence[Any]],
    *,
    code: Mapping[str, Any],
    engine_versions: Mapping[str, Any] | None = None,
    dbt: DbtProject | None = None,
    staged: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The build's pinned part. `inputs` are the lake's loads by source; `code` is code_state's
    record; `dbt` is read_dbt's, read here unless given; `staged` is what else a repository that
    loads its own files gave (staged.py)."""
    dbt = dbt or read_dbt(project)
    return {
        "manifest_version": MANIFEST_VERSION,
        "inputs": {
            source: [entry.model_dump(mode="json") for entry in entries]
            for source, entries in inputs.items()
        },
        "contracts": contract_files(project),
        "files": project_files(project, dbt),
        "environment": _variables(dbt.variables),
        "code": dict(code),
        "engines": dict(engine_versions or engines()),
        **({"staged": dict(staged)} if staged is not None else {}),
        **_asked(project),
    }


def _asked(project: Project) -> dict[str, Any]:
    """The queries of covenant.yaml, which a build writes for an app."""
    asked = project.config.queries
    return {"queries": {n: q.model_dump(mode="json") for n, q in asked.items()}} if asked else {}


# ------------------------------------------------------- what dbt read of it


def dbt_read(target: Path) -> tuple[dict[str, str | None], set[str]]:
    """The files the dbt run in `target` parsed, by their path from the dbt project's folder, with
    dbt's hash of each or null for a seed, and the environment variables it asked for."""
    import msgpack  # type: ignore[import-untyped]  # dbt-core brings it, and packs the record with it

    try:
        parsed = msgpack.unpackb((target / DBT_PARSED).read_bytes(), strict_map_key=False)
    except (OSError, ValueError):
        raise BuildManifestError(
            f"dbt's record of the files it read, {DBT_PARSED} in {target}, could not be read; run "
            "dbt again"
        ) from None
    try:
        return _parsed_files(parsed)
    except (AttributeError, KeyError, TypeError) as exc:
        raise BuildManifestError(
            f"dbt's record of the files it read, {DBT_PARSED} in {target}, is not laid out as this "
            f"covenant knows it ({type(exc).__name__}: {exc}), so nothing says what this build "
            f"read. dbt-core here is {engines()['dbt-core']}: go back to the version in uv.lock "
            "that last built, and open an issue at covenant"
        ) from None


def _parsed_files(parsed: Any) -> tuple[dict[str, str | None], set[str]]:
    name = parsed["metadata"]["project_name"]
    read = [f for f in parsed["files"].values() if f["project_name"] not in DBT_OWN]
    home = next((f["path"]["project_root"] for f in read if f["project_name"] == name), "")
    files = {}
    for file in read:
        path, kind = file["path"], file["parse_file_type"]
        at = os.path.join(path["project_root"], path["searched_path"], path["relative_path"])
        files[os.path.relpath(at, home)] = None if kind == "seed" else file["checksum"]["checksum"]
    return files, set(parsed.get("env_vars") or {})


def _few(names: Collection[str]) -> str:
    shown = ", ".join(sorted(names)[:FILES_SHOWN])
    return shown + (f" and {len(names) - FILES_SHOWN} more" if len(names) > FILES_SHOWN else "")


def _changed(
    project: Project, files: Mapping[str, str], dbt: DbtProject, read: Mapping[str, str | None]
) -> set[str]:
    """The files that were not what the pin's `files` say when dbt read them."""
    found = {name for name, held in _settings(project).items() if files.get(name) != held}
    for name in read.keys() & files.keys():
        told, held = read[name], dbt.texts.get(name)
        same = told == held if told and held else sha256_file(project.root / name) == files[name]
        found |= set() if same else {name}
    # Taken away before dbt looked, or put there since the pin and maybe gone again.
    found |= {n for n in dbt.texts.keys() - read.keys() if not (project.root / n).is_file()}
    if new := read.keys() - files.keys():
        found |= new & project_files(project).keys()
        found |= {n for n in new if not (project.root / n).is_file()}
    return found


def unpinned(
    project: Project, pinned: Mapping[str, Any], dbt: DbtProject, target: Path
) -> list[str]:
    """Why the tables of a finished dbt run are not made from what `pinned` names: a file was saved
    between the reading that named it and dbt's, or dbt read what no name was given to. `dbt` is
    the project as it was pinned."""
    parsed, variables = dbt_read(target)
    read = {os.path.normpath(f"{project.config.dbt}/{name}"): h for name, h in parsed.items()}
    changed = _changed(project, pinned["files"], dbt, read)
    unnamed = read.keys() - pinned["files"].keys() - changed
    asked = variables - set(pinned["environment"]) - OWN_ENV
    out = []
    if changed:
        out.append(f"{_few(changed)} changed while the build ran; build again")
    if unnamed:
        out.append(
            f"dbt read {_few(unnamed)}, which the build id does not cover; name the folder under "
            "build.pinned in covenant.yaml"
        )
    if asked:
        out.append(
            f"dbt read the environment variable {_few(asked)}, whose name no file gives in full, "
            "so the build id does not cover it; write env_var('NAME') in the model"
        )
    return out


def not_as_read(target: Path, files: Mapping[str, str]) -> list[str]:
    """Those of `files` (path in the dbt project -> text) that the dbt run in `target` did not
    read, or read with another text."""
    read, _ = dbt_read(target)
    return sorted(name for name, text in files.items() if read.get(name) != text_hash(text))


# ----------------------------------------------------------------- the outputs

# The alias each row is read under; a table with a column of this name is
# refused, since DuckDB would read the column instead of the row.
_ROW = "__covenant_digest_row__"
# And the one its hash is read under.
# Named in every table hash, so a change of method is never read as other data.
HASH_METHOD = "md5-of-row-json-summed-v1"


# What turns the eight bytes of a number: each two are swapped, then the pairs, then the halves.
_SWAPS = ((8, 0x00FF00FF00FF00FF), (16, 0x0000FFFF0000FFFF), (32, 0x00000000FFFFFFFF))


def _halves(hashes: str) -> str:
    """The two halves of each md5 `h`, as numbers, beside its row `r`. DuckDB's number of an md5
    has the first byte last, and HASH_METHOD reads the md5 as it is written. To turn the bytes is
    cheaper than to write each md5 out and read two numbers from the text."""
    first = f"(h & {0xFFFFFFFFFFFFFFFF}::UHUGEINT)::UBIGINT"
    query = f"SELECT {first} AS high, (h >> 64)::UBIGINT AS low, r FROM ({hashes})"
    for by, mask in _SWAPS:
        high, low = (
            f"((({half} & {mask}::UBIGINT) << {by}) | (({half} >> {by}) & {mask}::UBIGINT))"
            for half in ("high", "low")
        )
        query = f"SELECT {high} AS high, {low} AS low, r FROM ({query})"
    return query


def _filled(name: str, kind: str) -> str:
    """The value of a column in the row `r`. The null that a JSON holds is none."""
    return there(f"struct_extract(r, {literal(name)})", kind)


def _rows_hash(
    con: Any, relation: str, shape: list[list[str]], without: Sequence[str] = ()
) -> tuple[int, str, list[int]]:
    """How many rows a table has, a hash of them that ignores their order, and how many of them
    have a value in each column. Each row is hashed as its JSON (so NULL and the text 'NULL'
    differ) and the hashes are summed, as two 64-bit halves, so every row counts, duplicates
    included."""
    picked = f"* EXCLUDE ({', '.join(map(quote, without))})" if without else "*"
    values = "".join(f", count({_filled(name, kind)})" for name, kind in shape)
    rows, high, low, *filled = con.execute(
        f"SELECT count(*), coalesce(sum(high), 0), coalesce(sum(low), 0){values} FROM ("
        + _halves(
            f"SELECT md5_number(CAST(to_json({_ROW}) AS VARCHAR)) AS h, {_ROW} AS r "
            f"FROM (SELECT {picked} FROM query_table($1)) AS {_ROW}"
        )
        + ")",
        [relation],
    ).fetchone()
    content = canonical([HASH_METHOD, shape, int(rows), str(high), str(low)])
    return int(rows), hashlib.sha256(content).hexdigest(), filled


def table_digest(
    con: Any, schema: str, table: str, expected: Collection[str] = ()
) -> dict[str, Any]:
    """One table's row count, its columns, the hash of its rows, and how many rows are `filled` in
    each column that some row lacks. Of a table with columns that are `expected` to change with
    every build, their names too, and the hash without them."""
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
    relation = f"{quote(schema)}.{quote(table)}"
    shape = [[str(name), str(kind)] for name, kind in columns]
    rows, sha256, counts = _rows_hash(con, relation, shape)
    filled = {name: n for (name, _), n in zip(shape, counts, strict=True) if n < rows}
    found = {"rows": rows, "columns": shape, "sha256": sha256, "filled": filled}
    if apart := [name for name, _ in shape if name in expected]:
        rest = [column for column in shape if column[0] not in apart]
        found |= {"expected": apart, "steady_sha256": _rows_hash(con, relation, rest, apart)[1]}
    return found


def marks(table: Mapping[str, Any]) -> list[str]:
    """What tells a digested table again: its whole content, or all but the columns that are
    expected to change. Two tables that share one of these are the same."""
    return [str(table[part]) for part in ("sha256", "steady_sha256") if table.get(part)]


def digests(
    db: Path,
    *,
    views: Collection[str] = (),
    among: Collection[str] | None = None,
    expected: Mapping[str, Collection[str]] | None = None,
    memory_limit: str = "6GB",
    without: Collection[str] = (),
) -> dict[str, dict[str, Any]]:
    """The content digest of each table in a build's DuckDB file, or of those `among` the names
    given, and of each of these `views`. A view is run to be read, so only what is served is.
    `expected` names the columns of a table that change with every build."""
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
        con.execute(IN_UTC)
        con.execute(f"SET memory_limit = '{memory_limit}'")
        held = con.execute(
            "SELECT schema_name, table_name, false FROM duckdb_tables() "
            "WHERE database_name = current_database() AND NOT internal AND NOT temporary "
            "UNION ALL SELECT schema_name, view_name, true FROM duckdb_views() "
            "WHERE database_name = current_database() AND NOT internal AND NOT temporary "
            "ORDER BY ALL"
        ).fetchall()
        return {
            f"{schema}.{name}": table_digest(
                con, schema, name, (expected or {}).get(f"{schema}.{name}", ())
            )
            for schema, name, is_view in held
            if (among is None or f"{schema}.{name}" in among)
            and f"{schema}.{name}" not in without
            and (not is_view or f"{schema}.{name}" in views)
        }
    except duckdb.Error as e:
        raise BuildManifestError(
            f"the build's database {db} can't be read ({type(e).__name__})"
        ) from e
    finally:
        con.close()


def output_digest(
    db: Path,
    *,
    build_id: str,
    memory_limit: str = "6GB",
    views: Collection[str] = (),
    expected: Mapping[str, Collection[str]] | None = None,
    without: Collection[str] = (),
) -> dict[str, Any]:
    """The digest of every table a build wrote and of the `views` it serves, and one sha256 over
    them all. Other views are left out: each is a query over the tables, pinned with the
    transform code. So are the tables `without` names, which only report."""
    tables = digests(db, views=views, expected=expected, memory_limit=memory_limit, without=without)
    if not tables:
        raise BuildManifestError(f"the build's database {db} holds no tables, so no build wrote it")
    return {
        "outputs_version": OUTPUTS_VERSION,
        "build_id": build_id,
        "tables": tables,
        "sha256": hashlib.sha256(canonical(tables)).hexdigest(),
    }
