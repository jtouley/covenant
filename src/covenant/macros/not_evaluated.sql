{#
  For a test of the project's own that cannot always be asked. dbt says that a test passed when its
  query gives no row, and so does one that looked at nothing. These leave a comment, which dbt
  passes by and covenant reads after the run (covenant.build.looked).

  covenant_not_evaluated: the whole query of a test that lacks what it asks with, such as the day of
  the build. `why` says what is missing.
#}
{% macro covenant_not_evaluated(why) -%}
/* covenant_not_evaluated {{ tojson({"why": why}) | replace("/", "\\/") }} */
select null as not_evaluated where false
{%- endmacro %}

{#
  covenant_judges_if: stands before the query of a test that has something to judge only where
  `condition` holds, as SQL over the finished tables: a reference table has rows, or there are enough
  earlier builds to compare with. `why` says what is missing where it does not.
#}
{% macro covenant_judges_if(condition, why) -%}
/* covenant_judges_if {{ tojson({"condition": condition, "why": why}) | replace("/", "\\/") }} */
{%- endmacro %}

{#
  covenant_skips_if: the same place, for a test that has nothing to do where `condition` holds, and
  may do without it: no build was made before, or the owner accepted the change that it would judge.
#}
{% macro covenant_skips_if(condition, why) -%}
/* covenant_skips_if {{ tojson({"condition": condition, "why": why}) | replace("/", "\\/") }} */
{%- endmacro %}
