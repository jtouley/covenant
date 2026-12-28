{#
  A value that the project keeps, as SQL of its type (`settings:` in covenant.yaml). It stops the
  build where there is no such value, an empty text, or more than one, and where the type would
  round it.
#}
{% macro covenant_setting(value, name, type) -%}
{%- if value is undefined or value is none or (value is iterable and value is not string) or value | string | trim == "" -%}
  {{ exceptions.raise_compiler_error("the setting $" ~ name ~ " needs one value; give it as the dbt variable that covenant.yaml names for it, or say may_be_empty: true there") }}
{%- endif -%}
{%- set text = value | string -%}
{%- set whole = type in ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT") -%}
{%- if whole or type.startswith("DECIMAL") -%}
  {%- set places = 0 if whole else type.partition(",")[2].strip(" )") | int -%}
  {%- if "e" in text | lower or text.partition(".")[2].rstrip("0") | length > places -%}
    {{ exceptions.raise_compiler_error("the setting $" ~ name ~ " is " ~ text ~ ", which " ~ type ~ " would round; give it another type in covenant.yaml") }}
  {%- endif -%}
{%- endif -%}
cast('{{ text | replace("'", "''") }}' as {{ type }})
{%- endmacro %}
