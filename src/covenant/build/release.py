"""Which build is served, and why: the gate, the serving log, the build diff.

The gate (`judge`) reads dbt's own record of the run, never only its exit code, and sorts every
result into:

    model error   a model failed to build, or one the project declares has no
                  result
    rule error    a test could not run: it errored, has no result, or a contract
                  rule has no test in the dbt project at all
    rule failed   a test ran and its data broke it
    not evaluated a test that dbt passed though its query could give no row, whatever
                  the tables hold (looked.py), or a contract's rule that found no value
                  to judge. A test that only warns is recorded and holds nothing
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
from, to and why to builds/serving_log.jsonl. That file is only ever appended to, and what the
owner decided is read from it alone, so it holds after a build's folder is deleted and on another
machine: a rollback writes down the digest of every table it left.

From QuantFlux's release.py: the gate is health-data-registry's release_gate.py; the serving
log, rollback and build diff are coffee-data-tracker's quality.py.
"""

import json
import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from covenant.build.lineage import called
from covenant.build.looked import Asking, Unjudged, at_nothing
from covenant.build.manifest import BUILD_ID_ENV, node_name
from covenant.build.mark import own as covenants
from covenant.contracts import Allowance
from covenant.files import append_record, read_records, run_url, who
from covenant.lake.store import atomic_write
from covenant.sqltext import without_values

LATEST = "LATEST"
SERVING_LOG = "serving_log.jsonl"
# In builds/ of a lake without a build, until a pull that is to bring the one in use is done.
PULLING = ".pull-unfinished"
# One line for each run of dbt, whether its build passed or not.
RUNS = "runs.jsonl"
OWNERS_CHOICE = ("rollback", "accept_shrink")
# `serve_draft` is what the owner looked at first, and `reexport` serves the build in use once more,
# for what is written out of it.
MOVES = ("serve", "serve_draft", *OWNERS_CHOICE, "reexport")
# These say something of a build and leave LATEST where it was.
NOTES = ("hold", "repeat", "draft", "adopt")
ACTIONS = (*MOVES, *NOTES)
BUILT_TYPES = ("model", "seed", "snapshot")
TEST_TYPES = ("test", "unit_test")
# dbt's flags that build the models without their rows, and what the tests then judged.
PARTIAL = {"empty": "no rows", "sample": "a part of the rows"}
# The packages dbt brings, and what a project may replace of them though a test reads it: where a
# table goes, and whether the rows that a test finds go into one.
DBTS_OWN = ("dbt", "dbt_duckdb")
OWN_NAMES = re.compile("generate_(schema|alias|database)_name|should_store_failures")
# What dbt's settings of a test are where nothing changes what it judges. Those of a test
# covenant wrote are these, and the severity its contract gives it.
UNTOUCHED: Mapping[str, Any] = {
    "where": None,
    "limit": None,
    "fail_calc": "count(*)",
    "warn_if": "!= 0",
    "error_if": "!= 0",
}
# What the odcs_check macros raise where a rule about values finds none.
NOTHING_TO_JUDGE = "Not evaluated:"
# Other words for "any broken row".
ANY_ROW = re.compile(r"\s*(!=\s*0|<>\s*0|>\s*0|>=\s*1)\s*")


# Whether a node is what a contract promises: its model, or a rule of it.
Contracted = Callable[[str, Mapping[str, Any]], bool]

# -------------------------------------------------------------------- the gate


@dataclass
class Verdict:
    """One dbt run, sorted. Each item is {node, status, message}."""

    model_errors: list[dict[str, str]] = field(default_factory=list)
    rule_errors: list[dict[str, str]] = field(default_factory=list)
    rule_failures: list[dict[str, str]] = field(default_factory=list)
    not_evaluated: list[dict[str, str]] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    warnings: list[dict[str, str]] = field(default_factory=list)
    incomplete: list[str] = field(default_factory=list)
    # The loads of a history that a rule of their source refuses (past_loads.py).
    refused_loads: list[str] = field(default_factory=list)
    left_out: list[str] = field(default_factory=list)
    # The tables of nodes that only report, by their name in the warehouse.
    reported: list[str] = field(default_factory=list)
    # dbt's unit tests, where the project has its builds leave them out.
    unit_tests_left_out: list[str] = field(default_factory=list)
    # The tests that dbt passed and that had nothing to judge, with how that came: each of
    # `not_evaluated` too, those that only warn, those skipped on purpose, those without a row, and
    # those of which that could not be told, which passed.
    not_judged: dict[str, dict[str, str]] = field(default_factory=dict)
    # How each test ended that the project asks for before it serves a build.
    asked: dict[str, str] = field(default_factory=dict)
    models_built: int = 0
    tests_passed: int = 0

    @property
    def passed(self) -> bool:
        return not (
            self.incomplete
            or self.refused_loads
            or self.model_errors
            or self.rule_errors
            or self.rule_failures
            or self.not_evaluated
            or self.skipped
        )

    def reason(self) -> str:
        """Why the build is held, in plain words; empty when it passed."""
        parts = list(self.incomplete)
        if self.refused_loads:
            parts.append(f"{len(self.refused_loads)} earlier load(s) of a history broke a rule")
        for items, what in (
            (self.model_errors, "model(s) not built"),
            (self.rule_errors, "rule(s) could not run"),
            (self.rule_failures, "rule(s) failed"),
            (self.not_evaluated, "rule(s) not evaluated"),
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
    return str(node.get("name") or node_name(uid))


def _sort_result(
    verdict: Verdict,
    result: Mapping[str, Any],
    node: Mapping[str, Any],
    failed: Collection[str],
    hidden: bool,
    key: str,
    unjudged: Unjudged | None,
) -> None:
    """`failed` are the models that did not build, so a test of one had nothing to judge. dbt's
    message may repeat a value, which `hidden` leaves out, save what covenant said itself."""
    uid = str(result.get("unique_id", ""))
    kind, status = _kind(uid, node), str(result.get("status", ""))
    message = str(result.get("message") or "")
    if unjudged is not None:
        return _not_judged(verdict, unjudged, node)
    name, told = _name(uid, node), message
    if hidden:
        ours = covenants(message, key)
        told = without_values(message) if ours is None else ours.removeprefix(f"{name}: ")
    item = {"node": name, "status": status, "message": told[:500]}
    untested = kind in TEST_TYPES and status == "error" and _reads(node) & {*failed}
    if status == "skipped" or untested:
        verdict.skipped.append(item)
    elif kind in TEST_TYPES:
        _sort_test(verdict, status, message, item)
    elif kind in BUILT_TYPES and status == "success":
        verdict.models_built += 1
    elif kind in BUILT_TYPES or status != "success":  # anything else fails closed
        verdict.model_errors.append(item)


def _sort_test(verdict: Verdict, status: str, message: str, item: dict[str, str]) -> None:
    if status == "pass":
        verdict.tests_passed += 1
        return
    sorted_to = {"warn": verdict.warnings, "fail": verdict.rule_failures}
    if status == "error" and NOTHING_TO_JUDGE in message:
        sorted_to[status] = verdict.not_evaluated
    # error, or a status this gate does not know: it did not run
    sorted_to.get(status, verdict.rule_errors).append(item)


def _not_judged(verdict: Verdict, unjudged: Unjudged, node: Mapping[str, Any]) -> None:
    """Sort a test that dbt passed and that had nothing to judge. One that could not be evaluated
    holds the build, unless no failure of it would."""
    warns = str((node.get("config") or {}).get("severity", "error")).lower() == "warn"
    severity = "warning" if warns else "error"
    said = {"outcome": unjudged.outcome, "why": unjudged.why, "severity": severity}
    verdict.not_judged[unjudged.test] = said
    if unjudged.outcome == "could_not_be_told":
        verdict.tests_passed += 1
    if unjudged.outcome == "not_evaluated" and not warns:
        verdict.not_evaluated.append(
            {"node": unjudged.test, "status": "not evaluated", "message": unjudged.why}
        )


def _no_result(name: str, message: str) -> dict[str, str]:
    return {"node": name, "status": "no result", "message": message}


def _reads(node: Mapping[str, Any]) -> set[str]:
    return {*((node.get("depends_on") or {}).get("nodes") or [])}


def _attached_to(node: Mapping[str, Any]) -> str:
    """The model a test is attached to."""
    return str(node.get("attached_node") or "").rpartition(".")[2]


def _apart(verdict: Verdict, nodes: Mapping[str, Any], left_out: Collection[str]) -> set[str]:
    """The models that a build was told to do without, and the tests that read one."""
    models = {
        uid
        for uid, node in nodes.items()
        if _name(uid, node) in left_out and _kind(uid, node) in BUILT_TYPES
    }
    if unknown := set(left_out) - {_name(uid, nodes[uid]) for uid in models}:
        verdict.incomplete.append(f"no model is named {', '.join(sorted(unknown))}, to be left out")
    return models | {
        uid
        for uid, node in nodes.items()
        if _kind(uid, node) in TEST_TYPES and models & _reads(node)
    }


def _hooks(node: Mapping[str, Any]) -> bool:
    config = node.get("config") or {}
    return bool(config.get("pre-hook") or config.get("post-hook"))


def _reporting(
    verdict: Verdict,
    nodes: Mapping[str, Any],
    tag: str | None,
    contracted: Contracted,
    reports: Collection[str],
) -> set[str]:
    """The nodes that only report: those with the tag, and all that read one. A model or a rule of
    a contract is one only where that contract says so too (`reports`)."""
    found = {uid for uid, node in nodes.items() if tag and tag in (node.get("tags") or [])}
    while more := {uid for uid, node in nodes.items() if _reads(node) & found} - found:
        found |= more
    if tag and not found:
        verdict.incomplete.append(f"build.report_only: nothing in the dbt project is tagged {tag}")
    if hooked := sorted(_name(u, nodes[u]) for u in found if _hooks(nodes[u])):
        verdict.incomplete.append(
            f"{', '.join(hooked)} can't have a hook, as what only reports ({tag}) runs after the "
            "tests, and a hook could change a table that they passed"
        )
    if promised := sorted(_name(u, nodes[u]) for u in found if contracted(u, nodes[u])):
        verdict.incomplete.append(
            f"{', '.join(promised)} can't only report ({tag}): a contract promises it, and says "
            "no reportOnly"
        )
    if untold := sorted({*reports} - {_name(u, nodes[u]) for u in found}):
        verdict.incomplete.append(
            f"{', '.join(untold)}: the contract says reportOnly, and no model of that name has the "
            f"tag {tag} in the dbt project or reads one that has (build.report_only)"
        )
    verdict.reported = sorted(
        f"{nodes[uid].get('schema')}.{nodes[uid].get('alias') or _name(uid, nodes[uid])}"
        for uid in found
        if _kind(uid, nodes[uid]) in BUILT_TYPES
    )
    return found


def _may_skip(
    verdict: Verdict, nodes: Mapping[str, Any], names: Iterable[str], contracted: Contracted
) -> None:
    """Refuse an excuse for a test that is not there, or that a contract asks for."""
    tests = {_name(u, n): (u, n) for u, n in nodes.items() if _kind(u, n) == "test"}
    for name in sorted(names):
        if name not in tests:
            verdict.incomplete.append(
                f"build.may_skip names {name}, which is no test of the dbt project"
            )
        elif contracted(*tests[name]):
            verdict.incomplete.append(
                f"build.may_skip names {name}, which is a contract's rule: no build does without it"
            )


def _asked(verdict: Verdict, rows: Collection[Any], nodes: Mapping[str, Any], names: Any) -> None:
    """How each named test ended. One that no file declares is a mistake in the setting."""
    declared = {_name(u, n) for u, n in nodes.items() if _kind(u, n) in TEST_TYPES}
    if unknown := sorted({*names} - declared):
        verdict.incomplete.append(
            f"build.servable_if names {', '.join(unknown)}, which is no test of the dbt project "
            "that a build runs"
        )
    ended = {
        _name(uid, nodes.get(uid) or {}): str(row.get("status"))
        for row in rows
        if (uid := str(row.get("unique_id", "")))
    }
    ended |= {
        name: said["outcome"].replace("_", " ")
        for name, said in verdict.not_judged.items()
        if said["outcome"] != "could_not_be_told"
    }
    verdict.asked = {name: ended.get(name, "never ran") for name in names}


def _written_in(
    verdict: Verdict,
    nodes: Mapping[str, Any],
    contracted: Contracted,
    never_stored: Collection[str],
) -> set[str]:
    """The ephemeral models, whose SQL dbt writes into what reads them: no run has a result for
    one. A contract promises a table, so its model is one of them only where its layer says so too
    (`never_stored`), and then it has to be one."""
    found = {
        uid
        for uid, node in nodes.items()
        if (node.get("config") or {}).get("materialized") == "ephemeral"
    }
    stored = {
        _name(u, n) for u, n in nodes.items() if _kind(u, n) in BUILT_TYPES and u not in found
    }
    if wrong := sorted(stored & {*never_stored}):
        verdict.incomplete.append(
            f"{', '.join(wrong)}: covenant.yaml says that it is never stored (materialized: "
            "ephemeral), and the dbt project stored it. Take out what says otherwise there"
        )
    return {
        uid
        for uid in found
        if not contracted(uid, nodes[uid]) or _name(uid, nodes[uid]) in never_stored
    }


def _unreached(
    verdict: Verdict,
    nodes: Mapping[str, Any],
    seen: set[str],
    left_out: Collection[str],
    contracted: Contracted,
) -> None:
    """Each node the project declares that the run never reached. The models the build was told to
    do without, and the project's own tests that read one, are named apart. `contracted` says
    whether a test is a contract's: no build does without one of those."""
    apart = _apart(verdict, nodes, left_out)
    for uid, node in ((uid, node) for uid, node in nodes.items() if uid not in seen):
        kind = _kind(uid, node)
        if uid in apart and kind in TEST_TYPES and contracted(uid, node):
            verdict.incomplete.append(
                f"{_name(uid, node)} is a contract's rule and reads a model that this build was "
                f"told to leave out ({', '.join(sorted(left_out))}), so it never ran"
            )
            continue
        if uid in apart:
            verdict.left_out.append(_name(uid, node))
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
        if _kind(uid, node) in TEST_TYPES and _attached_to(node) in models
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
        if _kind(uid, node) != "test" or _attached_to(node) not in models or config is None:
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
    reached = called({"depends_on": {"macros": todo}}, macros)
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
    left_out: Collection[str] = (),
    before: Sequence[Path] = (),
    report_only: str | None = None,
    reports: Collection[str] = (),
    never_stored: Collection[str] = (),
    asked: Collection[str] = (),
    unit_tests: bool = True,
    hidden: bool = False,
    key: str = "",
    asking: Asking = Asking(None),  # noqa: B008 - it can't be changed
) -> Verdict:
    """Sort one dbt build (run_results.json and manifest.json in `target`).

    `expected` names the test of every contract quality rule with its severity, `models` the model
    of every contract, both without those that only report; the other tests come from dbt's
    manifest. `build_id` and `project`, when given, must be the ones the run record names.
    `left_out` names the models that dbt was told to do without. `before` are the targets of dbt
    runs that belong to the same build and came first, as where the models ran apart from the tests.
    `report_only` is the tag of nodes that decide nothing, and `reports` names the models of the
    contracts that say so of themselves; `never_stored` those of the models that covenant.yaml has
    dbt make no table of. `asked` names the tests whose outcome is wanted. Without
    `unit_tests` dbt's own decide nothing either. `hidden` says that no value of a row may be told,
    and `key` knows what covenant said of a failure itself (mark.py).
    `asking` says where to look whether a test that passed had judged anything, and which may not.
    """
    verdict = Verdict()
    runs = [
        (_read(folder / "run_results.json"), _read(folder / "manifest.json"))
        for folder in (*before, target)
    ]
    whole = [(results, parsed) for results, parsed in runs if results and parsed]
    if len(whole) < len(runs):
        verdict.incomplete.append("dbt's run record could not be read, so nothing was judged")
        return verdict
    manifest = whole[-1][1]
    units = manifest.get("unit_tests") or {}
    nodes = {**(manifest.get("nodes") or {}), **(units if unit_tests else {})}
    verdict.unit_tests_left_out = (
        [] if unit_tests else sorted(_name(u, n) for u, n in units.items())
    )

    def contracted(uid: str, node: Mapping[str, Any]) -> bool:
        return _attached_to(node) in models or _name(uid, node) in {*expected, *models}

    idle = _reporting(verdict, nodes, report_only, contracted, reports)
    idle |= set() if unit_tests else units.keys()
    rows = [
        row
        for results, _ in whole
        for row in results.get("results") or []
        if row.get("unique_id") not in idle
    ]
    failed = [
        uid
        for row in rows
        if _kind(uid := str(row.get("unique_id", "")), nodes.get(uid) or {}) in BUILT_TYPES
        and row.get("status") != "success"
    ]
    unjudged = {
        uid: found
        for folder in (*before, target)
        for uid, found in at_nothing(folder, asking, contracted).items()
    }
    for row in rows:
        uid = str(row.get("unique_id", ""))
        _sort_result(verdict, row, nodes.get(uid) or {}, failed, hidden, key, unjudged.get(uid))

    seen = {str(row.get("unique_id", "")) for row in rows} | idle
    seen |= _written_in(verdict, nodes, contracted, never_stored)
    _unreached(verdict, nodes, seen, left_out, contracted)
    _undeclared(verdict, manifest, models, expected)
    verdict.incomplete += _changed(nodes, models, expected) + _replaced(manifest)
    _asked(verdict, rows, nodes, asked)
    _may_skip(verdict, nodes, asking.may_skip, contracted)
    if not rows:
        verdict.incomplete.append("dbt's run record lists nothing built or tested")
    for results, parsed in whole:
        verdict.incomplete += _other_run(results, parsed, build_id, project)
    return verdict


def _other_run(
    results: Mapping[str, Any],
    manifest: Mapping[str, Any],
    build_id: str | None,
    project: str | None,
) -> list[str]:
    """Why the run record and the manifest are not both of one whole dbt run: this build's, and
    this project's."""
    ran, parsed = results.get("metadata") or {}, manifest.get("metadata") or {}
    flags = results.get("args") or {}
    found = [
        f"dbt ran with --{flag}, so its tests judged {judged}"
        for flag, judged in PARTIAL.items()
        if flags.get(flag)
    ]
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


def in_use(log: Iterable[Mapping[str, Any]]) -> str | None:
    """The build that a serving log says LATEST names: that of its last move. A build that is held
    or drafted while LATEST is gone is logged beside no build, and does not hide the one before."""
    moved = [entry["to"] for entry in log if entry["action"] in MOVES]
    return moved[-1] if moved else None


def lost(builds: Path, *, alone: bool = False) -> str | None:
    """What to do when LATEST is gone, though the log says that a build was in use: a new one would
    be compared with nothing, and served. With `alone` that is told only where that build is here:
    a draft is served by nobody unasked, and a project may keep the log elsewhere and no build."""
    if latest_id(builds) is not None:
        return None
    last = in_use(serving_log(builds))
    if last is None:
        if not (builds / PULLING).exists():
            return None
        return (
            "the pull that was to bring the build in use did not finish, so a new build would be "
            f"compared with nothing. Pull again, or delete {builds / PULLING} to do without"
        )
    said = f"{builds / LATEST} is missing, and the serving log says it named {last}"
    back = f"covenant rollback {last} --reason 'LATEST was lost'"
    tables = ("warehouse.duckdb", "served.duckdb")
    if (builds / last / "manifest.json").is_file() and any(
        (builds / last / file).is_file() for file in tables
    ):
        return f"{said}. Put it back first: {back}"
    if alone:
        return None
    return (
        f"{said}, whose tables are not here, so a new build would be compared with nothing. Where "
        f"a dataset keeps them: covenant pull, or covenant pull --build {last} and then {back}. "
        "Where no copy is left: covenant build --draft WHY, and then covenant serve BUILD "
        "--reason WHY once you have looked at it"
    )


def compared(moves: Iterable[Mapping[str, Any]], base: str) -> set[str]:
    """`base`, and the builds that these moves of LATEST served once the guard had compared them
    with it, by themselves or by way of another, or that the owner served by name."""
    found = {base}
    for entry in moves:
        if entry["action"] not in MOVES:
            continue
        if entry["from"] in found or entry["action"] in ("rollback", "serve_draft"):
            found.add(entry["to"])
    return found


def _entry(builds: Path, build_id: str, action: str, reason: str, to: str | None) -> dict[str, Any]:
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
    if not reason.strip():
        raise ValueError("a serving log entry needs a reason")
    return {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "who": who(),
        **run_url(),
        "action": action,
        "build_id": build_id,
        "from": latest_id(builds),
        "to": to,
        "reason": reason.strip(),
    }


def serve(
    builds: Path,
    build_id: str,
    *,
    action: str = "serve",
    reason: str,
    tables: Mapping[str, Mapping[str, Sequence[str]]] | None = None,
    without: Mapping[str, str] | None = None,
    bands: Sequence[str] = (),
) -> None:
    """Point builds/LATEST at a build. The one place LATEST moves; the move is
    logged first, so no move is ever unrecorded. The caller has checked that the
    build passed. `tables` is what tells each table again, by build, for a rollback, and `without`
    the tests that had not passed and that the owner did without, as each ended. `bands` names the
    bands over builds that held it and that the owner accepted: their past begins again with it."""
    if not (builds / build_id / "manifest.json").is_file():
        raise ValueError(f"no build {build_id} that passed its tests")
    entry = _entry(builds, build_id, action, reason, build_id)
    given = (("tables", tables), ("without", without), ("bands", [*bands]))
    more = {k: v for k, v in given if v}
    append_record(builds / SERVING_LOG, entry | more)
    atomic_write(builds / LATEST, build_id + "\n")


def hold(
    builds: Path,
    build_id: str,
    reason: str,
    *,
    differs: Collection[str] = (),
    bands: Sequence[str] = (),
) -> None:
    """Record that a build passed its tests but LATEST stayed where it was. `differs` names what
    came out otherwise when it was built again from the same inputs, and `bands` the bands over
    builds that it is out of: whoever serves it all the same accepts it there."""
    entry = _entry(builds, build_id, "hold", reason, latest_id(builds))
    given = (("differs", sorted(differs)), ("bands", [*bands]))
    more = {k: v for k, v in given if v}
    append_record(builds / SERVING_LOG, entry | more)


def draft(builds: Path, build_id: str, reason: str) -> None:
    """Record a build that was made to be looked at first, next to the build in use then."""
    append_record(
        builds / SERVING_LOG, _entry(builds, build_id, "draft", reason, latest_id(builds))
    )


def adopt(builds: Path, build_id: str, reason: str) -> None:
    """Record a release that was made before this log began (adopt.py)."""
    append_record(
        builds / SERVING_LOG, _entry(builds, build_id, "adopt", reason, latest_id(builds))
    )


def is_draft(builds: Path, build_id: str) -> dict[str, Any] | None:
    """The log's entry of a draft that nobody has ever served, nor any later build of the same
    inputs been judged by the guard."""
    log = serving_log(builds)
    if any(entry["to"] == build_id for entry in log):
        return None
    said = [e for e in log if e["build_id"] == build_id and e["action"] != "repeat"]
    return said[-1] if said and said[-1]["action"] == "draft" else None


def waiting(builds: Path) -> list[str]:
    """The drafts and the held builds since LATEST last moved, which the owner may yet serve."""
    found: dict[str, None] = {}
    for entry in reversed(serving_log(builds)):
        if entry["action"] in MOVES:
            break
        if entry["action"] in ("draft", "hold"):
            found[entry["build_id"]] = None
    return [*found]


def differed(builds: Path, build_id: str) -> str | None:
    """How this build came out otherwise when it was built again, unless it has come out the same
    since, or the owner served it as it was."""
    for entry in reversed(serving_log(builds)):
        if entry["build_id"] == build_id and entry.get("differs"):
            return str(entry["reason"])
        if entry["build_id"] == build_id and entry["action"] in (*OWNERS_CHOICE, "repeat"):
            return None
    return None


def repeated(builds: Path, build_id: str) -> None:
    """Record that a build that once came out otherwise now came out the same."""
    if differed(builds, build_id):
        reason = "built again from the same inputs, every table is the same"
        entry = _entry(builds, build_id, "repeat", reason, latest_id(builds))
        append_record(builds / SERVING_LOG, entry)


def earlier(builds: Path) -> list[str]:
    """The builds that were in use before the present one took over, the one that was so last
    first, without those that the owner took back and has not served again."""
    log, current = serving_log(builds), latest_id(builds)
    took_over = [n for n, e in enumerate(log) if e["to"] == current and e["from"] != current]
    back = [entry for entry, took_back in _decisions(log) if took_back]
    # In the order of the last move to each.
    found: dict[str, None] = {}
    for entry in log[: took_over[-1] + 1] if took_over else log:
        if any(entry is one for one in back):
            found.pop(entry["from"], None)
        if entry["action"] in (*MOVES, "adopt"):
            named = entry["build_id"] if entry["action"] == "adopt" else entry["to"]
            found.pop(named, None)
            found[named] = None
    return [build_id for build_id in reversed(found) if build_id != current]


def replaced_by(builds: Path, build_id: str) -> str | None:
    """The build LATEST named before it last moved to `build_id`."""
    for entry in reversed(serving_log(builds)):
        if entry["to"] == build_id and entry["from"] not in (None, build_id):
            return str(entry["from"])
    return None


def _decisions(log: list[dict[str, Any]]) -> list[tuple[dict[str, Any], bool]]:
    """Each build the owner served by name, newest first, and whether that took back the one it
    left. It did not where the build served had been held, or was newer than the one it left:
    `covenant rollback` serves those too."""
    held: dict[str, int] = {}  # each by when it was first held or drafted
    first: dict[str, int] = {}
    found = []
    for n, entry in enumerate(log):
        before, after = entry["from"], entry["to"]
        if entry["action"] == "adopt":  # it was in use, before this log began
            first.setdefault(entry["build_id"], n)
            continue
        if entry["action"] in NOTES:
            held.setdefault(entry["build_id"], n)
            continue
        newer = first.get(after, held.get(after, -1)) > first.get(before, n)
        if entry["action"] in OWNERS_CHOICE:
            moved_off = entry["action"] == "rollback" and before not in (None, after)
            found.append((entry, moved_off and not newer))
        first.setdefault(after, n)
    return found[::-1]


# What tells each table of a build again: one digest, as older covenants logged it, or several,
# of which one is enough (manifest.marks).
Marks = Mapping[str, Any]


def _alike(one: Marks, other: Marks) -> set[str]:
    """The tables that are the same in both."""

    def marks(found: Any) -> set[Any]:
        return {*found} if isinstance(found, list | tuple) else {found}

    return {t for t in one.keys() & other.keys() if marks(one[t]) & marks(other[t])}


def _came_back(here: Marks, left: Marks, back: Marks) -> set[str]:
    """The tables that hold again what they held in the build that was left, of those that a
    rollback changed. Where nothing says what it went back to, only all of them alike tell."""
    again = _alike(here, left)
    if back:
        return again - _alike(here, back)
    return again if again == here.keys() & left.keys() else set()


def rolled_back(
    builds: Path,
    build_id: str,
    here: Marks,
    held: Callable[[str, Marks], Marks],
    set_aside: Callable[[str, str], bool] = lambda left, back: False,
) -> str | None:
    """Why the owner took back this build, or a table that it holds again, unless a later decision
    served it after all. Only the owner's decisions count: another machine's log may be merged into
    this one, with builds that it served by itself.

    `here` is what tells each table that this build would serve. `held` gives the same of another
    build, from its id and what the log keeps of it: nothing, where an older covenant wrote that.
    `set_aside` says whether a file that came with the build that was left is out of the lake: the
    owner has then said what was wrong with it, and its other tables may come back."""
    settled: set[str] = set()
    for entry, took_back in _decisions(serving_log(builds)):
        before, after, kept = entry["from"], entry["to"], entry.get("tables") or {}
        if after == build_id:
            return None
        if took_back and before == build_id:
            return f"it was rolled back: {entry['reason']}"
        back = held(after, kept.get(after, {}))
        left = held(before, kept.get(before, {})) if took_back else {}
        again = _came_back(here, left, back) - settled
        if again and not set_aside(before, after):
            holds = "holds" if len(again) == 1 else "hold"
            return f"{', '.join(sorted(again))} {holds} what was rolled back: {entry['reason']}"
        settled |= _alike(here, back)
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
        a, b = (
            {e.get("period") or e["name"]: e for e in side.get(source, [])} for side in (old, new)
        )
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


def _fell(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, dict[str, int]]:
    """The columns of which a smaller share of the rows is filled than before, with how many were
    and are. A build that an older covenant made has no counts, so nothing is known then."""
    if "filled" not in old or "filled" not in new:
        return {}
    both = [name for name, _ in new["columns"] if name in {name for name, _ in old["columns"]}]
    counts = {
        name: {
            "old": old["filled"].get(name, old["rows"]),
            "new": new["filled"].get(name, new["rows"]),
        }
        for name in both
    }
    return {
        name: n for name, n in counts.items() if n["new"] * old["rows"] < n["old"] * new["rows"]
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
            "same": all(a[part] == z[part] for part in ("rows", "columns", "sha256")),
            "rows": {"old": a["rows"], "new": z["rows"]},
            "columns": _column_changes(a["columns"], z["columns"]),
        }
        if fell := _fell(a, z):
            out[table]["fell"] = fell
        # Only what both builds expected: a contract excuses no change that came with it.
        if apart := sorted({*a.get("expected", ())} & {*z.get("expected", ())}):
            out[table]["expected"] = apart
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


def judge_emptied(
    change: dict[str, Any],
    limit: float,
    warns: Collection[str],
    optional: Mapping[str, str | None],
) -> None:
    """Name in the change of a table which `optional` columns are `empty` now, each with the reason
    that its contract gives for that, and which of those in `warns` are `emptied`: they lost `limit`
    or more of the share of rows that they were filled in. A few values that are missing tell
    nothing of a share, so FEWEST have to lack; but a column that at least half of the rows had, and
    now none has, tells in a table of any size."""
    before, now = change["rows"]["old"], change["rows"]["new"]
    for column, filled in change.get("fell", {}).items():
        if column not in optional:
            continue
        expected = filled["old"] * now / before
        lacking, half = expected - filled["new"], 2 * filled["old"] >= before and filled["old"] > 1
        if not filled["new"] and (half or lacking >= FEWEST):
            change.setdefault("empty", {})[column] = optional[column]
        elif column in warns and lacking >= max(FEWEST, limit * expected):
            change.setdefault("emptied", []).append(column)


def told_empty(changes: Mapping[str, Any]) -> list[str]:
    """A line for each column that lost much of what it held between two builds."""
    return [
        f"{table}.{column} was filled in {_share(change, column, 'old')} of "
        f"{change['rows']['old']:,} rows, and is in {_share(change, column, 'new')} of "
        f"{change['rows']['new']:,}"
        for table, change in changes["tables"].items()
        for column in change.get("emptied", ())
    ]


def _share(change: Mapping[str, Any], column: str, side: str) -> str:
    return f"{change['fell'][column][side] / change['rows'][side]:.1%}"


def _lost(change: Mapping[str, Any]) -> int:
    """Rows the table had that are gone. New rows never make up for them, where
    the rows were matched by key."""
    if "past" in change:
        return int(change["past"]["gone"])
    return int(change["rows"]["old"] - (change["rows"]["new"] or 0))


def _taken(change: Mapping[str, Any]) -> int:
    """How many of those its contract excuses, because whoever they are of was taken out
    (taken_out.py). None of a table that is empty now, nor where more names went than it says."""
    found = (change.get("past") or {}).get("taken")
    if not found or not change["rows"]["new"] or found["names"] > found["most"]:
        return 0
    return int(found["rows"])


def _beside(change: Mapping[str, Any]) -> str:
    """What to say of rows that were taken out, or may have been, beside how many were lost."""
    found = (change.get("past") or {}).get("taken")
    if not found:
        return ""
    if why := found.get("unknown"):
        return f", and nothing tells which of them were taken out: {why}"
    if not found["rows"]:
        return ""
    of = f"{found['rows']:,} of {_names(found['names'])} in {found['list']}"
    if _taken(change):
        return f", beside {of}"
    if found["names"] > found["most"]:
        return f", {of}, where its contract excuses {_names(found['most'])} at most"
    return f", {of}"


def _names(n: int) -> str:
    return f"{n:,} name{'' if n == 1 else 's'}"


# How many values that were to be expected a column lacks before a share of them tells anything, as
# for the check columns_have_values.
FEWEST = 10

# What each served table's contract allows it to lose and to change (contracts.Allowance).
Allowed = Mapping[str, Mapping[str, Allowance]]


def _moved(
    changes: Mapping[str, Any], limit: float, served: Allowed
) -> Iterator[tuple[str, str | None]]:
    """Each served table where more than `limit` of the rows it had are gone, or hold other values,
    and each column that is empty now, in plain words, with what explains it. Only its contract
    excuses a row that is gone or an empty column, and nothing a table that lost all its rows.
    `served` names the tables served now: one whose contract was removed is not a shrink, since the
    contract-version check judges that."""
    most = Decimal(str(limit))  # 0.29 as a float is a little less, and 29 of 100 would be more
    for table, change in changes["tables"].items():
        before, past = change["rows"]["old"], change.get("past") or {}
        if table not in served or not before:
            continue
        yield from _gone(table, change, most, served[table].get("mayLose"))
        own = served[table].get("mayChange")
        # Of the rows that are left too, or many taken out would hide what changed in the others.
        changed = ("changed", past.get("changed", 0), before - _taken(change))
        yield from _judged(table, changed, most, _why(change), own)
        yield from _empty(table, change)


def _empty(table: str, change: Mapping[str, Any]) -> Iterator[tuple[str, str | None]]:
    """Each column that lost every value it had, in plain words, with its contract's leave."""
    for column, reason in change.get("empty", {}).items():
        yield (
            f"{table}.{column} holds nothing in {change['rows']['new']:,} rows, and was filled "
            f"in {_share(change, column, 'old')} of {change['rows']['old']:,}",
            f"its contract lets it be empty: {reason}" if reason else None,
        )


def _why(change: Mapping[str, Any]) -> str | None:
    """What explains other values in a table."""
    if by := change.get("by"):
        return f"{', '.join(by)} changed how it is made"
    return "its rows are pooled" if (change.get("past") or {}).get("pooled") else None


def _gone(
    table: str, change: Mapping[str, Any], most: Decimal, own: Allowance | None
) -> Iterator[tuple[str, str | None]]:
    """The rows that were taken out, with why, and those that were lost. The second are judged as if
    the first had never been there, or many taken out would hide a few that were lost."""
    before, taken = change["rows"]["old"], _taken(change)
    if taken:
        found = change["past"]["taken"]
        why = f"{_names(found['names'])} in {found['list']}: {found['reason']}"
        yield f"{table}: {taken:,} of {before:,} rows were taken out", why
    may_lose = own if change["rows"]["new"] else None
    lost = ("lost", _lost(change) - taken, before - taken)
    yield from _judged(table, lost, most, None, may_lose, _beside(change))


def _judged(
    table: str,
    found: tuple[str, int, int],
    most: Decimal,
    explained: str | None,
    own: Allowance | None,
    beside: str = "",
) -> Iterator[tuple[str, str | None]]:
    """How many of how many rows `found` says were lost or changed, by the limit for all tables or
    by the one that its contract gives."""
    what, n, before = found
    if n <= most * before and (own is None or own.covers(n, before)):
        return
    said = f"{table} {what} {n:,} of {before:,} rows ({n / before:.1%}){beside}"
    if own is None:
        yield said, explained
    elif not own.covers(n, before):
        yield f"{said}, where its contract allows {own}", explained
    else:
        yield said, f"its contract allows {own}: {own.reason}"


def shrunk(changes: Mapping[str, Any], limit: float, served: Allowed) -> list[str]:
    """What holds a build: too many earlier rows gone, or changed and nothing explains it, or a
    column without any value."""
    return [said for said, why in _moved(changes, limit, served) if why is None]


def let_through(changes: Mapping[str, Any], limit: float, served: Allowed) -> list[str]:
    """What would hold a build if nothing explained it, each with what does."""
    return [f"{said}: {why}" for said, why in _moved(changes, limit, served) if why]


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
        lines += _beneath(change)
    return lines


def _beneath(change: Mapping[str, Any]) -> Iterator[str]:
    """What more there is to say of a table that both builds have."""
    if past := change.get("past"):
        counts = [f"{past[n]:,} {n}" for n in ("gone", "changed", "ended") if n in past]
        yield f"  of the rows it had: {', '.join(counts)}"
    if found := (change.get("past") or {}).get("taken"):
        known = f"{found['rows']:,} of {_names(found['names'])} in {found['list']}"
        known += f": {found['reason']}" if _taken(change) else ", which excuses none"
        yield f"  of those gone, taken out: {found.get('unknown') or known}"
    if apart := change.get("expected"):
        yield f"  not counted, as its contract expects it: {', '.join(apart)}"
    if by := change.get("by"):
        yield f"  made otherwise than before: {', '.join(by)} changed"
    for column in (*change.get("empty", ()), *change.get("emptied", ())):
        shares = " -> ".join(_share(change, column, side) for side in ("old", "new"))
        yield f"  emptied: {column}, filled in {shares} of the rows"
