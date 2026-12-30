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
{%- if type.startswith("TIME") -%}
  {%- set finest = {"TIMESTAMP_S": 0, "TIMESTAMP_MS": 3, "TIMESTAMP_NS": 9, "TIME_NS": 9}.get(type, 6) -%}
  {%- set clock = "[0-9]{1,2}:[0-9]{2}(:[0-9]{2}([.][0-9]{0," ~ finest ~ "}0*)?)?" -%}
  {%- set day = "[0-9]{4}[-/][0-9]{1,2}[-/][0-9]{1,2}" -%}
  {%- set zone = ".*" if type.endswith("ZONE") else "( ?(Z|UTC|[-+]00(:?00)?))?" -%}
  {%- if not modules.re.fullmatch(clock if type.startswith("TIME_NS") or type == "TIME" else day ~ "([T ]" ~ clock ~ zone ~ ")?", text) -%}
    {{ exceptions.raise_compiler_error("the setting $" ~ name ~ " is " ~ text ~ ", and " ~ type ~ " would take it for another moment; write it in UTC and no finer than that type, or give it another in covenant.yaml") }}
  {%- endif -%}
{%- endif -%}
{%- if type in ("FLOAT", "DOUBLE") -%}
  {#- What it surely gives back as it was written: a whole number up to 2^53 (2^24), and as many
      digits as these; and no power that it takes for nothing or for no end. -#}
  {%- set digits = modules.re.sub("[eE].*|[^0-9]", "", text).strip("0") | length -%}
  {%- set whole = modules.re.fullmatch("[-+]?[0-9]+", text) -%}
  {%- set most, least, last = (2 ** 24, 1.2e-38, 3.4e38) if type == "FLOAT" else (2 ** 53, 2.3e-308, 1.7e308) -%}
  {%- set held = text | float(none) -%}
  {%- set near = text | int | abs > most if whole else digits > (6 if type == "FLOAT" else 15) and text != held | string -%}
  {%- set near = near or (type == "FLOAT" and not whole and digits > 6) -%}
  {%- if held is none or held - held != 0 or near or (digits and not least <= held | abs <= last) -%}
    {{ exceptions.raise_compiler_error("the setting $" ~ name ~ " is " ~ text ~ ", which a " ~ type ~ " holds only nearly or not at all; give it another type in covenant.yaml") }}
  {%- endif -%}
{%- endif -%}
cast('{{ text | replace("'", "''") }}' as {{ type }})
{%- endmacro %}
