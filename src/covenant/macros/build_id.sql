{#
  The id of the build that makes the row, `$build_id` in a contract; null where dbt runs for none.
#}
{% macro covenant_build_id() -%}
cast(nullif('{{ env_var("COVENANT_BUILD_ID", "") }}', '') as varchar)
{%- endmacro %}
