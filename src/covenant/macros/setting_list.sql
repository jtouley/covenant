{#
  The same of a list: each value is judged as one is, and a text in place of a list is refused.
#}
{% macro covenant_setting_list(value, name, type) -%}
{%- if not execute -%}
  {{ return("cast(null as " ~ type ~ ")") }}
{%- endif -%}
{%- if value is undefined or value is none or value is string or value is mapping or value is not iterable -%}
  {{ exceptions.raise_compiler_error("the setting $" ~ name ~ " needs a list; give it as the dbt variable that covenant.yaml names for it") }}
{%- endif -%}
cast([{% for one in value %}{{ covenant_setting(one, name, type[:-2]) }}{{ ', ' if not loop.last }}{% endfor %}] as {{ type }})
{%- endmacro %}
