{#
  A small list of the project's own, by its path in the repository. A build names the folder that
  holds the copies it has checked, and dbt run by itself reads the file as it is now.
#}
{% macro covenant_seed_file(path) -%}
'{{ (env_var("COVENANT_SEEDS", "") or env_var("COVENANT_PROJECT", "..")) | replace("'", "''") }}/{{ path }}'
{%- endmacro %}
