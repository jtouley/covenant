{#
  The typed Parquet files that a build was given for one table, and nothing else of the lake
  (build/staged.py of covenant). Columns are matched by name over all of the files, and one that
  only some of them have is empty in the rest. A folder's name, such as day=2026-01-01, is no
  column. A column that no file has stops the build, unless the contract says mayBeAbsent. A
  table with no files yet has its columns and no rows, and one of which not every file is found
  stops the build. dbt can parse the project and write its docs without any files, but no table.
#}
{% macro covenant_files(table, columns, may_be_absent=[]) -%}
{%- set folder = env_var("COVENANT_STAGED", "") -%}
{%- set files = covenant_file_path(folder ~ "/" ~ table) ~ "/**/*.parquet" -%}
{%- set given = fromjson(env_var("COVENANT_STAGED_FILES", "{}")).get(table) -%}
{%- set apart, held = [], [] -%}
{%- if execute and (folder or flags.WHICH != "generate") -%}
{%- if not folder or given is none -%}
{{ exceptions.raise_compiler_error(table ~ ": no files were named for it (COVENANT_STAGED and COVENANT_STAGED_FILES are what a build sets). Build with covenant.build.run.build(staged=...), or run a few models with covenant.build.part.run") }}
{%- endif -%}
{%- set found = run_query("select count(*) from glob('" ~ files ~ "')").columns[0].values()[0] | int -%}
{%- if found != given -%}
{{ exceptions.raise_compiler_error(table ~ ": " ~ found ~ " of its " ~ given ~ " files are found under " ~ folder ~ ". Move the project, or its lake, to a path of plain letters") }}
{%- endif -%}
{%- if given -%}
{%- set shapes = covenant_shapes(files) -%}
{%- do held.extend(shapes[0]["types"]) -%}
{%- for shape in shapes[1:] %}{% do held.extend(shape["types"]) %}{% endfor -%}
{%- do covenant_texts(table, columns, shapes) -%}
{%- do apart.extend(covenant_apart(table, columns, shapes)) -%}
{%- endif -%}
{%- endif -%}
{%- set held = held | map("lower") | list -%}
{%- set told = [] -%}
{%- for name in (may_be_absent if given else columns) if name | lower not in held %}{% do told.append(name) %}{% endfor -%}
{%- if not told and not apart -%}
read_parquet('{{ files }}', union_by_name = true, hive_partitioning = false)
{%- else -%}
(
{%- if told %}
  select {% for name in told %}cast(null as {{ columns[name] }}) as "{{ name | replace('"', '""') }}"{{ ", " if not loop.last }}{% endfor %}
  where false
{%- endif %}
{%- for part in apart %}
  {{ "union all by name" if told or not loop.first }}
  select *{% if part["empty"] %} replace ({% for name in part["empty"] %}null as "{{ name | replace('"', '""') }}"{{ ", " if not loop.last }}{% endfor %}){% endif %}
  from {{ covenant_these_files(part["files"]) }}
{%- else %}{% if given %}
  union all by name
  select * from read_parquet('{{ files }}', union_by_name = true, hive_partitioning = false)
{%- endif %}{% endfor %}
)
{%- endif -%}
{%- endmacro %}

{# Files by their names, columns by theirs. #}
{% macro covenant_these_files(paths) -%}
read_parquet([{% for path in paths %}'{{ covenant_file_path(path) }}'{{ ", " if not loop.last }}{% endfor %}], union_by_name = true, hive_partitioning = false)
{%- endmacro %}

{# The files that have the same columns of the same types, and those types by the columns' names. #}
{% macro covenant_shapes(files) -%}
{%- set shapes = [] -%}
{%- set alike = run_query("select cast(to_json(list(file_name order by file_name)) as varchar) as files from (select file_name, list([name, duckdb_type, cast(num_children as varchar)] order by column_id) as shape from parquet_schema('" ~ files ~ "') group by file_name) group by shape order by files") -%}
{%- for row in alike.rows -%}
{%- set paths = fromjson(row[0]) -%}
{%- do shapes.append({"files": paths, "types": covenant_types("select * from " ~ covenant_these_files(paths[:1]))}) -%}
{%- endfor -%}
{{ return(shapes) }}
{%- endmacro %}

{% macro covenant_types(query) -%}
{%- set types = {} -%}
{%- for name, type in fromjson(run_query("select cast(to_json(list([column_name, column_type])) as varchar) from (describe " ~ query ~ ")").rows[0][0]) -%}
{%- do types.update({name: type}) -%}
{%- endfor -%}
{{ return(types) }}
{%- endmacro %}

{#
  Older writers leave out that a text is one, and DuckDB then reads bytes: caf\xC3\xA9. A cast to
  VARCHAR would keep it so. Bytes that are all plain letters are the same text, and a UUID or a number is no text.
#}
{% macro covenant_texts(table, columns, shapes) -%}
{%- for shape in shapes %}{% for name, type in shape["types"].items() if "BLOB" in type -%}
{%- for column, asked in columns.items() if column | lower == name | lower and "BLOB" not in asked | upper and ("VARCHAR" in asked | upper or "JSON" in asked | upper) -%}
{%- if run_query("select 1 from " ~ covenant_these_files(shape["files"]) ~ " where contains(cast(\"" ~ name | replace('"', '""') ~ "\" as varchar), '\\x') limit 1").rows | length -%}
{{ exceptions.raise_compiler_error(table ~ "." ~ column ~ ": a file holds it as bytes that it does not call text. Write it as a string, as pyarrow and Spark do, or give the column the type BLOB") }}
{%- endif -%}
{%- endfor -%}
{%- endfor %}{% endfor -%}
{%- endmacro %}

{#
  DuckDB reads files of several types as the widest, before any cast is checked: a BIGINT beside a
  DOUBLE becomes one, and loses its last digit. So a column that some files hold as FLOAT or DOUBLE
  and others as an exact number stops the build. Two DECIMAL types become one with the digits of the
  longer, which may lack the decimals of the other. So there, and in a list or a struct, the values
  are compared, and one that would change stops it. Files in which such a column is empty say nothing of its
  type: they are read apart, and what is given back says which columns are empty in which files.
#}
{% macro covenant_apart(table, columns, shapes) -%}
{%- set empty = {} -%}
{%- for column in columns if shapes | length > 1 -%}
{%- set by_type = {} -%}
{%- for shape in shapes %}{% for name, type in shape["types"].items() if name | lower == column | lower -%}
{%- do by_type.setdefault(type, []).extend(shape["files"]) -%}
{%- endfor %}{% endfor -%}
{%- set types = by_type | join -%}
{%- if by_type | length > 1 and ("FLOAT" in types or "DOUBLE" in types or "DECIMAL" in types or "TIME" in types) -%}
{%- set quoted = '"' ~ column | replace('"', '""') ~ '"' -%}
{%- set filled, samples = {}, [] -%}
{%- for type, files in by_type.items() -%}
{%- if run_query("select count(" ~ quoted ~ ") from " ~ covenant_these_files(files)).rows[0][0] | int -%}
{%- do filled.update({type: files}) -%}
{%- do samples.append(files[0]) -%}
{%- else -%}
{%- for file in files %}{% do empty.setdefault(file, []).append(column) %}{% endfor -%}
{%- endif -%}
{%- endfor -%}
{%- set widest = (covenant_types("select " ~ quoted ~ " as c from " ~ covenant_these_files(samples)) if samples else {}).get("c", "") -%}
{%- for type, files in filled.items() if type != widest and ("FLOAT" in widest or "DOUBLE" in widest or "DECIMAL" in widest or "TIME" in widest) -%}
{%- if widest not in ("FLOAT", "DOUBLE") -%}
{%- set changed = run_query("select count(*) from " ~ covenant_these_files(files) ~ " where try(cast_to_type(cast(" ~ quoted ~ " as " ~ widest ~ "), " ~ quoted ~ ")) is distinct from " ~ quoted).rows[0][0] | int -%}
{%- else -%}
{%- set changed = type not in ("FLOAT", "DOUBLE") -%}
{%- endif -%}
{%- if changed -%}
{{ exceptions.raise_compiler_error(table ~ "." ~ column ~ ": its files hold it as " ~ filled | join(" and as ") ~ ". Read together they are " ~ widest ~ ", which changes a value. Write the column with one type in every file") }}
{%- endif -%}
{%- endfor -%}
{%- endif -%}
{%- endfor -%}
{%- set parts = {} -%}
{%- for shape in shapes if empty %}{% for file in shape["files"] -%}
{%- set names = empty.get(file, []) -%}
{%- do parts.setdefault(names | join("\n"), {"empty": names, "files": []})["files"].append(file) -%}
{%- endfor %}{% endfor -%}
{{ return(parts.values() | list) }}
{%- endmacro %}
