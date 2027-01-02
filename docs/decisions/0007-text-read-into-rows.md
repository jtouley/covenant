# ADR: text is read into rows by words of the contract

Draft of 2 January 2027. It counts as decided when the owner merges it. The owner asked for it.

## The fault it prevents

A repository with its own tools reads text files into tables: a line, a Markdown section, a table cell, a key of a YAML or JSON
file. covenant has no word for any of it, so each such parser is SQL or Python written by hand, which no check of a contract reads.

Public repositories on covenant with files, outside their tests, that split text into lines, take it apart with a pattern, or read
JSON or YAML: coffee-data-tracker, health-data-registry, quantflux and wine-registry (4 of 4). Nobody has yet tried these words there.

## Decision

Rules are config. covenant writes the SQL. No Python of the project's, and no SQL in the contract. Each step is one model.

### 1. A text column gives rows: `elements` with `read`

`elements` already gives a row for each element of a list. With `read`, `of` is a text column.

| `read:` | One row for | SQL covenant writes | Refused |
| --- | --- | --- | --- |
| `lines` | each line, cut at LF | `unnest(string_split(src.body, chr(10)))` | `of` that is no text |
| `matches`, with `pattern`, `group` | each match, or its group | `unnest(regexp_extract_all(src.body, '...', 1))` | no such pattern or group |
| `json` | each key and list item | `json_tree(src.body)` | text that is not JSON gives no row, and a check counts such files |
| `yaml` | each key and list item | `json_tree(covenant_yaml_json(src.body))` | the same |

```yaml
- {property: source, value: notes}
- {property: elements, value: {of: body, read: lines, element: line, position: number}}
```

An empty text has one line, which is empty. A missing text has none. A CR stays in its line. For `json` and `yaml` the columns are
`path`, `key`, `value`, `type`, `parent` and `position`; a key said twice gives two rows. With `at: "sources[*]"` there is a row for
each item of that list, and a column takes `key: {of: item, at: name}`: a list of objects is a table in one model. A text that is
not JSON or YAML is counted by a check that holds the build, from the first version: it never only loses its rows.

A value that a document prints once, such as `(?m)^Data as of ([A-Z][a-z]+, [0-9]{4})$`, is said by words that exist: `matches`
with `group: 1`; then `grain: [file, as_of]` with `primaryKey` on `file`, which refuses two different values; and a
`relationships` from the files to that table, which refuses none.

### 2. A pattern has a name

```yaml
patterns:                      # covenant.yaml
  ticket: '\bT-(\d+)\b'
```

A column takes `capture: {of: line, pattern: ticket, group: 1}` (empty where nothing matches) or `found: {of: line, pattern: ticket}`
(true or false). A pattern is at most 200 characters, so that one does not hide a parser; a longer rule is two steps.

### 3. A heading owns the lines under it

`span: {level: level, position: number, by: [file]}`, a column word, gives each heading the number of its last line: the one before the next
heading of the same or a higher level. Six windows over the rows of one file; no join.

### 4. What is made of the pieces

| Word | Says | Instead of |
| --- | --- | --- |
| `where:` | rows that stay: `{column, is / in / found / present / not}` | `filter` |
| `clean: [names]` | named replacements, in order | nested `regexp_replace` |
| `cut: {to: 300, at: word, mark: " ..."}` | a text no longer than that | `substr` with `case` |
| `firstOf: [columns]` | the first that has a value | `coalesce` |
| `filled: "{url}#L{line}"` | a text with columns in it | `\|\|` |
| `gather: {of, by, order, with}` | many rows' texts as one, in order | `string_agg` |
| `day:` | a date, or empty where the text is no real day | `try_cast` |
| `reasons: {column: [{when, say}]}` | why each column is empty, as JSON | a `case` for each |

## YAML

SQL reads YAML today with DuckDB's community extension `yaml`. A locked or offline build cannot fetch it, covenant's pins do not
hold its version, and its code is not covenant's or DuckDB's core.

**Chosen:** covenant registers `covenant_yaml_json(text)` through its dbt plugin, made with PyYAML, which it already depends on.
It works offline and moves only with covenant. It costs about 60 lines that covenant keeps, YAML 1.2's rules for bare words among
them, and it is slower than native code: one call a file. A text over 2 MB or nested over 100 deep is refused by name. The project writes
no Python. Not chosen: the extension, for the reasons
above; turning YAML to JSON when a file is fetched, since a text column may come from anywhere.

**JSON** is DuckDB's own `json`, built in. It accepts a comma before a closing bracket.

## Layers

Every word is one query. `matches` with its place in the text, and `span`, need one CTE below the last select. Nothing here needs
two. If a case does, it is two models, or the owner's yes first.

### 5. What parsers need beyond that

| Word | Example | SQL covenant writes |
| --- | --- | --- |
| `line`, `lastLine` on `matches`: where a match starts and ends | `{read: matches, pattern: statement, element: text, line: first}` | `1 +` the line ends in what `string_split_regex` and the matches before leave in front of it |
| `read: cells`: a row for each cell of a Markdown table, with its column's header and its row's first cell | `{read: cells, element: cell, header: column, row: label}` | two models: lines that start with `\|`, numbered by block with a window; then cells, the block's first row as the header |
| `carry`: the last value above that is there | `{column: heading_date, by: [line], per: [file]}` | `last_value(heading_date ignore nulls) over (partition by file order by line rows between unbounded preceding and current row)` |
| `names`: a text names a file, by its path, its name or a glob | `pairs: {script: {model: int_scripts, names: {text: body, path: path}}}` | `exists(... regexp_full_match(path, replace(regexp_escape(glob), '\*', '.*')))` over the globs that `regexp_extract_all` finds |

## In what order

1. `read: lines` and `read: matches` with `group`, `patterns`, `capture`, `found`.
2. `read: json` and `read: yaml`, `at`, `key`.
3. `span` and part 5. Part 4 only after the question below is answered.

## One question for the owner

`expression` and `filter` hold SQL today; `measure` does not. Proposed: short ones stay, and part 4 is not built. If "no SQL in a
contract" is for every column, part 4 is needed.
