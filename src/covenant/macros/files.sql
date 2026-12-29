{#
  The typed Parquet files that a build was given for one table, and nothing else of the lake
  (build/staged.py of covenant). Columns are matched by name over all of the files, and one that
  only some of them have is empty in the rest. A folder's name, such as day=2026-01-01, is no
  column. A column that no file has stops the build, unless the contract says mayBeAbsent. A
  table with no files yet has its columns and no rows.
#}
{% macro covenant_files(table, columns, may_be_absent=[]) -%}
{%- set files = (env_var("COVENANT_STAGED") ~ "/" ~ table ~ "/**/*.parquet") | replace("'", "''") -%}
{%- set found = run_query("select count(*) from glob('" ~ files ~ "')").columns[0].values()[0] if execute else 1 -%}
{%- set told = columns if not found else may_be_absent -%}
{%- if not told -%}
read_parquet('{{ files }}', union_by_name = true, hive_partitioning = false)
{%- else -%}
(
  select {% for name in told %}cast(null as {{ columns[name] }}) as "{{ name | replace('"', '""') }}"{{ ", " if not loop.last }}{% endfor %}
  where false
{%- if found %}
  union all by name
  select * from read_parquet('{{ files }}', union_by_name = true, hive_partitioning = false)
{%- endif %}
)
{%- endif -%}
{%- endmacro %}
