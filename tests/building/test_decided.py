"""What decides the rows of an incremental table, read from texts. No build."""

from pathlib import Path

import pytest

from covenant.build.decided import _dbt_calls, _hash, _said, _vars_apart
from covenant.build.imports import reached
from covenant.build.run import _settings

KIT = {
    "__init__.py": "",
    "a.py": "from kit import b",
    "b.py": "import kit.deep.c",
    "alone.py": "",
    "deep/__init__.py": "",
    "deep/c.py": "from .. import d\nfrom .e import thing",
    "deep/e.py": "thing = 1",
    "deep/f.py": "",
    "d.py": "",
    "listed/__init__.py": "__all__ = ['one']",
    "listed/one.py": "",
    "data.csv": "",
}
ALL = {name for name in KIT if name.endswith(".py")}


def reach(tmp_path: Path, model: str, **more: str) -> set[str]:
    kit = tmp_path / "kit"
    for name, text in {**KIT, **{f"{name}.py": text for name, text in more.items()}}.items():
        (kit / name).parent.mkdir(parents=True, exist_ok=True)
        (kit / name).write_text(text)
    (tmp_path / "model.py").write_text(model)
    found = reached(tmp_path / "model.py", {"kit": kit})
    return {path.relative_to(kit).as_posix() for path in found}


DEEP = {"deep/__init__.py", "deep/c.py", "deep/e.py", "d.py"}


@pytest.mark.parametrize(
    ("model", "found"),
    [
        ("import json, numpy.linalg", set()),
        ("from kit.a import x", {"__init__.py", "a.py", "b.py", *DEEP}),
        ("from kit.b import *", {"__init__.py", "b.py", *DEEP}),
        ("def model(dbt, session):\n    from kit.d import x", {"__init__.py", "d.py"}),
        # A part that is named, and that some other file may have imported.
        ("import kit\nkit.deep.f.run()", {"__init__.py", "deep/__init__.py", "deep/f.py"}),
        ("import kit as k\nk.d.run()", {"__init__.py", "d.py"}),
        ("from kit import deep\ndeep.f.run()", {"__init__.py", "deep/__init__.py", "deep/f.py"}),
        ("from kit.d import x\nx.alone.b", {"__init__.py", "d.py"}),
        ("from importlib import resources\nimport kit.d", {"__init__.py", "d.py"}),
    ],
)
def test_the_modules_that_a_model_reaches(tmp_path, model, found) -> None:
    assert reach(tmp_path, model) == found


@pytest.mark.parametrize(
    "model",
    [
        "import importlib\nimportlib.import_module('kit.' + name)",
        "from importlib import import_module",
        "import kit\ngetattr(kit, name).run()",
        "from kit.listed import *",
        "__import__(name)",
        "import sys\nsys.modules['kit.d'].run()",
    ],
)
def test_an_import_that_is_worked_out_has_every_module_count(tmp_path, model) -> None:
    assert reach(tmp_path, model) == ALL
    assert reach(tmp_path, "import kit.d", d=model) == ALL


def test_a_name_that_is_worked_out_has_every_macro_or_variable_count() -> None:
    said = _said(
        "select foo {{ adapter.dispatch('one', 'dbt')(two) }} {# var(q) #} {{ var('v', 3) }}"
    )
    assert {"one", "two"} <= said.words and "foo" not in said.words and "q" not in said.words
    assert said.variables == {("v",)} and not said.any_macro and not said.any_variable
    assert _said("{% set f = context['shop']['money'] %}").any_macro is False
    for text in (
        "{{ context[name]() }}",
        "{{ adapter.dispatch(name)() }}",
        "{{ context['a'][b] }}",
    ):
        assert _said(text).any_macro
    assert _said("{{ var(name) }}").any_variable
    assert _said("{{ var('a' ~ name) }}").any_variable
    assert _said("{{ 'open").any_macro  # which dbt will refuse


@pytest.mark.parametrize(
    ("text", "path"),
    [
        ("var('a')", ("a",)),
        ("f(var('a')['b'][\"c\"], 'x')", ("a", "b", "c")),
        ("var('a')['b'][name]", ("a", "b")),
        ("var('a').b", ("a",)),
        ("var('a', {})['b']", ("a",)),
    ],
)
def test_a_value_inside_a_variable_counts_by_itself(text, path) -> None:
    said = _said("{{ " + text + " }}")
    assert said.variables == {path} and not said.any_variable


def test_the_variables_of_a_dbt_project_stand_apart_unless_one_package_has_its_own(shop) -> None:
    given = {"limits": {"large": 5}, "day": "2026-01-01"}
    shop.edit("transform/dbt_project.yml", lambda d: d.update(vars=given))
    found, rest = _vars_apart(shop.project)
    assert found == given and rest
    shop.edit("transform/dbt_project.yml", lambda d: d["vars"].update(day="2026-01-02"))
    assert _vars_apart(shop.project)[1] == rest
    shop.edit("transform/dbt_project.yml", lambda d: d["vars"].update({d["name"]: {"day": "x"}}))
    assert _vars_apart(shop.project) == ({}, None)


@pytest.mark.parametrize("file", ["dbt_project.yml", "vars.yml"])
@pytest.mark.parametrize(
    "held",
    [
        "010",  # covenant's own reader refuses it
        "1:30",
        "2026-01-01",  # no JSON
        "{1: a, b: c}",  # no order among its keys
        "{2026-01-01: 1}",
        "!!set {x: null}",
        "&again [*again]",  # holds itself
    ],
)
def test_a_variable_that_dbt_takes_is_never_refused(shop, file, held) -> None:
    text = f"vars:\n  zip: {held}\n  9: kept\n"
    path = shop.root / "transform" / file
    path.write_text((path.read_text() if path.is_file() else "") + text)
    found, rest = _vars_apart(shop.project)
    assert rest and found.keys() == {"zip", "9"}
    assert _hash(found["zip"]) and _settings(shop.project)


@pytest.mark.parametrize("file", ["dbt_project.yml", "vars.yml"])
@pytest.mark.parametrize("key", ["1", "true", "null"])
def test_a_key_counts_with_its_type(shop, file, key) -> None:
    """Jinja tells `{1: a}` from `{"1": a}`, which JSON writes alike."""
    path = shop.root / "transform" / file
    before = path.read_text() if path.is_file() else ""
    hashes = []
    for held in (f"{{{key}: a}}", f"{{'{key}': a}}", f"[{{in: {{{key}: a}}}}]"):
        path.write_text(f"{before}vars:\n  zip: {held}\n")
        hashes.append((_hash(_vars_apart(shop.project)[0]["zip"]), _settings(shop.project)))
    path.write_text(f"{before}vars:\n  zip: [{{in: {{'{key}': a}}}}]\n")
    hashes.append((_hash(_vars_apart(shop.project)[0]["zip"]), _settings(shop.project)))
    assert len({one for one, _ in hashes}) == len({two for _, two in hashes}) == 4


@pytest.mark.parametrize(
    ("name", "calls"),
    [
        ("generate_schema_name", True),
        ("duckdb__create_table_as", True),
        ("shop__incremental_validate_on_schema_change", True),
        ("get_incremental_mine_sql", True),
        ("money", False),
        ("shop__money", False),
    ],
)
def test_the_macros_that_dbt_calls_by_itself(name, calls) -> None:
    assert _dbt_calls(name) is calls
