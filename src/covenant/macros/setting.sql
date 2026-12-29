{#
  A value that the project keeps, as SQL of its type (`settings:` in covenant.yaml). It stops the
  build where there is no such value, an empty text, or more than one, and where the type would
  round it or cut off its time. dbt reads every model before it runs any, and says nothing then: a
  value that only a report reads stops that report, and not the models before it.
#}
{% macro covenant_setting(value, name, type) -%}
{%- if not execute -%}
  {{ return("cast(null as " ~ type ~ ")") }}
{%- endif -%}
{%- if value is undefined or value is none or (value is iterable and value is not string) or value | string | trim == "" -%}
  {{ exceptions.raise_compiler_error("the setting $" ~ name ~ " needs one value; give it as the dbt variable that covenant.yaml names for it, or say may_be_empty: true there") }}
{%- endif -%}
{%- set text = value | string -%}
{%- set whole = type in ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT", "UHUGEINT") -%}
{%- if whole or type.startswith("DECIMAL") -%}
  {%- set places = 0 if whole else type.partition(",")[2].strip(" )") | int -%}
  {%- if "e" in text | lower or text.partition(".")[2].rstrip("0") | length > places -%}
    {{ exceptions.raise_compiler_error("the setting $" ~ name ~ " is " ~ text ~ ", which " ~ type ~ " would round; give it another type in covenant.yaml") }}
  {%- endif -%}
{%- endif -%}
{%- if type == "DATE" and ":" in text -%}
  {{ exceptions.raise_compiler_error("the setting $" ~ name ~ " is " ~ text ~ ", and DATE would cut off the time; give the day alone, or another type in covenant.yaml") }}
{%- endif -%}
cast('{{ text | replace("'", "''") }}' as {{ type }})
{%- endmacro %}
