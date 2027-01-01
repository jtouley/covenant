{#
  dbt's `table`, made in one transaction under its own name. dbt makes it under another name, moves
  the old one away, renames the new one and drops the old one, which takes about as long again for
  a table of few rows. Here too a table that fails leaves the old one as it was.

  A Python model writes through a cursor of its own, which does not see that the old table was
  dropped, so it is made under another name first. SQL that reads `this` needs that old table still
  there, so it takes the same path. dbt does what takes more than one step: a table that foreign
  keys hold, grants, partitions or an order on disk, and a catalog such as DuckLake.
#}
{% materialization table, adapter="duckdb", supported_languages=["sql", "python"] %}
{%- set existing = load_cached_relation(this) -%}
{%- set target = this.incorporate(type="table") -%}
{%- set language = model["language"] -%}
{%- set partitioned_by = duckdb__get_partitioned_by(target, false) -%}
{%- set sorted_by = duckdb__get_sorted_by(target, false) -%}
{%- if language == "sql" and (
    partitioned_by or sorted_by or config.get("grants")
    or not adapter.catalog_supports_rename(target)
    or not adapter.catalog_supports_transactions(target)
    or has_foreign_key_constraints(existing)
    or (existing is not none and existing.is_table and may_be_foreign_key_target(existing))
) -%}
  {{ return(dbt.materialization_table_duckdb()) }}
{%- endif -%}
{%- set in_place = language == "sql" and this.render() not in (compiled_code or "") -%}
{%- set made = target if in_place else make_intermediate_relation(target) -%}
{%- if not in_place -%}
  {{ drop_relation_if_exists(load_cached_relation(made)) }}
{%- endif -%}
{{ run_hooks(pre_hooks, inside_transaction=False) }}
{{ run_hooks(pre_hooks, inside_transaction=True) }}
{% call statement("main", language=language) -%}
  {%- if in_place and existing is not none %}drop {{ existing.type }} {{ existing }};
  {% endif -%}
  {{ create_table_as(False, made, compiled_code, language, partitioned_by=partitioned_by, sorted_by=sorted_by) }}
{%- endcall %}
{%- if not in_place -%}
  {{ drop_relation_if_exists(existing) }}
  {{ adapter.rename_relation(made, target) }}
{%- endif -%}
{% do create_indexes(target) %}
{{ run_hooks(post_hooks, inside_transaction=True) }}
{% do persist_docs(target, model) %}
{{ adapter.commit() }}
{{ run_hooks(post_hooks, inside_transaction=False) }}
{{ return({"relations": [target]}) }}
{% endmaterialization %}
