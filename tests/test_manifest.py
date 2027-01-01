"""The build pin, the content-derived build id and the output digest.

From QuantFlux's test_build_manifest.py, after health-data-registry's. Every table
is a few synthetic rows.
"""

import hashlib
from pathlib import Path
from typing import Any

import duckdb
import pytest
from conftest import git

from covenant.build import manifest as bm
from covenant.versions import git as read_git

BUILD = "build-" + "a" * 64


def _db(path: Path, *statements: str) -> Path:
    with duckdb.connect(str(path)) as con:
        for statement in statements:
            con.execute(statement)
    return path


def test_the_id_is_the_hash_of_the_pin_whatever_the_key_order() -> None:
    pinned = {"inputs": {"a": [1, 2]}, "code": {"commit": None}}
    turned = {"code": {"commit": None}, "inputs": {"a": [1, 2]}}
    expected = hashlib.sha256(bm.canonical(pinned)).hexdigest()
    assert bm.build_id_of(pinned) == bm.build_id_of(turned) == f"build-{expected}"
    assert bm.build_id_of({**pinned, "inputs": {"a": [2, 1]}}) != bm.build_id_of(pinned)


def test_the_pin_covers_each_input_and_holds_no_clock(shop: Any) -> None:
    code = {"commit": "c" * 40}

    def pin() -> dict[str, Any]:
        return bm.pin(shop.project, {"source": []}, code=code, engine_versions={"x": "1"})

    # dbt's own output is never an input
    shop.write("transform/target/run_results.json", "{}")
    first = pin()
    parts = {
        "manifest_version",
        "inputs",
        "contracts",
        "files",
        "folders",
        "environment",
        "code",
        "engines",
    }
    assert set(first) == parts
    assert first["folders"] == ["seeds"]
    assert first["contracts"]["contracts/orders.odcs.yaml"]["version"] == "1.0.0"
    assert not any("target" in name for name in first["files"])
    assert bm.build_id_of(pin()) == bm.build_id_of(first)  # nothing of the moment
    ids = {bm.build_id_of(first)}
    for name in (
        "contracts/orders.odcs.yaml",
        "covenant.yaml",
        "transform/dbt_project.yml",
        "catalog/shop-orders.yaml",  # how a file is read
    ):
        path = shop.root / name
        path.write_text(path.read_text() + "# reworded\n")
        ids.add(bm.build_id_of(pin()))
    code = {"commit": "d" * 40}
    ids.add(bm.build_id_of(pin()))
    assert len(ids) == 6  # each input alone changes the id


OUTSIDE = "shared/macros/outside.sql"


@pytest.mark.parametrize(
    "file", ["transform/dbt_packages/util/macros/of_a_package.sql", "elsewhere/linked.sql", OUTSIDE]
)
def test_every_folder_dbt_reads_from_is_in_the_pin(shop: Any, file: str) -> None:
    folders = {"macro-paths": ["macros", "../shared/macros"]}
    shop.edit("transform/dbt_project.yml", lambda d: d.update(folders))
    shop.write("elsewhere/linked.sql", "-- one").write(OUTSIDE, "-- one").write(file, "-- one")
    (shop.root / "transform/models/linked").symlink_to(shop.root / "elsewhere")
    first = bm.pin(shop.project, {}, code={})
    shop.write(file, "-- two")
    assert bm.pin(shop.project, {}, code={}) != first


def test_a_variable_the_dbt_project_asks_for_is_in_the_pin_and_not_what_it_holds(
    shop: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rate, own = "{{ env_var( 'SHOP_RATE', '1') }}", '{{ env_var("COVENANT_LAKE") }}'
    shop.write("transform/models/rate.sql", f"select {rate} as rate, '{own}' as at")
    found = []
    for rate in (None, "2", "secret"):
        if rate:
            monkeypatch.setenv("SHOP_RATE", rate)
        found.append(bm.pin(shop.project, {}, code={})["environment"])
    assert [set(held) for held in found] == [{"SHOP_RATE"}] * 3  # COVENANT_... is the build's own
    assert found[0] == {"SHOP_RATE": None} and found[1] != found[2]
    assert "secret" not in str(found)


@pytest.mark.parametrize("engine", ["python", "dbt-core", "dbt-duckdb", "duckdb"])
def test_another_version_of_each_engine_is_another_build(
    shop: Any, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    first = bm.pin(shop.project, {}, code={})
    real = bm.metadata.version
    monkeypatch.setattr(bm.metadata, "version", lambda n: "9.9" if n == engine else real(n))
    if engine == "python":
        monkeypatch.setattr(bm.platform, "python_version", lambda: "9.9")
    assert bm.build_id_of(bm.pin(shop.project, {}, code={})) != bm.build_id_of(first)


def test_the_code_state_is_the_commit_lock_and_any_uncommitted_change(
    tmp_path: Path,
) -> None:
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "uv.lock").write_text("lock\n")
    (root / "tracked.txt").write_text("a\n")
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    clean = bm.code_state(root, git=read_git)
    assert clean["commit"] == git(root, "rev-parse", "HEAD")
    assert clean["uncommitted_sha256"] is None
    assert clean["uv_lock_sha256"] == hashlib.sha256(b"lock\n").hexdigest()
    assert len(clean["package_sha256"]) == 64
    (root / "tracked.txt").write_text("b\n")
    edited = bm.code_state(root, git=read_git)["uncommitted_sha256"]
    (root / "new.txt").write_text("c\n")
    added = bm.code_state(root, git=read_git)["uncommitted_sha256"]
    assert edited and added and edited != added
    assert bm.code_state(root, git=read_git)["uncommitted_sha256"] == added


def test_without_a_git_checkout_the_commit_is_null_and_the_package_is_hashed(
    tmp_path: Path,
) -> None:
    """An installed wheel: nothing is guessed, and the code still has a hash."""
    for root in (None, tmp_path):  # no folder at all, or one git can't read
        code = bm.code_state(root, git=read_git)
        assert code["commit"] is None and code["uncommitted_sha256"] is None
        assert code["uv_lock_sha256"] is None
        assert len(code["package_sha256"]) == 64


def test_the_output_digest_is_equal_for_equal_data_whatever_the_row_order(
    tmp_path: Path,
) -> None:
    rows = "(1, 'a', NULL), (2, 'b', 1.5), (2, 'b', 1.5), (3, NULL, 0.1)"
    create = "CREATE TABLE t (id INTEGER, name VARCHAR, x DOUBLE)"
    a = _db(tmp_path / "a.duckdb", create, f"INSERT INTO t VALUES {rows}")
    b = _db(
        tmp_path / "b.duckdb",
        create,
        f"INSERT INTO t SELECT * FROM (VALUES {rows}) ORDER BY 1 DESC, 2",
    )
    one, two = bm.output_digest(a, build_id=BUILD), bm.output_digest(b, build_id=BUILD)
    assert one == two
    assert one["tables"]["main.t"]["rows"] == 4
    assert one["tables"]["main.t"]["columns"][0] == ["id", "INTEGER"]
    assert one["sha256"] == hashlib.sha256(bm.canonical(one["tables"])).hexdigest()


def test_the_digest_is_the_one_its_method_names_and_earlier_builds_recorded(tmp_path: Path) -> None:
    rows = (
        "SELECT i, i / 7 AS share, 'row ' || i AS text, [i, NULL] AS list FROM range(5000) r(i) "
        "UNION ALL FROM (VALUES (NULL, 'nan'::DOUBLE, 'çé\U0001f377', NULL), "
        "(NULL, -0.0, 'NULL', []))"
    )
    db = _db(
        tmp_path / "a.duckdb", f"CREATE TABLE t AS {rows}", "CREATE TABLE no AS SELECT 1 LIMIT 0"
    )
    with duckdb.connect(str(db)) as con:
        # Method v1 as it is written down: the md5 of each row's JSON, read as two numbers.
        md5s = con.execute("SELECT md5(to_json(t)::VARCHAR) FROM t").fetchall()
        sums = [str(sum(int(h[at : at + 16], 16) for (h,) in md5s)) for at in (0, 16)]
        held, empty = (bm.table_digest(con, "main", name) for name in ("t", "no"))
    said = [bm.HASH_METHOD, held["columns"], 5002, *sums]
    assert held["sha256"] == hashlib.sha256(bm.canonical(said)).hexdigest()
    assert held["sha256"] == "aee4d91489b99c1140b8c859619d292ba2b73c0f16746659c3aec8142d1a9677"
    assert empty["sha256"] == "77a9c6061620097fad8c464be875d92686fdaff4819ae6b254bd9f2ba9edb16d"


@pytest.mark.parametrize(
    "other",
    [
        "CREATE TABLE t AS SELECT 1 AS id, 'b' AS name",  # a value
        "CREATE TABLE t AS SELECT 1 AS id, NULL::VARCHAR AS name",  # NULL, not 'NULL'
        "CREATE TABLE t AS SELECT 1::BIGINT AS id, 'NULL' AS name",  # a type
        "CREATE TABLE t AS SELECT 1 AS id, 'NULL' AS label",  # a column name
        "CREATE TABLE t AS SELECT 1 AS id, 'NULL' AS name FROM range(2)",  # a duplicate
    ],
)
def test_the_digest_reads_whole_rows_types_and_duplicates(tmp_path: Path, other: str) -> None:
    base = _db(tmp_path / "a.duckdb", "CREATE TABLE t AS SELECT 1 AS id, 'NULL' AS name")
    changed = _db(tmp_path / "b.duckdb", other)
    one = bm.output_digest(base, build_id=BUILD)
    two = bm.output_digest(changed, build_id=BUILD)
    assert one["tables"]["main.t"]["sha256"] != two["tables"]["main.t"]["sha256"]
    assert one["sha256"] != two["sha256"]


def test_only_the_views_asked_for_are_read_and_a_database_that_is_no_build_is_refused(
    tmp_path: Path,
) -> None:
    db = _db(
        tmp_path / "a.duckdb",
        "CREATE TABLE t AS SELECT 1 AS id",
        "CREATE VIEW v AS SELECT * FROM t",
    )
    assert list(bm.output_digest(db, build_id=BUILD)["tables"]) == ["main.t"]
    served = bm.output_digest(db, build_id=BUILD, views=["main.v"])["tables"]
    assert served["main.v"] == served["main.t"]
    with pytest.raises(bm.BuildManifestError, match="missing"):
        bm.output_digest(tmp_path / "none.duckdb", build_id=BUILD)
    empty = _db(tmp_path / "empty.duckdb", "CREATE VIEW v AS SELECT 1")
    with pytest.raises(bm.BuildManifestError, match="holds no tables"):
        bm.output_digest(empty, build_id=BUILD)
    (tmp_path / "junk.duckdb").write_bytes(b"not a database")
    with pytest.raises(bm.BuildManifestError, match="can't be opened"):
        bm.output_digest(tmp_path / "junk.duckdb", build_id=BUILD)
    clash = _db(tmp_path / "c.duckdb", "CREATE TABLE t AS SELECT 1 AS __covenant_digest_row__")
    with pytest.raises(bm.BuildManifestError, match="reads rows by"):
        bm.output_digest(clash, build_id=BUILD)
