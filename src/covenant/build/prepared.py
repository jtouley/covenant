"""The SQL that dbt ran last time, run again without dbt (`build.reuse_sql`).

For `Unchanged` (unchanged.py), where only the files changed that the models read. dbt takes seconds
to start and to make the same SQL once more. This runs what it wrote, model by model and test by
test, in one transaction:

- Nothing here writes SQL of its own but the two lines that put a finished table in its place, as
  dbt does. What dbt sent is kept word for word once a run of it ended well.
- Only what this knows to be the same is taken over: a table or a view in SQL, and a plain test. A
  model with a hook, an index or a grant, or one that asks the warehouse as it compiles, is dbt's.
- A model whose columns come out with other names or types than those of the table in its place
  stops it, as dbt's own check of a contract would.
- It only ever says that all went well. After anything else nothing of it is left in the warehouse,
  and dbt runs, whose word on a failure is the one that counts.

Run as `python -m covenant.build.prepared`, with the steps on standard input. A process of its own
can be stopped, and has the folder, the environment and the lock that dbt would have.
"""

import json
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import duckdb

from covenant.sqltext import literal, quote

# What dbt puts behind the name of a table while it makes it.
_ASIDE = "__dbt_tmp"
# Where the SQL of a node may come out otherwise though nothing changed that `Unchanged` knows of:
# it asks the warehouse, the run or the machine as it compiles.
_ASKS = re.compile(
    r"\badapter\s*\.(?!\s*(?:dispatch|quote)\b)|\bmodules\b(?!\.re\.)|"
    # A refusal to compile adds nothing to the SQL, and what it judges is watched as any input is.
    r"\bexceptions\b(?!\s*\.\s*raise_compiler_error\b)|"
    r"\b(?:run_query|statement|load_result|load_relation|load_cached_relation|env_var|flags|"
    r"run_started_at|invocation_id|invocation_args_dict|dbt_metadata_envs|selected_resources|"
    r"thread_id|is_incremental|should_full_refresh|get_columns_in_\w+|"
    r"get_column_schema_from_query)\b"
)
_JINJA = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.DOTALL)
# dbt's own macros that a project may replace, as they are asked while the SQL is made.
_NAMING = re.compile(r"(?:\w+__)?(?:generate_(?:schema|alias|database)_name|test_\w+)")
# Settings of a node that make dbt do more than its one statement.
_MORE = ("pre-hook", "post-hook", "grants", "indexes", "sql_header", "store_failures_as")
_PLAIN = ("not_null", "check")  # constraints that need no index and no second table
# What profiles.yml may say of a database that is one file and nothing else.
_PROFILE = {"type", "path", "threads", "schema", "database", "settings"}
_FLAGS = ("warn_error", "store_failures", "empty", "sample", "full_refresh")


class NeedsDbt(Exception):
    """Why this is no run without dbt. Names only: it is printed."""


def session(project: Path, said: Mapping[str, Any]) -> dict[str, str]:
    """The settings that dbt gives each connection. `said` are the flags of its run."""
    from covenant.project import read_as_dbt  # not for the process that runs the SQL

    options = said.get("warn_error_options") or {}
    if set_flag := next((name for name in _FLAGS if said.get(name)), None):
        raise NeedsDbt(f"dbt was run with {set_flag}")
    if any(options.get(name) for name in ("error", "include")):
        raise NeedsDbt("dbt was told which warnings are errors")
    _own_profiles(project, str(said.get("profiles_dir") or ""))
    names = ("dbt_project.yml", "profiles.yml")
    own, profiles = (read_as_dbt(project / name) or {} for name in names)
    profile = profiles.get(said.get("profile") or own.get("profile")) or {}
    output = (profile.get("outputs") or {}).get(said.get("target") or profile.get("target"))
    if not isinstance(output, dict):
        raise NeedsDbt("which output of profiles.yml counts is worked out by dbt")
    if more := sorted(output.keys() - _PROFILE):
        raise NeedsDbt(f"profiles.yml has {', '.join(more)}")
    settings = output.get("settings") or {}
    if "{{" in json.dumps(settings, default=str) or "{%" in json.dumps(settings, default=str):
        raise NeedsDbt("the settings in profiles.yml are worked out by dbt")
    return {str(name): str(value) for name, value in settings.items()}


def _own_profiles(project: Path, used: str) -> None:
    """The profiles.yml that counts for all here is the one in the project folder, so dbt has to
    have read that one. A relative folder is one of wherever dbt ran, which nothing here knows."""
    folder = Path(used)
    own = folder.is_absolute() and folder.resolve() == project.resolve()
    if not (own and (project / "profiles.yml").is_file()):
        raise NeedsDbt("dbt's profiles_dir is not the project folder with its profiles.yml")


def replaced(macros: Iterable[str]) -> str | None:
    """Why no node of the project can run without dbt, given its macros that stand in for dbt's."""
    names = sorted(name for name in macros if not _NAMING.fullmatch(name))
    return f"the project has a {names[0]} of its own" if names else None


def step(node: Mapping[str, Any], target: Path, written: Iterable[str]) -> dict[str, str]:
    """What runs a node once more, or under `dbt` why only dbt can. `written` is its code, with
    that of every macro it calls."""
    try:
        return _step(node, target, written)
    except NeedsDbt as exc:
        return {"dbt": str(exc)}


def _step(node: Mapping[str, Any], target: Path, written: Iterable[str]) -> dict[str, str]:
    config, kind = node.get("config") or {}, str(node["resource_type"])
    ephemeral = _made_as(node, kind) == "ephemeral"
    if not ephemeral:
        _of_one_statement(node, config)
    if found := _ASKS.search("\n".join(b for text in written for b in _JINJA.findall(text))):
        raise NeedsDbt(f"its code asks for {found[0].strip()} as it compiles")
    if ephemeral:
        return {"kind": "ephemeral"}  # it stands in the SQL of others
    sql, select = _ran(node, target), str(node.get("compiled_code") or "")
    if not sql.strip() or not select.strip():
        raise NeedsDbt("dbt kept no SQL of it")
    if kind == "test":
        return {"kind": kind, "sql": sql, "severity": str(config.get("severity")).lower()}
    where = [str(node[part]) for part in ("database", "schema", "alias")]
    if node.get("relation_name") != ".".join(map(quote, where)):
        raise NeedsDbt("its name is quoted in a way of its own")
    how = str(config["materialized"])
    return {"kind": how, "sql": sql, "select": select, "name": str(node["relation_name"])}


def _made_as(node: Mapping[str, Any], kind: str) -> str:
    language = str(node.get("language") or "sql")
    if kind not in ("model", "test") or language != "sql":
        raise NeedsDbt(f"it is a {language} {kind}")
    how = str((node.get("config") or {}).get("materialized"))
    if kind == "model" and how not in ("table", "view", "ephemeral"):
        raise NeedsDbt(f"it is materialized as {how}")
    return how


def _of_one_statement(node: Mapping[str, Any], config: Mapping[str, Any]) -> None:
    """dbt does nothing for it but run that and put the table in its place."""
    if more := next((name for name in _MORE if config.get(name)), None):
        raise NeedsDbt(f"it has {more}")
    if config.get("store_failures") or any((config.get("persist_docs") or {}).values()):
        raise NeedsDbt("dbt writes more than its rows")
    _of_constraints(node)


def _of_constraints(node: Mapping[str, Any]) -> None:
    said = [*(node.get("constraints") or ())]
    for column in (node.get("columns") or {}).values():
        said += column.get("constraints") or ()
    if other := [one["type"] for one in said if str(one["type"]) not in _PLAIN]:
        raise NeedsDbt(f"it has a {other[0]} constraint")


def _ran(node: Mapping[str, Any], target: Path) -> str:
    """The statement as dbt sent it, which it writes beside its records."""
    path = str(node.get("build_path") or "").replace("\\", "/").rpartition(f"{target.name}/run/")[2]
    file = target / "run" / path
    return file.read_text(encoding="utf-8") if path and file.is_file() else ""


def run(
    warehouse: Path,
    settings: Mapping[str, str],
    steps: Sequence[tuple[str, Mapping[str, str]]],
    *,
    cwd: Path,
    environment: Mapping[str, str],
    timeout: float | None,
    pass_fds: Sequence[int],
) -> dict[str, str]:
    """How each node ended, `success`, `pass` or `warn`, once all is in the warehouse. Raises
    NeedsDbt where it is as it was."""
    plan = {"warehouse": str(warehouse.absolute()), "settings": settings, "steps": steps}
    try:
        done = subprocess.run(  # noqa: S603 - our own
            [sys.executable, "-P", "-m", "covenant.build.prepared"],
            input=json.dumps(plan),
            cwd=cwd,
            env=dict(environment),
            capture_output=True,
            text=True,
            timeout=timeout,
            pass_fds=tuple(pass_fds),
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise NeedsDbt(f"it was stopped after {timeout:g} seconds") from None
    try:
        said = json.loads(done.stdout)
    except ValueError:
        raise NeedsDbt(f"it ended with status {done.returncode}") from None
    if why := said.get("why"):
        raise NeedsDbt(why)
    ended: dict[str, str] = said["ended"]
    if missed := [uid for uid, _ in steps if uid not in ended]:
        raise ValueError(f"these did not run: {', '.join(missed)}")
    return ended


def _name(uid: str) -> str:
    return uid.split(".")[2]


def _columns(con: duckdb.DuckDBPyConnection, query: str) -> dict[str, str]:
    """The names and types that a query gives, for which DuckDB reads no row."""
    return {name.lower(): kind for name, kind, *_ in con.execute(f"DESCRIBE {query}").fetchall()}


def _make(con: duckdb.DuckDBPyConnection, uid: str, one: Mapping[str, str]) -> str:
    kind, name = one["kind"].upper(), one["name"]
    database, schema, alias = _parts(name)
    # As dbt asks before it makes a table under a contract: an insert would cast without a word.
    if _columns(con, one["select"]) != _columns(con, f"SELECT * FROM {name}"):
        raise NeedsDbt(f"the columns of {_name(uid)} come out with other names or types")
    con.execute(one["sql"])
    con.execute(f"DROP {kind} {name}")
    aside = ".".join(map(quote, (database, schema, alias + _ASIDE)))
    con.execute(f"ALTER {kind} {aside} RENAME TO {quote(alias)}")
    return "success"


def _parts(name: str) -> list[str]:
    return [part.replace('""', '"') for part in re.findall(r'"((?:[^"]|"")*)"', name)]


def _test(con: duckdb.DuckDBPyConnection, uid: str, one: Mapping[str, str]) -> str:
    """As dbt judges the one row that a test gives: how many failed, whether to warn and whether
    that is an error."""
    [(_, should_warn, should_error)] = con.execute(one["sql"]).fetchall()
    if one["severity"] == "error" and _yes(should_error):
        raise NeedsDbt(f"{_name(uid)} did not pass")
    return "warn" if _yes(should_warn) else "pass"


def _yes(value: object) -> bool:
    if not isinstance(value, bool):
        raise NeedsDbt("a test gave no verdict")
    return value


def _all(con: duckdb.DuckDBPyConnection, plan: Mapping[str, Any]) -> dict[str, str]:
    for name, value in plan["settings"].items():
        con.execute(f"SET {name} = {literal(value)}")
    ended = {}
    con.execute("BEGIN TRANSACTION")
    for uid, one in plan["steps"]:
        try:
            ended[uid] = (_test if one["kind"] == "test" else _make)(con, uid, one)
        except duckdb.Error as exc:  # whose words may hold a value of a row
            raise NeedsDbt(f"{_name(uid)} ended in a {type(exc).__name__}") from None
    con.execute("COMMIT")
    return ended


def main() -> None:
    plan = json.load(sys.stdin)
    try:
        # Leaving it closes the file, which undoes what was not committed.
        with duckdb.connect(plan["warehouse"]) as con:
            said: dict[str, Any] = {"ended": _all(con, plan)}
    except NeedsDbt as exc:
        said = {"why": str(exc)}
    except duckdb.Error as exc:
        said = {"why": f"the warehouse gave a {type(exc).__name__}"}
    print(json.dumps(said))


if __name__ == "__main__":
    main()
