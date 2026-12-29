{#
  In place of dbt's macro of this name, which says whether a test writes the rows that it finds into
  a table. One that reads an ephemeral model never does, whatever the project or `--store-failures`
  says: such a model is there because its rows are not to be stored. Any other test is as dbt has it.
#}
{% macro should_store_failures() %}
  {%- set asked = config.get('store_failures') -%}
  {%- if asked is none -%}{%- set asked = flags.STORE_FAILURES -%}{%- endif -%}
  {%- set found = namespace(ephemeral=false) -%}
  {%- if asked and execute -%}
    {%- for uid in model.depends_on.nodes if (graph.nodes.get(uid) or {}).get('config', {}).get('materialized') == 'ephemeral' -%}
      {%- set found.ephemeral = true -%}
    {%- endfor -%}
  {%- endif -%}
  {{ return(asked and not found.ephemeral) }}
{% endmacro %}
