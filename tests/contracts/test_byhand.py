"""Code that a person wrote passes only as it was let in. The tests of `handwritten` look at three
folders for files that nothing declares; none looks at what a file calls, at macros, functions,
hooks or packages, or at who let a file in."""

import pytest
from conftest import git

from covenant import byhand
from covenant.cli import main
from covenant.generate import is_generated

OWNERS = "/by-hand.yaml @owner\n"
MACRO, HELPER = "transform/macros/tidy.sql", "transform/macros/trim_all.sql"


def generated(shop):
    return {p for p in shop.project.dbt_dir.rglob("*") if p.is_file() and is_generated(p)}


def items(shop):
    code = byhand._Code(shop.project, generated(shop))
    found = sorted(code.items(), key=lambda item: (item.kind, item.name))
    return found, code.unresolved


def refused(shop) -> list[str]:
    return byhand.told(shop.project, generated(shop))[0]


def let_in_and_refused(shop) -> list[str]:
    shop.let_in()
    return refused(shop)


def kinds(shop) -> list[tuple[str, str]]:
    return [(item.kind, item.name) for item in items(shop)[0]]


def package(shop, name="coffee"):
    shop.write(f"src/{name}/__init__.py", "")
    return shop


def a_model(shop):
    shop.write("transform/models/intermediate/mine.sql", "select 1 as one\n")
    return "model", "transform/models/intermediate/mine.sql"


def an_upper_case_model(shop):
    shop.write("transform/models/intermediate/MINE.SQL", "select 1 as one\n")
    return "model", "transform/models/intermediate/MINE.SQL"


def a_python_model(shop):
    shop.write("transform/models/intermediate/mine.py", "def model(dbt, session): return None\n")
    return "model", "transform/models/intermediate/mine.py"


def a_model_in_another_folder(shop):
    shop.edit("transform/dbt_project.yml", lambda d: d.update({"model-paths": ["models", "more"]}))
    shop.write("transform/more/mine.sql", "select 1 as one\n")
    return "model", "transform/more/mine.sql"


def a_seed(shop):
    shop.write("transform/seeds/codes.csv", "code\n1\n")
    return "seed", "transform/seeds/codes.csv"


def a_snapshot(shop):
    shop.write("transform/snapshots/was.sql", "select 1\n")
    return "snapshot", "transform/snapshots/was.sql"


def a_test(shop):
    shop.write("transform/tests/none_lost.sql", "select 1 where false\n")
    return "test", "transform/tests/none_lost.sql"


def an_analysis(shop):
    shop.write("transform/analyses/look.sql", "select 1\n")
    return "analysis", "transform/analyses/look.sql"


def a_macro(shop):
    shop.write(MACRO, "{% macro tidy(x) %}trim({{ x }}){% endmacro %}\n")
    return "macro", MACRO


def a_hook(shop):
    shop.edit("transform/dbt_project.yml", lambda d: d["models"].update({"+post-hook": "select 1"}))
    return "hook", "transform/dbt_project.yml"


def a_rule(shop):
    a_macro(shop)
    rule = {
        "arguments": ["VARCHAR"],
        "returns": "VARCHAR",
        "macro": "tidy",
        "description": "Trims a text.",
    }
    shop.edit("covenant.yaml", lambda d: d.update(rules={"tidied": rule}))
    return "rule", "tidied"


def a_function(shop):
    package(shop).write("src/coffee/calls.py", "def far(x):\n    return x\n")
    shop.edit("covenant.yaml", lambda d: d.update(transforms={"far": "coffee.calls:far"}))
    return "function", "far"


def a_dbt_package(shop):
    shop.write("transform/packages.yml", "packages:\n- {package: a/b, version: 1.0.0}\n")
    return "package", "transform/packages.yml: a/b"


def a_macro_of_a_local_package(shop):
    shop.write("transform/packages.yml", "packages:\n- {local: ../shared}\n")
    shop.write("shared/dbt_project.yml", "name: shared\n")
    shop.write("shared/macros/theirs.sql", "{% macro theirs() %}1{% endmacro %}\n")
    return "macro", "shared/macros/theirs.sql"


def an_answering_query(shop):
    package(shop).write("src/coffee/answer.py", 'ASK = "select * from sales"\n')
    shop.edit("covenant.yaml", lambda d: d.update(answering=["coffee"]))
    return "query", "src/coffee/answer.py"


KINDS = [
    a_model, an_upper_case_model, a_python_model, a_model_in_another_folder, a_seed, a_snapshot,
    a_test, an_analysis, a_macro, a_hook, a_rule, a_function, a_dbt_package,
    a_macro_of_a_local_package, an_answering_query,
]  # fmt: skip


@pytest.mark.parametrize("write", KINDS, ids=[w.__name__ for w in KINDS])
def test_each_kind_of_code_fails_and_passes_once_approved(shop, write) -> None:
    shop.sync()
    assert refused(shop) == []
    kind, name = write(shop)
    assert (kind, name) in kinds(shop)
    (said, *_) = refused(shop)
    assert name in said and "approved:" in said and "sha256:" in said
    assert let_in_and_refused(shop) == []


def test_handwritten_allow_approves_nothing(shop) -> None:
    """`allow` switched the whole of the older check off."""
    shop.sync()
    a_macro(shop)
    shop.edit("covenant.yaml", lambda d: d.update(handwritten="allow"))
    assert len(refused(shop)) == 1


def helped(shop):
    shop.write(MACRO, "{% macro tidy(x) %}{{ trim_all(x) }}{% endmacro %}\n")
    shop.write(HELPER, "{% macro trim_all(x) %}trim({{ x }}){% endmacro %}\n")
    return MACRO, HELPER


def imported(shop):
    package(shop).write("src/coffee/calls.py", "from coffee import parts\n")
    shop.write("src/coffee/parts.py", "def part(x):\n    return x\n")
    shop.edit("covenant.yaml", lambda d: d.update(transforms={"far": "coffee.calls:far"}))
    return "far", "src/coffee/parts.py"


@pytest.mark.parametrize("calling", [helped, imported])
def test_approved_code_fails_again_when_what_it_calls_changes(shop, calling) -> None:
    shop.sync()
    name, helper = calling(shop)
    shop.let_in()
    assert refused(shop) == []
    with open(shop.root / helper, "a") as file:
        file.write("\n")
    said = refused(shop)
    assert any(name in line and "changed since Owner approved it" in line for line in said)


@pytest.mark.parametrize("missing", ["reason", "approved_by", "on", "fingerprint"])
def test_an_approval_without_who_when_why_or_what_is_refused(shop, missing) -> None:
    shop.sync()
    a_macro(shop)
    shop.let_in()
    shop.edit("by-hand.yaml", lambda d: d["approved"][0].pop(missing))
    with pytest.raises(ValueError, match=missing):
        refused(shop)


@pytest.mark.parametrize("owners", [None, "* @a\n/by-hand.yaml\n", "/src/ @a\n"])
def test_approvals_need_an_owner_of_their_file(shop, owners) -> None:
    """Nothing else keeps whoever writes the code from approving it in the same change."""
    shop.sync()
    a_macro(shop)
    shop.let_in()
    (shop.root / "CODEOWNERS").unlink()
    if owners:
        shop.write("CODEOWNERS", owners)
    assert any("CODEOWNERS" in line for line in refused(shop))


def test_what_cannot_be_followed_is_refused_and_not_approved(shop) -> None:
    shop.sync()
    project = "transform/dbt_project.yml"
    shop.edit(project, lambda d: d.update({"model-paths": ["{{ var('x') }}", "../../out"]}))
    shop.write("transform/packages.yml", "packages:\n- {git: 'https://e.test/x.git'}\n")
    shop.edit("covenant.yaml", lambda d: d.update(transforms={"far": "elsewhere.calls:far"}))
    said = " ".join(items(shop)[1])
    for told in ("worked out", "outside the project", "not pinned", "no module"):
        assert told in said


def test_a_folder_spelled_in_another_case_is_refused(shop) -> None:
    """A Mac would read it, and the machine that checks would not."""
    shop.sync()
    shop.write("transform/Extra/mine.sql", "select 1\n")
    shop.edit("transform/dbt_project.yml", lambda d: d.update({"model-paths": ["models", "extra"]}))
    assert any("is on disk as Extra" in line for line in items(shop)[1])


def test_installed_packages_in_git_are_refused(shop) -> None:
    shop.sync()
    shop.write("transform/dbt_packages/x/macros/a.sql", "{% macro a() %}1{% endmacro %}\n")
    git(shop.root, "init", "-b", "main")
    git(shop.root, "add", "-f", ".")
    assert any("installed packages are in Git" in line for line in items(shop)[1])


def test_a_docstring_that_begins_like_a_query_is_none(shop) -> None:
    shop.sync()
    package(shop).write("src/coffee/answer.py", 'def f():\n    """Select the day."""\n')
    shop.edit("covenant.yaml", lambda d: d.update(answering=["coffee"]))
    assert kinds(shop) == []


@pytest.fixture
def taken_up(shop, monkeypatch, capsys):
    """A repository with code from before, on a branch from the day it took this up."""
    for name in ("COVENANT_BASE", "GITHUB_BASE_REF"):
        monkeypatch.delenv(name, raising=False)
    shop.sync()
    a_macro(shop)
    shop.write("CODEOWNERS", OWNERS)
    git(shop.root, "init", "-b", "main")
    git(shop.root, "add", ".")
    git(shop.root, "commit", "-m", "before")
    git(shop.root, "switch", "-c", "work")
    assert main(["--root", str(shop.root), "check", "--accept-new"]) == 0
    assert "wrote 1 entries" in capsys.readouterr().out
    git(shop.root, "add", ".")
    git(shop.root, "commit", "-m", "taken up")
    git(shop.root, "switch", "main")
    git(shop.root, "merge", "work")
    git(shop.root, "switch", "-c", "next")
    return shop


def test_older_code_passes_and_new_code_cannot_join_it(taken_up) -> None:
    assert refused(taken_up) == []
    taken_up.write("transform/models/intermediate/mine.sql", "select 1\n")
    (new,) = [i for i in items(taken_up)[0] if i.kind == "model"]
    assert "nobody approved it" in refused(taken_up)[0]
    entry = {"kind": new.kind, "name": new.name, "fingerprint": new.fingerprint}
    taken_up.edit("by-hand.yaml", lambda d: d["older"].append(entry))
    assert any("which only shrinks" in line for line in refused(taken_up))
    with pytest.raises(ValueError, match="only shrinks"):
        byhand.accept_new(taken_up.project, set())


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda root: (root / MACRO).unlink(), "is gone; take its entry out"),
        (lambda root: (root / MACRO).write_text("{% macro tidy() %}2{% endmacro %}"), "changed"),
    ],
    ids=["gone", "changed"],
)
def test_older_code_that_is_gone_or_changed_fails(taken_up, change, said) -> None:
    change(taken_up.root)
    assert any(said in line for line in refused(taken_up))


def test_without_the_base_it_says_so_and_does_not_pass(taken_up, monkeypatch) -> None:
    monkeypatch.setenv("COVENANT_BASE", "nowhere")
    assert any("can't tell whether older: has grown" in line for line in refused(taken_up))


def test_two_runs_say_the_same_in_the_same_order(shop) -> None:
    shop.sync()
    for write in (a_model, a_seed, a_rule):
        write(shop)
    assert refused(shop) == refused(shop)
    assert len(refused(shop)) == 3


def test_an_approved_model_stands_where_generate_allowed_none(shop) -> None:
    """`handwritten: refuse` refuses the file in generate and check alike, approved or not."""
    shop.sync()
    a_model(shop)
    assert main(["--root", str(shop.root), "check"]) == 1
    shop.let_in()
    assert main(["--root", str(shop.root), "check"]) == 0
    shop.sync()


def test_a_unit_test_with_a_long_number_is_dbts_to_judge(shop) -> None:
    """covenant reads no number out of it, and a real repository has such files."""
    shop.sync()
    shop.write("transform/models/marts/unit.yml", "unit_tests:\n- given: 628.79999999999995\n")
    assert items(shop)[1] == []


@pytest.mark.parametrize(
    ("line", "helper"),
    [("from helpers import k", "src/helpers.py"), ("from util.k import k", "src/util/k.py")],
    ids=["a module", "a folder without __init__"],
)
def test_a_helper_that_is_no_package_ends_an_approval_too(shop, line, helper) -> None:
    shop.sync()
    package(shop).write("src/coffee/calls.py", f"{line}\n")
    shop.write(helper, "k = 1\n")
    shop.edit("covenant.yaml", lambda d: d.update(transforms={"far": "coffee.calls:far"}))
    assert let_in_and_refused(shop) == []
    shop.write(helper, "k = 2\n")
    assert any("changed since" in said for said in refused(shop))


@pytest.mark.parametrize(
    "query",
    [
        "from mart.cases where place = 'x'",
        "-- cases\nselect * from t",
        "(select 1) union all (select 2)",
        "pivot t on a using sum(b)",
        "drop table t",
        "set search_path = 'x'",
    ],
)
def test_every_way_a_query_may_begin_is_seen(shop, query) -> None:
    shop.sync()
    package(shop).write("src/coffee/answer.py", f"ASK = {query!r}\n")
    shop.edit("covenant.yaml", lambda d: d.update(answering=["coffee"]))
    assert kinds(shop) == [("query", "src/coffee/answer.py")]


def test_a_linked_folder_of_an_answering_package_is_refused(shop) -> None:
    shop.sync()
    package(shop).write("src/elsewhere/q.py", "Q = 'select * from t'\n")
    (shop.root / "src/coffee/sub").symlink_to(shop.root / "src/elsewhere")
    shop.edit("covenant.yaml", lambda d: d.update(answering=["coffee"]))
    assert any("src/coffee/sub is a link" in said for said in items(shop)[1])


def test_two_packages_of_one_repository_are_two(shop) -> None:
    shop.sync()
    listed = "".join(
        f"- {{git: 'https://e.test/x.git', subdirectory: {one}, revision: main}}\n" for one in "ab"
    )
    shop.write("transform/packages.yml", f"packages:\n{listed}")
    locks = "".join(
        f"- {{git: 'https://e.test/x.git', subdirectory: {one}, revision: {one * 40}}}\n"
        for one in "ab"
    )
    shop.write("transform/package-lock.yml", f"packages:\n{locks}")
    assert len(kinds(shop)) == 2
    assert let_in_and_refused(shop) == []
    held = (shop.root / "transform/package-lock.yml").read_text().replace("b" * 40, "c" * 40)
    shop.write("transform/package-lock.yml", held)
    (said,) = refused(shop)
    assert " in b " in said and "changed since" in said


def test_a_sql_header_is_counted_as_a_hook_is(shop) -> None:
    shop.sync()
    project = "transform/dbt_project.yml"
    shop.edit(project, lambda d: d["models"].update({"+sql_header": "delete from x;"}))
    assert kinds(shop) == [("hook", project)]
