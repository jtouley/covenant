# The words of a model

What a [contract](contracts.md) for a table of yours can say, so that covenant writes its SQL. At the end, what one says to
compare with the build in use, to keep every version of a row, and to leave alone what didn't change.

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
| `transform: {callable: <name>}` | a [function of yours](#rows-that-a-function-of-yours-gives) gives a row for each row of one model, by a rule that other Python calls too |
| `filter: <SQL>` | rows stay by what they hold themselves, or by a column of a [join](#a-join-by-a-key-that-no-contract-declares), before they are grouped |
| `matching: [{model, on: {<its column>: <own>}, rows: keep}]` | rows stay because another model has a row with the same values, or with `rows: drop` because it has none. With `where: [is_coffee, not is_old]`, only its rows for which those true or false columns hold count, or don't |
| `keep: [is_sound, not is_partial]` | rows stay by true or false columns that this table works out. Each has to hold, and an empty one holds for neither. The rows are worked out first, so one that goes still counts in a `measure` and as a neighbour; with `latest`, only those that stay compete. The first row of each key is `latest` itself, and a lone `row_number() = 1` here is refused |
| `elements: {of, element, position}` | each element of the list `of` is a row. `element` and `position` (from 1) name the columns that hold it, both or one of them: `position` alone is enough to read `variants[place].price`. An empty list gives none |
| `elements: {of, read: lines, element, position}` | each line of the text `of` is a row, cut at LF: a CR stays in its line, an empty text has one line and a missing one none |
| `elements: {of, read: json, at, element, position, key}` | each item of the list, or value of the mapping, that `at` names in a text is a row: `repos[*].hooks[*]`, `jobs.*` with `key` for the name, or `**` for every key and item, with `path` and `type`. `read: yaml` is the same for YAML ([text that cannot be read](#text-that-cannot-be-read)) |
| `elements: {of, read: matches, pattern, group, element, position}` | each match of a [pattern](#patterns) in the text is a row, left to right, or what `group` of it holds. A text without a match gives none |
| `pairs: {<name>: {model, on: {<its column>: <own>}}}` | each [match with another model](#every-match-of-two-models) is a row |
| `grain: [columns]` | several rows are rolled up to one. The columns are the source's own, taken whole. `grain: []` rolls up all of them, and is one row when there is none, so each other column is a figure over all rows or a fixed value |
| `latest: {key, order}` | one row of each key wins, whole. A part of `order` is `<column> desc`, or `{column, ranking: [approved, draft]}`: the values from best to worst, any other last. [Rows that tie](#rows-that-tie-for-the-latest) are never settled for you |
| `asofJoin: {model, equal: [columns], before: <own date>, key: <its date>}` | each row takes the nearest row of another model: the first `after` a date or `on_or_after` it, or the last `before` it or `on_or_before` it. A row that finds none stays, and `unmatched: drop` leaves it out. `on_or_after` has to say `unmatched: keep` or `drop`. With `equal: []` the other model has one row for each date. The date may be any value with an order. To take two rows, [name each join](#the-nearest-row-more-than-once) |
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
| `rounded: 2`, beside one of these | a `DOUBLE` is given with so many decimals, 0 to 12, and [a half goes away from zero](contracts.md#rounding). It comes last: what a `default` puts in is rounded too, and a column that reads this one reads the rounded value |

**A column may be read below**, by an `expression` or by `keep`, whichever word says what it holds, and is worked out once. A
figure of a figure, or of a row before or after, is refused with the column to read in a model after.

`mapped` reads one in the same way: `sourceField` names the source's column, or else one that stands above it in this table.

**A name is one thing.** In an `expression` it is the source's column, or this table's where the source has none of that name. Where
both have it and this table holds another value under it, write `src.price` for the source's; to read this table's, give it a name of
its own. `price` alone is refused, except inside an aggregate, where only the source's can stand. `keep` and `grain` name columns of
this table, and every other word names those of the source.

**Where a value stands**, in `default`, `mapped`, `ranking`, `at`, the `where` of a `measure` or the `values` of a source, and in the SQL of an `expression` or a `filter`:

| Word | Use it when |
| --- | --- |
| `rule(column)` | in SQL only: the project names that [rule](#rules) once, for whoever needs it |
| `$name` | the value is a [setting](#settings) of the project: a tolerance, a threshold, the day of the build |

The figures of a `measure` are `{count: rows}`; `count`, `count_distinct`, `sum`, `min`, `max`, `average` and `median` of a column, as
in `{sum: price}`; `any` and `every` of a true or false one; `{quantile: price, at: 0.9}`; and `{last: status, by: [day]}` or `first`,
whose `by` is never empty. `where` lists true or false columns of the source, or of a [join](#a-join-by-a-key-that-no-contract-declares) as
`of_rule.is_coffee`, that all have to hold, or not, as `not is_returned` says. `has price` in it takes the rows where `price` is not
empty, of any type. Or it gives columns their values: `{max: words, where: {kind: note, part: 2}}` is of the rows that hold them all. Each is
one fixed value or a `$setting` of the column's type, and one that its `enum` lists. A row whose column is empty holds none. `null`, more than
one value for a column, and `{is_hot: true}`, which `[is_hot]` says, are refused. `where` takes no SQL and one of its two forms, so any other
rule is worked out once, in a true or false column with a name.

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
  varchar)}`. A wider number is fine, and in a narrower one a value that doesn't fit stops the build. A `DOUBLE` is not wider than
  every number: it holds 15 digits, so a `BIGINT`, or a `DECIMAL` of 16 digits or more, may come out as its neighbour and is refused. An
  `INTEGER` is fine. A `FLOAT` holds 6: a `SMALLINT` is fine. Where that is what you want, say `cast(n as double)`.
- **A sum** has at least the decimals of what it adds up, or is refused.
- **An average, a median or a quantile in a `DECIMAL` column** is rounded from the exact figure, so no half cent goes
  [the wrong way](contracts.md#rounding). In a `DOUBLE` one, `rounded` says the decimals. A median or a quantile of a `DECIMAL` column keeps its half cents in a `DOUBLE` too.

A new word is added only when a real model needs it and no word here says it.

## Settings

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
  has no value, or one that its type would round. A `DATE` with a time of day stops it too.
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

## Rows read from a text, in their order

These look along the rows, as `previous` does: `by`, or `position` with `per`, has to hold the source's key, so that no two rows tie.

- `carry: {column: heading, by: [line], per: [file]}` gives the column's last value at this row or above it in its `per`. An empty
  text is a value and is carried; a missing one is not. Before the first value it is empty.
- `span: {level: level, position: line, per: [file]}` gives a heading the position just before the next row of its `per` whose level
  is as high or higher (a smaller number), and the last position where there is none. Levels are 1 to 6; any other row is empty.
- With `read: matches`, `line: column` and `lastLine: column` give the lines on which each match starts and ends, from 1, cut at
  LF. No match gives no row, several give one each, and a pattern that matches an empty text is refused.

## Text that cannot be read

A text that is not JSON or YAML gives no row, so a check of the table, `texts_are_read`, counts such texts and holds the build.
It counts the texts that the table reads: those that its `filter` takes. So that it can, the `filter` of such a table names
columns of its source and no setting, and `matching`, `keep`, `latest` and `unmatched: drop` are refused: put them in the model
before, and a condition on the items in the model after.
Where people write the files and one may be broken, `tolerateUnreadable: <why>` inside `elements` makes it a warning.

`element` is the item as JSON text. A column takes what it holds with `key: {of: item, at: name}`, or without `at` the item itself
as plain text. Where a key is said twice, `**` and `jobs.*` give both and `key` takes the first.

YAML is read by a function that covenant gives DuckDB through its dbt plugin, so the project's profile has to name
`covenant.dbt_plugin`, and such a model is always a table. A layer that is never stored (`ephemeral`) refuses it. Bare words are those of YAML 1.2: only `true` and `false` are truths,
and `012` is twelve. A text over 2 MB, nested over 100 deep or whose aliases make over a million values or 20 MB cannot be read.

## Patterns

A regular expression that a contract uses has a name in covenant.yaml, is DuckDB's (RE2) and has at most 200 characters. A longer
one hides a parser: read the text in two steps.

```yaml
patterns:
  ticket: '\bT-([0-9]+)\b'
```

`elements` with `read: matches` takes it, and two words of a column: `capture: {of: line, pattern: ticket, group: 1}` gives what the
first match holds, as a whole without `group`, and is empty where nothing matches or the match leaves the group out (a group that
matched an empty text is that text); `found: {of: line, pattern: ticket}` is true or
false. Both read a text column of the source and are empty where it is. A changed pattern changes the SQL of each table that uses it
and no contract, so `covenant versions` does not see it.

## Rules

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
  `DOUBLE` is [refused](contracts.md#rounding).
- **Types are checked**: what a contract gives it, and what it `returns`. Where the type can't be told, as in a `lambda`, write
  `normalise(cast(x as varchar))`.
- **Another text is a change of the tables that call it.** An [`incremental`](#rows-that-stay-while-their-input-does) one is worked out
  again, also when a variable or a macro that the rule uses changes. The others keep their rows.
- **The same text by hand is refused**: by `covenant check` as the `expression` of a column, which `covenant lint --fix contracts`
  replaces, and by `covenant lint sql` anywhere else, as a [repeated rule](sql.md).
- A rule that no contract calls is refused, and so is one with the name of a DuckDB function. A quality rule calls none, and neither
  does the `filter` of a `history`.

## A column that is handed on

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
- **The full contracts stand in the file that [`facts:`](contracts.md#4-covenantyaml) names**, for code that reads them without covenant.

## A value that may be withheld

A column with [`reasonFor`](contracts.md#2-a-contract) says why a value of another is missing. A table that is made from such a
value keeps the reason, or says that it doesn't:

- **Take both.** Each needs only its name, and the reason stays with its value where both are renamed.
- **What is worked out of such a value,** by an `expression`, `mapped`, `previous` or a default from another column, takes the reason
  beside it and says one of two things. It is missing with the value: `reasonFor: [cases, rate]` is one reason for both. Or it is never
  missing, as `coalesce(cases, 1)` or `case ... else 'not known' end` is: say `required: true`. A rate of two such values takes the
  reason of each. Only whether a value is there, `cases is null`, can be asked without it.
- **Where only some withheld values leave a column missing,** it says neither as it stands. In SQL `null and false` is `false` and `null
  or true` is `true`, and `coalesce` of two values is missing only where both are. So give it a reason of its own, as
  `case when big is null then cases_why end` with `reasonFor: big`. Or leave it missing wherever the value is, as
  `case when cases is not null then cases > 3 and is_open end`, and name it under the value's reason: `reasonFor: [cases, big]`.
- **A key is read as well.** What a row takes from a join, an `asofJoin`, a declared foreign key or `matching` is worked out of the
  columns that find that row. Where one is withheld, the column says one of the two things above.
- **What is made from a column that is `required: true`, from a count, or from a measure that says `has cases` needs no reason.**
- **Or name the reason under `leavesOut`.** One of a join is named with it: `of_place.beds_why`.
- **A figure says that it is of the known values:** `{sum: cases, where: [has cases]}`. Without it the contract is refused, since a sum over
  ten places of which three are withheld looks like a total. `{count: cases}` counts the known ones by its name, and
  `{count: rows, where: [has cases_why]}` those with a reason. A figure over the rows where a flag holds that may be withheld, which another
  column is made from, says that it knows it: `where: [is_ok, has is_ok]`.
- **A fixed `default` is refused** on such a value and on what is made from it, since a withheld one would become a number.

A `filter`, and a `where` that asks for one value, pass over a missing one without a word, and so does the SQL of an `expression`, which
only has to have the reason beside it. Each build checks that no row has both a value and a reason. That check is all that a model
by hand and a [`transform`](#rows-that-a-function-of-yours-gives) have: covenant doesn't know what they are made from.

## Rows that tie for the latest

`latest` over a source with a primary key has an order that completes the key, so nothing can tie. A source without one, such as a
record of decisions, may hold two rows that are equally late:

- Two that hold the same in this table are one.
- Two that differ stop the build, with their number. Add a column to `order` that decides. covenant doesn't pick one.
- The primary key of the table is the `key` of `latest`, since that check is what finds them. A part of it that may be empty says
  [`keyMayBeEmpty`](contracts.md#what-a-contract-says-with-a-reason), and all rows without it are one group. A `filter` with `<column> is not null` leaves
  them out instead.

`order` may name a column that this table joins or works out, though not by a window. Such a table can't be `incremental`. A `filter`
acts before the choice: to drop what was deleted last, choose first and filter in a model after.

## A join by a key that no contract declares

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
- **An empty value finds nothing**, unless that part of the key [may be empty](contracts.md#what-a-contract-says-with-a-reason); then empty finds empty.
- **One model may be joined twice**, by two keys under two names, and a source may be joined to itself by a column that holds the other row's key. By its own key each row would find itself, which
  is refused. A key that a contract
  declares is refused here unless SQL reads the join, and so is a join that no column uses.
- **SQL reads it by its name**, and the table does not have to hold the column: `case of_decision.action when 'include' then true else
  is_coffee end` in an `expression`, or in what it gives a rule. A model's name is none in SQL, also where a foreign key is declared:
  name the join, and then use that name in `from` too. A column as it stands is `from`. A `filter` may read it as well:
  `first_seen > of_release.run_date`. A row that finds none has nothing there, so such a condition leaves it out.
- **In a table with a `grain`** a row is joined before rows are grouped. An `expression` reads the join inside its aggregates, and a
  `measure` by its `where`: `{count: rows, where: [of_rule.is_coffee]}`, or `where: {of_rule.kind: bean}`. A column by `from` belongs in a model before, or after.
- **An element is a key too.** `on` may name the column that `elements` fills with an element or its place, and so may the `on` of
  a `matching`. Where that column declares a foreign key, `via` names it: `{property: via, value: note}`. If the source has a column
  of that name as well, it is refused.

## The nearest row, more than once

A join under `joins` that says `before`, `after`, `on_or_before` or `on_or_after` in place of `on` takes the nearest row, as
`asofJoin` does, and has a name. So a table takes as many as it needs, also of one model, and SQL compares them:

```yaml
- property: joins
  value:
    opening: {model: int_ranges, equal: [], on_or_before: last_page, key: first_page}
    closing: {model: int_ranges, equal: [], on_or_after: first_page, key: last_page, unmatched: keep}
```

```yaml
- {property: expression, value: case when opening.chapter = closing.chapter then opening.chapter end}
```

- **The key is any value with an order**: a date, a number, or a text such as an address of a fixed length.
- **No two rows may tie.** `equal` and `key` hold that model's whole primary key, or one column that its contract calls
  `unique: true` and `required: true`. A promise that [only warns](contracts.md) is none.
- **`unmatched: drop`** leaves a row out that finds none in that join, whatever it finds in the others.

## SQL that a word says

`covenant check` reads each `expression`, and refuses one that is only what a word says: `sum(price)`, `coalesce(x, 0)`, or another
column's name. It also refuses a column of a `grain` that is worked out on the way. The message has the lines to put, and
`covenant lint --fix contracts` puts them, all but those that need a model of their own. The contracts it changes need a new
version. A figure with `filter (where x is not null)` may stay as it is.

It never changes a figure. Where a word may give another one, the message says so and leaves the line to you: `avg(price)` in a
`DECIMAL` column rounds the nearest `DOUBLE`, and `average` [the exact mean](contracts.md#rounding), so the last digit can differ. So can
that of `median(price)` where `price` is a `DECIMAL`, since DuckDB cuts it off. Put it by hand,
build, and look at what `covenant diff` says moved.

For warnings first, write down until when:

```yaml
sql: {levels: {expression: {warn_until: 2027-03-31}}}
```

## Every match of two models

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

## A table as people read it now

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

## What changed from one load to the next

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
- **The rules of the source's contract judge every load that it takes in.** Staging judges the newest file of a period. A file
  that a newer one of its period has replaced, and that the build in use did not judge, is asked what the newest is asked, with
  the other periods as staging has them. One that breaks a rule of severity `error` holds the build, and the message names it
  with the command that sets it aside. Two things are not asked, as they look at more than the load: the age of the newest value
  (`latency`), and a band over builds. A column that is `required` has a value in every load: one that lacks it, empty or not
  there at all, is set aside, or the column is not `required`. Of a column that a file does not have, as an older one may not,
  no other rule is asked, and the build says so with the load and the column.

It is worked out from the dated files in every build, so a rebuild loses nothing and gives the same rows. `covenant diff --rows`
is the other half: what differs between two builds, a change in your own SQL included.

## Rows that stay while their input does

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

## Rows that a function of yours gives

Some rules live in Python, because a crawler or a job calls them too. `transform` has such a function give a table's rows, one for
each row of the model that it reads, and covenant writes the dbt model around it. First let the function in, by name, in
`covenant.yaml`:

```yaml
transforms:
  grade: "shop.grades:grade"             # <module>:<function>
build:
  packages: [shop]                       # whose code a build hashes
```

Then name it in the contract, with the model whose rows it is given:

```yaml
customProperties:
- {property: layer, value: intermediate}
- {property: incremental, value: {from: int_inputs, fingerprint: input_hash}}   # or {property: source, value: int_inputs}
- {property: transform, value: {callable: grade}}
```

```python
def grade(row):  # {column: value} of int_inputs; nothing of dbt, Arrow or covenant
    return {"score": slow(row["answer"])}
```

The function gives every column that the contract has and no other. The key may be left out, and the fingerprint has to be: covenant
puts both there. The types come from the contract, so they are written down once.

- **Whole tables beside its rows**: `transform: {callable: grade, beside: {names: {model: int_names, columns: [id, name]}}}`. The function
  is then called once with each as a `pyarrow.Table`, by its name, and gives the function that is given the rows:
  `def grade(names): ... return lambda row: ...`. They are held in memory, so they should be small. Where a row looks up one row of
  another table by its key, `joins` in the model that it reads does better: only the rows that find another one are worked out again.
- **With `incremental`**, a row is worked out again when its input is another. Every row is when a named column of a table `beside`
  it is another, or the function, or a file of your packages that its module imports.
- **What is refused before anything runs**: a name that `covenant.yaml` does not have, a function that is not there or that no contract calls, a
  package that no build hashes, and a type that Arrow does not hand back as it was, such as a `UUID`.
- **With `incremental` the function's module is held to what a model by hand is**: no clock, chance, file, environment or network, and
  no import that no build hashes. That goes for the function, for what the module runs when it is imported, such as
  `LEAD = os.environ["LEAD"]`, and for each function and class there that one of these names. One that none names may do as it likes.
  Another module of your package that this one imports is hashed and not read: `covenant build --rebuild` finds a clock there.
- **What stops the build**: a column too few or too many, a value that its type would cut, an empty one where the contract
  requires it, inside lists and objects too, a row with another key than its input, and whatever the function raises. The message has
  the function, the batch and the line of your code, and never a value. No row of it is served or kept. What your code prints or logs by
  itself is not held back.
- **Memory stays level**: 2,048 rows go through at a time, and DuckDB takes each batch as it comes. Only tables `beside` are whole.
- **Do not take it for what SQL can do.** A function is called for each row and `covenant diff` can't read it. A filter, a join, a
  group or a sum belongs in the model that it reads or in one after it.
