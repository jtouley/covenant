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
reason, a value that can't be read, or a part of it that breaks its promise, only warns. A year of `%Y` has four digits:
`26` can't be read, and `0024`, a slip of whoever wrote it, is the year 24, for a rule to judge. A `sourceField` may
also be a fact about the file: `file:last_modified` or `file:retrieved_at`. A number with more decimals than its column
has is rounded to them, so give a `DECIMAL` as many as you need.

A contract for a later table names its `layer` and the `source` it is built from, and says what a row is and what each column
holds in the words below. From those covenant writes the dbt model, its enforced types, its tests and its documentation. Leave
out `source` and you write the SQL yourself, with the contract still enforced on it.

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

### The words of a model

A table is config when you can say what it is without saying how to work it out: what one row is, which tables it comes from and
by which keys, which rows stay, which one wins, and for each column whether it is taken, renamed, defaulted, mapped, counted
or summed. SQL is for an algorithm.

```yaml
customProperties:                                  # one row per shop, of the cups that count
- {property: layer, value: intermediate}
- {property: source, value: int_cups}
- {property: matching, value: [{model: int_recalls, on: {batch: batch}, rows: drop}]}
- {property: grain, value: [shop]}
schema:
- name: int_shops
  properties:
  - {name: shop, physicalType: VARCHAR, logicalType: string, required: true, description: ...}
  - name: paid
    physicalType: DECIMAL(18, 2)
    customProperties:
    - {property: measure, value: {sum: price, where: [is_sold, not is_returned]}}
    - {property: default, value: 0}
```

Each word is the only way to say its thing. **What a row is**, on the table:

| Word | Use it when |
| --- | --- |
| `source: <model>` | the table is made from the rows of one model |
| `source: [{model, columns: {<own>: <its column>}, values: {<own>: <value>}}, ...]` | it holds the rows of several models, one below the other. `columns` names what is called otherwise there. `values` gives what the model does not hold: a fixed value, `null` or `{expression: <SQL over its columns>}`; without it a missing column is refused. A part may have a `filter` and a `matching` of its own, and one model may stand in several |
| `source: {served: <table>}` | it holds the rows of a served table [as people read it now](#a-table-as-people-read-it-now), to compare this build with |
| `filter: <SQL>` | rows stay by what they hold themselves, or by a column of a [join](#a-join-by-a-key-that-no-contract-declares), before they are grouped |
| `matching: [{model, on: {<its column>: <own>}, rows: keep}]` | rows stay because another model has a row with the same values, or with `rows: drop` because it has none. With `where: [is_coffee, not is_old]`, only its rows for which those true or false columns hold count, or don't |
| `keep: [is_sound, not is_partial]` | rows stay by true or false columns that this table works out. Each has to hold, and an empty one holds for neither. The rows are worked out first, so one that goes still counts in a `measure` and as a neighbour; with `latest`, only those that stay compete. The first row of each key is `latest` itself, and a lone `row_number() = 1` here is refused |
| `elements: {of, element, position}` | each element of the list `of` is a row. `element` and `position` (from 1) name the columns that hold it, both or one of them: `position` alone is enough to read `variants[place].price`. An empty list gives none |
| `pairs: {<name>: {model, on: {<its column>: <own>}}}` | each [match with another model](#every-match-of-two-models) is a row |
| `grain: [columns]` | several rows are rolled up to one. The columns are the source's own, taken whole. `grain: []` rolls up all of them, and is one row when there is none, so each other column is a figure over all rows or a fixed value |
| `latest: {key, order}` | one row of each key wins, whole. A part of `order` is `<column> desc`, or `{column, ranking: [approved, draft]}`: the values from best to worst, any other last. [Rows that tie](#rows-that-tie-for-the-latest) are never settled for you |
| `asofJoin: {model, equal: [columns], before: <own date>, key: <its date>}` | each row takes the nearest row of another model: the first `after` a date or `on_or_after` it, or the last `before` it or `on_or_before` it. A row that finds none stays, and `unmatched: drop` leaves it out. `on_or_after` has to say `unmatched: keep` or `drop`. With `equal: []` the other model has one row for each date |
| `leavesOut: [columns]` | each column of the source is one that a column here is made from, or one of these. A column that comes to the source later is then refused until somebody takes it or lists it. Without the word nobody asks |
| `history` | [each version of a row](#what-changed-from-one-load-to-the-next) is a row |

**What a column holds**, if not the source's column of its name. One that is taken as it is, by its name, `sourceField` or a plain
`from`, needs [only its name](#a-column-that-is-handed-on):

| Word | Use it when |
| --- | --- |
| `sourceField` | it has another name in the source |
| `from: <model.column>`, with `via` | a foreign key that the source declares, or this table for a column it takes from there, or the `asofJoin`, reaches the row that has it. `via` says which of several, or the element whose key it is |
| `from: <join.column>`, with `joins` on the table | [a join that the table names](#a-join-by-a-key-that-no-contract-declares) reaches it |
| `default` | something stands where there is no value: a fixed value, `{column: <the source's>}`, `{from: <model.column>}`, or a list of these, of which the first that is there counts. A fixed one stands last |
| `mapped: {map: {<value>: <value or null>}, otherwise}` | each value becomes another, or `null` where it says nothing here. A value that is not listed stops the build, unless `otherwise` says what it becomes, `null` too. An empty one stays empty |
| `matching: {model, on}`, with `where` | it says, true or false, whether another model has a row with the same values, of all or of those that `where` names |
| `measure` | it is one figure of a group, in a table with a `grain` |
| `previous`, `next`: `{column, per, by, steps}` | it is that column of the row before or after, among the rows with the same `per`, in the order of `by`. Rows that `filter` or `matching` leaves out are no neighbours |
| `expression: <SQL>` | none of these says it |

**A column may be read below**, by an `expression` or by `keep`, whichever word says what it holds, and is worked out once. A
figure of a figure, or of a row before or after, is refused with the column to read in a model after.

`mapped` reads one in the same way: `sourceField` names the source's column, or else one that stands above it in this table.

**A name is one thing.** In an `expression` it is the source's column, or this table's where the source has none of that name. Where
both have it and this table holds another value under it, write `src.price` for the source's; to read this table's, give it a name of
its own. `price` alone is refused, except inside an aggregate, where only the source's can stand. `keep` and `grain` name columns of
this table, and every other word names those of the source.

**Where a value stands**, in `default`, `mapped`, `ranking`, `at` or the `values` of a source, and in the SQL of an `expression` or a `filter`:

| Word | Use it when |
| --- | --- |
| `rule(column)` | in SQL only: the project names that [rule](#rules) once, for whoever needs it |
| `$name` | the value is a [setting](#settings) of the project: a tolerance, a threshold, the day of the build |

The figures of a `measure` are `{count: rows}`; `count`, `count_distinct`, `sum`, `min`, `max`, `average` and `median` of a column, as
in `{sum: price}`; `any` and `every` of a true or false one; `{quantile: price, at: 0.9}`; and `{last: status, by: [day]}` or `first`,
whose `by` is never empty. `where` lists true or false columns of the source, or of a [join](#a-join-by-a-key-that-no-contract-declares) as
`of_rule.is_coffee`, that all have to hold, or not, as `not is_returned` says. `has price` in it takes the rows where `price` is not
empty, of any type. It takes no SQL, so a rule is worked out once, in a column with a name.

- **`last` gives what the last row holds**, empty or not, and `first` that of the first. For the newest value that is there, write
  `{last: price, by: [day], where: [has price]}`. Where two rows tie in `by`, `last` takes the greatest of their values and `first`
  the smallest, and an empty one counts as greater than any.

- **One model does one step.** Two that both decide the rows, such as `elements` and `grain`, are two models, and so is a value
  that is worked out before rows are grouped by it.
- **What could give two answers is refused.** The order of `latest`, `previous` and `next` has to hold the source's whole primary
  key, and the message names the column to add. So is a `map` that leaves out a value of the enum, or lists one it lacks.
- **What a column takes over keeps its kind.** By `sourceField`, `from`, `default`, `previous`, `next`, or as the `last`, `first`, `min`
  or `max` of a `measure`, a number that becomes a text (where 10 stands before 2), a time that becomes a date, a `DOUBLE` that becomes a
  whole number or fewer decimals are refused. Declare the type it has, or say the change: `{property: expression, value: cast(n as
  varchar)}`. A wider number is fine, and in a narrower one a value that doesn't fit stops the build.
- **An average, a median or a quantile in a `DECIMAL` column** is made a decimal first and then rounded, so no half cent goes
  [the wrong way](#rounding).

A new word is added only when a real model needs it and no word here says it.

#### Settings

A value that the project keeps is named in a contract and never copied there. `covenant.yaml` declares its type, and the dbt variable
that holds it if that has another name; the value stays in `vars:` of `dbt_project.yml`, or in what `Staged(vars=...)` gives a build:

```yaml
settings:
  as_of: {type: DATE}
  may_differ: {type: DOUBLE, var: pages.may_differ}   # `may_differ` inside the variable `pages`
  too_common: {type: "VARCHAR[]"}                     # a list of values
```

```yaml
- {property: expression, value: abs(said - measured) > $may_differ}
```

- **Only a whole `$name` is one.** `'$5 off'` and a pattern such as `'foo$'` stay as they are.
- **A name that is not declared is refused**, and so is one whose type does not fit the column. A build stops where the setting
  has no value, or one that its type would round.
- **Another value is a change of the tables that name it.** An [`incremental`](#rows-that-stay-while-their-input-does) one is worked out
  again, and one that does not name it keeps its rows.
- **It is one value, or a list of some**, as in `not list_contains($too_common, word)`. A list whose values have more to them than
  themselves is a table of its own, which a contract joins or matches.
- **What only some builds are given**, such as the day of a weekly run, says `may_be_empty: true`. Where `vars:` has it as null or
  `""`, it is a null; else a build stops there.
- **`$build_id` is the build's own**, and needs no declaring: a `VARCHAR` column with `{property: expression, value: $build_id}` says
  which build made its row, and so does `values: {made_by: {expression: $build_id}}` in a part of a `source` of several. It is empty where dbt runs for no build. It is another one each time, so
  [no comparison of two builds](builds.md) counts the column, no table that keeps its rows may hold it, and nothing is worked
  out of it. A table that reads this one says it too.
- **A quality rule names none, and neither does the `filter` of a `history`.** Both are refused. For a rule, compare with the setting
  in the `expression` of a true or false column, and have the rule judge that column. For a history, put the condition in the
  `filter` of a model that reads it.

#### Rules

What a project works out in more than one table, such as the form in which names are compared, is a macro of its dbt project.
`covenant.yaml` names it, and contracts call it like a function: in an `expression`, in a `filter`, in the `values` of a source,
and inside other functions.

```yaml
rules:
  normalise:
    arguments: [VARCHAR]
    returns: VARCHAR
    macro: normalise
    variables: [name_steps]        # the dbt variables that the macro asks for, if it does
    description: A name in the form names are matched in
```

```yaml
- {property: expression, value: normalise(producer)}
```

The generated model holds `{{ normalise("producer") }}`, so the text stays in the macro and nothing else has to be built first.

- **A rule only computes from its arguments.** Its text is judged like an `expression`: no table, query, window, clock, file or
  environment variable, and no name that is not an argument. More functions go under `sql_functions:`.
- **A variable is a text.** One that the macro asks for is listed under `variables`, and stands in the SQL in quotes, with each
  quote in it doubled. A number, a date or a list that stands bare in the SQL is an argument, which a contract gives as a
  `$setting`: `suspect(rows, $fewest_rows)` or `own_words(words, $too_common)`.
- **A rule rounds with `covenant_round`**, `{{ covenant_round(price ~ ' / ' ~ grams, 2) }}`, or rounds a decimal. `round` of a
  `DOUBLE` is [refused](#rounding).
- **Types are checked**: what a contract gives it, and what it `returns`. Where the type can't be told, as in a `lambda`, write
  `normalise(cast(x as varchar))`.
- **Another text is a change of the tables that call it.** An [`incremental`](#rows-that-stay-while-their-input-does) one is worked out
  again, also when a variable or a macro that the rule uses changes. The others keep their rows.
- **The same text by hand is refused**: by `covenant check` as the `expression` of a column, which `covenant lint --fix contracts`
  replaces, and by `covenant lint sql` anywhere else, as a [repeated rule](sql.md).
- A rule that no contract calls is refused, and so is one with the name of a DuckDB function. A quality rule calls none, and neither
  does the `filter` of a `history`.

#### A column that is handed on

A column that a table takes from the one below, by its name, `sourceField` or a plain `from`, says only what is its own here:

```yaml
properties:
- {name: order_id, primaryKey: true, primaryKeyPosition: 1, required: true}
- {name: status}
```

| Taken from the column below | Always written here |
| --- | --- |
| the type, with its scale and inner fields | the key, `unique` and `required` |
| `description`, `enum`, `classification` | relationships, quality rules, and limits such as a minimum |

- **What the column says itself stands.** If that is word for word what it would take over, `covenant check` refuses it, and
  `covenant lint --fix contracts` takes it out. `sql: {levels: {expression: warn}}` makes that a warning.
- **A column that is worked out, mapped or given a `default`** says its own type and description. Of a `source` of several models
  all parts have to agree, or the column says it here.
- **A column with a limit says its type too**, since ODCS reads `logicalTypeOptions` by the type beside them.
- **`required` is not taken over**, since a join can leave a column empty.
- **`covenant versions` compares the full contracts.** A type or a value of an `enum` that changes below needs a new version of
  each table that hands it on. A description that is corrected there doesn't, and neither does a contract that says the same in fewer words.
- **The full contracts stand in the file that [`facts:`](#4-covenantyaml) names**, for code that reads them without covenant.

#### Rows that tie for the latest

`latest` over a source with a primary key has an order that completes the key, so nothing can tie. A source without one, such as a
record of decisions, may hold two rows that are equally late:

- Two that hold the same in this table are one.
- Two that differ stop the build, with their number. Add a column to `order` that decides. covenant doesn't pick one.
- The primary key of the table is the `key` of `latest`, since that check is what finds them. A part of it that may be empty says
  [`keyMayBeEmpty`](#what-a-contract-says-with-a-reason), and all rows without it are one group. A `filter` with `<column> is not null` leaves
  them out instead.

`order` may name a column that this table joins or works out, though not by a window. Such a table can't be `incremental`. A `filter`
acts before the choice: to drop what was deleted last, choose first and filter in a model after.

#### A join by a key that no contract declares

A foreign key says once, in the contract that holds it, which row a value stands for. Where none does, as the key is known only
together with a fixed part, the table names the join:

```yaml
- property: joins
  value:
    of_bean: {model: int_styles, on: {scope: {value: bean}, scope_id: bean_id, roast: roast}}
```

```yaml
- {property: from, value: of_bean.body}
```

- **`on: {}` reaches the one row** of a model with `grain: []`, and is refused for any other.
- **`on` gives the whole primary key of that model**, each part as a column of the source or as `{value: <fixed value or $setting>}`,
  so a row finds one row or none. A part that is missing is refused, with its name.
- **A key that only warns** is refused, since a row could find two, unless the `grain` or the `latest` of that model gives one row
  for each key, or for each value of a part of it.
- **An empty value finds nothing**, unless that part of the key [may be empty](#what-a-contract-says-with-a-reason); then empty finds empty.
- **One model may be joined twice**, by two keys under two names, and a source may be joined to itself by a column that holds the other row's key. By its own key each row would find itself, which
  is refused. A key that a contract
  declares is refused here unless SQL reads the join, and so is a join that no column uses.
- **SQL reads it by its name**, and the table does not have to hold the column: `case of_decision.action when 'include' then true else
  is_coffee end` in an `expression`, or in what it gives a rule. A model's name is none in SQL, also where a foreign key is declared:
  name the join, and then use that name in `from` too. A column as it stands is `from`. A `filter` may read it as well:
  `first_seen > of_release.run_date`. A row that finds none has nothing there, so such a condition leaves it out.
- **In a table with a `grain`** a row is joined before rows are grouped. An `expression` reads the join inside its aggregates, and a
  `measure` by its `where`: `{count: rows, where: [of_rule.is_coffee]}`. A column by `from` belongs in a model before, or after.
- **An element is a key too.** `on` may name the column that `elements` fills with an element or its place, and so may the `on` of
  a `matching`. Where that column declares a foreign key, `via` names it: `{property: via, value: note}`. If the source has a column
  of that name as well, it is refused.

#### SQL that a word says

`covenant check` reads each `expression`, and refuses one that is only what a word says: `sum(price)`, `coalesce(x, 0)`, or another
column's name. It also refuses a column of a `grain` that is worked out on the way. The message has the lines to put, and
`covenant lint --fix contracts` puts them, all but those that need a model of their own. The contracts it changes need a new
version. A figure with `filter (where x is not null)` may stay as it is.

It never changes a figure. Where a word may give another one, the message says so and leaves the line to you: `avg(price)` in a
`DECIMAL` column rounds the nearest `DOUBLE`, and `average` [the exact mean](#rounding), so the last digit can differ. Put it by hand,
build, and look at what `covenant diff` says moved.

For warnings first, write down until when:

```yaml
sql: {levels: {expression: {warn_until: 2027-03-31}}}
```

### Every match of two models

`joins` finds one row or none. `pairs` makes a row for each match, such as each review that is of one of the wines of its maker:

```yaml
customProperties:
- {property: layer, value: intermediate}
- {property: source, value: int_wines}
- {property: pairs, value: {review: {model: int_reviews, on: {maker_key: maker_key}}}}
- {property: filter, value: "starts_with(place, review.place)"}
schema:
- name: int_wine_reviews
  properties:
  - {name: wine_id, required: true, primaryKey: true, primaryKeyPosition: 1}
  - {name: review_id, required: true, primaryKey: true, primaryKeyPosition: 2,
     customProperties: [{property: from, value: review.review_id}]}
```

- **A row without a match is left out**, and an empty value matches nothing. The name, here `review`, stands for the other model in a
  `from`, a `filter` and an `expression`, as a join's does. `joins` may stand beside it.
- **The key tells each pair.** Both models have a key, and this table's holds both, taken as they are. A column that `on` makes equal
  to one of the other side counts for both.
- **`on: {}` needs a `filter` that compares the two**, such as `first_seen <= run.day`. `is_active and run.is_active` compares
  nothing, and would pair every row with every row, so it is refused.
- **Where `on` holds the whole key of one side**, a row of the other finds one at most. That is what `joins` is for, so it is refused.
- **Do one step here.** A group, the latest row, a list's elements or a look along the rows is the model after.
- `manifest.json` of a build has, under `pairs`, the rows of the source, the pairs and the most that one row has.

### A table as people read it now

A model can compare this build with the one in use, such as a report of what is new since last week:

```yaml
- {property: layer, value: intermediate}
- {property: source, value: {served: mart_orders}}
```

Its rows are those of `mart_orders` in the build that was in use when this one began, with the columns the contract has today.
`mart_orders` stands in a served layer and has a key, and no `keepNoCopy`. It may be a later table than the one that reads it.

| Case | What happens |
| --- | --- |
| Nothing was ever served | no rows, and the state is `first build` |
| The served table is empty | no rows, and the state is `there` |
| That build lacks the table, or a column | what it lacks is empty, and its state is `missing`. Without a column of the key the build stops |
| The copy should be there and is not | the build stops. With `source: {served: mart_orders, mayBeGone: <why>}` it goes on without rows, and the state is `gone` |
| A value does not fit the type of today | the build stops |

- **The state is a table**, `covenant_served`, with a row for each table and column that is read. Name it as a `source`, or in SQL of your
  own as `ref('covenant_served')`. It also has the id of that build and when it was made.
- **The build id holds that build's id** and the digest of each table read. While nothing else changes, the build in use is kept, so a
  second run doesn't compare a build with itself.
- **`covenant build --rebuild`** reads the earlier build that the first one read. Where that one is gone, covenant says that the build
  can't be repeated.
- **What such a report holds changes with each build**, so a served one says so with [`mayChange`](builds.md), or the build is held.
- **Nothing made from it is `incremental`.** dbt run by itself, without `covenant build`, finds no rows.

### What changed from one load to the next

A publisher that sends its whole table each time does not say what it changed. A contract with `history` works that out, for a
table with one row for each version of a row:

```yaml
customProperties:
- {property: layer, value: intermediate}
- {property: source, value: stg_products}
- property: history
  value:
    from: snapshots
    seen: run_date                # the source's column that dates a load
    per: [shop_id]                # optional: the part of the key that says whose load it is
    tracks: [name, price]         # optional: what makes a new version, [] for nothing but coming and going
    mayEnd: {limit: 80%, reason: The shop clears its list each season.}   # optional
```

Its primary key is the key of a row and `valid_from`. covenant fills these columns, the first four of which it needs:

| Column | |
| --- | --- |
| `valid_from`, `valid_to` | the first load that had it so, and the first that did not. `valid_to` is empty while it holds |
| `change` | how it began: `first_load` (there from the start), `added`, `changed`, or `returned` after loads without it |
| `ending` | how it ended: `changed` or `removed` |
| `is_current` | true while it holds. These rows are the newest load |
| `changed_columns` | the names of those that differ from the version before |

- **What changed on a day** is `where valid_from = DAY or valid_to = DAY`; **what was known then** is `where valid_from <= DAY and
  (valid_to > DAY or valid_to is null)`.
- **It dates what was sent, not what happened.** A date of the publisher's own stays a column like any other.
- **Without `tracks`**, every column makes a new version but the key, the `seen` column and what is said of the file (`file:`), which
  differ in each load. Two loads are compared in this table's own types.
- **A row that a load lacks has ended.** With `per`, a shop that was not reached that day ends nothing. A load that ends more than
  half of the rows that the one before it held is taken for a partial one and holds the build: set it aside, or raise `mayEnd`.
  Each load is judged by itself, and so is each shop with `per`, and each period of the files covenant ingests.
- **A key twice in one load stops the build**, and so does a row without a key. The message names the table and the load.
- **A source that isn't files** has `seen` in its primary key, and no `latestBy`: it has to hold every load.
- **Files that covenant ingests need no `seen` or `per`.** Each accepted file of a period is a load of that period, dated by when it
  was fetched. The build then reads all of them, where staging reads the newest. One set aside leaves the history too.
- **An older file is read by today's contract.** A column that it lacks is empty there. A value that can't be read holds the
  build, as in the newest file, and the message names the load: set it aside, or give the contract the older form too.

It is worked out from the dated files in every build, so a rebuild loses nothing and gives the same rows. `covenant diff --rows`
is the other half: what differs between two builds, a change in your own SQL included.

### Rows that stay while their input does

`incremental` has a table keep the rows of the build in use whose input did not change ([what that
promises](builds.md#rows-that-are-not-worked-out-again)). For a model you write, first write one that holds everything a row is
made from, one row for each key, such as an order with the newest answer to it. Then name it:

```yaml
customProperties:
- {property: layer, value: intermediate}
- {property: incremental, value: {from: int_inputs, fingerprint: input_hash}}
```

`fingerprint` names a `VARCHAR`, `required` column of the table, which holds the hash of the input. `key` names the columns that
the two share, if that is not the table's primary key: one row of input may give several rows. covenant writes the model
`int_scored__pending`, the rows of `int_inputs` that have to be worked out, with that column added. Read it, and give the key and the
fingerprint back as they are:

```sql
select order_id, slow(answer) as score, input_hash
from {{ ref('int_scored__pending') }}
```

```python
def model(dbt, session):
    rows = dbt.ref("int_scored__pending").project("order_id, answer, input_hash").fetchall()
    made = [{"order_id": o, "score": slow(a), "input_hash": h} for o, a, h in rows]
    return pyarrow.Table.from_pylist(made, SCHEMA)  # there may be no row, so give the types
```

- **Write it as if it ran in full.** No `is_incremental()`, no filter, no `config(materialized=...)`: covenant does that part.
- **A row may depend on its own input row and nothing else.** Another relation, `this`, a clock, chance, the environment, a file or
  a network is refused, and so is a window, an aggregate or a `limit` over rows of several keys: only those to be worked out are
  there, so that belongs in the model before or after. With `latest` this goes for each `expression`, and for the text of a
  [rule](#rules) that it calls, whatever `sql_functions` lists. A module or a plugin of dbt-duckdb that no build hashes is refused too.
  Name your own under `build.packages`.
- **Three looks find it, and none finds all.** `covenant generate` reads the model, the macros it names and, of Python, the syntax
  tree of the model's own file. Once dbt has run, and before anything is served, the build reads dbt's record of the refs and the
  SQL that DuckDB was given, so whatever a macro does is seen there. Not seen is what stands elsewhere or is worked out: a clock or
  a file inside a function of your package or of a library, a `getattr` by a name, SQL that Python puts together, a sum that
  Python makes over several rows, and rows of one query joined with each other. `covenant build --rebuild` finds those, if
  what they read has changed by then.
- **Leave out what decides nothing.** A row whose input has another value in any column is worked out again. So a model with
  `_snapshot_id`, which names the file, has every row of a file that is sent again worked out.
- **An input that gives no row is tried again in each build**, since nothing says that it was looked at. Give it a row that says so.

Two kinds of table that covenant writes can have it too:

- **`latest`**: `incremental: {fingerprint: <column>}`. A key is looked up again when any of its source's rows is another. No
  `expression` of it may have a window or an aggregate, which would see the rows of those keys alone.
- **`history`**: `incremental: true`. Only loads that were not read yet are read, and they end or begin versions. The
  checks of its loads judge those too, as the others were judged in the build that read them. If a load that it was
  made from is gone, set aside or changed, or one came that is older than the newest of its kind, it is worked out in full.

### What a contract says with a reason

Five things, each with its reason in writing:

- **A key part that may be empty**: `keyMayBeEmpty: <reason>` on its column. Two rows that agree on the rest and both lack it are
  one key twice, and no other part may be empty. A model without a contract asks for the same in its YAML:
  `unique_key: {arguments: {columns: [a, b], may_be_empty: [b]}}`.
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

How much of a served table a new build may lose or restate (`mayLose`, `mayChange`), and that one is never copied to a dataset
(`keepNoCopy`), stands in its contract too, and so does that a table only reports and never holds a build back (`reportOnly`): see
[builds](builds.md).

A hand-written model may be Python. dbt enforces no contract on one, so the check `columns_and_types` compares it with its
contract instead.

The top of [`contracts.py`](../src/covenant/contracts.py) lists every property in a line or two. One it does not know is refused, and so is a
limit of the standard that covenant would not check, such as a text's `format`.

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
- A change to one of the `metadata_properties` needs a patch version only.

The rest, each with what it is when you don't name it:

| Setting | For |
| --- | --- |
| `lake: lake`, `lake_env:` | the folder of the lake, and an environment variable of your own that holds the full path of another. `COVENANT_LAKE` does so in every project, and wins |
| `handwritten: refuse` | whether a model by hand may stand in a folder that covenant generates into: `allow` |
| `one_table_per_contract: false` | with `true`, a contract holds one table, and the file, the contract and the table share a name |
| `layering: enforce` | `off` for a project on its way in: no model is held to the layers |
| `uncontracted_sources: {}` | a catalog entry that no contract reads yet, with the reason. Refused once one does |
| `tests_per: rule` | `table` runs all rules of a table as one dbt test, for a build that somebody waits for |

## What is checked without a rule of yours

| The contract says | Every build checks |
| --- | --- |
| nothing; the table reads files | `has_rows`, `rows_raw_to_staging`, `columns_have_values`, and `values_are_read`: no value was lost on the way in |
| `primaryKey`, `unique`, `required` | one row per key, no repeats, no gaps |
| `relationships`, on a column or on the table | each row's parent is there |
| `logicalTypeOptions` | lengths, bounds, patterns, sizes, `multipleOf`, `uniqueItems` |
| the same, or an `enum`, on a field inside a list or an object | each of its values, at any depth |
| `latestBy` | no two rows are equally late and differ |
| `latest` | the same, by the primary key, where the source has no key. Where it has one, an order that can tie is refused |
| `history` | no load ends more of the rows held than `mayEnd` allows, and over files, `loads_are_read`: each value of the older ones was read |

Each of these holds the build. A value outside a column's `enum` only warns, because publishers add codes; `enum_severity: error`
makes it hold too. Rules of your own go under `quality:`. Those of type `text` and `custom` are counted by `covenant generate` and
never run. A rule that measures nothing (no row, NULL or NaN) is an error, never a pass.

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
`arguments: {missingValues: [null, '', n/a]}`. With `unit: rows` the limit is a number of rows. A column whose contract says nothing is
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
that is private, reads a private source or has a table with `keepNoCopy` lists none, and neither does a table with `derivedOutput`.

Two gaps. With `read: typed` your own macro reads the files, so ties in `latestBy` are decided alike in every build but not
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
`random()`. Add one that is missing under `sql_functions:`, and a macro of your own under [`rules:`](#rules). A quality rule may also read the project's other tables and
today's date.

It gives one answer, however the rows lie. An expression that takes a row by its place, such as `lag(status) over (order by day)` or
`string_agg(name, ', ')`, is refused unless its order, together with what it is partitioned or grouped by, holds the key that the
contract of the source gives. The message names the columns to add. The text of a rule that it calls is judged there with it, and so
is an expression in a part of a `source` of several, by the key of that part's model. With `elements` the key is the source's and
the `position`. A list needs an order too, and nothing is believed where the
source promises no key. A quality rule is refused where it is known that [its order leaves ties](sql.md#an-order-that-leaves-ties).

## Rounding

A `DOUBLE` can't hold most half cents: 6.795, the median of 6.79 and 6.80, is stored as 6.79499999… DuckDB 2.0.0 rounded it to
6.80 and 2.0.1 to 6.79, so an upgrade moved published prices by a cent. Rounded as a decimal it is 6.80 on both.

- **In SQL you write yourself**, `{{ covenant_round('median(price)', 2) }}` does that. The result is a `DOUBLE` again, so the
  column keeps its type. `covenant check` names each line that calls `round(value, places)` without a decimal in it.
- **In a contract**, `measure: {median: price}` does it in a `DECIMAL` column. In an `expression`, write `round(cast(median(price) as decimal(38, 8)), 2)`. A `DOUBLE` there is refused, and so
  is a value whose type can't be told. For amounts over 60 million, cast to `varchar` first, as the macro does: the cast from a
  `DOUBLE` alone then misses some half cents.

Rounding to a whole number is left alone, since a `DOUBLE` holds every half that matters there.
