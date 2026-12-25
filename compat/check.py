"""Compare what covenant generates from the four source repositories with what each has committed.

    uv run python compat/check.py [--checkouts DIR] [REPO ...]

DIR holds a checkout of each repository; nothing in them is written. SQL is compared as parsed
syntax, so layout, quoting and letter case do not count, and nothing else is forgiven. Prints one
line per repository and every difference, and exits 1 when there is one.
"""

import argparse
import re
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import sqlglot
import yaml
from sqlglot import exp

from covenant.contracts import Tables, load_tables, not_run
from covenant.generate import generate
from covenant.project import Project

HERE = Path(__file__).parent
REPOS = ("quantflux", "wine-registry", "coffee-data-tracker", "health-data-registry")


def parsed(sql: str) -> str:
    """The query in one spelling: jinja calls as table names, no quotes, lower case."""
    sql = re.sub(r"\{\{\s*config\(.*?\)\s*\}\}", "", sql)
    sql = re.sub(r"'\{\{ var\(\"(\w+)\"\) \}\}'", r"'__var_\1'", sql)
    sql = re.sub(
        r"\{\{\s*(\w+)\(([^)]*)\)\s*\}\}",
        lambda m: "__" + re.sub(r"\W+", "_", f"{m[1]}_{m[2]}").strip("_"),
        sql,
    )
    tree = sqlglot.parse_one(sql, read="duckdb")
    for name in tree.find_all(exp.Identifier):
        name.set("quoted", False)
        name.set("this", name.this.lower())
    for select in tree.find_all(exp.Alias):
        # `x AS x` says nothing that `x` does not.
        if isinstance(select.this, exp.Column) and select.this.name == select.alias:
            select.replace(select.this)
    return tree.sql(dialect="duckdb", comments=False)


def compare_sql(project: Project, files: dict[str, str], folder: str) -> tuple[int, list[str]]:
    ours = {k: v for k, v in files.items() if k.startswith(folder) and k.endswith(".sql")}
    theirs = {
        p.relative_to(project.dbt_dir).as_posix(): p.read_text(encoding="utf-8")
        for p in (project.dbt_dir / folder).rglob("*.sql")
    }
    found = [f"only covenant writes {k}" for k in sorted(set(ours) - set(theirs))]
    found += [f"covenant does not write {k}" for k in sorted(set(theirs) - set(ours))]
    both = sorted(set(ours) & set(theirs))
    found += [f"{k} differs" for k in both if parsed(ours[k]) != parsed(theirs[k])]
    return len(both), found


def quantflux(project: Project, tables: Tables, files: dict[str, str]) -> tuple[str, list[str]]:
    """Text for text, the header, the plugin's name and a test's `reads` aside."""
    found, same = [], 0
    ours = {k: v for k, v in files.items() if k.startswith("models/")}
    for path in sorted(project.models_dir.rglob("*")):
        name = path.relative_to(project.dbt_dir).as_posix()
        if path.is_dir() or name.startswith("models/calendar/"):
            continue  # the calendar seed is QuantFlux's own, a `references:` entry here
        if name not in ours:
            found.append(f"covenant does not write {name}")
            continue
        a = path.read_text(encoding="utf-8").replace("qf_raw", "covenant_raw").split("\n", 1)[1]
        b = ours.pop(name).split("\n", 1)[1]
        # QuantFlux's odcs_check macro knows its calendar; here the test names what it reads.
        b = b.replace("        reads:\n          '{calendar}': nyse_sessions\n", "")
        same += a == b
        found += [] if a == b else [f"{name} differs"]
    found += [f"only covenant writes {name}" for name in sorted(ours)]
    return f"{same} generated files identical", found


def wine(project: Project, tables: Tables, files: dict[str, str]) -> tuple[str, list[str]]:
    count, found = compare_sql(project, files, "models/base")
    columns = 0
    for folder in ("base", "marts"):
        committed = yaml.safe_load((project.models_dir / folder / "_contracts.yml").read_text())
        for model in committed["models"]:
            text = files.get(f"models/{folder}/{model['name']}.yml")
            if text is None:
                found.append(f"no schema for {model['name']}")
                continue
            ours = yaml.safe_load(text)["models"][0]["columns"]
            a = [(c["name"], c["data_type"].lower()) for c in model["columns"]]
            b = [(c["name"], c["data_type"].lower()) for c in ours]
            columns += len(a)
            found += [] if a == b else [f"{model['name']}: columns or types differ"]
    # Every sql rule of the contracts is a test here.
    for table in tables.values():
        text = files.get(f"models/{table.folder}/{table.id}.yml", "")
        found += [
            f"{table.id}.{rule.name} is not tested"
            for _, rule in table.rules()
            if table.folder and f"odcs__{table.id}__{rule.name}\n" not in text
        ]
    return f"{count} base models equal, {columns} enforced column types equal", found


def coffee(project: Project, tables: Tables, files: dict[str, str]) -> tuple[str, list[str]]:
    count, found = compare_sql(project, files, "models/base")
    views, more = compare_sql(project, files, "models/staging/generated")

    def tests(entry: dict[str, Any]) -> list[str]:
        names = [t if isinstance(t, str) else next(iter(t)) for t in entry.get("data_tests") or []]
        # Its own `grain` test is unique_key here, when the pattern adds it.
        return sorted("unique_key" if n == "grain" else n for n in names)

    folder = project.models_dir / "staging/generated"
    theirs = yaml.safe_load((folder / "_generated__models.yml").read_text())["models"]
    ours = yaml.safe_load(files["models/staging/generated/_views.yml"])["models"]
    by_name = {m["name"]: m for m in ours}
    for model in theirs:
        mine = by_name.get(model["name"], {"columns": []})
        a = [(c["name"], tests(c)) for c in model["columns"]]
        b = [(c["name"], tests(c)) for c in mine["columns"]]
        if a != b or tests(model) != tests(mine):
            more.append(f"{model['name']}: columns or tests differ")
    return f"{count} base and {views} staging models equal", found + more


def health(project: Project, tables: Tables, files: dict[str, str]) -> tuple[str, list[str]]:
    """Contracts are read and their SQL guarded; its models are not generated by covenant."""
    return "contracts read and rules guarded only", []


CHECKS = dict(zip(REPOS, (quantflux, wine, coffee, health), strict=True))


def check(repo: str, checkouts: Path) -> tuple[str, list[str]]:
    project = Project.load(checkouts / repo, HERE / f"{repo}.yaml")
    try:
        tables = load_tables(project)
        files = generate(project, tables)
    except ValueError as exc:
        return f"{repo}: not read", str(exc).splitlines()
    said, found = CHECKS[repo](project, tables, files)
    skipped = len(not_run(tables))
    return f"{repo}: {len(tables)} tables; {said}; {skipped} custom or text rules not run", found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--checkouts", type=Path, default=HERE / "checkouts")
    parser.add_argument("repos", nargs="*", default=REPOS)
    args = parser.parse_args()
    failed = False
    with ProcessPoolExecutor(4) as pool:
        for line, found in pool.map(check, args.repos, [args.checkouts] * len(args.repos)):
            print(line)
            for item in found:
                print("  -", item)
            failed |= bool(found)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
