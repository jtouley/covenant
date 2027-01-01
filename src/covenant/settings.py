"""A value that the project keeps, such as a tolerance or the day of the build, named in a contract.

`$as_of` stands for it wherever a contract takes a value, or SQL over the source's columns. Its type
stands in covenant.yaml, and so does the dbt variable that holds it, if that has another name. The
value stands in neither:

    settings:
      as_of: {type: DATE}
      may_differ: {type: DOUBLE, var: pages.may_differ}    # a value inside a variable
      too_common: {type: "VARCHAR[]"}                      # a list of values

Only a whole `$name` counts: not one inside a text, as in '$5 off' or 'foo$', nor in a comment.
What is written into the model asks for the variable by its name, so that a build knows which models
use it (build/decided.py), and stops where it has no value, or one that the type would change
(macros/setting.sql, and setting_list.sql for a list).
"""

import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from covenant.column_types import holds_every
from covenant.contracts import ContractError
from covenant.project import Setting, read_yaml
from covenant.sqltext import APART

Settings = Mapping[str, Setting]
BUILD_ID = "build_id"  # covenant's own (buildid.py)
_NAMED = re.compile(r"\$([A-Za-z_]\w*)")
# What dbt writes into holds no setting any more.
_EITHER = re.compile(rf"(?:\{{\{{.*?\}}\}}|{APART.pattern})|{_NAMED.pattern}", re.DOTALL)

_CLOSES = re.compile(r"(?<=\})(?=\})")
_BITS = {"TINYINT": 8, "SMALLINT": 16, "INTEGER": 32, "BIGINT": 64}


def named(value: Any) -> str | None:
    """The setting that a value of a contract is, if it is one."""
    found = _NAMED.fullmatch(value) if isinstance(value, str) else None
    return found[1] if found else None


def names_in(value: Any) -> set[str]:
    """The settings that a value of a contract names, in SQL and wherever else one may stand."""
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return {name for one in value for name in names_in(one)}
    return {m[1] for m in _EITHER.finditer(value) if m[1]} if isinstance(value, str) else set()


def _declared(name: str, settings: Settings) -> Setting:
    if name == BUILD_ID:
        return Setting(type="VARCHAR")
    if name not in settings:
        raise ContractError(
            f"${name} is no setting of this project. Declare its type in covenant.yaml, as "
            f"settings: {{{name}: {{type: DATE}}}}, and give its value as the dbt variable {name}"
        )
    return settings[name]


def as_type(name: str, kind: str, settings: Settings) -> str:
    """A setting where a value of that type is asked for."""
    held = _declared(name, settings).type
    if not holds_every(held, kind):
        raise ContractError(f"${name} is a {held} by covenant.yaml, and a {kind} is asked for here")
    return f"CAST(${name} AS {kind})"


def _put(sql: str, settings: Settings, what: Callable[[str, Setting], str]) -> str:
    def put(found: re.Match[str]) -> str:
        name = found[1]
        return what(name, _declared(name, settings)) if name else found[0]

    return _EITHER.sub(put, sql)


def value(name: str | None, settings: Settings, variables: Mapping[str, Any]) -> Any:
    """What a setting holds among these dbt variables, or None."""
    if name is None or name not in settings:
        return None
    held: Any = variables
    for part in (settings[name].var or name).split("."):
        held = held.get(part) if isinstance(held, Mapping) else None
    return held


def variables(dbt_dir: Path, staged: Mapping[str, Any]) -> dict[str, Any]:
    """The dbt variables of a build as var() gives them to a model of the project: those of
    vars.yml or dbt_project.yml, over them those scoped to the project's name, and over both what
    the build was given. `staged` is what the build pinned of it (build/staged.py)."""
    said = read_yaml(dbt_dir / "dbt_project.yml") or {}
    file = dbt_dir / "vars.yml"  # dbt refuses variables in both
    kept = (read_yaml(file) or {} if file.is_file() else {}).get("vars") or said.get("vars") or {}
    scoped = kept.get(said.get("name"))
    # Of a file or folder that was given, dbt gets where it is on this machine, which is no number.
    places = dict.fromkeys(staged.get("paths") or {})
    return {
        **kept,
        **(scoped if isinstance(scoped, Mapping) else {}),
        **(staged.get("vars") or {}),
        **places,
    }


def count(name: str, settings: Settings, among: Mapping[str, Any]) -> int | str:
    """How many a setting says there may be: a whole number of 0 or more that its type holds.
    Otherwise why it says none."""
    held = value(name, settings, among)
    if type(held) is not int:
        return f"the setting {name} holds no whole number"
    if held < 0:
        return f"the setting {name} is below 0"
    kind = settings[name].type
    if held >= 2 ** (_BITS[kind] - 1):
        return f"the setting {name} holds a number too large for its type, {kind}"
    return held


def typed(sql: str, settings: Settings) -> str:
    """The SQL with an empty value for each setting, to see that it holds together."""
    return _put(sql, settings, lambda _, setting: f"CAST(NULL AS {setting.type})")


def _call(name: str, setting: Setting) -> str:
    if name == BUILD_ID:
        return "covenant_build_id()"
    first, *rest = (setting.var or name).split(".")
    variable = f'var("{first}")' + "".join(f'["{part}"]' for part in rest)
    macro = "covenant_setting_list" if setting.type.endswith("[]") else "covenant_setting"
    if setting.may_be_empty:
        macro = "covenant_setting_or_null"
    return f'{macro}({variable}, "{name}", {json.dumps(setting.type)})'


def asked_of_dbt(sql: str, settings: Settings) -> str:
    """The SQL as dbt gets it."""
    return _put(sql, settings, lambda name, setting: f"{{{{ {_call(name, setting)} }}}}")


def in_jinja(sql: str, settings: Settings) -> list[str]:
    """The SQL as Jinja's own texts, and the settings between them: what a macro is given."""
    parts, at = [], 0
    for found in _EITHER.finditer(sql):
        if name := found[1]:
            parts += [_text(sql[at : found.start()]), _call(name, _declared(name, settings))]
            at = found.end()
    return [part for part in [*parts, _text(sql[at:])] if part]


def _text(sql: str) -> str:
    """A text in Jinja, in whichever quotes it needs no escape for. Nothing in it reads as the end
    of what dbt writes into."""
    if not sql:
        return ""
    held = json.dumps(sql, ensure_ascii=False)
    if '"' in sql and "'" not in sql:
        held = "'" + held[1:-1].replace('\\"', '"') + "'"
    return _CLOSES.sub(f"{held[0]} ~ {held[0]}", held)
