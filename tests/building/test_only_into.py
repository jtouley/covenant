"""`build.only_into`: dbt writes no table into a database that the project did not name, or one that
holds what is not its own, however it was started."""

from pathlib import Path

import duckdb
import pytest
from builds import land, served
from conftest import Shop
from plain_dbt import PROFILE, PROJECT, Plain

from covenant import only_into
from covenant.build.run import BuildFailed, build
from covenant.contracts import ContractError
from covenant.generate import MACROS
from covenant.project import Project

ALLOWED = ["build/till.duckdb", "build/till-build"]
BUILD = "build/till-build/builds/build-" + "a1" * 32
CONFIG = "version: 1\nname: small\ndbt: dbt\nbuild: {{only_into: {}}}\n"


@pytest.fixture(scope="module")
def till(tmp_path_factory) -> Plain:
    root = tmp_path_factory.mktemp("till")
    (root / "covenant.yaml").write_text(CONFIG.format(ALLOWED))
    guard = (MACROS / "only_into.sql").read_text()
    macro = only_into.macro(guard, Project.load(root), ["known"])
    hook = f'on-run-start: ["{only_into.HOOK}"]\n'
    return Plain(root, {
        "models/sales.sql": "select 1 as sale",
        "models/named.sql": "{{ config(alias='takings') }} select * from {{ ref('sales') }}",
        "macros/only_into.sql": macro, "dbt_project.yml": PROJECT + hook,
    })  # fmt: skip


def holding(path: Path, *tables: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    with duckdb.connect(str(path)) as con:
        for name in tables:
            con.execute(f'create table "{name}" as select 7 as x')


def tables(path: Path) -> set[str]:
    with duckdb.connect(str(path), read_only=True) as con:
        return {
            name for (name,) in con.execute("select table_name from duckdb_tables()").fetchall()
        }


@pytest.mark.parametrize("path", ["build/till.duckdb", f"{BUILD}/warehouse.duckdb",
                                  f"{BUILD}.rebuild/warehouse.duckdb"])  # fmt: skip
def test_a_database_that_is_named_is_built(till, path) -> None:
    at = till.root / path
    # What a stopped build and covenant itself leave there is the project's own.
    holding(at, "sales__dbt_tmp", "takings__dbt_backup", "known")
    given = path if path in ALLOWED else str(at)
    ended = till.build(SMALL_DB=given)
    assert (ended["sales"], ended["named"]) == ("success", "success"), till.said
    assert {"sales", "takings"} <= tables(at)


@pytest.mark.parametrize(
    "path",
    [
        "build/shop.duckdb",  # another database
        "elsewhere/build/till.duckdb",
        "build/till.duckdb.duckdb",
        "build/till-build/warehouse.duckdb",  # the folder, and no build in it
        f"build/other-build/builds/build-{'a1' * 32}/warehouse.duckdb",
        "build/till-build/builds/build-a1/warehouse.duckdb",
        f"{BUILD}/warehouse.duckdb.shop.duckdb",
    ],
)
def test_another_database_is_not_even_opened(till, path) -> None:
    at = till.root / path
    at.parent.mkdir(parents=True, exist_ok=True)
    before = {*till.root.rglob("*.duckdb")}
    assert till.build(SMALL_DB=str(at)) == {}
    assert "is no database of the project small, which builds only into build/till.duckdb, " in (
        " ".join(till.said.split())
    )
    assert {*till.root.rglob("*.duckdb")} == before


def test_the_rows_that_a_test_kept_are_the_projects_own(till) -> None:
    at = till.root / "build/till.duckdb"
    holding(at)
    till.write("tests/odd.sql", "select * from {{ ref('sales') }} where sale = 1")
    till.write(
        "models/s.yml", "models: [{name: sales, columns: [{name: sale, data_tests: [unique]}]}]"
    )
    given = {"SMALL_DB": "build/till.duckdb"}
    ended = till.build("--store-failures", **given)
    assert ended["sales"] == "success" and ended["odd"] == "fail"
    assert {"odd", "unique_sales_sale"} <= tables(at)
    assert till.build(**given)["sales"] == "success", till.said
    # A table of that name in another place is none of them.
    with duckdb.connect(str(at)) as con:
        con.execute("create table main.odd as select 7 as x")
    assert "success" not in till.build(**given).values()
    # Once the test is gone, what it left may be anybody's.
    (till.dbt / "tests/odd.sql").unlink()
    (till.dbt / "models/s.yml").unlink()
    assert "success" not in till.build(**given).values()
    said = " ".join(till.said.split())
    assert "not of the project small: " in said and "odd" in said
    assert "Drop a table that the project left behind, as after a model was renamed or" in said
    assert "or check the path" in said


@pytest.mark.parametrize("foreign", ["customers", "customers__dbt_tmp", "sales__dbt_tmpx", "named"])
def test_a_table_that_is_not_its_own_stops_it_before_a_table_is_made(till, foreign) -> None:
    at = till.root / "build/till.duckdb"
    holding(at, foreign)
    ended = till.build(SMALL_DB="build/till.duckdb")
    assert "success" not in ended.values()
    assert f"holds tables that are not of the project small: {foreign}" in till.said
    assert tables(at) == {foreign}


def test_a_table_of_a_database_that_is_attached_counts_too(till) -> None:
    holding(till.root / "build/till.duckdb")
    holding(till.root / "public.duckdb", "customers")
    attached = f"attach: [{{path: '{till.root / 'public.duckdb'}'}}], type: duckdb"
    till.write("profiles.yml", PROFILE.replace("type: duckdb", attached))
    ended = till.build(SMALL_DB="build/till.duckdb")
    till.write("profiles.yml", PROFILE)
    assert "success" not in ended.values() and tables(till.root / "build/till.duckdb") == set()
    assert "not of the project small: customers" in till.said


# With covenant --------------------------------------------------------------------


def only(shop: Shop, *allowed: str, hooked: bool = True) -> None:
    shop.edit("covenant.yaml", lambda d: d.setdefault("build", {}).update(only_into=[*allowed]))
    if hooked:
        shop.edit("transform/dbt_project.yml",
                  lambda d: d["on-run-start"].insert(0, only_into.HOOK))  # fmt: skip


def test_a_build_of_covenants_own_is_made_where_the_setting_says(shop) -> None:
    only(shop, "lake")
    assert "macros/covenant/only_into.sql" in " ".join(shop.sync())
    land(shop, shop.sample)
    assert build(shop.project, rebuild=True).build_id == served(shop)


def test_a_lake_that_is_not_named_is_refused_before_dbt_starts(shop) -> None:
    only(shop, "build/till-build")
    shop.sync()
    land(shop, shop.sample)
    with pytest.raises(BuildFailed, match="no folder that this project builds in"):
        build(shop.project)
    assert not [*shop.project.lake().glob("builds/build-*")]


def test_a_link_to_another_folder_is_refused(shop, tmp_path) -> None:
    only(shop, "lake")
    other = tmp_path / "public"
    other.mkdir()
    (tmp_path / "lake").symlink_to(other)
    assert only_into.refusal(shop.project, tmp_path / "lake")
    (tmp_path / "lake").unlink()
    assert only_into.refusal(shop.project, tmp_path / "lake") is None


def test_the_hook_comes_before_all_others(shop) -> None:
    only(shop, "lake", hooked=False)
    with pytest.raises(ContractError, match="holds only where dbt asks before all else"):
        shop.generate()
    shop.edit("transform/dbt_project.yml", lambda d: d["on-run-start"].append(only_into.HOOK))
    with pytest.raises(ContractError, match="Put it first in transform/dbt_project.yml"):
        shop.generate()


@pytest.mark.parametrize("path", ["", "/build/till.duckdb", "../till.duckdb", "a/../b", "'x'"])
def test_a_place_is_a_path_inside_the_project(shop, path) -> None:
    only(shop, path, hooked=False)
    with pytest.raises(ValueError, match="only_into"):
        _ = shop.project
