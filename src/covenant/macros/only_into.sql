{#
  Run first (on-run-start): dbt stops here, before it writes a table, where the database is none of
  those that `build.only_into` names, or where it holds a table that is none of the project's own.
  The path is judged as dbt reads the project, so another database is not even opened.
  covenant/only_into.py fills in what is allowed.
#}
{% macro covenant_only_into() %}
    {%- set databases = __DATABASES__ -%}
    {%- set building = __BUILDING__ -%}
    {%- if target.path not in databases and not (building and modules.re.search(building, target.path)) -%}
        {{ exceptions.raise_compiler_error(
            target.path ~ " is no database of the project " ~ project_name ~ ", which builds only into __SAID__ "
            ~ "(build.only_into in covenant.yaml)"
        ) }}
    {%- endif -%}
    {%- if execute -%}
        {#- Beside the models: dbt's work tables, which a build that was stopped leaves, and what covenant puts there. -#}
        {%- set own = __OWN__ -%}
        {%- for node in graph.nodes.values() if node.resource_type in ('model', 'seed', 'snapshot') and node.package_name == project_name -%}
            {%- for part in ('', '__dbt_tmp', '__dbt_backup') -%}
                {%- do own.append(node.alias ~ part) -%}
            {%- endfor -%}
        {%- endfor -%}
        {%- set foreign = [] -%}
        {%- for row in run_query("select table_name from information_schema.tables order by all").rows if row[0] not in own -%}
            {%- do foreign.append(row[0]) -%}
        {%- endfor -%}
        {%- if foreign -%}
            {{ exceptions.raise_compiler_error(
                target.path ~ " holds tables that are not of the project " ~ project_name ~ ": " ~ foreign | join(', ')
            ) }}
        {%- endif -%}
    {%- endif -%}
{% endmacro %}
