{#
  unique_key, in a project where it says which parts of a key may be empty (covenant.generate
  writes this one instead of the shorter one then). Each returns the keys that break it.

  With may_be_empty, a list, no other part of the key may be empty, so [] allows none. An empty
  part is a value like any other: two rows with the same rest and both without it are one key
  twice. Without may_be_empty, only a key that is there twice breaks it.
#}
{% test unique_key(model, columns, may_be_empty=none) %}
{%- for c in may_be_empty or [] if c not in columns -%}
  {{ exceptions.raise_compiler_error("unique_key: may_be_empty names " ~ c ~ ", which is not one of columns") }}
{%- endfor -%}
select
  {% for c in columns %}{{ adapter.quote(c) }}, {% endfor %}
  count(*) as rows_with_this_key
from {{ model }}
group by {% for c in columns %}{{ adapter.quote(c) }}{{ ", " if not loop.last }}{% endfor %}

having count(*) > 1
  {% if may_be_empty is not none %}{% for c in columns if c not in may_be_empty %} or {{ adapter.quote(c) }} is null{% endfor %}{% endif %}
{% endtest %}
