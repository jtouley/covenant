# Contracts, the catalog and layers

You write four kinds of file, and covenant does the rest. `covenant init` writes a working example of each, six files in all:
`catalog/shop-orders.yaml`, `contracts/orders.odcs.yaml`, the two under `contracts/models/`, `products/sales.odps.yaml` and
`covenant.yaml`. To start on your own data, delete the first five and write yours. Then, after any change:

```bash
covenant generate        # writes the dbt files
covenant check           # says what does not hold
covenant ingest SOURCE   # fetches, or takes --file F
covenant build
```

## 1. A catalog entry

It says where a source is and how to read it (`catalog/shop-orders.yaml`). [Sources](sources.md) has the rest.

```yaml
id: shop-orders
title: Orders exported by the shop, one file a month
endpoint_template: https://example.com/exports/orders-{period}.csv
adapter: file            # or json_api: pages by link, cursor or offset
source: {format: csv, period: month, since: 2026-01-01}
```

## 2. A contract

It says what a table holds. This is a whole one (`contracts/visits.odcs.yaml`). Every column needs a description:

```yaml
apiVersion: v3.2.0
kind: DataContract
id: visits
version: 1.0.0
status: active
customProperties:
- {property: catalogSource, value: clinic-visits}
- {property: member, value: file}        # or a file's name inside the zip
schema:
- name: visits
  physicalType: table
  description: One row per visit.
  properties:
  - {name: visit_id, physicalType: VARCHAR, logicalType: string, required: true, primaryKey: true, primaryKeyPosition: 1,
     description: The clinic's number for the visit.}
  - name: seen_on
    physicalType: DATE
    logicalType: date
    required: true
    description: The day of the visit.
    customProperties:
    - {property: sourceField, value: Visit Date}   # the publisher's own name for it
    - {property: dateFormat, value: "%d/%m/%Y"}    # how it writes a day; 2026-01-31 needs none
```

How the publisher's text is read is said per column: `dateFormat`, `booleanValues`, `missingCodes` (codes that mean
"nothing", each as the publisher spells it: `-999` is not `-999.0`) and `mayBeAbsent`. With `tolerateUnreadable` and a
reason, a value that can't be read, or a part of it that breaks its promise, only warns. A `dateFormat` has a year, a month and a day,
each once. It may have a time of day, and a fraction of a second as
`%S.%f` (six digits at most), `%S.%g` (three) or `%S.000`. A `DATE` holds no time, so only midnight is read: any other time
can't be read, and is never cut off ([a day that is sent with a time](#a-day-that-is-sent-with-a-time)). A year of `%Y` has four digits:
`26` can't be read, and `0024`, a slip of whoever wrote it, is the year 24, for a rule to judge. Where two numbers run together, as in `%Y%m%d`,
each has all of its digits. A `sourceField` may
also be a fact about the file: `file:last_modified` or `file:retrieved_at`. A number with more decimals than its column
has is rounded to them, so give a `DECIMAL` as many as you need. In the text of a JSON, a list or an object DuckDB reads a number with a
fraction as a `DOUBLE`. One of more than 15 digits can't be read there, unless it stands in quotes or the type is a `DOUBLE`.

A comma in a number is refused, unless the column says that the publisher groups thousands with it:

```yaml
- name: reported_count
  physicalType: BIGINT
  logicalType: integer
  description: Cases reported.
  customProperties:
  - {property: sourceField, value: count}
  - {property: thousandsSeparator, value: ","}
```

`1,005`, `-1,005` and `1,614.0` are then read as 1005, -1005 and 1614, and `1005` as before. Only whole groups of three count,
behind one to three digits of which the first isn't 0: `1,00`, `12,34`, `0,005`, `01,005` and `1.005,5` are refused, as `1,005%`
and `<1,000` are. `1,5` is refused too, but `1,500` is read as fifteen hundred, so say it only where the comma is no decimal point.
`missingCodes` are compared first, with the text as sent. `","` is its only value, on a number column that reads the publisher's
text ([why](decisions/0006-a-number-written-with-separators.md)). With `raw: {dir: null}`, where covenant reads no source, the
word loads all the same and changes nothing; `read: typed` refuses it.

Where the publisher says why it gives no value, a text column beside it keeps that, with `reasonFor`:

```yaml
- {name: cases, physicalType: BIGINT, logicalType: integer, description: Cases in the week.}
- name: cases_why
  physicalType: VARCHAR
  logicalType: string
  description: Why no number of cases is given.
  enum:
  - {value: S, label: suppressed}
  - {value: U, label: unavailable}
  customProperties:
  - {property: reasonFor, value: cases}
```

Both read the cell of `cases`. An `S` in it leaves `cases` empty and stands in `cases_why`, so `missingCodes` isn't said as well. An
empty cell leaves both empty. Where `cases` is a number, a date or a time, a text without a digit that the `enum` doesn't list, such as a
code the publisher starts to use, stands in `cases_why` too, and the check of the `enum` tells of it, by `enum_severity`. Any other, such
as `1,00` or `<5`, may be a figure written in another way: it stops the load, unless `cases` has `tolerateUnreadable`. So does any
unlisted text for another type, such as a BOOLEAN, a list, an object or JSON. A code in a field of the publisher's own is a column as any other: say
`reasonFor` in the first table after it, where a `mapped` turns a code for "published" into `null`. What a later table does with the two is
under [a value that may be withheld](models.md#a-value-that-may-be-withheld).

A contract for a later table names its `layer` and the `source` it is built from, and says what a row is and what each column
holds, in [the words of a model](models.md). From those covenant writes the dbt model, its enforced types, its tests and its documentation. Leave
out `source` and you write the SQL yourself, with the contract still enforced on it.

### A day that is sent with a time

A `DATE` holds midnight only. Where the text has the year first (`2026-01-02 13:45:00`), make the column a `TIMESTAMP`.
Otherwise make it a `VARCHAR`, and read its day in the next table. Neither takes a `dateFormat`.

For `02/01/2026 13:45` in a column `paid`, `covenant.yaml` allows the function that reads it:

```yaml
sql_functions: [strptime]
```

and the next table's contract has the day:

```yaml
- name: paid_on
  physicalType: DATE
  logicalType: date
  required: true
  description: The day it was paid.
  customProperties:
  - property: expression
    value: >-
      case when regexp_full_match(paid, '[0-9]{2}/[0-9]{2}/[0-9]{4} [0-9]{2}:[0-9]{2}')
      then cast(strptime(paid, '%d/%m/%Y %H:%M') as date) end
```

The pattern says what the text has to look like, digit for digit, and goes with the layout: `strptime` alone reads
`02/01/26` as a day of the year 26, and `epoch` as 1970-01-01. The column is `required`, so a text of another shape stops
the build, and so does an empty one. That makes this the way for a day that every row has; where it may be absent, keep
the text.

### A small list of your own

A list that you keep in Git, such as the words a flavour goes by, is a table with a contract too (`contracts/models/flavor_lexicon.odcs.yaml`):

```yaml
apiVersion: v3.2.0
kind: DataContract
id: flavor_lexicon
version: 1.0.0
status: active
customProperties:
- {property: seed, value: flavor_lexicon.csv}   # in the folder seeds/
schema:
- name: flavor_lexicon
  physicalType: table
  description: One row per word.
  properties:
  - {name: word, physicalType: VARCHAR, logicalType: string, required: true, primaryKey: true, primaryKeyPosition: 1,
     description: A word a roaster writes.}
  - {name: family, physicalType: VARCHAR, logicalType: string, required: true, description: The flavour it stands for.}
```

- **Any contract may read it by its name**, whatever its layer. It has no layer, no publisher and nothing that is worked out: do that
  in a model that has it as its `source`.
- **It is read as text and typed as a publisher's file is**, so `001` stays `001` in a `VARCHAR`. An empty field holds no value.
- **A mistake is refused before a build starts**, with its row: a column that is missing, extra, there twice or in another place, a
  value that is not of its type, and a file that is not UTF-8. It is a CSV with commas and a first line that names the columns.
- **A build is made from the file as its id names it.** If the file is saved while a build runs, that build is not served.
- **Editing it explains other values** in the tables that read it, as editing a contract does. Rows that go still hold the build.
- `covenant.seeds.rows(project, "flavor_lexicon")` gives the same rows, typed the same, to code that runs before a build.
- `seeds: {files: seeds, dir: seeds, schema: seeds}` in `covenant.yaml` names the folder of the files, and the folder and the schema
  of the tables. dbt loads what lies in its own seeds folder and guesses the types, so the files can't lie there.

### What a contract says with a reason

Six things, each with its reason in writing:

- **A key part that may be empty**: `keyMayBeEmpty: <reason>` on its column. Two rows that agree on the rest and both lack it are
  one key twice, and no other part may be empty. A model without a contract asks for the same in its YAML:
  `unique_key: {arguments: {columns: [a, b], may_be_empty: [b]}}`.
- **A table without a key**: [`noKey: <reason>`](#a-table-without-a-key).
- **A column that may go empty**: `mayEmpty: <reason>`, on a column of a served table that is neither required nor of the key. Without
  it, a column that lost all its values [holds the build](builds.md#a-column-that-empties).
- **A promise that only warns**: `promises: {required: {severity: warning, reason: ...}}` on a column, for `required`, `unique` or
  `relationships`; on a table for `primaryKey`, or `relationships` for the foreign keys declared there. Nothing joins to a key
  that only warns, since a row could come out twice. Softening one of the first three needs the version of a breaking change.
- **A table that is a copy** other code writes of a model: `exportOf: <model>`. `covenant check` holds it to that model's columns and
  types. A column only the copy has says `notInModel: <reason>`. A second model of the same table name says `dbtModel: <name>`, and
  `exclude_tables` takes `<contract id>.<table>` where a name alone fits two.
- **Two projects that share a folder of contracts**: name the file under `contracts:`, without a `*`, and the others there are not
  this project's. Where a pattern has a `*`, `covenant check` names each contract of its folder that no pattern takes in.
- **A rule another tool runs** (`type: custom`, `engine: dbt` or `pytest`): `covenant check` fails if what its `implementation`
  names is not there. That is a file, pytest's `file::test` or `file::Class::test`, or a dbt test in a YAML file as
  `{file, model, columns, test}`, of which `columns` and `test` may be left out.

How much of a served table a new build may lose or restate (`mayLose`, `mayChange`), which rows went because whoever they are of was to
be left out (`takenOut`), and that one is never copied to a dataset
(`keepNoCopy`), stands in its contract too, and so does that a table only reports and never holds a build back (`reportOnly`): see
[builds](builds.md).

A hand-written model may be Python. dbt enforces no contract on one, so the check `columns_and_types` compares it with its
contract instead. So it does for one that covenant writes around [a function of
yours](models.md#rows-that-a-function-of-yours-gives).

The top of [`contracts.py`](../src/covenant/contracts.py) lists every property in a line or two. One it does not know is refused, and so is a
limit of the standard that covenant would not check, such as a text's `format`. A limit is compared exactly, and is refused where that takes
more than the 38 digits that DuckDB's decimals have, by itself or beside its column ([#90](https://github.com/jtouley/covenant/issues/90)).
The same goes for the numbers of an `enum`, `validValues` and `missingValues`.
A number in a `DOUBLE` or inside a JSON is compared as a `DOUBLE`, which holds 15 digits. It has no `multipleOf`: that is asked of whole
types and decimals alone.

### What a promise means where it could mean two things

- **A key part** always has a value, also where the column isn't `required`, unless it says `keyMayBeEmpty`.
- **A foreign key** has the type of the column that it names. DuckDB would cast one of them, and find `2.4` on shelf 2.
- **What is no number** (`NaN`, as 0/0 gives) breaks a `minimum` as well as a `maximum`. It is a value for `required`. In a band it is no number.
- **A `pattern`** under `logicalTypeOptions` may be found anywhere in the text, as in JSON Schema: write `^` and `$` for all of it. The
  `pattern` of a rule on `invalidValues` has to match the whole text.
- **Inside a JSON** a value has the type that its `logicalType` says: `"5"` is no number, and `5` no text. `null` counts as no value. The
  JSON itself has to be the object or the array that the column says. It takes no `physicalType`, and says `logicalType` beside an `enum` or an
  option. `uniqueItems` is asked of texts alone, and the keys of a map are texts. A JSON is compared with nothing, so it is no key, neither its
  own nor another's, and has no `enum`. Of a name that an object has twice, DuckDB reads the first.
- **A moment** is written as `2026-01-31T10:00:00Z`. One with another zone is refused where its type has none, and so is one that is finer
  than its type. A zone is `Z`, an offset or a place such as `Europe/Paris`, and no abbreviation: there is more than one `BST`.
  A day as a bound goes with a `DATE`: for a `TIMESTAMP` it would be the midnight, so give the time.
- **Numbers in YAML** are counted by ten. `010`, `0x1F` and `1:30` are refused, as YAML makes 8, 31 and 90 of them. A code that is no plain whole number
  stands in quotes, since of `1.10` YAML keeps `1.1`.
- **A table named in a rule** is found after `from` and `join`. Inside quotes and comments it stays text, and `{object}` there is refused.

All of it is worked out in UTC. So is what dbt builds: `covenant generate` refuses a DuckDB profile without `settings: {TimeZone: UTC}`,
where a time without a zone would be another moment on another machine.

## 3. A product

Every table of the last layer is the output of exactly one product, whose inputs are the tables it is built from
(`products/sales.odps.yaml`):

```yaml
inputPorts:
- {name: orders, version: 1.0.0, contractId: orders}
outputPorts:
- {name: daily-sales, version: 1.0.0, contractId: fct_daily_sales}
```

Its `apiVersion` is ODPS v1.0.0 or v1.1.0. In v1.1.0 an input may name no contract, such as a publisher's site; it is left out of
the lineage.

## 4. `covenant.yaml`

It says how the tables are layered, once:

```yaml
raw: {dir: staging, schema: staging, prefix: stg_, materialized: table}
layers:
  intermediate: {dir: intermediate, schema: intermediate, prefix: int_, materialized: view}
  marts: {dir: marts, schema: marts, materialized: table}
```

| Layer | Holds | Written by |
| --- | --- | --- |
| the lake (bronze) | the publishers' files, byte for byte, named by their hash | `covenant ingest` |
| staging (`raw:` above) | those files typed as the contract says; all rows, or the latest per key if the contract asks | generated |
| intermediate (silver) | one row per thing: latest, joined, derived | generated, or your SQL |
| marts (gold) | what people read, at a declared grain | generated, or your SQL |

The names, order and number of layers are yours. `covenant check` holds every model to them, hand-written SQL included:
no model reads a later layer, only the first reads the lake (`reads_lake: true` allows another), and each sits in its
layer's folder. SQL reads another table with `ref()`, never by its schema. An exception goes under `layer_exceptions:` with its
reason, and is refused once it excuses nothing.

A `schema` that a layer or the seeds name is the schema in the warehouse with the macro that `covenant init` writes,
`macros/generate_schema_name.sql`; without it dbt builds `main_<schema>`, also for the `seeds` that you never named.
covenant asks its rules of each table where dbt's record says that it built it. A build is refused where it can't: dbt names
no relation for the table, it isn't there after the build, or it can't be read, as in another database. Of a report-only
table that is a warning. A served table has to be where `covenant.yaml` says.

`materialized` is `table`, `view`, or `ephemeral` for a layer of [models that are never stored](builds.md#models-that-are-never-stored).

Settings that are off until you name them:

```yaml
layers:
  marts: {dir: marts, schema: marts, materialized: table, constraints: true}  # `raw:` takes it too
arrow: {schemas: "shop.lake:SCHEMAS", nullable: compare}   # or ignore
facts: web/contracts.json
required: {contract: [description.usage], table: [dataGranularityDescription]}
metadata_properties: [askedBy]                             # some of custom_properties
```

- `constraints` makes each required column a `not_null` constraint, so DuckDB stops the model that would break it.
- `arrow` names your code's mapping of table name to `pyarrow.Schema`. `covenant check` names each column, type, at any depth, and
  empty value it allows that the contract does not, and the reverse. `VARCHAR[]` does not say whether an item may be empty, so that
  is compared only if the contract's `items` gives `required`.
- `facts` is a JSON file of every contract's id, version, name, description and tags, and its tables' columns (each in full), keys, references and own properties, for code that runs without covenant.
  `only_warns` lists the promises of a table or a column that a served build may break: `required` there means empty values can come.
  `covenant generate` writes it, and `--check` compares it.
- `required` names what each `contract`, `table`, `rule` or `raw_column` has to fill in beyond the standard, so no repository needs a script or
  hook of its own for that.
- A change to one of the `metadata_properties` needs a patch version only. They are your own words, so covenant's are refused, and so is `*`.

The rest, each with what it is when you don't name it:

| Setting | For |
| --- | --- |
| `lake: lake`, `lake_env:` | the folder of the lake, and an environment variable of your own that holds the full path of another. `COVENANT_LAKE` does so in every project, and wins |
| `handwritten: refuse` | where a model by hand may stand; `allow`: in a layer's folder too. Neither lets code pass [unapproved](#code-written-by-hand) |
| `answering: []` | your packages that answer readers, where SQL text counts as [code by hand](#code-written-by-hand) |
| `one_table_per_contract: false` | with `true`, a contract holds one table, and the file, the contract and the table share a name |
| `layering: enforce` | `off` for a project on its way in: no model is held to the layers |
| `uncontracted_sources: {}` | a catalog entry that no contract reads yet, with the reason. Refused once one does |
| `tests_per: rule` | `table` runs all rules of a table as one dbt test, for a build that somebody waits for |

## What is checked without a rule of yours

| The contract says | Every build checks |
| --- | --- |
| nothing; the table reads files | `has_rows`, `rows_raw_to_staging`, `columns_have_values`, and `values_are_read`: no value was lost on the way in |
| `primaryKey`, `unique`, `required` | one row per key, no repeats, no gaps |
| `grain` | `one_row` for `grain: []`, or none where `keep` may take it out, and `one_row_per_grain` where the key is not of the grain |
| a `latency` under `slaProperties` | the newest value of a column is [no older](#how-fresh-a-table-has-to-be) than it says |
| `relationships`, on a column or on the table | each row's parent is there |
| `logicalTypeOptions` | lengths, bounds, patterns, sizes, `multipleOf`, `uniqueItems` |
| the same, or an `enum`, on a field inside a list or an object | each of its values, at any depth |
| `latestBy` | no two rows are equally late and differ |
| `latest` | the same, by the primary key, where the source has no key. Where it has one, an order that can tie is refused |
| `history` | no load ends more of the rows held than `mayEnd` allows, and over files, `loads_are_read`: each value of the older ones was read, and the rules of the source's contract hold of each one |

Each of these holds the build. A value outside a column's `enum` only warns, because publishers add codes; `enum_severity: error`
makes it hold too. A view doesn't ask again what a table below it asks, as that would work the view out once more. That is a view
that `covenant.yaml` makes one (`materialized: view` on its layer), which holds each row of that table once and takes the column
as it is, with the same list. Its line in `quality.json` is then how the check ended there, and its `condition` names that table.
A view that may leave a row out or give one twice (`filter`, `latest`, `matching`, `keep`, `grain` and the like) asks for itself,
as does one whose test `servable_if` or `may_skip` names.
Rules of your own go under `quality:`. Those of type `text` and `custom` are counted by `covenant generate` and never run. A
rule that measures nothing (no row, NULL or NaN) was [not evaluated](builds.md#a-test-that-passed-without-looking), which is
never a pass.

### A table without a key

`covenant check` refuses a table that says neither a `primaryKey`, a `grain` nor a column that is `unique` and `required`: a row that
came twice would be in every total, and no check would see it. A rule of the table on `duplicateValues` stands in for them if it says
`mustBe: 0` and is an error, since any other lets such a row through. Give the key, or say why there is none:

```yaml
customProperties:
- {property: noKey, value: "the till sends a sale again after a timeout"}
```

Until a day, this can be a warning, in `covenant.yaml`: `sql: {levels: {untested: {warn_until: <date>}}}`.

### Names that people use

For a contract of ODCS v3.2.0 or newer, `covenant check` asks three things of its `synonyms`:

- a table in a served layer or with a `context`, its own or its contract's, and a column with `semanticType: measure` or
  `dimension` have the field. `synonyms: []` says that someone asked and there are none;
- one name is not given to two tables, or to two columns of one table, whether it is their own `name` or a synonym;
- a synonym is not the thing's own name, nor listed twice for one `locale`.

Names are compared without case, `_`, spaces and hyphens, so `Net Sales` is `net_sales`. A finding is an error in a contract that
is new or says something else than where the branch started, and a warning in the rest, so what is missing can only shrink. The
branch is the one that the gates compare with; `COVENANT_BASE` names another. Where it can't be read, as in a checkout one commit
deep, the check fails and says so. For one level everywhere, in `covenant.yaml`: `sql: {levels: {synonyms: error}}`, or `warn`,
or `{warn_until: <date>}`.

A column without `semanticType` is not asked, and `covenant check` says how many served columns have none. A change of synonyms
alone is `metadata`: a patch version, and nothing to build again.

It does not judge whether a synonym is a good one, and does not look at `businessName`, `physicalName`, export contracts or the
tables of `exclude_tables`.

### Code written by hand

Tables come from contracts, and covenant writes their code. `covenant check` refuses what a person wrote unless `by-hand.yaml`,
beside covenant.yaml, names it as it now is. It counts, by kind:

| Kind | What |
| --- | --- |
| `model`, `seed`, `snapshot`, `macro`, `test`, `analysis`, `function` | each file in every folder that `dbt_project.yml` names for the kind, or in dbt's usual one, and in local dbt packages too. Not what covenant generated, a seed that a contract declares, or the files of `covenant init`. Endings count in any case |
| `hook` | `on-run-start`, `on-run-end`, `pre-hook`, `post-hook` and `sql_header` |
| `package` | each dbt package that is not a folder of the project |
| `rule`, `function` | each macro under `rules:` and function under `transforms:` |
| `query` | each Python file of a package under `answering:` with a text that DuckDB reads as a query |

```yaml
approved:
- kind: macro
  name: transform/macros/tidy.sql
  fingerprint: sha256:...        # covenant check prints it
  reason: The publisher pads its codes, and no contract word trims them.
  approved_by: the owner's name
  on: 2030-01-01
older: []                        # what was there when the repository took this up
```

- **The fingerprint** is of the code and of the macros and Python files of the repository that it calls, so a change to any of
  them ends the approval.
- **`older:`** is written once, by `covenant check --accept-new`, and only shrinks: an entry that the base branch lacks is refused,
  as is one whose code is gone or changed. Where the base can't be read, the check fails and says so.
- **Who approves:** `CODEOWNERS` has to name an owner for `by-hand.yaml`. Turn on "require review from code owners" for the main
  branch, and let agents push as an account that is no owner: covenant reads files and Git, and can't tell who wrote a line.
- **Refused outright:** a folder that is worked out, outside the project, a link, or spelled in another case on disk, a dbt
  package without one exact version or commit, installed packages kept in Git, and a function that is no module of the repository.

**Not covered:** what an installed dbt package holds (its version is what is approved); Python outside `transforms:` and
`answering:`; in those, SQL put together from parts, and files read or written without SQL; SQL in `vars`, and a
`profiles.yml`; anything that runs outside this repository.

### How fresh a table has to be

The standard has a place for it, at the top of the contract:

```yaml
slaProperties:
- property: latency
  element: orders.ordered_on    # a date or a time of a table in this contract
  value: 3
  unit: d                       # or h
```

A build warns where the newest value is older, by the clock in UTC. A value still to come counts for nothing, so it warns too where
no row has one up to now. A table without a row says nothing: a new source may have no file yet. To hold the build, add `customProperties: [{property: severity, value: error}]` to the entry.

A source that stopped sends no file, and covenant makes no second build of the same files, so a rule of your own with
`current_date` is not asked when it matters. `covenant build` and `covenant status` therefore ask a latency of the build in use
too, and `covenant build` ends with an error where one of severity `error` is over. A model that is
[never stored](builds.md#models-that-are-never-stored) is not in that build, so there it is refused: say it of a table made from it.

An `element` that is no `<table>.<column>` of the contract is refused. In a list, as in `orders.ordered_on, orders.sent_on`, each is
judged by itself. A latency without an `element` is a statement for people, so with a severity it is refused too. `covenant generate` names it, and the
other entries of `slaProperties`, which no check holds.

### A number held against its own past

Some numbers have no fixed limit: a week has about as many events as the weeks before it, a file about as many rows as the others.
Such a rule is of type `custom` with the engine `covenant`, the standard's place for what one tool runs. It stands on
the table, and names its column under `of`; on a column it is refused:

```yaml
quality:
- name: events_in_band
  description: A week has about as many events as the eight before it.
  type: custom
  engine: covenant
  implementation:
    band: {of: events, over: week, last: 8, atLeast: 4, times: 3}
  severity: warning
```

| Word | What it says |
| --- | --- |
| `of` | a numeric column, or `rows`; summed for each step |
| `over` | the steps: a column that orders them, such as a week or `_period`, or `builds` |
| `per` | the columns that name one series, each with a past of its own |
| `last`, `atLeast` | how many steps before it a number is held against, and how few are too few. Without `last`, all steps |
| `times` | up to so many times the median, and down to the median divided by it. Where the median is below 0 it goes by size: `times: 3` of -10 is from -30 to -3.3 |
| `mads`, `share`, `least` | or so many standard deviations, by the median deviation; so large a share of the median, as in `10%`; so large an amount. The widest counts. `share: 0%` alone asks for the median itself |
| `side`, `filter` | `below` or `above` for one side only; which rows count, as SQL |
| `asOf` | with `builds`: a column whose newest value says which run a build is of. Of several builds of one run the last counts, and a build is not held against the others of its own run |

`over: builds` holds the numbers of a build against those of the builds that were in use before it, which stand in `builds/runs.jsonl`. No
rule in SQL can ask that. With severity `error` such a build is not served until somebody accepts it, as after
[lost rows](builds.md#what-covenant-build-promises), and the past of that band begins anew with it, also where `covenant rollback` serves the held build. Every other band keeps its own,
also where a build was accepted for lost rows alone. After a rollback a band has the past back that the build in use had, without the
builds that were left. Too few builds before it, and a number that is no longer
there, are told. Of a table whose values are
not shown ([what a private source hides](builds.md#what-a-private-source-hides)) only `rows` can be counted so.

A value on the edge of its band is in it. Whole numbers and decimals are compared exactly, also over builds. Where a number is too long for a
`DECIMAL(38)` once it is multiplied by the factor, the check fails and says so. A `DOUBLE` can't hold 0.3, so where one is among the numbers
compared, a value counts as on the edge up to one part in a million million past it. Give an amount of money a `DECIMAL`.
The factors are exact too. One with a point and more than about 15 digits goes in quotes: `least: "9007199254740993.25"`.

The newest step of a series has to have a number. Where rows are there and `of` is empty in all of them, it is off, with `side` too.

A band over a column in which no step has enough steps before it is `no_data` in `quality.json`, not `pass`.

### How full a column has to be

A column of the key or with `required` has a value in every row, or the build fails. Where some may be missing, say how many, with
the standard's own rule on that column:

```yaml
quality:
- name: note_is_mostly_there
  description: Four of five orders come with a note.
  metric: nullValues
  unit: percent
  mustBeLessOrEqualTo: 20
  dimension: completeness
  severity: error
```

More than 20% without a value fails the build. `missingValues` does the same with codes that count as missing beside NULL:
`arguments: {missingValues: [null, '', n/a]}`. Of a text column, put a number in quotes, as `'0'`. With `unit: rows` the limit is a number of rows. A column whose contract says nothing is
[compared with the build in use](builds.md#a-column-that-empties): a quarter gone warns, and all of it gone holds the build.

### Which rows broke a rule

The checks above on keys, `required`, missing and allowed values, limits and relationships name the first 20 rows
that break them, by their keys. A rule of yours does so if its query selects the whole primary key of each such row and says so:

```yaml
quality:
- name: price_above_zero
  type: sql
  description: Every coffee that is for sale has a price above zero.
  dimension: accuracy
  query: select coffee_id from {object} where price_per_100g <= 0
  mustBe: 0
  customProperties:
  - {property: listsBroken, value: true}
```

`covenant check` runs the query on empty tables, and refuses it if a row comes back, as from a `count(*)`. The keys are only in
`broken_rows.json`, in the folder of the build on the machine that built it: never in a log or the manifest, and never pushed. A project
that is private or has a table with `keepNoCopy` lists none. Neither does a table with `derivedOutput`, nor one that a
[private source reaches](builds.md#what-a-private-source-hides), nor a rule that reads such a table.

Two gaps. With `read: typed` the files carry their types, so ties in `latestBy` are decided alike in every build but not
reported. And `unique`, a foreign key or a rule on a field inside an object is refused, since nothing would check it.

Each rule is a dbt test of its own. dbt is slow to start one, so `tests_per: table` runs a table's rules in one query and
still names each that breaks: a project with 361 rules went from 12 to 3 seconds in dbt.

A macro of yours that has the name of one dbt runs tests with holds the build, since the rules would judge what it says. Beside
the test macros themselves these are dbt's helpers, such as `cast` and `create_table_as`, also with `duckdb__` or `default__`
before the name. The message names the file.

## A table that may leave the lake because it pools rows

`derivedOutput`, with a reason, a review date and `minimumRows`, says that a mart is meant to show no single source row. Smaller
groups are left out, and a figure is empty where too few rows have a value. A figure is a count, a sum, a mean or a sum of squares
of one column. It is refused if a generated model above worked that column out by comparing a key with a few fixed values, as in
`CASE WHEN order_id = 'A1' THEN amount ELSE 0 END`.

The rest is for the person who reviews it: one row far larger than the rest, two tables that differ by a row, a range or a
pattern so narrow that it fits one key, a column joined from another table, and any model whose SQL you wrote yourself.

## SQL in a contract

It is parsed before it runs. An expression or a filter reads only declared columns, and calls only functions on a
[list](../src/covenant/guard.py) of those that compute and nothing more: no files, no settings, neither the clock nor
`random()`. Add one that is missing under `sql_functions:`, and a macro of your own under [`rules:`](models.md#rules). A quality rule may also read the project's other tables and
today's date.

It gives one answer, however the rows lie. An expression that takes a row by its place, such as `lag(status) over (order by day)` or
`string_agg(name, ', ')`, is refused unless its order, together with what it is partitioned or grouped by, holds the key that the
contract of the source gives. The message names the columns to add. The text of a rule that it calls is judged there with it, and so
is an expression in a part of a `source` of several, by the key of that part's model. With `elements` the key is the source's and
the `position`. A list needs an order too, and nothing is believed where the
source promises no key. A quality rule is refused where it is known that [its order leaves ties](sql.md#an-order-that-leaves-ties).

## Rounding

A `DOUBLE` can't hold most half cents: 6.795 is stored as 6.79499999… DuckDB 2.0.0 rounded it to 6.80 and 2.0.1 to 6.79, so an
upgrade moved published prices by a cent. Rounded as a decimal it is 6.80 on both.

And DuckDB cuts off the median or the quantile of a `DECIMAL` column at that column's own decimals: the median of 6.79 and 6.80 is 6.79, and
no rounding after it can bring the half cent back.

- **In a contract**, say the figure as a `measure`. In a `DECIMAL` column `average`, `median` and `quantile` are rounded half away from zero from
  the exact figure. An `average` is right for every value. So is a `median` while the two values it lies between are less than 10^15
  of the source's last digits apart, and a `quantile` while that distance, times the rows of the group, times ten for each decimal
  of `at`, stays below 10^15. DuckDB works out what lies between two values in a `DOUBLE`, which has no more. A `DECIMAL(9,2)` never comes
  near that.
- A median takes one decimal more than its source while it is worked out, and a quantile one more for each decimal of `at` too. A `DECIMAL` has 38
  digits. The contract is refused where the decimals alone are more, and the build stops at a value whose digits before the
  point no longer fit. Give the source fewer decimals then.
- **`rounded: 2` beside the word** that works a `DOUBLE` out gives it two decimals: `{property: measure, value: {median: price}}` and
  `{property: rounded, value: 2}`. The number is written out first, as `{{ covenant_round(...) }}` does, so it is right up to 15 digits. It keeps
  six decimals more until then, so 0.00499999996 to two decimals is 0.01. A value that is not finite, or that has over 26 digits before
  the point with six decimals, stops the build. `covenant lint --fix contracts` writes it for that same SQL by hand in a `DOUBLE` column.
- **In an `expression`**, a `DOUBLE` that is rounded is refused, and so is a value whose type can't be told. Say `rounded` beside it, or
  inside a longer one write `round(cast(cast(x as varchar) as decimal(38, 8)), 2)`, with the cast to text: straight from the `DOUBLE`, amounts of millions miss some half
  cents. For the median of a `DECIMAL(9,2)` write `round(median(cast(price as decimal(38, 3))), 2)`, with a decimal more than the
  column has. `round(median(price), 2)` is let through, and gives the median that was cut off.
- **In SQL you write yourself**, `{{ covenant_round('avg(price)', 2) }}` rounds a `DOUBLE` as the number it is written as, which is right up
  to 15 digits. The result is a `DOUBLE` again, so the column keeps its type. It can't mend a median of a `DECIMAL` column: write the
  line above. `covenant check` names each line that calls `round(value, places)` without a decimal in it.

Rounding to a whole number is left alone, since a `DOUBLE` holds every half that matters there.
