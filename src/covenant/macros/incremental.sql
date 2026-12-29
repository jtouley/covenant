{#
  What the models beside an incremental table call (covenant.incremental writes them).

  covenant build puts the rows of the build in use into the new, empty warehouse and names their
  tables in COVENANT_CARRIED, once it knows that nothing but the data can have changed them. In any
  other run nothing is carried: every row is worked out, and those that an earlier run of dbt left
  are taken out first.
#}
{% macro covenant_is_carried(name) %}
{{ return(name in env_var('COVENANT_CARRIED', '').split(',')) }}
{% endmacro %}

{% macro covenant_beside(name) %}
{{ return(this.incorporate(path={'identifier': name}, type='table')) }}
{% endmacro %}

{# Whether two rows have the same key. An empty part of a key is a value like any other. #}
{% macro covenant_same(a, b, key) -%}
{%- for c in key %}{{ a }}.{{ adapter.quote(c) }} is not distinct from {{ b }}.{{ adapter.quote(c) }}{{ ' and ' if not loop.last }}{% endfor -%}
{%- endmacro %}

{# The columns of a relation with their types, as a text in SQL. #}
{% macro covenant_shape(columns) -%}
'{% for c in columns %}{{ c.name | replace("'", "''") }} {{ c.dtype | replace("'", "''") }}{{ ', ' if not loop.last }}{% endfor %}'
{%- endmacro %}

{# One number for a row. -0.0 equals 0.0 and a month 30 days, but they are written otherwise. #}
{% macro covenant_row_hash(columns) -%}
hash({{ covenant_shape(columns) }}{% for c in columns %}, {% set kind = c.dtype | upper %}
  {%- if kind in ('DOUBLE', 'FLOAT', 'INTERVAL') or '(' in kind and not kind.startswith('DECIMAL') or '[' in kind -%}
  cast({{ adapter.quote(c.name) }} as varchar)
  {%- else %}{{ adapter.quote(c.name) }}{% endif %}{% endfor %})
{%- endmacro %}

{#
  The rows of `input` that `name` has to work out: those whose key it lacks, or holds with another
  fingerprint. The fingerprint is the MD5 of all that the row holds, with its columns' names and types.
#}
{% macro covenant_rows_pending(input, name, key, fingerprint, beside=[]) %}
{%- set columns = adapter.get_columns_in_relation(input) if execute else [] -%}
{%- if fingerprint | lower in columns | map(attribute='name') | map('lower') -%}
  {{ exceptions.raise_compiler_error(input ~ " has a column " ~ fingerprint ~ " of its own; give the fingerprint of " ~ name ~ " another name") }}
{%- endif -%}
select * from (
  select given.*, md5({{ covenant_shape(columns) }} || cast(to_json([
    {%- for c in columns %}cast(given.{{ adapter.quote(c.name) }} as varchar){{ ', ' if not loop.last }}{% endfor -%}
  ]) as varchar){{ covenant_with_whole(beside) }}) as {{ adapter.quote(fingerprint) }}
  from {{ input }} as given
) as given
{{ covenant_not_there(name, key, fingerprint) }}
{% endmacro %}

{#
  The keys of `input` whose latest row `name` has to look for again: any of their rows is another.
  `apart` names the columns that `name` does not read, such as the file that a row came with.
#}
{% macro covenant_keys_pending(input, name, key, fingerprint, apart, beside=[]) %}
{%- set columns = adapter.get_columns_in_relation(input) if execute else [] -%}
{%- set columns = columns | rejectattr('name', 'in', apart) | list -%}
select * from (
  select {% for theirs, _ in key %}{{ adapter.quote(theirs) }}, {% endfor -%}
    count(*) || '-' || sum({{ covenant_row_hash(columns) }}){{ covenant_with_whole(beside) }} as {{ adapter.quote(fingerprint) }}
  from {{ input }} group by {% for theirs, _ in key %}{{ adapter.quote(theirs) }}{{ ', ' if not loop.last }}{% endfor %}
) as given({% for _, own in key %}{{ adapter.quote(own) }}, {% endfor %}{{ adapter.quote(fingerprint) }})
{{ covenant_not_there(name, key | map(attribute=1) | list, fingerprint) }}
{% endmacro %}

{# What a fingerprint has of the tables that every row depends on: a sum over the columns read of them. #}
{% macro covenant_with_whole(beside) -%}
{%- for relation, names in beside %}
{%- set columns = adapter.get_columns_in_relation(relation) | selectattr('name', 'in', names) | list if execute else [] %} || '-' || (
    select count(*) || '-' || coalesce(sum({{ covenant_row_hash(columns) }}), 0) from {{ relation }}
  )
{%- endfor %}
{%- endmacro %}

{% macro covenant_not_there(name, key, fingerprint) -%}
{%- if covenant_is_carried(name) -%}
where not exists (
  select 1 from {{ covenant_beside(name) }} as held
  where {{ covenant_same('held', 'given', key) }}
    and held.{{ adapter.quote(fingerprint) }} = given.{{ adapter.quote(fingerprint) }}
)
{%- endif -%}
{%- endmacro %}

{#
  After that: take out the carried rows whose key is gone or has to be worked out, and keep them as
  they were in <name>__before. `key` gives each part of the key as `input` and as `name` call it.
#}
{% macro covenant_make_room(input, name, key, one_row_each) %}
{%- set own = key | map(attribute=1) | list -%}
{%- if one_row_each %}
select error('{{ name }} is worked out from one row of {{ input.identifier }} for each {{ own | join(', ') }}, and a key is there twice')
from (select 1 from {{ input }} group by {% for theirs, _ in key %}{{ adapter.quote(theirs) }}{{ ', ' if not loop.last }}{% endfor %} having count(*) > 1 limit 1);
{% endif %}
{%- if covenant_is_carried(name) %}
{%- set held, before = covenant_beside(name), covenant_beside(name ~ '__before') %}
create or replace table {{ before }} as
select held.* from {{ held }} as held
where exists (select 1 from {{ this }} as given where {{ covenant_same('held', 'given', own) }})
  or not exists (
    select 1 from {{ input }} as given
    where {% for theirs, mine in key %}held.{{ adapter.quote(mine) }} is not distinct from given.{{ adapter.quote(theirs) }}{{ ' and ' if not loop.last }}{% endfor %}
  );
delete from {{ held }} as held
where exists (select 1 from {{ before }} as gone where {{ covenant_same('held', 'gone', own) }});
{%- else %}
{{ covenant_start_over(name) }}
{%- endif %}
{% endmacro %}

{#
  Take out what an earlier run of dbt by hand left. The table itself stays, as dbt has it in its
  cache; covenant build makes an empty one in the first place.
#}
{% macro covenant_start_over(name) %}
{%- set held = adapter.get_relation(this.database, this.schema, name) if execute -%}
{%- if held and held.type == 'table' %}delete from {{ held }}{% else %}select 1{% endif %}
{% endmacro %}

{# Whether each load that a history was made from is there as it was, and each other one is later. #}
{% macro covenant_loads_hold(loads, name, scope) -%}
{%- set known = covenant_beside(name ~ '__known') -%}
(not exists (
  select 1 from {{ known }} as k where not exists (
    select 1 from {{ loads }} as l
    where {{ covenant_same('l', 'k', scope + ['_load', '_rows', '_sum']) }}
  )
) and not exists (
  select 1 from {{ loads }} as l inner join {{ known }} as k
    on {{ covenant_same('l', 'k', scope) ~ ' and ' if scope }}l._load <= k._load
  where not exists (select 1 from {{ known }} as k where {{ covenant_same('l', 'k', scope + ['_load']) }})
))
{%- endmacro %}

{# The loads that the history `name` has yet to read. #}
{% macro covenant_loads_pending(loads, name, scope) %}
select {% for c in scope %}{{ adapter.quote(c) }}, {% endfor %}_load from {{ loads }} as l
{% if covenant_is_carried(name) -%}
where not {{ covenant_loads_hold(loads, name, scope) }}
  or not exists (
    select 1 from {{ covenant_beside(name ~ '__known') }} as k
    where {{ covenant_same('l', 'k', scope + ['_load']) }}
  )
{%- endif %}
{% endmacro %}

{# After that: where a load is gone, changed or came late, take out every carried version. #}
{% macro covenant_make_room_for_loads(loads, name, scope) %}
{%- if covenant_is_carried(name) %}
delete from {{ covenant_beside(name) }} where not {{ covenant_loads_hold(loads, name, scope) }}
{%- else %}
{{ covenant_start_over(name) }}
{%- endif %}
{% endmacro %}

{#
  How dbt puts the new rows into the table: by the columns' names, each as the type the table has. A
  model in Python gives the types its library chose, by the few rows it was given: a value that its
  column can't hold as it is stops the build.
#}
{% macro get_incremental_covenant_sql(given) %}
{%- set target, new = given['target_relation'], given['temp_relation'] -%}
{%- set wanted = adapter.get_columns_in_relation(target) -%}
{%- set types = {} -%}
{%- for c in adapter.get_columns_in_relation(new) %}{% do types.update({c.name: c.dtype}) %}{% endfor -%}
{%- set names = wanted | map(attribute='name') | list -%}
{%- set lacking = names | reject('in', types) | list -%}
{%- set unknown = types | reject('in', names) | list -%}
{%- if lacking or unknown -%}
  {{ exceptions.raise_compiler_error(target.identifier ~ (" gives no " ~ lacking | join(', ') if lacking else " gives " ~ unknown | join(', ') ~ ", which its contract does not have")) }}
{%- endif -%}
{%- if given['unique_key'] %}
delete from {{ target }} as held
where exists (select 1 from {{ new }} as new where {{ covenant_same('held', 'new', given['unique_key']) }});
{%- endif %}
insert into {{ target }} ({% for n in names %}{{ adapter.quote(n) }}{{ ', ' if not loop.last }}{% endfor %})
select {% for c in wanted %}{{ covenant_kept_as(c, types[c.name], target.identifier) }}{{ ', ' if not loop.last }}{% endfor %}
from {{ new }}
{% endmacro %}

{% macro covenant_kept_as(column, given, table) -%}
{%- set name, text = adapter.quote(column.name), 'VARCHAR' -%}
{%- if given == column.dtype -%}
  {{ name }}
{%- else -%}
  {%- set as_it_is = 'false' if (given == text) != (column.dtype == text) else
      'try_cast(try_cast(' ~ name ~ ' as ' ~ column.dtype ~ ') as ' ~ given ~ ') is not distinct from ' ~ name -%}
  case when {{ name }} is null then null when {{ as_it_is }} then try_cast({{ name }} as {{ column.dtype }})
    else error('{{ table }} gives {{ column.name | replace("'", "''") }} as {{ given | replace("'", "''") }}, with a value that is no {{ column.dtype | replace("'", "''") }}') end
{%- endif -%}
{%- endmacro %}
