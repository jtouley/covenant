"""Which build is served, and why: the gate, the serving log, the build diff.

The gate (`judge`) reads dbt's own record of the run, never only its exit code, and sorts every
result into:

    model error   a model failed to build, or one the project declares has no
                  result
    rule error    a test could not run: it errored, has no result, or a contract
                  rule has no test in the dbt project at all
    rule failed   a test ran and its data broke it
    skipped       a model or test dbt skipped because something before it failed
                  (kept apart, so one failed rule is not read as failed models)
    warning       a warning-severity rule failed: served, and recorded

A build passes only when every model built and every test passed or warned. The
expected tests are the ones dbt's manifest.json declares, plus one per contract
quality rule, so a test that was skipped, renamed, disabled or never ran holds the
build, as does a contract with no model. So does a run whose models were built
with no rows or a part of them (--empty, --sample): its tests judged nothing.
A build that fails a test never becomes LATEST.

builds/LATEST moves only through `serve`, which first appends who, what, when,
from, to and why to builds/serving_log.jsonl. That file is only ever appended to.

From QuantFlux's release.py: the gate is health-data-registry's release_gate.py; the serving
log, rollback and build diff are coffee-data-tracker's quality.py.
"""

import json
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from covenant.build.manifest import BUILD_ID_ENV
from covenant.files import append_record, read_records, who
from covenant.lake.store import atomic_write

LATEST = "LATEST"
SERVING_LOG = "serving_log.jsonl"
ACTIONS = ("serve", "rollback", "accept_shrink", "hold")
BUILT_TYPES = ("model", "seed", "snapshot")
TEST_TYPES = ("test", "unit_test")
# dbt's flags that build the models without their rows, and what the tests then judged.
PARTIAL = {"empty": "no rows", "sample": "a part of the rows"}
# The packages dbt brings, and what a project may replace of them though a test reads it: where a
# table goes.
DBTS_OWN = ("dbt", "dbt_duckdb")
OWN_NAMES = re.compile("generate_(schema|alias|database)_name")
# What dbt's settings of a test are where nothing changes what it judges. Those of a test
# covenant wrote are these, and the severity its contract gives it.
UNTOUCHED: Mapping[str, Any] = {
    "where": None,
    "limit": None,
    "fail_calc": "count(*)",
    "warn_if": "!= 0",
    "error_if": "!= 0",
}
# Other words for "any broken row".
ANY_ROW = re.compile(r"\s*(!=\s*0|<>\s*0|>\s*0|>=\s*1)\s*")


# -------------------------------------------------------------------- the gate


@dataclass
class Verdict:
    """One dbt run, sorted. Each item is {node, status, message}."""

    model_errors: list[dict[str, str]] = field(default_factory=list)
    rule_errors: list[dict[str, str]] = field(default_factory=list)
    rule_failures: list[dict[str, str]] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    warnings: list[dict[str, str]] = field(default_factory=list)
    incomplete: list[str] = field(default_factory=list)
    models_built: int = 0
    tests_passed: int = 0

    @property
    def passed(self) -> bool:
        return not (
            self.incomplete
            or self.model_errors
            or self.rule_errors
            or self.rule_failures
            or self.skipped
        )

    def reason(self) -> str:
        """Why the build is held, in plain words; empty when it passed."""
        parts = list(self.incomplete)
        for items, what in (
            (self.model_errors, "model(s) not built"),
            (self.rule_errors, "rule(s) could not run"),
            (self.rule_failures, "rule(s) failed"),
            (self.skipped, "model(s) or rule(s) skipped after a failure"),
        ):
            if items:
                # What was skipped did nothing wrong: failure.json lists it.
                names = "" if items is self.skipped else ", ".join(i["node"] for i in items)
                parts.append(f"{len(items)} {what}{names and f' ({names})'}")
        return "; ".join(parts)

    def record(self) -> dict[str, Any]:
        return {**asdict(self), "status": "pass" if self.passed else "hold"}


def _read(path: Path) -> Mapping[str, Any] | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, Mapping) else None


def _kind(uid: str, node: Mapping[str, Any]) -> str:
    return str(node.get("resource_type") or uid.split(".", 1)[0])


def _name(uid: str, node: Mapping[str, Any]) -> str:
    parts = uid.split(".")
    return str(node.get("name") or (parts[2] if len(parts) > 2 else uid))


def _sort_result(verdict: Verdict, result: Mapping[str, Any], node: Mapping[str, Any]) -> None:
    uid = str(result.get("unique_id", ""))
    kind, status = _kind(uid, node), str(result.get("status", ""))
    item = {
        "node": _name(uid, node),
        "status": status,
        "message": str(result.get("message") or "")[:500],
    }
    if status == "skipped":
        verdict.skipped.append(item)
    elif kind in TEST_TYPES:
        if status == "pass":
            verdict.tests_passed += 1
            return
        sorted_to = {"warn": verdict.warnings, "fail": verdict.rule_failures}
        # error, or a status this gate does not know: it did not run
        sorted_to.get(status, verdict.rule_errors).append(item)
    elif kind in BUILT_TYPES and status == "success":
        verdict.models_built += 1
    elif kind in BUILT_TYPES or status != "success":  # anything else fails closed
        verdict.model_errors.append(item)


def _no_result(name: str, message: str) -> dict[str, str]:
    return {"node": name, "status": "no result", "message": message}


def _unreached(verdict: Verdict, nodes: Mapping[str, Any], seen: set[str]) -> None:
    """Each node the project declares that the run never reached."""
    for uid, node in nodes.items():
        kind = _kind(uid, node)
        if uid in seen:
            continue
        if kind in BUILT_TYPES:
            verdict.model_errors.append(_no_result(_name(uid, node), "no part of dbt's last run"))
        elif kind in TEST_TYPES:
            verdict.rule_errors.append(_no_result(_name(uid, node), "never ran"))


def _undeclared(
    verdict: Verdict, manifest: Mapping[str, Any], models: Collection[str], expected: Iterable[str]
) -> None:
    """Each contract the project has no model for, each contract rule it has no test for, and each
    test of a contract's model that it turned off."""
    nodes = manifest.get("nodes") or {}
    tests = {uid for uid, node in nodes.items() if _kind(uid, node) in TEST_TYPES}
    made = {_name(uid, nodes[uid]) for uid in nodes.keys() - tests}
    tested = {_name(uid, nodes[uid]) for uid in tests}
    off = [
        _name(uid, node)
        for uid, copies in (manifest.get("disabled") or {}).items()
        for node in copies
        if _kind(uid, node) in TEST_TYPES
        and str(node.get("attached_node") or "").rpartition(".")[2] in models
    ]
    verdict.model_errors += [
        _no_result(name, "a contract with no model in the dbt project")
        for name in sorted(set(models) - made)
    ]
    verdict.rule_errors += [
        _no_result(name, "a contract rule with no test in the dbt project")
        for name in sorted(set(expected) - tested)
    ]
    verdict.rule_errors += [_no_result(name, "disabled in the dbt project") for name in off]


def _judges(setting: str, value: Any) -> Any:
    """What a setting has a test judge: a broken row is one of 100 at most as of all."""
    if setting == "limit" and isinstance(value, int) and value > 0:
        return UNTOUCHED["limit"]
    if setting in ("warn_if", "error_if") and ANY_ROW.fullmatch(str(value)):
        return UNTOUCHED[setting]
    return value


def _changed(
    nodes: Mapping[str, Any], models: Collection[str], expected: Mapping[str, str]
) -> list[str]:
    """What the project's own settings, such as `data_tests:` in dbt_project.yml, change of the
    tests of its contracts: one line for each setting. Every test dbt attaches to a contract's
    model is covenant's, as a model has one schema file and that one is generated."""
    found: dict[str, list[str]] = {}
    for uid, node in nodes.items():
        config, name = node.get("config"), _name(uid, node)
        attached = str(node.get("attached_node") or "").rpartition(".")[2]
        if _kind(uid, node) != "test" or attached not in models or config is None:
            continue
        given = {setting: config.get(setting, value) for setting, value in UNTOUCHED.items()}
        given["severity"] = str(config.get("severity", "error")).lower()
        asked = {**UNTOUCHED, "severity": expected.get(name, "error")}
        for setting in given:
            if _judges(setting, given[setting]) != asked[setting]:
                found.setdefault(f"{setting}: {given[setting]}", []).append(name)
    return [
        f"the dbt project changes what {len(names)} of its contracts' tests judge, with {setting} "
        f"({', '.join(sorted(names)[:3])}{', ...' if len(names) > 3 else ''}). A rule is changed "
        "in its contract"
        for setting, names in found.items()
    ]


def _replaced(manifest: Mapping[str, Any]) -> list[str]:
    """The macros that dbt runs a test with and the project has put its own in place of: a rule
    would then judge what they say."""

    def plain(name: str) -> str:
        # duckdb__x and default__x are what dbt calls for x.
        name = re.sub("^(duckdb|default)__", "", name)
        return re.sub("^(materialization_.+)_(duckdb|default)$", r"\1", name)

    macros = manifest.get("macros") or {}
    shipped = {uid for uid in macros if uid.split(".")[1] in DBTS_OWN}
    todo = [uid for uid in macros if plain(uid.split(".")[2]) == "materialization_test"]
    for node in (manifest.get("nodes") or {}).values():
        if node.get("resource_type") == "test":
            todo += (node.get("depends_on") or {}).get("macros") or []
    reached: set[str] = set()
    while todo:
        if (uid := todo.pop()) in macros and uid not in reached:
            reached.add(uid)
            todo += (macros[uid].get("depends_on") or {}).get("macros") or []
    # dbt has no macro of these two names, and calls one that stands there.
    names = {plain(uid.split(".")[2]) for uid in reached} | {"ref", "source"}
    judged = names & ({plain(uid.split(".")[2]) for uid in shipped} | {"ref", "source"})
    return [
        f"{macros[uid].get('original_file_path') or uid} puts a macro {uid.split('.')[2]} in place "
        "of the one dbt runs the tests with. Take it out"
        for uid in sorted(macros.keys() - shipped)
        if plain(uid.split(".")[2]) in judged and not OWN_NAMES.fullmatch(plain(uid.split(".")[2]))
    ]


def judge(
    target: Path,
    expected: Mapping[str, str],
    build_id: str | None = None,
    *,
    models: Collection[str] = (),
    project: str | None = None,
) -> Verdict:
    """Sort one dbt build (run_results.json and manifest.json in `target`).

    `expected` names the test of every contract quality rule with its severity, `models` the model
    of every contract; the other tests come from dbt's manifest. `build_id` and `project`, when
    given, must be the ones the run record names.
    """
    verdict = Verdict()
    results = _read(target / "run_results.json")
    manifest = _read(target / "manifest.json")
    if results is None or manifest is None:
        verdict.incomplete.append("dbt's run record could not be read, so nothing was judged")
        return verdict
    nodes = {**(manifest.get("nodes") or {}), **(manifest.get("unit_tests") or {})}
    rows = results.get("results") or []
    for row in rows:
        _sort_result(verdict, row, nodes.get(str(row.get("unique_id", ""))) or {})
    _unreached(verdict, nodes, {str(row.get("unique_id", "")) for row in rows})
    _undeclared(verdict, manifest, models, expected)
    verdict.incomplete += _changed(nodes, models, expected) + _replaced(manifest)
    if not rows:
        verdict.incomplete.append("dbt's run record lists nothing built or tested")
    flags = results.get("args") or {}
    verdict.incomplete += [
        f"dbt ran with --{flag}, so its tests judged {judged}"
        for flag, judged in PARTIAL.items()
        if flags.get(flag)
    ]
    ran, parsed = results.get("metadata") or {}, manifest.get("metadata") or {}
    verdict.incomplete += _other_run(ran, parsed, build_id, project)
    return verdict


def _other_run(
    ran: Mapping[str, Any], parsed: Mapping[str, Any], build_id: str | None, project: str | None
) -> list[str]:
    """Why the run record and the manifest are not both of one dbt run: this build's, and this
    project's."""
    found = []
    if str(ran.get("invocation_id") or "") != str(parsed.get("invocation_id") or "?"):
        found.append("dbt's run record and its manifest come from different runs")
    if build_id is not None and (ran.get("env") or {}).get(BUILD_ID_ENV) != build_id:
        found.append("dbt's run record does not name this build")
    if project is not None and parsed.get("project_name") != project:
        found.append(f"dbt ran the project {parsed.get('project_name')}, not {project}")
    return found


# ------------------------------------------------------------- the serving log


def latest_id(builds: Path) -> str | None:
    """The build id builds/LATEST names; None before the first build."""
    pointer = builds / LATEST
    return pointer.read_text().strip() or None if pointer.is_file() else None


def serving_log(builds: Path) -> list[dict[str, Any]]:
    return read_records(builds / SERVING_LOG)


def lost(builds: Path) -> str | None:
    """What to do when LATEST itself is gone and the build it named is still here. A log pulled to
    another machine names builds this one never had, and there nothing is lost."""
    log = serving_log(builds) if latest_id(builds) is None else []
    last: str | None = log[-1]["to"] if log else None
    if not last or not (builds / last / "manifest.json").is_file():
        return None
    return (
        f"{builds / LATEST} is missing, and the serving log says it named {last}. Put it back "
        f"first: covenant rollback {last} --reason 'LATEST was lost'"
    )


def _entry(builds: Path, build_id: str, action: str, reason: str, to: str | None) -> dict[str, Any]:
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
    if not reason.strip():
        raise ValueError("a serving log entry needs a reason")
    return {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "who": who(),
        "action": action,
        "build_id": build_id,
        "from": latest_id(builds),
        "to": to,
        "reason": reason.strip(),
    }


def serve(builds: Path, build_id: str, *, action: str = "serve", reason: str) -> None:
    """Point builds/LATEST at a build. The one place LATEST moves; the move is
    logged first, so no move is ever unrecorded. The caller has checked that the
    build passed."""
    if not (builds / build_id / "manifest.json").is_file():
        raise ValueError(f"no build {build_id} that passed its tests")
    append_record(builds / SERVING_LOG, _entry(builds, build_id, action, reason, build_id))
    atomic_write(builds / LATEST, build_id + "\n")


def hold(builds: Path, build_id: str, reason: str) -> None:
    """Record that a build passed its tests but LATEST stayed where it was."""
    append_record(builds / SERVING_LOG, _entry(builds, build_id, "hold", reason, latest_id(builds)))


def replaced_by(builds: Path, build_id: str) -> str | None:
    """The build LATEST named before it last moved to `build_id`."""
    for entry in reversed(serving_log(builds)):
        if entry["to"] == build_id and entry["from"] not in (None, build_id):
            return str(entry["from"])
    return None


def rolled_back(
    builds: Path, build_id: str, alike: Callable[[str], bool] = lambda other: False
) -> str | None:
    """Why the owner last moved LATEST off this build, or off another that is `alike`, unless a
    later decision served it again."""
    for entry in reversed(serving_log(builds)):
        action, before, after = entry["action"], entry["from"], entry["to"]
        if action == "hold":
            continue
        undone = action == "rollback" and before is not None
        if undone and before == build_id:
            return str(entry["reason"])
        if after == build_id or (undone and alike(after)):
            return None
        if undone and alike(before):
            return str(entry["reason"])
    return None


# -------------------------------------------------------------- the build diff


def _contract_changes(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    """`old` and `new` map contract id -> {version, sha256}; sha256 is None for a
    build from before contract hashes were pinned."""

    def differs(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
        hashed = a.get("sha256") and b.get("sha256")
        return a["version"] != b["version"] or bool(hashed and a["sha256"] != b["sha256"])

    return {
        "added": {k: new[k]["version"] for k in sorted(new.keys() - old.keys())},
        "removed": {k: old[k]["version"] for k in sorted(old.keys() - new.keys())},
        "changed": {
            k: {"old": old[k]["version"], "new": new[k]["version"]}
            for k in sorted(old.keys() & new.keys())
            if differs(old[k], new[k])
        },
    }


def _input_changes(
    old: Mapping[str, list[Any]], new: Mapping[str, list[Any]]
) -> dict[str, dict[str, int]]:
    """Per source whose pinned files differ: how many files each build read, and
    how many periods were added, removed or read from another file."""
    out = {}
    for source in sorted(old.keys() | new.keys()):
        a = {e["period"]: e for e in old.get(source, [])}
        b = {e["period"]: e for e in new.get(source, [])}
        if a == b:
            continue
        out[source] = {
            "old": len(a),
            "new": len(b),
            "added": len(b.keys() - a.keys()),
            "removed": len(a.keys() - b.keys()),
            "changed": sum(1 for k in a.keys() & b.keys() if a[k] != b[k]),
        }
    return out


def _column_changes(old: list[list[str]], new: list[list[str]]) -> dict[str, list[str]]:
    a, b = ({name: kind for name, kind in side} for side in (old, new))
    return {
        "added": sorted(b.keys() - a.keys()),
        "removed": sorted(a.keys() - b.keys()),
        "retyped": sorted(k for k in a.keys() & b.keys() if a[k] != b[k]),
    }


def compare_tables(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Per table in either build: whether it is the same (rows, columns and
    content hash all equal), its rows before and after, and its changed columns."""
    out: dict[str, dict[str, Any]] = {}
    for table in sorted(old.keys() | new.keys()):
        a, z = old.get(table), new.get(table)
        if a is None or z is None:
            side = "old" if a is None else "new"
            rows = {"old": a and a["rows"], "new": z and z["rows"]}
            out[table] = {"same": False, "missing_from": side, "rows": rows}
            continue
        out[table] = {
            "same": a == z,
            "rows": {"old": a["rows"], "new": z["rows"]},
            "columns": _column_changes(a["columns"], z["columns"]),
        }
    return out


def diff(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    """What changed between two builds. Each side is {build_id, contracts,
    inputs, tables}: the contracts as _contract_changes reads them, the inputs
    as pinned, the tables as build_manifest.output_digest records them."""
    return {
        "old": old["build_id"],
        "new": new["build_id"],
        "contracts": _contract_changes(old["contracts"], new["contracts"]),
        "inputs": _input_changes(old["inputs"], new["inputs"]),
        "tables": compare_tables(old["tables"], new["tables"]),
    }


def _lost(change: Mapping[str, Any]) -> int:
    """Rows the table had that are gone. New rows never make up for them, where
    the rows were matched by key."""
    if "past" in change:
        return int(change["past"]["gone"])
    return int(change["rows"]["old"] - (change["rows"]["new"] or 0))


def shrunk(changes: Mapping[str, Any], limit: float, served: Collection[str]) -> list[str]:
    """Each served table where more than `limit` of the rows it had are gone, or hold other
    values though no contract changed, in plain words. `served` names the tables served now: one
    whose contract was removed is not a shrink, since the contract-version check judges that."""
    contracts = changes["contracts"]
    same_rules = not any(contracts.values())
    out = []
    for table, change in changes["tables"].items():
        before = change["rows"]["old"]
        if table not in served or not before:
            continue
        found = [("lost", _lost(change))]
        if same_rules and "past" in change and not change["past"]["pooled"]:
            found.append(("changed", change["past"]["changed"]))
        out += [
            f"{table} {what} {n:,} of {before:,} rows ({n / before:.1%})"
            for what, n in found
            if n > limit * before
        ]
    return out


def _counts(found: Mapping[str, Any]) -> str:
    return ", ".join(f"{len(v)} {k}" for k, v in found.items() if v) or "none"


def describe(changes: Mapping[str, Any]) -> list[str]:
    """The diff as lines for a person."""
    contracts = changes["contracts"]
    lines = [
        f"build diff: {changes['old']} -> {changes['new']}",
        f"contracts changed: {_counts(contracts)}",
    ]
    lines += [f"  {k}: {v['old']} -> {v['new']}" for k, v in contracts["changed"].items()]
    lines.append(f"inputs changed: {len(changes['inputs']) or 'none'}")
    lines += [
        f"  {source}: {c['old']} -> {c['new']} files "
        f"({c['added']} added, {c['removed']} removed, {c['changed']} changed)"
        for source, c in changes["inputs"].items()
    ]
    for table, change in changes["tables"].items():
        rows = change["rows"]
        if "missing_from" in change:
            lines.append(f"{table}: not in the {change['missing_from']} build")
            continue
        columns = _counts(change["columns"])
        same = "same content" if change["same"] else "content differs"
        lines.append(
            f"{table}: rows {rows['old']:,} -> {rows['new']:,}, {same}"
            + ("" if columns == "none" else f", columns: {columns}")
        )
        if past := change.get("past"):
            gone, changed = f"{past['gone']:,} gone", f"{past['changed']:,} changed"
            lines.append(f"  of the rows it had: {gone}, {changed}")
    return lines
