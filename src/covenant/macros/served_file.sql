{#
  The rows that people read when this build began, in a file that the build lays out (served.py of
  covenant). dbt run by itself compares with nothing: it has the columns and no rows.
#}
{% macro covenant_served_file(name, columns) -%}
{%- set folder = env_var("COVENANT_SERVED", "") -%}
{%- if folder -%}
read_parquet('{{ folder | replace("'", "''") }}/{{ name }}.parquet')
{%- else -%}
(
  select {% for column in columns %}null as "{{ column }}"{{ ", " if not loop.last }}{% endfor %}
  where false
)
{%- endif -%}
{%- endmacro %}
