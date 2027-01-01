"""covenant's `table` beside dbt's own: what either leaves in the warehouse."""

from pathlib import Path

import pytest
from plain_dbt import Plain

from covenant.generate import MACROS

OURS = (MACROS / "table.sql").read_text()
HOOKED = """\
{{ config(
    pre_hook=["create table if not exists hooks (h varchar)", "insert into hooks values ('pre')"],
    post_hook=["insert into hooks select 'post ' || count(*) from {{ this }}"],
    indexes=[{'columns': ['b']}] if var('indexed', false) else []
) }}
select 1 as a, 'x' as b union all select {{ var('second', 2) }}, 'y'
"""
SCHEMA = """\
models:
  - name: told
    description: What it is
    config: {contract: {enforced: true}, persist_docs: {relation: true, columns: true}}
    columns:
      - {name: a, data_type: integer, description: The one, constraints: [{type: not_null}]}
      - {name: b, data_type: "decimal(9, 2)"}
  - name: parent
    config: {contract: {enforced: true}}
    columns: [{name: a, data_type: integer, constraints: [{type: primary_key}]}]
  - name: child
    config: {contract: {enforced: true}}
    columns:
      - name: a
        data_type: integer
        constraints: [{type: foreign_key, to: ref('parent'), to_columns: [a]}]
"""
FILES = {
    "models/hooked.sql": HOOKED,
    "models/told.sql": "select 1 as a, 2.5::decimal(9, 2) as b",
    "models/turned.sql": "{{ config(materialized=var('kind', 'view')) }} select 1 as a",
    "models/reads.sql": "{{ config(materialized='view') }} select * from {{ ref('hooked') }}",
    "models/parent.sql": "select 1 as a",
    "models/child.sql": "select a from {{ ref('parent') }}",
    "models/sorted.sql": "{{ config(sorted_by='a') }} select 1 as a",
    "models/in_python.py": "def model(dbt, session):\n    return session.sql('select 1 as a')\n",
    "models/schema.yml": SCHEMA,
}
WAREHOUSE = (
    "select table_name, comment, sql from duckdb_tables() order by all",
    "select view_name from duckdb_views() where not internal",
    "select table_name, column_name, data_type, is_nullable, comment "
    "from duckdb_columns() where not internal order by all",
    "select table_name, constraint_text from duckdb_constraints() order by all",
    "select * from hooks",
    "select * from reads order by all",
    "select * from told",
    "select * from in_python",
)


def built(root: Path, files: dict[str, str]) -> Plain:
    found = Plain(root, files)
    assert set(found.build().values()) == {"success"}, found.said
    return found


@pytest.fixture(scope="module")
def pair(tmp_path_factory: pytest.TempPathFactory) -> tuple[Plain, Plain]:
    root = tmp_path_factory.mktemp("table")
    return built(root / "dbts", FILES), built(root / "ours", {**FILES, "macros/table.sql": OURS})


def test_it_leaves_what_dbts_own_leaves_anew_and_over_what_is_there(pair: tuple[Plain, Plain]):
    dbts, ours = pair
    assert ours.asked(*WAREHOUSE) == dbts.asked(*WAREHOUSE)
    for one in pair:  # a view becomes a table, and each table is there already
        ended = one.build(variables={"second": 3, "kind": "table"})
        assert set(ended.values()) == {"success"}, one.said
    assert ours.asked(*WAREHOUSE) == dbts.asked(*WAREHOUSE)
    assert ours.asked("select * from reads order by a") == [(1, "x"), (3, "y")]
    assert any("What it is" in row for row in ours.asked(WAREHOUSE[0]))


def test_a_table_that_reads_itself_is_made_anew(tmp_path: Path):
    sql = """\
{% set old = load_relation(this) %}
{% if old %}
select count(*)+1 as n from {{ this }}
{% else %}
select 1 as n
{% endif %}
"""
    ours = built(tmp_path / "ours", {"macros/table.sql": OURS, "models/main_model.sql": sql})
    dbts = built(tmp_path / "dbts", {"models/main_model.sql": sql})
    first = ours.asked("select * from main_model")
    assert first == dbts.asked("select * from main_model") == [(1,)]
    assert ours.build() == {"main_model": "success"}, ours.said
    assert dbts.build() == {"main_model": "success"}, dbts.said
    second = ours.asked("select * from main_model")
    assert second == dbts.asked("select * from main_model") == [(2,)]


def test_an_index_is_made_anew_with_its_table(pair: tuple[Plain, Plain]):
    """dbt's own fails here from the second run on: it looks for the index of the old table."""
    _, ours = pair
    for _ in range(2):
        ended = ours.build("--select", "hooked", variables={"indexed": True})
        assert ended == {"hooked": "success"}, ours.said
        assert ours.asked("select expressions from duckdb_indexes()") == [("[b]",)]


@pytest.mark.parametrize(
    "file, text, says",
    [
        ("told.sql", "select 7 as a, error('half-way')::decimal(9, 2) as b", "half-way"),
        ("told.sql", "select 7 as a, 'x' as b", "enforced contract"),
        ("told.sql", "select 7 as a", "enforced contract"),
        ("told.sql", "select null::integer as a, 1::decimal(9, 2) as b", "NOT NULL"),
        ("hooked.sql", HOOKED.replace("from {{ this }}", "from nowhere"), "nowhere"),
    ],
    ids=["a value", "a type", "a column", "a constraint", "a hook"],
)
def test_a_table_that_fails_leaves_the_old_one(
    pair: tuple[Plain, Plain], file: str, text: str, says: str
):
    _, ours = pair
    name = file.removesuffix(".sql")
    before = ours.asked(f"select * from {name}", WAREHOUSE[0])
    ours.write(f"models/{file}", text)
    assert ours.build("--select", name) == {name: "error"} and says in ours.said
    ours.write(f"models/{file}", FILES[f"models/{file}"])
    assert ours.asked(f"select * from {name}", WAREHOUSE[0]) == before
