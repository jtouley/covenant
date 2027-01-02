# Builds

A build is one DuckDB file, `lake/builds/<id>/warehouse.duckdb`. `lake/builds/LATEST` names the one in use, and serving a
build means moving that name. Anything that reads DuckDB 2 can open it:

```sh
uv run python -c "
import duckdb; from pathlib import Path
served = Path('lake/builds/LATEST').read_text().strip()
print(duckdb.connect(f'lake/builds/{served}/warehouse.duckdb', read_only=True).sql('from marts.fct_daily_sales limit 3'))"
```

How a build gets to other machines, and what a server does with it, is in [copies](copies.md).

## What `covenant build` promises

- **Same inputs, same build.** The id is the hash of the files read, the catalog, contracts and dbt project with its
  packages, the environment variables it asks for, the code and the versions. The code includes your Git commit and any
  uncommitted change, so a commit gives a new id even when the tables come out the same. When dbt is done, its own record
  of what it read is held against the id: a file saved in between, or one the id does not cover, refuses the build.
  `--rebuild` builds twice, a first build too, and compares every table and served view. One that gave another result
  stays out until `--rebuild` finds it the same, or until you name it: `covenant rollback BUILD --reason WHY`. That goes by
  the id, so after a commit or a new file only another `--rebuild` tells.
- **A broken rule keeps a build out.** If an `error` rule fails, or could not run, the build is refused and the one in use
  stays. `failure.json` in its folder says why, and `broken_rows.json` [which rows](contracts.md#which-rows-broke-a-rule). A rule of severity `warning` is only reported, and a value outside a
  column's `enum` [warns by default](contracts.md). A table whose source has no file yet is built empty, and the build says
  that its rules judged nothing: `no_data` in `quality.json`, not `pass`.
- **No silent loss.** A build is held when over 1% of a served table's earlier rows are gone, or hold other values that no
  contract explains. Rows are matched by the primary key; without one that says which row is which, by all they hold. The message ends in the command
  that serves that one build: `covenant build --accept-shrink BUILD --reason WHY`. Rows that [had to go](#rows-that-had-to-go), such as
  those of a shop that asked to be left out, are told and don't count.
- **No column goes empty unseen.** The rows may all be there while a publisher's renamed field leaves one column empty. A build is
  [held](#a-column-that-empties) when a column lost all it had, and warns when it lost a quarter.
- **An old file is told.** Where `covenant ingest` refused a source's newest file, the build reads the one before and is
  judged and served as any other. It warns for each: which load it read, since when newer files have been refused, why the
  last one was, and which served tables rest on the source. The lines are kept in `old_sources.json` beside the build, until
  a file is accepted. Where nothing came (a 404 or another failed request, a run cut off or never finished), no file
  was refused and none is warned of. Of a source that is not public, the line says only that a check refused it and which landing file says why.
- **Every move is logged.** `covenant rollback BUILD --reason` serves an earlier build. [What it took
  back](#after-a-rollback) does not return by itself. The log is `builds/serving_log.jsonl`.

One build runs at a time for a lake. Old builds are kept until you delete them; keep the one in use. `covenant status`
says when a new build would not give the one in use. With `--check` it exits 1 on a problem or a late source, for a
scheduled job.

## After a rollback

A rollback takes back each served table that differs between the two builds. A later build that holds one of them again is
held, whatever else is new in it, until you do one of these:

- **Set the bad file aside**, with `covenant ingest SOURCE --reject VERSION --reason WHY`. The other tables that came with it
  may then return.
- **Mend the contract or the SQL.** The mended table is another one, so it passes. If other tables came with the bad build,
  the next build is held once, since nothing says that those were right.
- **Serve the build after all**, with `covenant rollback BUILD --reason WHY`. Later builds with the same tables pass too.

The log keeps the digest of each table, so this holds after you delete the build, and on any machine that has the log. One
exception: if you then mark another column `expectedToChange`, only a machine that still has the build can tell the table
again. Keep it until the bad file is set aside.

## When other values are let through

An edited contract explains other values only in the tables built from its own, and only if the edit changed how that one is
made: its SQL, a macro it calls, the `vars:` or `models:` of `dbt_project.yml`, or the fields it reads of its source. Other
words, a new version, another rule or a comment in the SQL explain nothing. Neither does a value that dbt fills in anew each
time, such as the date, an environment variable, or a variable given to one build. If your own SQL changed and its contract did not, the build is held: edit the contract that
promises the table, or accept the build.

Tables with `derivedOutput` are never held for changed rows, since old rows move as new events join them.

In a table with [`history`](models.md#what-changed-from-one-load-to-the-next), a version that a new load ended is not a changed
row: `covenant diff` counts it as ended, and `--rows` lists it. A version that is gone, or that began at another time, ended
at another time or holds other values, counts as in any table.

A column that moves with every build, such as a count of weeks, would make every row a changed one. Say so in its contract,
with the reason: `{property: expectedToChange, value: "one more each week it is listed"}`. The guard then leaves that column
out when it counts changed rows, and `covenant diff` names it. In the build that brings the property the column still counts,
so no edit excuses the change it arrives with. A key can't have it. Rollbacks go by the other columns too.

A contract with a `source` writes into its rows which build made them by [`$build_id`](models.md#settings), and that column never
counts. A model of your own SQL can do so too: `'{{ env_var("COVENANT_BUILD_ID", "") }}' as build_id`.
Give that column `expectedToChange` as well, since every build has another id. The variable is no part of the id, and it is
empty where dbt runs for no build.

What a contract explains is named in the log:

> passed its tests [let through: marts.fct_daily_sales changed 9 of 18 rows (50.0%): fct_daily_sales changed how it is made]

A publisher's restated file that arrives with such an edit passes too: nothing can tell the two apart. `covenant diff` says
how many rows changed.

## A column that empties

Three things judge how full a column is:

| The contract says | An empty value |
| --- | --- |
| `required`, or a part of the key | one fails the build |
| [a rule on how many may be missing](contracts.md#how-full-a-column-has-to-be) | too many fail the build. A fall within the rule does not warn |
| nothing | is compared with the build in use: a quarter gone warns, and all of it gone holds the build |

**A quarter gone** is on the screen of `covenant build`, in `covenant status` and `covenant diff`, and as `emptied` in the build's
`diff.json`. The build is served:

```
WARN marts.fct_orders.note was filled in 80.0% of 1,000 rows, and is in 20.0% of 1,100
```

It is a quarter of the column's own share, as when one of four sources stops giving it, and at least ten values that were to be
expected. In a table of a dozen rows a few missing values tell nothing.

**All of it gone** holds the build, as lost rows do, even where a rule on how many may be missing let it pass: the served one stays, and the message ends in the command that serves this one,
`covenant build --accept-shrink BUILD --reason WHY`. It counts in a table of any size if at least half the rows had a value, and
two of them did. A column that fewer rows had needs ten values that were to be expected, so one that was always nearly empty holds
nothing. An edited contract explains other values, but no empty column, since the edit may be the fault. If the column is to
stay empty, say so there, and it neither warns nor holds:

```yaml
- name: note
  customProperties:
  - {property: mayEmpty, value: the shop stopped asking for it}
```

Only served tables are compared. A new column or table has nothing to be compared with, and neither has the first build after one that
covenant 0.4.0 or older made, which counted nothing. An empty text counts as a value. A column that loses a little with each
build is not named: a rule in its contract finds that. `build: fill_limit` in covenant.yaml sets another share for the warning.

## A test that passed without looking

dbt says that a test passed when its query gave no row. `select 1 where false`, written for a day that nobody gave, gives none
either. So a build asks each test that passed whether it had anything to judge:

| Outcome | What happened | Does it hold the build |
| --- | --- | --- |
| `not_evaluated` | no row could come of its query, whatever the tables hold, or the test says itself what was missing | yes. With severity `warn` the build says so and goes on |
| `skipped_on_purpose` | the same, and `build.may_skip` or the test itself says why that is right | no |
| `no_rows` | every table that it reads is empty | no |
| `could_not_be_told` | DuckDB has no plan for its query after the run | no. It counts as passed, as dbt said |

A build that is held names each test and what it lacked. One that passes prints them, and they stand in the manifest under
`not_judged`, in `runs.jsonl` and in `covenant status`. None of the first three counts as a pass for `servable_if`.

Whether a query can give a row is asked of DuckDB, which plans it over empty copies of your tables and runs nothing. A test that
needs something says so better itself. covenant writes these macros into your project once a test calls one:

```sql
{% if var('today', '') %}
select max(day) as newest from {{ ref('orders') }} having max(day) < date '{{ var("today", "") }}' - 9
{% else %}
{{ covenant_not_evaluated('no day was given (today)') }}
{% endif %}
```

```sql
{{ covenant_judges_if('(select count(*) from ' ~ ref('catalog') ~ ') > 0', 'no catalog was given') }}
select c.id from {{ ref('clicks') }} as c anti join {{ ref('catalog') }} as k on k.id = c.id
```

```sql
{{ covenant_skips_if('not exists (from ' ~ ref('past_builds') ~ ')', 'no build was made before this one') }}
{{ covenant_judges_if('exists (from ' ~ ref('baseline') ~ ')', 'the build to compare with has no figures') }}
select ...
```

The last two ask their condition on the finished tables, and the first that says something counts. A test that `covenant_skips_if`
stops was skipped on purpose, and holds nothing. A condition is one expression, and may read whatever the test itself may. Only a
test of yours that calls one of these macros says so of itself: the same words in a contract's rule, or in a text, count for
nothing. Write no value of a row into a reason. Not seen without these: a test that has
nothing to compare with because of what the tables hold, and one that `could_not_be_told`. That is one that calls a macro which your
project makes in DuckDB, as `on-run-start` may, or reads files that lay there only while dbt ran.

A contract's rule about each row of a table without a row is `no_data` in `quality.json`, not `pass`. So it is of a
model that is [never stored](#models-that-are-never-stored) and gave no row. One that finds no value to
judge holds the build, as `not_evaluated` too. A `latency` that only warns is the exception, and warns.

A `value` there is the number that DuckDB gave. A decimal with more digits than a float can say is written as text, to keep them.

## Files for your own readers

A website or a notebook may read fixed names in the same dataset. `exports:` writes them with each build:

```yaml
remote:
  store: huggingface
  datasets:
    shop-lake-served:
      served: true
      exports:
        - {path: "marts/{table}.parquet", tables: ["marts.*"]}
        - {path: "own/{table}.parquet", tables: ["staging.*"], with: run}
        - {files: "shop.release:files", with: release}
```

- `with: release`, the default, goes in the same commit as `LATEST`, so no reader sees one without the other. Only the build in
  use at the push is written. One that was served and rolled back before it never goes out.
- `with: run` goes after every run, a refused one too, with the tables it could build. Those of a draft are not written.
- `with: release` writes served tables only. A machine that goes back to a build it pulled has no others of it, and would leave
  those of the bad build in place. `with: run` is for the rest. A pattern passes over what is not served, and what is
  `keepNoCopy`; a table of either kind that you name in full is refused. What a function of yours reads is up to it.
- `path` takes `{table}`, `{schema}`, `{build}` and `{date}`. For any other layout, `files` names a function of yours. It gets
  an [`Event`](../src/covenant/lake/exports.py) and an empty folder, and returns names and files. So that it can keep a record, it
  is called for all that happened since the last push: each run, with `event.entry["draft"]` true for a draft, and each time
  a build was served, with `event.in_use` false if another has taken its place. It is never called for a build served
  [`--without`](models.md#settings) a test, nor for the second run of a `--rebuild`.
- An export never writes under `served/` or `incremental/`, where [covenant keeps the tables of each
  build](copies.md#the-tables-of-every-build).
- They are never read back, and a push writes them only when a build was served or ran. So what you delete from one stays
  deleted until the next release. `covenant serve LATEST --reason WHY` has the next push write them once more.

## Which rows moved

```sh
covenant diff OLD NEW --rows marts.fct_daily_sales               # the counts, and the first 20 rows
covenant diff OLD NEW --rows marts.fct_daily_sales --out moved.parquet
```

The file has the table's own columns after `_change_type`: `insert`, `delete`, and for a row that changed two lines,
`update_preimage` and `update_postimage`. Those are the names that DuckLake and Delta use in their change feeds. Rows are
matched by the contract's key, and what counts as changed is what the guard counts. Any two builds that are here can be
compared, one that was pulled with `--build` too. So a program that follows a table keeps the id of the last build it read, and
asks from there. This command prints values; `covenant build` prints counts only.

## Rows that are not worked out again

A build is a new file, and by default dbt works out every row of it. A table whose contract has
[`incremental`](models.md#rows-that-stay-while-their-input-does) takes over the rows of the build in use whose input is as it
was, and works out the others. `covenant build` says so, and so does `carried` in the build's `manifest.json`:

```
int_scored: 139,412 rows kept from build-4b1f..., 588 worked out
int_graded: worked out in full, 140,000 rows (transform/macros/score.sql changed)
```

- **The build is the same one either way.** Its id and the digest of its tables do not say what was carried. `covenant build
  --rebuild` works everything out in full and compares, so it is the proof. Run it now and then, and after you wrote such a model.
- **Changes decide, and never dates.** The usual filter for the newest rows misses an answer that another table gives later for an
  older row. Here a row is worked out again when anything it is made from is another.
- **All else that decides a row has to be as it was**: the contract, the model's file, `dbt_project.yml`, `profiles.yml`,
  `covenant.yaml`, the catalog, `uv.lock`, the versions, and the macros that the model reaches, with the variables they ask for:
  of `vars:` in `dbt_project.yml` only those too, unless some stand under a package's name. So a build may be told its date: only
  a table that asks for it is worked out again. A macro that dbt calls by itself, such as `generate_schema_name`, counts for every
  table. A Python model counts the files of `build.packages` that its imports reach, or all of them where an import is worked out
  as it runs. One in SQL counts them all, since a plugin of dbt-duckdb can give DuckDB a function that is written there, and so
  does one that covenant writes where `sql_functions` names any. Another model's file does not count: what it changes is in the
  input. `decided_by` in `manifest.json` lists what counted.
- **A copy is checked first.** The rows are held to the digest in the manifest of the build they come from. A damaged one, a build
  that did not repeat, and a first build mean in full. So does a dbt run without `covenant build`, and `part.run`.
- **What changed is a table too.** `<table>__changes` has the rows that this build added, changed or removed, with the
  `_change_type` of `covenant diff --rows`. It depends on the build before, so only models with the tag of
  [`report_only`](models.md#settings) may read it. Where nothing was carried, every row is an `insert`.
- **It travels.** With [`served: true`](copies.md#on-a-machine-without-earlier-builds) a push also keeps the incremental tables of the build in
  use, under `incremental/`, for a job that starts empty. They are served to nobody, but **silver is then in the
  dataset**: `keepNoCopy: <reason>` in a contract keeps a table out, and it is worked out in full each time. A dataset from
  before has none, so the first build after a pull is in full.

It saves the work of the model alone. dbt still reads the files, builds staging and runs every test. Copying and checking the rows
takes time of its own: for a plain `latest`, about as long as working it out. It pays for slow SQL, for Python, and for a long
`history`.

## A dbt run while somebody waits

A program that runs dbt itself, into the same warehouse each time, may leave out what nothing has changed for.
[`covenant.build.unchanged`](../src/covenant/build/unchanged.py) works that out from dbt's own record of the last run that ended
well. For dbt every model costs some hundredths of a second, however few rows it has, so the time goes by how many run.

```python
run = Unchanged(
    record, warehouse, project_dir, {"staged/orders.parquet": path}, variables, environment=env
)
subprocess.run(["dbt", "build", ..., *run.flags()], env=env)  # and stop here if it failed
run.remember(target)  # dbt's target folder
```

- **What counts**: the files a model's SQL reads, the variables that it, its macros and its schema file ask for, and every model it
  reads. A test is left out on the same terms, by itself.
- **A view stands** where only the rows below it changed: what it reads has a contract, so the types are the same. It is in
  `run.standing` and not in `run.left_out`, since its rows may be others. Its tests and what is made from it run.
- **Everything runs** after a change of any file of the project, of a version, of covenant, or of dbt's environment, after a run that
  failed or was stopped, where a file changed while dbt ran, and when the warehouse is not the file that the last run left. So a new
  contract or macro is always seen.
- **What can't be known always runs**, with all that is made from it: SQL that asks for the time, for chance or for a file that you
  did not name, a table that no model makes, a function that is none of DuckDB's own or has the name of a macro that was made (such a macro may read any table),
  a query while dbt compiles, a source, a snapshot, a Python model, and a test that warned. DuckDB says which functions are its own
  and which depend on the moment, so one that a later version brings counts too.
- A plugin, `module_paths` or `attach` in `profiles.yml` reads what lies outside the project. Give those files as `code`, or it refuses.

`covenant build` has no use for this: each of its builds is a new file, so that the same inputs can be shown to give the same tables.

### Without dbt, where only data changed

dbt takes seconds to start, and then writes the same SQL as the last time. With `build: {reuse_sql: true}` in `covenant.yaml` the SQL
that dbt made is kept, and runs again by itself:

```python
run = Unchanged(..., project=Project.load())
if not run.without_dbt(cwd=folder, timeout=600):
    subprocess.run(["dbt", "build", ..., *run.flags()], env=env)  # and stop here if it failed
run.remember(target)
```

- **It's the same SQL and the same list.** Both come from dbt's record of the last run that ended well. No model or test is left out
  that dbt would have run, but dbt's unit tests, which judge the SQL and not the data. Before a table is replaced, the names and types
  of its new columns are compared with the old ones, as dbt does under a contract.
- **It only ever says yes.** All of it is one transaction. A test that fails or an error undoes everything, and dbt runs. So a
  broken rule is told by dbt, in the words you know, and takes longer than without the setting. A test that warned is printed as `WARN`
  and its name.
- **It has a time limit of its own**: `timeout` seconds, else `build.time_limit_s`. A run that is stopped then hands the work to dbt,
  which starts its own time.
- **dbt runs too, and the log says why,** where a definition or a version changed, and where a variable or an environment variable
  changed that any file of the project names (such as the day), since it may switch a model or a test on. It runs for whatever dbt does
  more than run one statement: hooks, incremental models, snapshots, seeds, Python, indexes, keys as constraints, grants, comments in
  the database, stored failures, a warning given while it compiles, a macro in the place of one of dbt's, two tests of one name, models that
  read each other by name, a call that may be a macro or a function that is told what to read, and code that asks the warehouse or
  the environment while it compiles, in an ephemeral model too. So it does for extensions, plugins, secrets or `attach` in
  `profiles.yml`.
- **dbt's `profiles_dir` is the project folder**, given as a whole path, with `profiles.yml` in it; else dbt runs each time. The
  settings in it are read anew for each run, and the record holds none of them.
- `cwd` is the folder that dbt would run in. It runs as a process of its own with the `environment` you gave `Unchanged`. A lock that dbt
  inherits goes in `pass_fds`.

`covenant build` refuses the setting.

## A build that takes longer than usual

Each line of `builds/runs.jsonl` says under `took` what the run cost: its time, its processor time, the most memory, and the seconds of
each model. A build warns when it takes over 20% and over 2 seconds more processor time than usual, and names the models that slowed
down. It is served all the same, and nothing of this is in the build's id.

Usual is the middle one of the last five builds that passed, of the same kind and on the same kind of machine. A build that goes on
from the one in use is another kind than a whole one. With fewer than five, covenant only writes them down. A program that runs dbt
itself does the same with `covenant.build.timing`.

## An app that asks with the build's own SQL

An app may need what the build would say of rows that are in no table, such as a bottle that nobody owns yet. Name the query in
`covenant.yaml`, and it is the SQL that dbt ran:

```yaml
queries:
  wine_portrait:
    model: int_portraits
    inputs:
      int_portrait_subjects: given                        # the app has the rows
      int_review_words: {served: mart_review_words}       # a served table has them
      int_page_evidence: empty                            # there are none
```

```python
from covenant.ask import Query

portrait = Query.served(lake, "wine_portrait")  # of the build in use
rows = portrait.ask({"int_portrait_subjects": [{"subject_id": "a", "grape": "riesling"}]})
```

- **The query is `model` and every model between it and its inputs**, with the rules and the settings of that build. An input is a
  model with a contract, which says what columns its rows have.
- **`covenant check` refuses** an input that nothing reads, a way that ends at a table which the app has not, and a model on the way
  that is Python, `incremental` or a `history`. A served table that stands for a model has that model's columns.
- **Each build proves it.** It asks the query over the build's own rows, and compares the answer with the table that the same SQL
  made. The build is refused if a row differs. An `empty` input has its rows for that, since the table was made with them.
- **One question reads one build.** The query lies in the build's folder with the types that it takes and gives, and goes wherever the
  served tables go. Rows that don't fit, and tables of another build, stop it with a message that says which. A value that the
  column's type would change, such as 2.7 for a whole number or a time for a `DATE`, is refused by its table, column and row. The
  message doesn't repeat the value, which may be private.
- **It reads that build and nothing else**, no file and no address, on a connection of covenant's own that is locked. A view or a
  generated column in the build's file is not read, since its SQL would run with the question.
- **Tables that you keep elsewhere** are asked as files, `ask(rows, files={"marts.mart_review_words": path})`, one Parquet file
  for each served table that the query reads. covenant holds the files open, and the connection is allowed no path of the computer.
- **On a connection of your own**, `ask(rows, con=con, relations=...)`, the query reaches what that connection does: its files,
  its addresses and its tables. A query that came from elsewhere, as one that a pull brought, is asked with `files`.

A program that asks one query of the same files again and again can keep the connection: `kept = Kept(query)`, then
`kept.ask(rows, files=...)`. It makes a new one when a path or a limit of room changes; threads ask one after another.

### What a query may hold

However it is asked, and in the build too, a query that holds anything else is refused before it runs, with the query and the step:

- Each step, and the query as a whole, is one `SELECT`. Its names and types are names and types.
- A step reads the query's inputs, the steps before it and what its own `WITH` gives. No other table, view or catalog.
- `FROM` takes no function but `unnest`, `range` and `generate_series`.
- It calls scalar, aggregate and window functions that DuckDB says have no side effect, `error`, and DuckDB's macros that call
  only those. So no `random()` or `uuid()`, no `getvariable()` or `current_setting()`, and no macro or function of a connection's own. A function that a later DuckDB adds
  is taken if it has no side effect; a function in `FROM` only once covenant names it.
- No `PIVOT` without `IN`.

Through `files`, a column of one of these types is refused, as a Parquet file does not give it back as DuckDB wrote it:
`HUGEINT`, `UHUGEINT`, `INTERVAL` (microseconds are lost), `TIME WITH TIME ZONE` (the zone is lost), `TIMESTAMP_S`,
`TIMESTAMP_MS`, `BIT`, `BIGNUM`, `UNION` and `GEOMETRY`, also inside a list, a struct or a map. Ask those with `con`.

### What a question may take

| Argument | Default | It stops a question that |
|---|---|---|
| `time_limit_s` | 30 | runs longer, in seconds; `None` lets it run |
| `memory_limit` | `"2GB"` | needs more memory |
| `max_temp_directory_size` | `"2GB"` | puts more on disk while it runs |

Each is an argument of `ask`, and the message names the one to raise. With `con`, memory and disk are that connection's; the time
limit holds there too. The limits are several times what was measured: a question of 21 steps over 170,000 rows took 1.1 s on 4
busy CPUs and ran in 500 MB of memory without disk (not in 250 MB).

- **A program that runs dbt itself** calls `covenant.build.questions.write`, and gives `ask` its own connection as `con` and its own tables as
  `relations`.

## A draft

`covenant build --draft WHY` builds and judges, and leaves `LATEST` where it is. `covenant serve BUILD --reason WHY` then
serves that build. It is refused if another build was served since: what the draft was compared with is no longer in use. A draft
that the guard holds waits for you as any other build, and the message names the command that serves it.

With [`served: true`](copies.md#on-a-machine-without-earlier-builds) a push keeps the drafts and the held builds since `LATEST` last
moved, so another machine can serve one: `covenant pull`, `covenant pull --build BUILD`, then `covenant serve BUILD` for a
draft or `covenant rollback BUILD` for a held one, each with `--reason WHY`, and `covenant push`.

## Settings

```yaml
build:
  served_layers: [marts]        # guarded against loss; without it, the last layer dbt builds
  shrink_limit: 0.01
  fill_limit: 0.25              # a column that lost this much of its share warns
  pinned: [semantic]            # other folders that decide what a build is
  command: shop-build           # what builds here, if not covenant build
  memory_limit: 6GB
  threads: 2                    # models and tests at once; without it, what profiles.yml says
  time_limit_s: 3600            # dbt is stopped after this; without it, never
  reuse_sql: true               # for a program that runs dbt itself, not for covenant build
  tests: after                  # all models first, then the tests; with, the default, stops at the first bad table
  report_only: reporting        # models with this tag run last, and no failure of theirs holds a build
  unit_tests: false             # dbt's unit tests are left to your CI; without it, a build runs them
  servable_if: [verdicts]       # a build where this test only warned is kept, and never served
  may_skip:                     # a test that a build may do without, and why
    stock_is_counted: "the shop counts its stock once a quarter"
  commit_from: SHOP_COMMIT      # the variable with the commit, where there is no Git checkout
  packages: [shop]              # your own Python packages whose code decides what a build is
  private: true                 # print names and numbers only
  only_into: [build/till.duckdb, build/till-build]    # the databases dbt may write
```

- **`report_only`** is for tables about the build itself. A served table can't be one of them, nor read one. They run after the
  tests, so a hook on one is refused: it could change a table that the tests had passed.
- A table with a contract is one of them only if that says so too, with the reason:
  `{property: reportOnly, value: "a person reads it after the release"}`. A build is refused where dbt and the contract disagree,
  or where a contract without `reportOnly` promises something about a table that reads one. A `band` over builds and a
  `latency` of such a table are told, and decide neither whether the build is served nor how a command ends, also with severity
  `error`. How its rules ended is in `report` and, marked `reported`, in `quality.json` and the manifest; `covenant status` names those that are broken.
- **`threads`** is how many models and tests run at once. They share `memory_limit` and the disk, so a few heavy ones at the same
  moment can fill either, though each fits alone. Two that need no temporary disk when each runs alone can still fill it together
  (seen with DuckDB 2.0.1, [#153](https://github.com/jtouley/covenant/issues/153)), so a build that passes with more than one at
  once doesn't show that the next one fits. `1` rules this out. Unset, it is the number in `profiles.yml`. A build that fails for
  lack of room says what ran out (the disk, the memory or DuckDB's `max_temp_directory_size`), how much there was, and which models
  or tests needed more.
- **`unit_tests: false`** is for a project whose CI runs dbt's unit tests, which judge the SQL over rows written by hand and say
  nothing of a build's data. No step runs them then, and the manifest names each under `unit_tests_left_out`.
- **`reuse_sql`** runs the SQL of the last run again [without dbt](#without-dbt-where-only-data-changed) where only data changed.
- **`servable_if`** names tests that may warn. The build passes, and `LATEST` stays. To serve one all the same:
  `covenant rollback BUILD --without verdicts --reason WHY`. Such a build stays on this machine: a push refuses it.
- **`may_skip`** names tests of your own that may pass [without having looked](#a-test-that-passed-without-looking). A
  contract's rule can't be one of them.
- **`commit_from`** is refused when it names another commit than the checkout.
- **`private`** shows no value of a row, on the screen or in a record. dbt's own words may repeat one, so they go to `logs/` in
  the build's folder, and a refusal names the model, the column and the kind of error. The number that a rule's own SQL measures
  can be a row's value, so the rule says whether it held, and `value_hidden` stands for the number. Counts are shown. The same holds without the setting where
  a contract says `keepNoCopy` or a model is never stored. A source with `access: private` hides
  [the tables that it reaches](#what-a-private-source-hides).

- **`only_into`** names [the only databases](#a-database-of-its-own) that dbt may write.

How much a served table may lose or change is set for all by `shrink_limit`. One that moves more by its nature says so in its
own contract, with the reason:

```yaml
customProperties:
  - property: mayChange
    value: {limit: "20%", reason: "a shop's latest price is in its row"}
  - property: mayLose
    value: {limit: "not judged", reason: "it lists what is new this week"}
```

A `limit` is a share, a number of rows, or `not judged`. A table that loses all its rows is held even so. The limit counts from
the build that brings it, so read such an edit with care; the log names each table that one let through, with its reason.

Name a `command` when your own code checks something first and then calls `covenant.build.run.build`. `covenant build` then
refuses and names it, and so does the message of a held build, so give it `--accept-shrink BUILD --reason WHY` too, and pass
them on as `accept_id` and `accept_shrink`.

### Rows that had to go

A shop asks to be left out, and all its rows go in one build. To the limit that is a loss, and the shop stays public until somebody
serves the build by hand. `takenOut` names the list of who was taken out:

```yaml
customProperties:
  - property: takenOut
    value:
      list: int_opted_out              # a model; each row names one who was taken out
      on: {roaster_id: roaster_id}     # the list's column: this table's column
      names: $opt_outs_a_build         # more names than this in one build excuse nothing
      reason: a roaster may ask to be left out
```

- **A row that is gone and whose name is in the list does not count as lost.** Every other lost row does, and the limit stays what it
  was. It is a share of the rows that are left without those: 8 lost of 700 hold a build, also where 300 more were taken out. Rows with
  other values are counted against those 700 as well.
- **A name that still has a row in the table was not taken out**, so all its rows that went are lost. So they are where a name is
  nowhere in the list, where more than `names` names went, where the table is empty now, and where the list isn't in the build.
- **`names` is a number, or a setting,** as here: [`settings`](models.md#settings) has its type and the build gives its value, so it can
  change without a new contract. Work it out from the requests you have on record. It is read as dbt's `var()` reads it: what the build
  was given (`Staged(vars=...)`) goes before `vars:` under the project's name, and that before `vars:` for all. The build writes the
  value down, and it is judged by that one also later, as a draft that is served or in `covenant diff`. Where there is none, or it is no
  whole number of 0 or more that the setting's type holds, nothing is excused. A text such as `"5"` is no number here.
- **The build tells it**: the rows, how many names and the reason, in its log, on the screen and as `past: taken` in `diff.json`. It
  never tells which names.
- The table needs a primary key. The list and the table are read as the new build holds them.

covenant can't see whether somebody really asked. Make the list straight from your record of requests, and set `names` near the most
that one build can bring. [Why it is so](decisions/0003-rows-that-had-to-go.md).

### A served view

A served view is run again each time it is compared, so serve a costly one as a table.

## What a private source hides

A source of the catalog with `access: private` hides the values of each table that it reaches, and of no other: its raw tables,
and all that is made from them, however far down. A rule that reads two tables, such as a foreign key, hides its number where
either of them does. A table that is hidden has no rows in `broken_rows.json`.

A table shows its values only where covenant can tell that no private source reaches it. It can't, and so hides them, where

- the table reads [what was served before](models.md#a-table-as-people-read-it-now), as those rows are of another build;
- a raw table names no source of the catalog, or a macro of yours reads its files (`raw.macro`);
- its SQL is written by hand and holds jinja beside `ref('name')`, `source('raw', 'name')` and a `config()` of `materialized`,
  `tags` or `schema`, names a table that neither wrote, calls a function that is none of DuckDB's own, such as a
  macro, or reads through a function that gives rows, such as `read_csv`.
  `range`, `generate_series` and `unnest` are fine;
- a `ref` can't be traced to a model of this project for certain, such as one to a model of another package.

Some things can write into a table that they are not the model of. With one of them every table hides: a hook other than
covenant's own and `create schema if not exists`, `run_query` or `statement` in a file of yours, a macro of your own for
`ref`, `source`, `config`, a materialization or a `default__` or `duckdb__` name, `external_location`, `attach` or a plugin
in `profiles.yml` beside covenant's, a `packages.yml` or `dependencies.yml`, a model in Python that is written by hand, a
model that is given an `alias`, `database` or `versions`, or the schema of the raw tables, a `generate_..._name` macro other than covenant's, and a file among these that can't be read.

A source of the catalog that no contract names hides nothing where every table can be told. Where one can't, such as one
whose SQL reads a file, it may read that source's files, and hides.

The rows of an incremental table that a private source reached are worked out anew in the first build in which none does.

What a function of [`transform`](models.md#rows-that-a-function-of-yours-gives) reads is taken to be what its contract names.

What is said of no one table stays hidden while any table is: what dbt and DuckDB say, on the screen and in `logs/`.

## A database of its own

A repository may hold two dbt projects, one of them private. A profile takes the path of its database from the environment, so
one wrong value would write private tables into the database that the public site is made from. `only_into` stops that:

```yaml
# covenant.yaml
build:
  only_into: [build/till.duckdb, build/till-build]
```

```yaml
# dbt_project.yml, before every other hook
on-run-start:
  - "{{ covenant_only_into() }}"
```

A path that ends in `.duckdb` is a database, written as the profile gives it. Any other is a folder in which covenant builds: the one
that `lake` names, or the one your code hands to `covenant.build.run.build`. Paths are those from the repository's root. However dbt is
started, by covenant or by hand, it stops before it writes a table

- where the database is none of these. It isn't opened, or made;
- where it holds a table that is none of the project's: no model, seed or snapshot, nor a work table that dbt left beside one.
  Those of a database that the profile attaches count too. The rows that a test of the project kept with `--store-failures` are its
  own. What a model or a test left behind that has another name now, or is gone, is not: drop that table.

`covenant generate` refuses the setting where the hook is not the first. A build is refused before dbt starts where its
folder is none of these, or is a link to another. `dbt run-operation` runs no hooks, so there only the path is judged.

## A project that loads its own data

With `raw.read: typed`, your own code writes the lake. Have it name the files to a build, by table and by a name of your own:

```python
from covenant.build.run import build
from covenant.build.staged import Staged

files = {
    "orders": {"day=2026-01-01/a.parquet": path},
    "refunds": {},
}  # {} says that there are none yet
build(project, staged=Staged(files, vars={"as_of": "2026-01-01"}))
```

All that this page promises then holds for it. covenant hashes the files, and links them in one folder,
`$COVENANT_STAGED/<table>/<name>`, which is there while dbt runs. That folder is what the models over the raw tables read, and
nothing else of the lake. `dbt parse`, `dbt ls` and `dbt docs generate` need no files. `dbt run` by itself stops and says so.

```yaml
raw: {dir: staging, schema: staging, prefix: stg_, read: typed}
```

covenant reads the Parquet files there by the raw contract, so a contract names a table and never a path:

- Columns go by their names. One that only some of the files have is empty in the rows of the others.
- A column that no file has stops the build. With `mayBeAbsent` it is empty.
- A table that was given `{}` has its columns and no rows.
- The name of a folder, such as `day=2026-01-01`, is no column. What a table needs of it has to stand in the file.
- A value that the contract's type would change stops the build: a `DOUBLE` of `1.239` for a `DECIMAL(9, 2)`, but not `2.01`. In a list
  or a struct each value is asked too, and a field that the contract doesn't name has to be empty.
- Files may differ in a column's type, as `INTEGER` and `BIGINT` do. A column that some files hold as `FLOAT` or `DOUBLE` and others as an
  exact number stops the build, since DuckDB would read them all as `DOUBLE`, where 9007199254740993 becomes 9007199254740992. Inside
  a list or a struct such files stop it once a number would change. A file in which the column is empty may give it any type.
- A column of decimals of more than 38 digits stops the build, also where it is empty or no contract lists it, and whichever macro reads the
  file: DuckDB 2.0.1 would read it as `DOUBLE` and round it. Write it with fewer digits, or as text. So does an encrypted file, whose columns
  can't be told. The files that are given under `paths` are asked too.
- A table of which not every file is found stops the build. `$COVENANT_STAGED_FILES` says how many each has.
- A file of another kind is refused. Read those in a macro of your own that takes the table's name, `macro: lake_rows`, which then
  has to see to all of this itself.

**Raw rows that may stand in no table**, such as an address that is looked up once: with `dir: null` dbt builds none for the raw
tables, and a model contract that names one as its `source` reads the files itself. Its layer says that it may:

```yaml
raw: {dir: null, read: typed}
layers:
  staging: {dir: staging, schema: staging, prefix: stg_, materialized: table, reads_lake: true}
```

Only the columns that the model has are kept. No rule of the raw contract is run then, its key included, so put them on the model.
`covenant generate` names them. A `judged: true` source's loads are not asked them either.
Its `latest` has to have the model's own primary key as its `key`, which stops a build in which two rows tie. A join, a history
or `incremental` can't read files: put a model between.

### Models that are never stored

Some rows are needed once, on the way to others, and may not be kept: an address that is looked up for its city, say. Give them a
layer of their own that dbt makes no table of:

```yaml
raw: {dir: null, read: typed}
layers:
  passing: {dir: passing, schema: passing, materialized: ephemeral, reads_lake: true}
  staging: {dir: staging, schema: staging, prefix: stg_, materialized: table}
```

dbt then writes the SQL of such a model into each one that reads it, where it is worked out again each time. Its contract holds as
any other's: covenant writes each column as a cast to its type, and dbt asks each rule of its SQL, in a test of its own. A rule
that breaks keeps the build out.

Nothing of its rows is left by `covenant build`, `covenant.build.run.build` or `covenant.build.part.run`:

- No table or view, and no copy in a later build.
- No failing rows. A test that reads such a model writes none into a table, whatever `--store-failures`, `store_failures:` or
  `store_failures_as:` say. Your other tests do as they are told. covenant puts a macro of dbt's name,
  `should_store_failures`, in `macros/covenant/` for this.
- No value in dbt's words. DuckDB quotes a text that it can't read. covenant takes that out before dbt has it, so the screen,
  `logs/` and `run_results.json` say `Conversion Error in the column minutes` and no more. That goes for every model of the project.
  Of a model in Python they say the class of what it raised and the line: `the model raised ValueError, line 9`. Words that covenant
  chose itself stay whole, as they hold no value: where [a function of yours](models.md#rows-that-a-function-of-yours-gives) failed, and
  that a rule was `Not evaluated`. In the log such a line ends in `[covenant …]`, a mark made with a key that each build has for itself,
  so that no row and no code of yours can pass for covenant.
- No value in `quality.json` or `failure.json`, and no `broken_rows.json`, as with `private: true`.

Refused, each with what to do instead: such a layer that is served or asks for `constraints`, a model in it that is written by hand
(dbt checks no types of what it doesn't build) or is a `history` or `incremental`, one of these two that reads it (they
keep a hash of each row), a model in Python that reads it, a `queries` whose way goes through it, and a
[`latency`](contracts.md#how-fresh-a-table-has-to-be) of one of its columns, which nobody could ask of the build in use. Say that of
a table made from it.

What it doesn't do:

- **What another model takes of it is stored there.** Read that contract: it names each column. Put
  [`leavesOut`](models.md) on it, and a column that is to stay behind is named, and refused where one is made from it.
- The staged files are yours. covenant only links them, and takes the links away.
- DuckDB may put rows on the disk while it sorts more than fits in memory, in a folder beside the build's file. It takes them away
  at the end. A machine that loses its power leaves them there until that build runs again.
- What your own code prints, logs or writes into the SQL of a model stays as it is.
- A `dbt` that you start yourself stores nothing of it either, but its log has DuckDB's own words.

Four more things can be given to a build:

- `vars`: dbt variables. They are part of the build's id.
- `paths`: variables that name a file or a folder of this machine. What is in it is part of the id, and where it lies is not.
- `attached`: documents that decide what the build is, such as the owner's decisions that `vars` came from. The manifest keeps
  them, and the id takes their hash.
- `leave_out`: models to do without, with your own tests that read them. One that a contract promises is refused, and so is one
  that a contract's rule reads.

The files are linked there only while dbt runs, so whatever reads them, or a folder under `paths`, has to be a table:
`materialized: table` under `raw:`. A view of them is refused. What should leave no table can be a
[model that is never stored](#models-that-are-never-stored). Keys inside `vars` have to be text.

Where the lake is at a store, `covenant.lake.fixed.fetch` brings its files as they were at one moment, checks each against the
store's list and keeps them for the next build. It reads a pattern as `fixed:` under `remote:` does, and refuses one that no
file fits. `build(..., notes={...})` writes what you want remembered into the manifest
and the log of runs; it is no part of the id, and has to be what JSON can hold. dbt is not given the store's key unless one of your dbt files asks for it.

Name your command under `build.command`, so that messages point to it. A bad file is taken out by your own code: the next
build is then another one. If other tables came with the bad build, that one is held once, as after a mended contract.

Without this, run `dbt build` yourself, then `covenant gate
--target DIR --warehouse FILE`, which judges the rules, with `report_only`, `may_skip` and `unit_tests` as set, and promises nothing else above. The gate reads the record of dbt's last command, so `dbt run`
and then `dbt test` leaves it no model built. It holds a run whose files are not the ones the contracts give
now, one without a model or a test the contracts ask for, and one made with `--empty` or `--sample`.

If you run dbt by hand on another file than covenant.yaml, name its full path in `COVENANT_CONFIG`.

## Releases from before covenant

`covenant.build.adopt.adopt` takes in a release that your repository made earlier, from its tables as Parquet. The first build
here is then compared with it, and you can go back to it. Give them oldest first, and the one that is served now with
`in_use=True`: it stays in use, whatever its tests said then.

## When a query fills the disk

On DuckDB 2.0.1, `median(...)` and `count(DISTINCT ...)` in one `GROUP BY` over a large table can write tens of gigabytes to
the temporary folder: one such query took over 24 GB, where 1.5.6 took 0.6 GB. Split it in two, a query for each, joined on
the group. That one then took 28 seconds and 0.5 GB.
