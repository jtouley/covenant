{#
  The same of one that `may_be_empty`: a null where the variable holds none, or an empty text.
#}
{% macro covenant_setting_or_null(value, name, type) -%}
{%- if value is none or value == '' -%}
cast(null as {{ type }})
{%- elif type.endswith("[]") -%}
{{ covenant_setting_list(value, name, type) }}
{%- else -%}
{{ covenant_setting(value, name, type) }}
{%- endif -%}
{%- endmacro %}
