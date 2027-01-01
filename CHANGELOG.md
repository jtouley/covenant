# Changelog

What each release asks of a repository on covenant. [Releases](docs/repositories.md#releases) says what the numbers promise.

## Unreleased

- A change to covenant is released when a release is wanted, no longer each by itself. Until then `main` holds it and this
  part says it; [an install from `main`](docs/repositories.md#releases) has the last release's version.
- The `covenant-review` skill asks for a change's words under `## Unreleased`. Run `covenant skills --write` where the
  repository keeps covenant's skills.

## v0.6.0

Faults of v0.5.0 mended, guards where covenant meets DuckDB and dbt, and new words and settings. A contract that works today
stays as it is.

**To take it**

1. Raise the tag, then `uv lock` and `uv sync`.
2. `covenant generate`, which also writes anew the raw models that have a list or a struct, and `covenant skills --write` where
   the repository keeps covenant's skills.

**Mended**

- A build leaves out what did not change also where a contract uses a `$setting`. v0.5.0 made each such table anew every time, with all
  that is made from it. The rows were right, only late.
- A program that leaves out what nothing changed for ([`covenant.build.unchanged`](docs/builds.md)) runs a model again when a table changed that
  its SQL names without a `ref`. v0.5.0 left it out, so it kept old rows. One that names a table which no model makes, or calls a function that is none of DuckDB's own, runs each time. So does one that reads through a function named in quotes, such as
  `"query_table"(...)`, or calls a name that a macro was made in, such as `abs`.
- A variable in `vars.yml` counts as one in `dbt_project.yml` does. `covenant diff` missed that it changed, so a build could be held
  where a contract's edit answers for it, each such change worked every incremental table out again, and the SQL checks did not see
  a list there.
- A `null` that a JSON column holds with blanks beside it is a missing value, as `null` alone was
  ([#104](https://github.com/jtouley/covenant/issues/104)). Rules such as `minProperties` held a build for one. `covenant generate` writes
  other SQL for the rules of JSON columns. Where a whole column holds nothing else, the first build can be held as one in which it
  lost every value.
- In a project that shows no values, a value that can't be read is named by its column, the count and the first period again
  ([#110](https://github.com/jtouley/covenant/issues/110)).
- A view asks no `enum` again that a table below it asks, and `quality.json` names that table
  ([#114](https://github.com/jtouley/covenant/issues/114)). On large tables each such check worked the view out once more. This
  is a view of a layer that `covenant.yaml` makes `materialized: view`, with each row of the table once and the column as it
  is. One that may leave a row out, as by `filter` or `latest`, keeps its check, and so does one whose test `servable_if` or
  `may_skip` names. `covenant generate` takes the other tests out. A view that only `dbt_project.yml` makes keeps them.
- The look for keys before a push reads text of two bytes to a letter whatever stands beside a key. A file whose name looks like
  a key has a mark of its own in the message, `<hidden 3f2a>`, and an excuse under `remote: not_secret:` names that. One that says
  `<hidden>` has to be written again, unless the name looked like a password.
- `covenant check` now parses requirement pins with `packaging.requirements` instead of a regex, so pinned tools with extras (such as `sqlfluff[rs]`) are enforced and non-matching environment markers are respected.
- The `dbt-duckdb` plugin now verifies `DuckDBConnectionManager.env()` and `env.load_source`'s attribute and arity before wrapping it, failing loudly with the installed `dbt-duckdb` version if an upstream release changes the internal hook.
- Clarified the DuckDB exact-hold comment and pinned `sqlglot` in covenant's own dev group.
- A list or a struct in a file that has the type of its contract already is no longer compared value by value. For 170,000 lists of 256
  numbers that took 4.6 seconds each time a model read them, and now takes 0.3.

**New**

- `threads` under `build:` says how many models and tests run at once. A build that ran out of disk or memory, or reached
  DuckDB's `max_temp_directory_size`, says which ([#115](https://github.com/jtouley/covenant/issues/115)).
- A private source hides the values of the tables that it reaches, and no longer those of every table
  ([#113](https://github.com/jtouley/covenant/issues/113)). A rule on a table that reads public sources only shows its number again, on
  the screen, in `quality.json` and in `failure.json`, lists the keys of the rows that break it and may hold a band over builds.
  Where covenant can't tell what a table is made from, it hides: [what a private source hides](docs/builds.md#what-a-private-source-hides). `private: true`,
  `keepNoCopy` and a model that is never stored hide every table, as before.
- A served table can name the list of those who were to be left out: `takenOut`. Their rows no longer count as lost, so a build that
  only left out a large shop is served, and its record tells how many rows of how many names went. Every other lost row counts as
  before. How many names may go in one build is a number or a setting, which the build can be given and writes down ([#118](https://github.com/jtouley/covenant/issues/118), [the decision](docs/decisions/0003-rows-that-had-to-go.md),
  [how to use it](docs/builds.md#rows-that-had-to-go)).
- `build: {reuse_sql: true}` is for a program that runs dbt itself while somebody waits. Where only data changed, the SQL that dbt made the
  last time runs again without dbt, in one transaction, with every test. After any failure nothing of it is left, and dbt runs
  ([docs](docs/builds.md#without-dbt-where-only-data-changed)). It is off unless you ask for it.
- `reasonFor`, on a text column that says why another has no value, such as "suppressed". `missingCodes` forgets which code it was. A later
  table takes the reason with the value or says that it doesn't, a column that is worked out of one says whether it may be missing, and a
  sum says that it is of the known values
  ([docs](docs/models.md#a-value-that-may-be-withheld), [why](docs/decisions/0004-reasons-for-missing-values.md)).
- `thousandsSeparator: ","`, on a number column whose publisher writes `1,005`. Only whole groups of three are read, so `1,00` still
  stops a load ([docs](docs/contracts.md), [why](docs/decisions/0006-a-number-written-with-separators.md)).
- `root-tests`, a check of `sprawl` that a repository turns on in `[tool.check_sprawl]`: no test file stands directly in the tests
  root. What is there already is listed, and the list only shrinks ([how](docs/repositories.md#tests-in-folders),
  [#132](https://github.com/jtouley/covenant/issues/132)).

## v0.5.0

What coffee-data-tracker needed to give up its own copies of builds, releases and contract checks
([#35](https://github.com/jtouley/covenant/issues/35)). Most of it is off until you ask for it. The first three lists are what a
repository meets that asks for nothing.

**To take it**

1. Raise the tag, then `uv lock` and `uv sync`. Where machines share a lake or a dataset, update them together: an older covenant can't
   read the new lines in the serving log.
2. If the repository has covenant's skills, run `covenant skills --write`, and copy the `exclude:` line for them from the
   [template's hooks](src/covenant/template/pre-commit-config.yaml).
3. `covenant lint --fix contracts` writes the new words where a contract says the same in SQL, and names what it leaves to you. It also
   names the generated files that are out of date, which the next step mends. `covenant versions --base REF` then names each contract
   that needs a new version. A product's port gives that version too.
4. `covenant generate`. It writes the SQL in new forms, and a build refuses until it has run.
5. `covenant lint --fix sql`, which lays your own models out and changes no query, and `covenant check`.
6. `covenant build`. It is made anew once, and compared with the build in use as always.

To take the new checks in steps, make them warnings until a day in `covenant.yaml`: `sql: {levels: {expression: {warn_until: <date>}}}`,
and the same for the kinds that `covenant lint sql` prints.

**What is refused now**

- A test of your own that passed without having looked, such as `select 1 where false` for a variable that nobody set. The refusal
  says which and why. Give it what it needs, or name it under `build.may_skip` with the reason. One of severity `warn` is only told
  ([docs](docs/builds.md#a-test-that-passed-without-looking)). One that calls a macro which your project makes in DuckDB passes, and the
  build says that this could not be told of it.
- `covenant check` refuses a table that says neither a key nor a `grain`, since no check would see a row that is there twice. Give
  the `primaryKey`, or say why there is none, as `noKey: <reason>`. Until a day it can be a warning, with
  `sql: {levels: {untested: {warn_until: <date>}}}` ([docs](docs/contracts.md#a-table-without-a-key)).
- A rule of your own named `one_row` or `one_row_per_grain` on a table with a `grain`: covenant writes that check itself now.
- A number with a point in a contract or `covenant.yaml` that has more digits than are kept, such as `1000000000000000.01`. It was rounded
  without a word, and a limit stood somewhere else than the contract said. Write it with fewer.
- A limit of a rule that is no number, such as `mustBe: few`. It ended in an error of Python's.
- A limit that DuckDB can't compare exactly: one that takes more than 38 digits, by itself or beside its column. The digits before the point
  are those of the longer of the two, and so are those behind it, so `minimum: 0.125` doesn't fit a `DECIMAL(38, 2)`. It was compared as a `DOUBLE`,
  where two numbers that are apart can be one, or stopped the build at a long value. Write it with fewer decimals. A `DOUBLE` column takes any.
  So is a `multipleOf` that DuckDB would work out as a `DOUBLE`, as of 1 in a `DECIMAL(38, 30)`, and a bound or an `enum` of 2^53 or more for a
  whole number inside a JSON. Leave that bound out.
- `multipleOf` on a `DOUBLE`, on a `FLOAT` or inside a JSON. A `DOUBLE` that is near a multiple may be a number that is none: 999999999999998
  passed as a multiple of 3. Give the column a `DECIMAL` or a whole type, or write a rule. No contract of the four repositories has one.
- A list of allowed or missing values that DuckDB can't compare exactly with its column, for the same reason as a limit, and a whole number that
  a `DOUBLE` column would hold as another one.
- A Parquet file with a column of decimals of more than 38 digits, alone or inside a list or a struct, in a staged build and in `adopt`,
  and in a load where the contract lists the column. DuckDB 2.0.1 reads one as `DOUBLE` without a word, so two prices a cent apart came out as one.
  The refusal names the file, the column and its digits. Contracts, types
  and generated files stay as they are ([#90](https://github.com/jtouley/covenant/issues/90) has the plan for wider ones).
- A model written by hand (`.sql` or `.py`) in the folder of the raw models is refused, with `handwritten: allow`
  too. Move it to a folder of its own. Notes and YAML may stay.
- `covenant lint` judges the contracts, their versions and the SQL of every `covenant.yaml` in the repository. Until now it was the
  one in the root alone, and a second dbt project went unseen, as did all where the root had none. A project that is complete in a
  folder of its own is judged there. `covenant --config <file> lint sql` judges one, and `covenant lint --fix contracts` mends each.
- Queries may not be stacked in dbt's own tests either, and there is no setting for more than one layer. An exception of kind
  `stacked` names who agreed to it, in `approved_by`.
- A model that covenant writes can't read a table of a layer with `dir: null`, since dbt builds none for it. Write a model of that name
  by hand, or give the layer a folder.
- `covenant check` refuses an `expression` that only says what a word says, such as `sum(price)`, and a column of a `grain` that is
  worked out on the way. `covenant lint --fix contracts` writes most of them, and none that changes a figure. It leaves `avg(x)`
  in a `DECIMAL` column, a median or a quantile of a `DOUBLE` there, and one of a `DECIMAL` anywhere, and names the column: the word
  rounds from the exact figure, so the last digit can change. It leaves an `arg_max` too where two rows of a group may tie. Put it by hand when you can say so to your readers.
- The order of `latest` has to hold the source's whole primary key, or the contract is refused with the column to add. The test
  `latest_is_one_row` is gone from those tables, since no two rows can tie.
- `asofJoin` with `on_or_after` has to say `unmatched`. It left rows out without saying so. `covenant lint --fix contracts` writes
  `unmatched: drop`, which is what it did.
- A column that is taken as it is from the table below, and says its type, description, `enum` or `classification` again, is refused.
  `covenant lint --fix contracts` takes that out, and the generated SQL stays the same. A column that said no `enum` where the one
  below has one now gets its check too.
- An `expression` that depends on how the rows of its source lie is refused: a window or a `string_agg` whose order leaves ties, or a
  list without an order. A key settles no order where the query's `select` takes a list apart. End the order with the source's key, as the message says. So is a quality rule that does so, or that
  takes `any_value` or a `limit` without an order. Two builds of the same files could differ by it
  ([docs](docs/contracts.md#sql-in-a-contract)).
- `views`, `views_dir` and `views_layer` are gone from `covenant.yaml`, and with them the second language that they were written in.
  Write a contract for each view: `latest` for its latest rows, `sourceField` for another name, `default` for what fills a gap, and
  `leavesOut` for `drop`.
- **The reason for a model by hand has to be true of it.** `covenant lint sql` let any SQL pass as `parsing`, and any Python as
  `package`. Now `parsing` calls, itself or in a macro, what takes a text, a list or JSON apart, and `package` imports one of
  `build.packages`. Say `recursive` or `files` where that is what it is, or write a contract ([docs](docs/sql.md)). It is a warning,
  as all of `by_hand` is, unless `sql: {levels: {by_hand: error}}` asks for more.
- `keep` of one column that says `row_number() … = 1` is refused where `latest` keeps the same rows.
- If `custom_properties` lists one of the new words, a model's column can't use it: give your own another name. On a raw table it stays yours.
- **A column that is taken over as it is keeps its kind.** A number declared as a text, a time as a date, or a `DOUBLE` as a whole
  number is refused, unless an `expression` says the change. Before, it was made without a word. A `DOUBLE` holds 15 digits, so
  a `BIGINT` or a `DECIMAL` of 16 digits or more is refused there too, and in a `FLOAT` what has more than 6 or an `INTEGER`. Declare
  the type it has, or say `cast(n as double)`.
- **A name in an `expression` that could be the source's column or another value of this table is refused**: write `src.price`.
  DuckDB takes the source's, and whoever wrote it may have meant the column above.
- **A product has to name what its models by hand read** with `ref()` too, and what stands below that. It is told every input it
  lacks at once, each with the way to it.
- A table is no longer joined to itself by its own key, where each row found itself. Name the join under `joins`, by the column that
  holds the other row's key.
- A number or a yes/no without quotes under `missingValues` or `validValues` of a text column
  ([#70](https://github.com/jtouley/covenant/issues/70)). `0` counted `00` too, and stopped at a text that is no number. Write `'0'`.
- A `physicalType` that is more than one type, or one that only an extension of DuckDB knows, such as `INET`. Take that as `VARCHAR`.
- A property of a quality rule that covenant doesn't know, and a `dbt` or `pytest` rule whose test is not there.
- `covenant build` refuses where the serving log names a build in use and `builds/LATEST` is gone, if a dataset has `served: true`,
  and after a pull that failed. Before, it was compared with nothing and served. The refusal says how to go on.
- `covenant push` refuses a build that was served here without being compared with the one in use in the dataset.

- **What a contract could mean in two ways** ([docs](docs/contracts.md#what-a-promise-means-where-it-could-mean-two-things)). Each of these let
  a wrong row through, or stopped at a right one:
  - A part of a key without a value, where the column wasn't `required`. A foreign key of another type than what it names. `NaN` above a `minimum`.
  - Inside a JSON, a number for a text and a text for a number, a `null` in the place of a required value, and an object where the column says an array.
    A `physicalType` there, `uniqueItems` of anything but texts, and a map whose keys are no texts are refused. So is a JSON wherever two values
    are compared: as a key, a `grain`, an `enum` or by `duplicateValues`, also inside a list or a struct.
  - A time in another zone, or finer than its type: in an `enum`, a bound, a fixed value, a setting, and text in files that are read `typed`.
    It was moved or cut off without a word. A day as the bound of a `TIMESTAMP` is refused too. A zone is `Z`, an offset or a place such as
    `Europe/Paris`: `BST` was read as Bangladesh.
  - `010`, `0x1F` and `1:30` without quotes in any YAML file. A code with a point under `missingCodes` or `booleanValues` without quotes. A `dateFormat`
    without a month or a day, or with `%M`, which are minutes.
  - A text setting that dbt's YAML takes for something else, as `no` and `1.10`, and a `DATE` setting that is no day, as `epoch`.
  - `validValues: placed` and other lists that are none. An `enum` or `validValues` whose values are of another kind than the column. Where a rule
    has `validValues` of its own, the column's `enum` is now asked beside it.
  - `unit: percent` beside `listsBroken`, which counts rows. A band's `of: rows` or `over: builds` where a column has that name.
  - A name of a table inside the quotes of a rule was replaced as if it were the table. `{object}` in quotes or a comment is refused, and so is a rule
    that returns a text or a yes/no ([#61](https://github.com/jtouley/covenant/issues/61), [#66](https://github.com/jtouley/covenant/issues/66)),
    or that takes the name of a table for a part of its `with`.
  - A table, or a reference, with the name `object`.
  - Two rules that would have one test name, such as `c` of `x__b` and `b__c` of `x`. One was told as the other.
- **A DuckDB profile without `settings: {TimeZone: UTC}`.** A time without a zone was another moment on another machine.
- **A sum with fewer decimals than what it adds up**, or of a `DOUBLE` in a `DECIMAL`, and a history over files that has fewer than they have.
  Say it with an `expression`. So is an `average`, a `median` or a `quantile` in a column of whole numbers.
- **Files of one column with two decimal types, or two of time**, where a value would change. DuckDB takes one type for both, which may
  lack the cents of the other.
- **A number with a fraction of more than 15 digits in the text of a list or an object**, unless its own part of the type is a `DOUBLE`. It was read as one first. A part
  that is a JSON or a text keeps one whose digits come back as they were, but not beside whole numbers or decimals without a `DOUBLE`.
- **In a publisher's text**: a day such as `2026011` by a `dateFormat` whose numbers run together, a name in an object or an item in quotes that is
  no value of its type, and a time with more than six decimals of a second.
- **Bytes that are more than plain letters, in a Parquet file for a column of text.** Some old writers don't say that they are one, and `café` became
  `caf\xC3\xA9`.
- **Text for a list or a struct in files that are read `typed`.** `[5.7]` became `[6]`. Write it as a list.
- **What a function under `transform` would not see as it is**: a `TIME WITH TIME ZONE`, whose zone Arrow drops, and a `UHUGEINT`.
- **A list or a struct that holds a `HUGEINT`, an `INTERVAL` or a `TIME WITH TIME ZONE`** in what is copied as Parquet, which has no type for them.

- With `raw.read: typed`, a value that the contract's `DECIMAL`, `DOUBLE`, `FLOAT`, list or struct would change stops the build, as it
  did for whole numbers and dates: a `DOUBLE` of `1.239` for `DECIMAL(9, 2)` became `1.24`. So does a sum such as
  `0.30000000000000004`: round it where the file is written.

**What changes by itself**

- **The comparison with the build in use sees more.** An empty list that becomes no value, 30 days that become a month and two whole numbers
  in a `DOUBLE` that are one apart are changes. A limit of `29%` lets 29 of 100 rows through; it was 28. Where a key stands twice in one of
  the two builds, as in one with another `grain`, the table is compared by whole rows, and those lost are counted by their keys. Before, 30 rows
  that became 10 could be told as none lost.
- **The `null` of a JSON is no value** for `nullValues` and for a column that lost every value it had.
- **After a rollback to a build that had been held** the build that was left stays out, as after any other.
- **What `exports` and `covenant diff --rows` write as Parquet keeps a `HUGEINT`** as `DECIMAL(38, 0)`, and an `INTERVAL` and a `TIME WITH TIME ZONE` as text. DuckDB wrote the first as a
  `DOUBLE`, so an id of 16 digits could come back one less.
- A message shows a number with all of its digits: `99.9999999` was told as `100`.
- `covenant push` leaves out a draft, a held or an earlier build that was made from a source with `may_store: false`, or from one
  that the catalog no longer has, and names it. Before, only the build in use was asked.
- `covenant push` looks through every row and file for keys and tokens first, and refuses where it finds what looks like one
  ([docs](docs/copies.md#no-key-goes-along)). A false hit is excused under `remote: not_secret:`, and `secret_shapes:` adds
  what a key of your own looks like. It finds one that begins a line inside JSON or bytes, and in a column's name, and names each file
  that it can't look into. If your own code uploads, have it call `covenant.lake.secrets.refuse`.
- A project whose path has `[`, `*` or `?` in it, such as `shop[1]`, reads its own files. DuckDB takes such a path for a pattern, and
  read those of a folder `shop1` beside it, or none.
- A build in which a column of a served table lost every value it had is held. Say `mayEmpty` on the column where that is right.
- A build of the same files gets a new id once, so the first build after this one is made anew and compared as usual.
- covenant writes its SQL in the forms it asks of yours: lower case, four spaces, the source's columns under `group by` and not their
  numbers, and a direction for each column of an order. The rows are the same. For the first build after it, a table with a
  `grain` or a `latest` counts as one whose SQL changed.
- `covenant lint` has a new gate, `sql`. For what `covenant lint --fix sql` leaves, it prints the lines that make it a warning up to a day.
- `served: true` now keeps one Parquet file for each table and each build, in place of one `served.duckdb`. Each table has
  [a folder of its own](docs/copies.md#the-tables-of-every-build), `served/<schema>/<table>/build_date=<day>/build=<id>/data.parquet`,
  so DuckDB, Spark and Athena read all its builds as one table, or those of some days. `served/` and `incremental/` in that dataset are covenant's: a push refuses other files there.
  Else there is nothing to do:
  `covenant pull` reads what v0.4.0 kept, the first build is compared with it, and the next push writes the new files. The same
  holds for a lake that v0.4.0 built. A dataset that v0.3.0 or older filled needs one build and one push with v0.4.0 first.
- `multipleOf` is asked exactly, of whole numbers and decimals alone ([#60](https://github.com/jtouley/covenant/issues/60)). Before, exact
  cents above 100,000 could be refused, and a very large number that is no multiple could pass.
- `minimum`, `maximum` and the exclusive two are asked exactly of whole numbers and decimals too, and so is the limit of a rule of yours
  ([#69](https://github.com/jtouley/covenant/issues/69)). Before, a limit above 9,007,199,254,740,992 could be off by a little.
- A `value` in `quality.json` and in the manifest is the number that DuckDB gave: a count is `3` and no longer `3.0`, and a decimal that a
  float can't say is a text with all its digits.
- A number inside a list or an object of a JSON source stays a number, with the publisher's digits
  ([#80](https://github.com/jtouley/covenant/issues/80)). It became a text: `{"price": 1.50}` was kept as `{"price": "1.50"}`. A
  column that holds such JSON changes in the first build. SQL that takes the number out with `->>` gets it as DuckDB writes a
  `DOUBLE`: `1.5` for `1.50`, and `12345678901234568.0` for `12345678901234567.89`. Take it with
  `from_json(held, '{"price": "DECIMAL(19, 2)"}').price`, which is exact.
- The contracts and products are held to their schemas in about half the time: `jsonschema-rs`, in Rust, is asked first, and
  `jsonschema` judges whatever it doesn't pass, in the words it always had
  ([#73](https://github.com/jtouley/covenant/issues/73)). It comes with covenant, at one exact version.
- dbt no longer gets `HF_TOKEN`, unless a file of the dbt project asks for it.
- Where a contract says `keepNoCopy` or a source has `access: private`, dbt's own words go to `logs/` in the build's folder and no
  longer to the screen, as with `private: true`. The refusal names the model, the column and the kind of error.
- In those projects, and with `private: true`, the number that a rule's own SQL measures is on no screen and in no record either, since
  it can be a row's value ([#65](https://github.com/jtouley/covenant/issues/65)). The rule still says whether it held.
- Where you took `measure` from a commit of `main`: an `average` in a `DECIMAL` column, and a `median` or a `quantile` of a `DECIMAL` one, are
  now rounded from the exact figure ([docs](docs/contracts.md#rounding)). `covenant generate` writes other SQL for those tables alone, and
  their last digit can move in the first build: DuckDB cut the median of 6.79 and 6.80 to 6.79, and an average of large amounts
  missed half cents. It still cuts in your own SQL and in an `expression`, `covenant_round('median(price)', 2)` too, where
  `round(median(cast(price as decimal(38, 3))), 2)` keeps the half cent of a price with two decimals.
- Where you took `incremental` from a commit of `main`, the first build with this version works each such table out in full once, as
  it does after any change of covenant itself. The next build keeps the rows again.

- A contract's rule about each row of a table that has none is `no_data` in `quality.json`, where it was `pass`, and one that finds no value
  to judge is counted as not evaluated, no longer among those that could not run. Both still say so on the screen.

**SQL** ([docs](docs/sql.md))

- **`covenant lint sql`** judges every model, those by hand and those covenant writes. It finds a query that stands twice, a
  business rule in two models or contracts, queries stacked on one another, a model by hand that is no algorithm, and what is
  written another way than the one form covenant keeps for it. sqlfluff checks the layout, with one configuration for all.
- The gate reads each macro by itself, with its variables set and without, as it reads a model. Where a macro called another of
  its file that uses `return()`, its own text was lost, and so was the other side of its `{% if %}`: expect a finding or two
  more. It names each file and line that it could not judge, and why. `macro-paths` of `dbt_project.yml` is followed.
- **One switch for each kind** under `sql:` in covenant.yaml, and exceptions by model with a reason. One that excuses nothing
  any more is an error, and there is no baseline. A model by hand is a warning so far.
- **[The forms](docs/sql.md#the-forms)** stand in one table, each with why, and what would change it.

**Builds** ([docs](docs/builds.md))

- **Go back from any machine**: `covenant pull --build previous`, then `covenant rollback previous --reason WHY`.
- **Which rows moved**: `covenant diff OLD NEW --rows TABLE` lists each row that was added, removed or changed, in the form of
  DuckLake's and Delta's change feeds ([#26](https://github.com/jtouley/covenant/issues/26)).
- **Drafts**: `covenant build --draft WHY` serves nothing, and `covenant serve BUILD --reason WHY` does so later, on this
  machine or, after a push, on another. So can a build that was held.
- A run of GitHub Actions is recorded under the name of who started it (`GITHUB_ACTOR`), unless `COVENANT_WHO` says otherwise.
- **A folder as the store** (`covenant.lake.folder`), for a mounted disk or a copy to work on.
- **`covenant.build.part.run`** runs a few models and tests over files that are not in the lake yet, for a check of your own.
- **`exports:`** writes files for your own readers, in the same commit as `LATEST`.
- **`COVENANT_BUILD_ID`** is in dbt's environment, so that a model can write into its rows which build made them.
- **`builds/runs.jsonl`** has a line for each run of dbt, refused ones too.
- **`tests: after`**, **`report_only`**, **`servable_if`**, **`commit_from`**, **`packages`** and **`private`** are new under `build:`.
- **`reportOnly`** in a contract lets a table have one and still hold no build back. **`unit_tests: false`** under `build:` leaves
  dbt's unit tests to your CI, and the manifest says so.
- **`mayLose`** and **`mayChange`** give one table its own limit, with the reason. **`keepNoCopy`** keeps one out of every copy,
  also of the builds from before the contract said so. A push names the files that a dataset still has of it.
- **`raw.read: typed` needs no macro of yours**: covenant reads the Parquet files that a build was given, by the contract, with a
  rule for each case that a macro had to think of ([docs](docs/builds.md#a-project-that-loads-its-own-data)). It refuses files that
  hold one column as `DOUBLE` and as an exact number, and a table of which it doesn't find every file. With `raw.dir: null` a
  model contract reads them as its `source`, for raw rows that may stand in no table.
- **`Staged(attached=...)`** keeps the documents that decided a build in its manifest, and `build(notes=...)` what you want
  remembered of it.
- **`covenant.lake.fixed.fetch`** brings a dataset's files as they were at one moment, and refuses a pattern that no file fits.
- **`covenant.build.adopt.adopt`** takes in a release from before covenant, to compare with and go back to.
- A push or a pull tries again when the store is busy, and a push also when somebody else wrote to the dataset meanwhile.
- Less of a build's time goes to anything but the queries: dbt reads the project whole once a build and not once a step
  (`tests: after`, `report_only`). A process judges the contracts again only when a contract, `covenant.yaml` or a rule's macro
  changed, and holding one to the ODCS schema takes less than half the time.
  Once dbt has passed the rules, a build works out again only those that can hold it, and not the columns' promises nor a rule that
  only warns. The digest of a table is the one it was, and takes about a sixth less time to work out.
- **[An app asks with the build's own SQL](docs/builds.md#an-app-that-asks-with-the-builds-own-sql)**: `queries:` in `covenant.yaml`
  names a model and where the rows of its inputs come from, and `covenant.ask` answers over rows that are in no table.
  It refuses a value that its column's type would change, by table, column and row, and doesn't repeat the value.
- **[A build that takes longer than usual](docs/builds.md#a-build-that-takes-longer-than-usual) warns** and names the models that slowed
  down. Each run's time, processor time, memory and models stand in `builds/runs.jsonl`. No build is refused for it.
- **[`covenant.build.unchanged`](docs/builds.md#a-dbt-run-while-somebody-waits)** says what a program that runs dbt itself, into
  one warehouse that stays, may leave out. A view whose own SQL and types are as they were isn't written again.
- A manifest that a newer covenant wrote is named as that, and not as damaged.
- **A server follows the newest served build** ([docs](docs/copies.md#a-server-that-follows)): `covenant.lake.follow.Following` takes
  it up in the background while the server runs, once it is the one its manifest describes and holds what the server's contracts ask.
  `covenant pull --newer` looks once.
- **A column that empties** ([docs](docs/builds.md#a-column-that-empties)). One that isn't required is compared with the build in use: a
  quarter of its filled share gone warns, and all of it gone holds the build, as lost rows do. **`mayEmpty`** on the column gives it
  leave, with the reason, and `fill_limit` under `build:` sets another share for the warning. The counts come from the pass that hashes
  the rows, so no table is read again.
- A rule on `missingValues` takes codes that the column's type can't hold, such as `''` for a number. It could not run before.
- `latest_build` gives the file that the tables are read from. For a build that a pull brought, it named a warehouse that is not there.
- A layer with `schema: null` builds into dbt's own target schema. Where a project kept dbt's `generate_schema_name`, it was `main_main`.

**What changed in a source** ([docs](docs/models.md#what-changed-from-one-load-to-the-next))

- **`history: {from: snapshots}`** gives a table with every version a row has had: from which load to which, whether it was added,
  changed, removed or came back, and in which columns ([#4](https://github.com/jtouley/covenant/issues/4)). Worked out from
  the dated files, so a rebuild gives the same rows. A build then reads every load of that source, not only the newest.

**Rows that are never stored** ([docs](docs/builds.md#models-that-are-never-stored))

- **`materialized: ephemeral` on a layer.** Its models have contracts and no table, as for an address that is looked up once. Their
  types and rules hold, and a build leaves nothing of their rows: no failing rows with `--store-failures`, and no value in a log, in
  `run_results.json` or in a record. In a project with such a layer DuckDB's errors say only their kind and the column, and those of a
  model in Python their class and the line.

**Silver that is not worked out again** ([docs](docs/builds.md#rows-that-are-not-worked-out-again))

- **`incremental`** has a table keep the rows of the build in use whose input is as it was: a model you write in SQL or Python, a
  table with `latest`, or one with `history`. What changed decides which rows are worked out, and never a date. The build's id and
  tables are the same as in full, and `covenant build --rebuild` proves it. A window, an aggregate or a `limit` over rows of
  several keys is refused there, since only the rows to be worked out are at hand. So is all that a model in SQL or Python, or a
  macro it names, reads beside its input, as far as [a text or dbt's record](docs/models.md#rows-that-stay-while-their-input-does)
  shows it.
- **`<table>__changes`** has the rows that a build added, changed or removed, as a change feed. Each model beside such a table
  has the test of its key.
- With `served: true` a push also keeps these tables of the build in use, so a job that starts empty goes on from them. A contract
  with `keepNoCopy` keeps one out, and what stands beside it (`__changes`, `__pending`, its loads) out of every export too.

**Rows that a function of yours gives** ([docs](docs/models.md#rows-that-a-function-of-yours-gives))

- **`transform: {callable: grade}`** has a function of your own package give a table's rows, a row for each row of one model, and
  covenant writes the dbt model that calls it ([#86](https://github.com/jtouley/covenant/issues/86)). `transforms:` in `covenant.yaml`
  lists the functions that a contract may name, and `beside` hands one whole small tables too. The types come from the contract, which
  each batch is held to, and with `incremental` the fingerprint stays with its key by itself.
  The function's module is then held to what a model by hand in Python is: no clock, file or environment, and no import that no build hashes.
- An error in such a function is told with its batch and the line of your code, and never with a value of a row.

**Reviews** ([docs](docs/repositories.md#a-review))

- **A skill for reviewers, `covenant-review`,** comes with `covenant skills --write`. `covenant check` asks for it in a repository that
  took the skills. The hooks that leave the copied skills alone name it too: see the template's `.pre-commit-config.yaml`.

**Contracts** ([docs](docs/contracts.md))

- **[A column that is handed on](docs/models.md#a-column-that-is-handed-on)** needs only its name. `covenant versions` compares
  the full contracts, so a type that changes below still asks for a new version of each table that hands it on.
- **`latest` takes any source**, also one without a key. Rows that [tie](docs/models.md#rows-that-tie-for-the-latest) and differ
  stop the build. Its order may name a joined or worked-out column.
- **`grain: []`** is one row for the whole table, also when there is nothing in it. A join with `on: {}` reaches it.
- **`asofJoin` looks back too**, with `before` and `on_or_before`, and `unmatched` says what becomes of a row that finds none.
- **[`source: {served: <table>}`](docs/models.md#a-table-as-people-read-it-now)** reads a table as the build in use has it, for a model
  that says what is new or changed. A copy that is gone stops the build and never passes for a first one.
- **[`pairs`](docs/models.md#every-match-of-two-models)** makes a row for each match of two models, where `joins` finds one or none. Its
- **[The nearest row, more than once](docs/models.md#the-nearest-row-more-than-once)**: a join under `joins` takes `before`, `after` or
  their kin in place of `on`, and SQL reads it by its name. Its key, and that of `asofJoin`, may also be a column that is `unique`
  and `required` in the other model.
  key has to tell each pair, and one that would pair every row with every row is refused.
- **[`seed`](docs/contracts.md#a-small-list-of-your-own)**: a small list that you keep in Git as a CSV is a table with a contract, typed
  as a publisher's file is, where dbt's own seeds guess. A mistake in it is refused with its row. To move one of dbt's, take the
  file out of dbt's folder for them and write its contract.
- The file of `facts:` has each column's `enum` and `classification`.
- **[Which rows broke a rule](docs/contracts.md#what-is-checked-without-a-rule-of-yours)**: `broken_rows.json` in a build's folder holds the
  keys of the first 20 rows for each of covenant's own checks, and for an SQL rule with `listsBroken`. It is never logged or
  pushed, and a private project has none.
- **More of a model is said without SQL** ([every word](docs/models.md#the-words-of-a-model)): `measure`, `previous`, `next`, `mapped`, `default` and
  `matching` for a column; `matching`, `elements`, a `source` of several models and a `ranking` in `latest` for a table.
  `{last: price, by: [day]}` gives what the last row holds, empty or not, where `arg_max` passes over an empty one. For the last
  that is there, add `where: [has price]`, as `covenant lint --fix contracts` does for an `arg_max`.
- **A `measure` may be of the rows that hold a value**: `{max: words, where: {kind: note}}`, for one column or several, a
  fixed value or a `$setting` each ([docs](docs/models.md#the-words-of-a-model)). A value that the column's type or `enum` lacks is refused. `covenant
  check` names each `filter (where kind = 'note')` in an `expression` that says no more than that, and `covenant lint --fix contracts` writes the word.
- **`rounded: 2`** beside the word that works a `DOUBLE` out gives it so many decimals, a half away from zero
  ([docs](docs/contracts.md#rounding)), so no contract needs `round(cast(cast(... as varchar) as decimal(38, 8)), 2)` or a macro for it. `covenant check`
  names that SQL by hand, with the word to put, and `covenant lint --fix contracts` writes it where no figure changes.
- `covenant lint --fix contracts` leaves a `coalesce` in a `coalesce` alone. It wrote the last value as the `default`, and lost the one before.
- **`keep: [name, not name]`** has rows stay by true or false columns that the table itself works out: joined, measured, or
  one of the first of a group.
- **Each model of a `source` of several** may have a `filter`, a `matching` and values worked out by an `{expression: ...}` of
  its own, and may stand in several parts.
- **`joins:`** names a row of another model by its whole key, where no contract declares the key: a column for each part, or a
  fixed value. `from: of_bean.body` takes a column of it. One model may be joined twice, and a source to itself.
- **`rules:`** in `covenant.yaml` names a macro of the project that contracts call, as in `normalise(producer)`. It may only
  compute from its arguments, whose types are checked. The same text by hand is refused, and another text works out again only
  the incremental tables that call it.
- **`elements` may give the `position` alone**, without a column for the element.
- **An `expression` and a `filter` may read a column of a join**, `of_decision.action`, which the table need not hold, and `joins` goes with a
  `grain`: `{count: rows, where: [of_rule.is_coffee]}` ([docs](docs/models.md#a-join-by-a-key-that-no-contract-declares)).
- **`on` reads the same in `joins` and in `matching`**: the other model's column on the left, this table's on the right. One that
  is turned round is refused, with the line to write.
- **A foreign key counts on this table too**, for a column that it takes from the source as it is.
- **A model whose key only warns can be joined** where its `grain` or `latest` gives one row for each key.
- **`matching` takes a `where`**: true or false columns of the other model, which say which of its rows count.
- **`mapped` reads a column of its own table**, one that stands above it, where the source has none of that name. It may give `null` for a value that it lists, while one that it does not list still stops the build.
- **Every column can be read by an `expression` below it and by `keep`**, `mapped` and `matching` too, which DuckDB refused
  in the build. `covenant check` now has DuckDB read each model it writes, on empty tables, so what it would refuse is refused
  there.
- **An `expression` may use the element that `elements` gives, or its place**, as in `shares[place]`; it was refused before.
- **An element that `elements` gives, or its place, is a key**: `via`, `joins` and `matching` may name it.
- **`settings:`** in `covenant.yaml` declares a value that the project keeps as a dbt variable, and `$name` stands for it in a contract
  ([docs](docs/models.md#settings)). It is one value or a list, `VARCHAR[]`,
  and with `may_be_empty: true` a null where a build is given none. A value that its type would round, or a `DATE` with a time, stops the build.
- **`$build_id`** in the `expression` of a column says which build made its row, as it does in the `values` of a part
  of a source. No comparison of two builds counts the column.
- **`keyMayBeEmpty`**: a part of the key that may be empty, with the reason
  ([#30](https://github.com/jtouley/covenant/issues/30)).
- **`promises`**: a required, unique or related column that only warns.
- **`dbtModel`** and **`exportOf`**: a model under another name, and a table that is a copy of one.
- **`constraints: true`** on a layer has DuckDB check required columns as dbt writes a table.
- **Data products** may follow ODPS v1.1.0 and name inputs that no contract describes.
- `covenant check` finds an Arrow schema in your code that differs from its contract, and a test or a macro that reads the lake by itself.
- **`build.only_into`** names the only databases that dbt may write, and stops it before it writes a table into another, or beside
  tables that are not the project's own ([docs](docs/builds.md#a-database-of-its-own)). It takes the place of a guard by hand in a repository that
  keeps a private project beside a public one.
- **[A number held against its own past](docs/contracts.md#a-number-held-against-its-own-past)**: `band` in a rule of the engine `covenant` holds a count or a sum
  against the median of the weeks, files or builds before it. Over builds it says what no SQL of a contract could.
  Whole numbers and decimals are compared exactly, and a value on the edge of its band is in it.
- **A `latency` under `slaProperties`** is checked: the newest value of the column it names may be so many days or hours old. It warns, or holds
  the build with `severity: error`, and `covenant build` and `covenant status` ask the build in use too, since a source that stopped
  sends nothing to build ([docs](docs/contracts.md#how-fresh-a-table-has-to-be)). It was read by nobody before. An `element` that is no
  column of the contract is refused, and so is one on a model that is never stored.
- **Every `grain` is checked**: `grain: []` has one row, and one that the key doesn't hold has one row for each of its values.
- The contracts can be written out as JSON, for code that runs without covenant
  ([#32](https://github.com/jtouley/covenant/issues/32)).

## v0.4.0

Two readers who had not written v0.2.0 and v0.3.0 went through them. This release mends what they found, eight of them ways in
which the wrong build could have been served. Take it in place of either.

To take it, run `covenant generate` once, since `macros/covenant/round.sql` changed. Where machines share a lake or a dataset,
update them together: an older covenant can't read what a rollback now logs. A `served: true` dataset that an older covenant
filled is still read, with a warning until the next build is pushed.

**What a build now refuses**

- `leave_out` with a model that a contract's rule reads. The rule used to be dropped with it. A contract's rule that never ran
  now holds any build.
- A view of the files that a build was given, or of a folder under `paths`. It could not be read once dbt was done.
- A key that is no text inside a dbt variable, and a file that joins a folder under `paths` while dbt runs. Links in such a
  folder are followed now.
- A contract's `expression` that rounds a value whose type can't be told. Cast it to a decimal there.

**What the release gate now holds**

- Restated values after an edit that changed only words. With staged files the path of the build's folder, which is in the
  SQL, used to pass for a change in how the table is made. So did a date, a variable or an environment variable that dbt filled
  in, and a comment. In `dbt_project.yml` only `vars:`, `models:` and `seeds:` count now.
- A table that was rolled back and comes again once `expectedToChange` was added to its contract or taken out, as long as the
  build's folder is [still there](docs/builds.md#after-a-rollback).

**The served tables in a dataset** (`served: true`)

- A copy that lacks a served table is refused, as is one with a damaged or foreign manifest. Which tables were served is now
  written down by the build, and no longer read from the contracts of the day.
- A pull into a lake without a build also brings the lines of the serving log that this lake lacks, so what was rolled back
  elsewhere stays out here too.
- A first build that was refused no longer keeps the served tables out.
- A push is refused when `LATEST` is not the build that the lake's own log served last, or the log is gone. `covenant
  rollback` then takes the build in use too, to say that it is the right one.
- The terms asked are also those of the sources that the build in use read, and those that a `typed` contract names.
- The same files built again may end in another last digit of a `DOUBLE` sum.
- The other datasets are pushed first, so one that is refused keeps none of them back.

**Also**

- `covenant_round` is right for amounts over 60 million too. It missed some half cents there.
- `covenant check` finds `price.round(2)` and `round(price, 2::int)` too, and rounding a `DOUBLE` to 0 places is no longer refused.
- Your own environment variables that begin with `COVENANT_` are part of the build's id, as any other.
- A build's messages for staged files no longer name commands that do not work there.

## v0.3.0

A half cent now goes the same way on every DuckDB version ([#33](https://github.com/jtouley/covenant/issues/33)). To take it,
run `covenant generate` once: it adds `macros/covenant/round.sql`.

- **`{{ covenant_round(value, 2) }}`** rounds as a decimal and gives a `DOUBLE` back. DuckDB's own `round` of the `DOUBLE`
  6.795 is 6.80 in 2.0.0 and 6.79 in 2.0.1. [Why](docs/contracts.md#rounding)
- **A contract's `expression` that rounds a `DOUBLE`** to a number of decimals is refused. The message says how to write it.
- **`covenant check` names the lines** of SQL written by hand that do so. It warns and refuses nothing, since it can't know
  the types there.

## v0.2.0

For a repository that writes its own lake, and for jobs that start on an empty machine. Nothing has to change to take it. The
next build has a new id, as after any new version.

- **covenant builds files you staged yourself** ([#3](https://github.com/jtouley/covenant/issues/3)): `build(project, staged=...)`
  gives them the same id, gate, serving log and rollback as files it brought in.
  [How](docs/builds.md#a-project-that-loads-its-own-data)
- **A job on an empty machine holds a build that lost rows** ([#25](https://github.com/jtouley/covenant/issues/25)), with
  `served: true` on a dataset under `remote:`. [How](docs/copies.md#on-a-machine-without-earlier-builds)
- **`expectedToChange` on a column** that moves with every build, such as a count of weeks
  ([#26](https://github.com/jtouley/covenant/issues/26), its first question).
  [What it leaves out](docs/builds.md#when-other-values-are-let-through)
- **`build.time_limit_s`** stops a dbt that hangs. dbt now also keeps the lock when the process that started it is stopped, so
  the next build is refused until it ends.

## v0.1.0

The first release. From contracts, a catalog and one `covenant.yaml`, covenant fetches files, writes and runs the dbt project,
checks every rule, and serves a build only if it holds. The [README](README.md) shows it; [docs/](docs/) has the rest.

**If you were on a commit of `main` before this one:**

1. Name the tag in `pyproject.toml`: `odcs-covenant = { git = "https://github.com/jtouley/covenant", tag = "v0.1.0" }`, then
   `uv lock`. Use covenant's actions at this release's commit, with `# v0.1.0` after it.
2. Run `covenant generate`. Staging files change: a number is read only up to what its type holds, and a zone or a part of a
   second that a type would drop stops the build.
3. Expect the release gate to hold more. A changed contract explains other values only in the tables built from its own; a table
   that a rollback took back stays out; rows without a key are compared too. [Builds](docs/builds.md) says how to let one through.
4. A figure of a `derivedOutput` is refused if its column comes from comparing a key with a few fixed values.

**Not there yet:**

- A build of covenant's own for a repository that stages its own files:
  [#3](https://github.com/jtouley/covenant/issues/3).
- On a machine that keeps no earlier build there is nothing to compare a new one with:
  [#25](https://github.com/jtouley/covenant/issues/25).
- Two gaps in what the gate sees, a table without a key and a late correction to an old file:
  [#29](https://github.com/jtouley/covenant/issues/29).
