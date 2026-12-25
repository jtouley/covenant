"""The commands: what each prints and the status it ends with."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from covenant.cli import main
from covenant.project import Project


def run(shop, *args):
    return main(["--root", str(shop.root), *args])


def test_init_never_overwrites(shop, capsys, tmp_path) -> None:
    with pytest.raises((SystemExit, ValueError)) as refused:
        raise SystemExit(run(shop, "init", "shop"))
    assert refused.value.args[0] != 0
    (tmp_path / "new/transform").mkdir(parents=True)
    (tmp_path / "new/transform/profiles.yml").write_text("mine")
    with pytest.raises((SystemExit, ValueError)):
        raise SystemExit(main(["--root", str(tmp_path / "new"), "init", "new"]))
    assert (tmp_path / "new/transform/profiles.yml").read_text() == "mine"
    assert not (tmp_path / "new/covenant.yaml").exists()


def test_init_keeps_a_repositorys_own_readme(tmp_path) -> None:
    (tmp_path / "README.md").write_text("mine")
    assert main(["--root", str(tmp_path), "init", "new"]) == 0
    assert (tmp_path / "README.md").read_text() == "mine"
    assert (tmp_path / ".gitignore").exists() and "__NAME__" not in "".join(
        p.read_text() for p in tmp_path.rglob("*.y*ml")
    )


def _files(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


SKILL = ".claude/skills/odcs-context"
IN_THE_WAY = [
    ({f"{SKILL}/SKILL.md": "my own", f"{SKILL}/notes.md": "mine"}, "odcs-context/SKILL.md"),
    ({"transform/models/marts/mine.sql": "select 1"}, "mine.sql is in marts and has no contract"),
    ({"contracts/mine.odcs.yaml": "id: mine\n"}, "mine.odcs.yaml does not conform"),
    ({"pyproject.toml": "not toml"}, "pyproject.toml is not valid TOML"),
]


@pytest.mark.parametrize(("there", "said"), IN_THE_WAY, ids=[said for _, said in IN_THE_WAY])
def test_init_writes_all_of_a_project_or_nothing(tmp_path, capsys, there, said) -> None:
    for name, text in there.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    before = _files(tmp_path)
    assert main(["--root", str(tmp_path), "init", "new"]) == 1
    error = capsys.readouterr().err
    assert said in error and "Nothing was written" in error and "covenant-init-" not in error
    assert _files(tmp_path) == before
    for name in there:
        (tmp_path / name).unlink()
    assert main(["--root", str(tmp_path), "init", "new"]) == 0


def test_init_keeps_what_is_the_same_and_the_files_beside_it(shop, tmp_path) -> None:
    root = tmp_path / "new"
    shutil.copytree(shop.root / ".claude", root / ".claude")
    (root / SKILL / "notes.md").write_text("mine")
    assert main(["--root", str(root), "init", "new"]) == 0
    assert (root / SKILL / "notes.md").read_text() == "mine"


@pytest.mark.parametrize("name", ["true", "null", "on", "yes"])
def test_a_project_may_have_a_name_that_yaml_reads_as_something_else(tmp_path, name) -> None:
    assert main(["--root", str(tmp_path), "init", name]) == 0
    assert Project.load(tmp_path).config.name == name


def test_a_module_that_is_not_there_is_named_with_its_setting(shop, capsys) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(adapters=["shop.nowhere"]))
    assert run(shop, "check") == 1
    assert "covenant.yaml, adapters: shop.nowhere can't be loaded" in capsys.readouterr().err
    shop.edit("covenant.yaml", lambda d: d.update(adapters=[], source_model="json:Nothing"))
    assert run(shop, "check") == 1
    assert "covenant.yaml, source_model: json:Nothing can't be loaded" in capsys.readouterr().err


def test_check_finds_drift_and_generate_mends_it(shop, capsys) -> None:
    assert run(shop, "check") == 0
    path = shop.root / "transform/models/intermediate/int_orders.sql"
    text = path.read_text()
    path.write_text(text + "--")
    assert run(shop, "check") == 1
    assert run(shop, "generate", "--check") == 1
    assert run(shop, "generate") == 0 and path.read_text() == text
    assert run(shop, "check") == 0


def test_a_file_by_hand_then_status(shop, capsys) -> None:
    file = str(shop.root / "sample/2026-01.csv")
    assert run(shop, "ingest", "shop-orders", "2026-01", "--file", file) == 0
    assert json.loads(capsys.readouterr().out)["records"] == 73
    assert run(shop, "status") == 0
    out = capsys.readouterr().out
    assert "1 period(s) held" in out and "no build" in out.lower()


def test_a_file_put_right_under_another_name_settles_the_one_refused(shop, capsys) -> None:
    good, bad = shop.root / "sample/2026-01.csv", shop.root / "bad.csv"
    bad.write_text(good.read_text().splitlines()[0] + "\n")
    assert run(shop, "ingest", "shop-orders", "2026-01", "--file", str(bad)) == 1
    run(shop, "status")
    assert "PROBLEM 2026-01 bad.csv" in capsys.readouterr().out
    assert run(shop, "ingest", "shop-orders", "2026-01", "--file", str(good)) == 0
    capsys.readouterr()
    run(shop, "status")
    assert "bad.csv" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("args", "said"),
    [
        (["--accept-drop", "it closed"], "--accept-drop does nothing by itself"),
        (["--reason", "why", "--new"], "--reason does nothing with --new"),
        (["2026-01", "--reparse", "x"], "a named period does nothing with --reparse"),
        (["--list", "--since", "2026-01-01"], "--since does nothing with --list"),
        (["--reject", "", "--reason", "why"], "Not a dataset version"),  # an unset variable
    ],
)
def test_an_option_nothing_acts_on_is_refused(shop, capsys, args, said) -> None:
    assert run(shop, "ingest", "shop-orders", *args) == 1
    assert said in capsys.readouterr().err


def test_a_file_is_set_aside_or_taken_back_not_both(shop, capsys) -> None:
    with pytest.raises(SystemExit):
        run(shop, "ingest", "shop-orders", "--reject", "a", "--restore", "b")
    assert "not allowed with argument" in capsys.readouterr().err


def test_a_project_that_runs_dbt_itself_is_judged_by_the_gate(shop, tmp_path, capsys) -> None:
    assert run(shop, "gate", "--target", str(tmp_path / "none")) == 1


def test_a_project_with_a_build_command_of_its_own_builds_by_that(shop, capsys) -> None:
    shop.edit("covenant.yaml", lambda d: d["build"].update(command="shop-build"))
    assert run(shop, "build") == 1
    assert "this project builds with `shop-build`" in capsys.readouterr().err


def test_a_source_no_contract_reads_yet_needs_a_reason(shop, capsys) -> None:
    text = (shop.root / "catalog/shop-orders.yaml").read_text()
    shop.write("catalog/later.yaml", text.replace("id: shop-orders", "id: later"))
    assert run(shop, "check") == 1 and "no raw contract reads later" in str(capsys.readouterr())
    excuse = {"later": "its contract is still being written"}
    shop.edit("covenant.yaml", lambda d: d.update(uncontracted_sources=excuse))
    assert run(shop, "check") == 0
    excuse["shop-orders"] = "this one has a contract already"
    shop.edit("covenant.yaml", lambda d: d.update(uncontracted_sources=excuse))
    assert run(shop, "check") == 1 and "excuses shop-orders" in str(capsys.readouterr())


def test_a_member_its_source_never_holds_is_named(shop, capsys) -> None:
    """Each load would be refused for it, so it is found before there is one."""

    def rename(contract: dict) -> None:
        said = contract["customProperties"]
        next(p for p in said if p["property"] == "member")["value"] = "orders.csv"

    shop.edit("contracts/orders.odcs.yaml", rename)
    assert run(shop, "generate") == 0
    assert run(shop, "check") == 1
    assert "its member is file, not orders.csv" in capsys.readouterr().err


def test_lint_runs_the_gates_and_names_a_wrong_one(shop, capsys) -> None:
    subprocess.run(["git", "init", "-q", str(shop.root)], check=True)
    assert run(shop, "lint", "contracts") == 0
    path = shop.root / "transform/models/intermediate/int_orders.sql"
    text = path.read_text()
    path.write_text(text + "--")
    assert run(shop, "lint", "contracts") == 1
    assert run(shop, "lint", "--fix", "contracts") == 1  # only `generate` writes a model
    assert "--fix does nothing for contracts" in capsys.readouterr().err
    path.write_text(text)
    assert run(shop, "lint", "contracts") == 0
    assert run(shop, "lint", "contrats") != 0
    assert "no gate is named contrats" in capsys.readouterr().err
    assert run(shop, "--config", "other.yaml", "lint", "contracts") == 1
    assert "--config is not for it" in capsys.readouterr().err
