# Builds

A build is one DuckDB file, `lake/builds/<id>/warehouse.duckdb`. `lake/builds/LATEST` names the one in use, and serving a
build means moving that name. Anything that reads DuckDB 2 can open it:

```sh
uv run python -c "
import duckdb; from pathlib import Path
served = Path('lake/builds/LATEST').read_text().strip()
print(duckdb.connect(f'lake/builds/{served}/warehouse.duckdb', read_only=True).sql('from marts.fct_daily_sales limit 3'))"
```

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
  contract explains. Rows are matched by the primary key; without one, by all they hold. The message ends in the command
  that serves that one build: `covenant build --accept-shrink BUILD --reason WHY`.
- **No column goes empty unseen.** The rows may all be there while a publisher's renamed field leaves one column empty. A build is
  [held](#a-column-that-empties) when a column lost all it had, and warns when it lost a quarter.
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

In a table with [`history`](contracts.md#what-changed-from-one-load-to-the-next), a version that a new load ended is not a changed
row: `covenant diff` counts it as ended, and `--rows` lists it. A version that is gone, or that began at another time, ended
at another time or holds other values, counts as in any table.

A column that moves with every build, such as a count of weeks, would make every row a changed one. Say so in its contract,
with the reason: `{property: expectedToChange, value: "one more each week it is listed"}`. The guard then leaves that column
out when it counts changed rows, and `covenant diff` names it. In the build that brings the property the column still counts,
so no edit excuses the change it arrives with. A key can't have it. Rollbacks go by the other columns too.

A contract with a `source` writes into its rows which build made them by [`$build_id`](contracts.md#settings), and that column never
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

## On a machine without earlier builds

A scheduled job that starts empty has nothing to compare with. It serves what passes its rules, and says so: `No earlier
build is here to compare with, so lost or changed rows would not show`. Pull the serving log before you build, and at least
tables that were [rolled back](#after-a-rollback) stay out. A rollback logged by an older covenant names only the build:
keep that folder.

To hold lost and changed rows there too, keep the served tables in a private dataset of their own:

```yaml
remote:
  store: huggingface
  datasets:
    shop-lake-served: {served: true}
```

The job then runs `covenant pull --if-there`, `covenant build` and `covenant push`. The dataset holds the serving log and, of
each build that was in use at a push or [waited to be served](#a-draft), its manifests and one Parquet file per served table under `builds/<id>/served/`. Good
to know:

- A pull takes them only into a lake without a build of its own, and only if every table that the build served is there with
  the digest its manifest gives. A damaged copy is refused: delete that build's folder in the dataset and push again from a
  machine that has it. While a build runs here, a pull brings none.
- The tables come first, and the serving log and `LATEST` last, once the build is whole here. After a pull that failed, or where
  the log names a build in use and `LATEST` is gone, `covenant build` refuses: it would compare with nothing. Pull again. Where no
  copy of that build is left, `covenant build --draft WHY` and `covenant serve BUILD --reason WHY` go on without one.
- Any machine can go back: `covenant pull --build previous`, then `covenant rollback previous --reason WHY`, then `covenant
  push`. An id works in place of `previous`, which is the build that was in use last before this one, without those that you took
  back, that read a file you set aside since, or that lack a test they need. A pull also passes over one that was never pushed and
  names the one it brought; go back to that by its id. The copy is checked against its manifest first.
- A served table with `{property: keepNoCopy, value: "a person may ask for their rows to be deleted"}` is never copied, nor
  [exported](#files-for-your-own-readers). There only its number of rows is compared. If the contract says so only after a build
  was made, the next push and every pull leave the table out of that build as well, and `not_kept.json` in its folder names it.
- **What was sent before stays in the dataset**, in the files of earlier builds, in earlier exports and in the store's history:
  covenant deletes nothing there. The push names such files. Delete them at the store, and also from its history: on Hugging
  Face a deleted file can still be read in earlier commits until you squash them or delete the dataset.
- The same files built again there must give the same tables. The last digit of a `DOUBLE` sum may differ, and so may a
  column that is `expectedToChange`; the dataset then keeps the copy it has.
- A served view is run anew for the copy. If its sum of a `DOUBLE` then ends in another digit, the push of this dataset is
  refused, after the others went: serve it as a table.
- Staging and intermediate tables are not kept, so they are not compared there.
- A push is refused if another machine served or took back a build that this lake's log lacks. Pull into a new lake, and
  build there. The same goes for a build that was served here without being compared with the one in use there, by itself or by
  way of another, unless you served it by name.
- A push is also refused if this lake's log says that another build than `LATEST` was served last: name the right one with
  `covenant rollback`, which also takes the build in use then.
- A machine that keeps its lake pulls no serving log from there. Let one machine build for a dataset.
- Every served build adds its copy to the dataset's history.
- `builds/runs.jsonl` goes there too: a line for each run of dbt, passed, refused or stopped by `time_limit_s`, with names and
  numbers and no value of a row. `rebuild` marks a second run of the same inputs. `COVENANT_WHO` and `COVENANT_RUN` say who asked for a run and where it ran; GitHub Actions is told by itself.
- A busy store or a dropped connection is tried again for some minutes. A refused key is not.

## A server that follows

`covenant pull` leaves a lake with a build as it is. A server that answers from the served tables takes up newer builds with
`Following`, without a restart:

```python
import duckdb
from covenant.lake.follow import Following
from covenant.project import Project

following = Following(Project.load("."))


def answer(sql):
    manifest, file = following.build()
    with duckdb.connect(str(file), read_only=True) as con:
        return con.execute(sql).fetchall()
```

`build()` gives the build in use. Once an hour (`every_s=`), it also has the dataset asked for a newer one, in the background,
so no answer waits for that; only a lake without a build that will do is filled first. `look()` asks now. `state()` has the build's id and date, when
the dataset was last asked, and why nothing newer was taken. For a server in another language, a timer can run
`covenant pull --newer`, which looks once and exits 1 when it could take nothing. The file is then
`builds/<id>/served.duckdb`, with the id that `builds/LATEST` names.

- A newer build is held against its manifest and swapped in whole: `LATEST` moves last. Each build is a file of its own, so a query
  under way ends on the one it opened. Open the file for each answer, not once for the server's life.
- **Whatever goes wrong, the build in use stays**: a store that doesn't answer, a dataset that is public, a copy that is cut short or
  holds other rows.
- A build that lacks a table or a column of the server's own contracts, or has it in another type, is refused before its tables are
  fetched. So is one whose contract has another major version. More columns do no harm.
- Newer is what the publisher's serving log says, not a date. So a rollback there is followed, and an older copy of the dataset
  is not. A lake that served a build of its own is left alone: go back where the builds are made, and push.
- Several servers may share a lake. One brings the build, and the others find it.
- The builds that following brought are taken away again, but for the one in use and the one before. `builds/followed.jsonl` lists
  them. Builds made here, or pulled with `--build`, stay.
- It sends nothing, and never changes what the publisher serves.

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
  [`--without`](#settings) a test, nor for the second run of a `--rebuild`.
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
[`incremental`](contracts.md#rows-that-stay-while-their-input-does) takes over the rows of the build in use whose input is as it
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
  [`report_only`](#settings) may read it. Where nothing was carried, every row is an `insert`.
- **It travels.** With [`served: true`](#on-a-machine-without-earlier-builds) a push also keeps the incremental tables of the build in
  use, under `builds/<id>/incremental/`, for a job that starts empty. They are served to nobody, but **silver is then in the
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
- **Everything runs** after a change of any file of the project, of a version, of covenant, or of dbt's environment, after a run that
  failed or was stopped, where a file changed while dbt ran, and when the warehouse is not the file that the last run left. So a new
  contract or macro is always seen.
- **What can't be known always runs**, with all that is made from it: SQL that asks for the time, for chance or for a file that you
  did not name, a query while dbt compiles, a source, a snapshot, a Python model, and a test that warned. DuckDB says which of
  its functions those are, so one that a later version brings counts too.
- A plugin, `module_paths` or `attach` in `profiles.yml` reads what lies outside the project. Give those files as `code`, or it refuses.

`covenant build` has no use for this: each of its builds is a new file, so that the same inputs can be shown to give the same tables.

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
  served tables go. Rows that don't fit, and tables of another build, stop it with a message that says which.
- **A program that runs dbt itself** calls `covenant.build.questions.write`, and names its own tables to `ask` as `relations`.

## A draft

`covenant build --draft WHY` builds and judges, and leaves `LATEST` where it is. `covenant serve BUILD --reason WHY` then
serves that build. It is refused if another build was served since: what the draft was compared with is no longer in use. A draft
that the guard holds waits for you as any other build, and the message names the command that serves it.

With [`served: true`](#on-a-machine-without-earlier-builds) a push keeps the drafts and the held builds since `LATEST` last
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
  time_limit_s: 3600            # dbt is stopped after this; without it, never
  tests: after                  # all models first, then the tests; with, the default, stops at the first bad table
  report_only: reporting        # models with this tag run last, and no failure of theirs holds a build
  unit_tests: false             # dbt's unit tests are left to your CI; without it, a build runs them
  servable_if: [verdicts]       # a build where this test only warned is kept, and never served
  commit_from: SHOP_COMMIT      # the variable with the commit, where there is no Git checkout
  packages: [shop]              # your own Python packages whose code decides what a build is
  private: true                 # print names and numbers only
```

- **`report_only`** is for tables about the build itself. A served table can't be one of them, nor read one. They run after the
  tests, so a hook on one is refused: it could change a table that the tests had passed.
- A table with a contract is one of them only if that says so too, with the reason:
  `{property: reportOnly, value: "a person reads it after the release"}`. A build is refused where dbt and the contract disagree,
  or where a contract without `reportOnly` promises something about a table that reads one. How its rules ended is in `report` and,
  marked `reported`, in `quality.json` and the manifest; `covenant status` names those that are broken.
- **`unit_tests: false`** is for a project whose CI runs dbt's unit tests, which judge the SQL over rows written by hand and say
  nothing of a build's data. No step runs them then, and the manifest names each under `unit_tests_left_out`.
- **`servable_if`** names tests that may warn. The build passes, and `LATEST` stays. To serve one all the same:
  `covenant rollback BUILD --without verdicts --reason WHY`. Such a build stays on this machine: a push refuses it.
- **`commit_from`** is refused when it names another commit than the checkout.
- **`private`** shows no value of a row, on the screen or in a record. dbt's own words may repeat one, so they go to `logs/` in
  the build's folder, and a refusal names the model, the column and the kind of error. The same holds without the setting where
  a contract says `keepNoCopy` or a source of the catalog has `access: private`.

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

A served view is run again each time it is compared, so serve a costly one as a table.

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
`$COVENANT_STAGED/<table>/<name>`, which is there while dbt runs. Read that folder in the macro that `raw.macro` names, and
nothing else of the lake is in reach. Four more things can be given:

- `vars`: dbt variables. They are part of the build's id.
- `paths`: variables that name a file or a folder of this machine. What is in it is part of the id, and where it lies is not.
- `attached`: documents that decide what the build is, such as the owner's decisions that `vars` came from. The manifest keeps
  them, and the id takes their hash.
- `leave_out`: models to do without, with your own tests that read them. One that a contract promises is refused, and so is one
  that a contract's rule reads.

The files are linked there only while dbt runs, so whatever reads them, or a folder under `paths`, has to be a table:
`materialized: table` under `raw:`. A view of them is refused. What should leave no table, such as an address that is
looked up once, can be an ephemeral model: dbt writes it into what reads it. Keys inside `vars` have to be text.

Where the lake is at a store, `covenant.lake.fixed.fetch` brings its files as they were at one moment, checks each against the
store's list and keeps them for the next build. `build(..., notes={...})` writes what you want remembered into the manifest
and the log of runs; it is no part of the id, and has to be what JSON can hold. dbt is not given the store's key unless one of your dbt files asks for it.

Name your command under `build.command`, so that messages point to it. A bad file is taken out by your own code: the next
build is then another one. If other tables came with the bad build, that one is held once, as after a mended contract.

Without this, run `dbt build` yourself, then `covenant gate
--target DIR`, which judges the rules, with `report_only` and `unit_tests` as set, and promises nothing else above. The gate reads the record of dbt's last command, so `dbt run`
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

## A private copy

A publisher may never send yesterday's file again, so `remote:` names where copies go:

```yaml
remote:
  store: huggingface            # needs the extra odcs-covenant[huggingface]
  datasets:
    shop-lake-orders: {sources: [shop-orders]}
    shop-lake-records: {files: ["builds/serving_log.jsonl"]}
    shop-lake-ledger: {fixed: ["ledger/**/*.json"]}
```

`covenant push` sends what a dataset lacks and `covenant pull` adds what this lake lacks. They use `HF_TOKEN` or a saved
`hf auth login`.

- A public dataset is refused, both ways. A missing one is made private by the first push; a pull of it is refused, or with
  `--if-there` passed over.
- Nothing in covenant or its settings can make a dataset public. Its owner still can, at the store, where no file of a
  repository has a say. So covenant asks the store each time.
- Every raw file is hashed before it goes and after it comes. A damaged one is refused by name.
- Files set aside on one machine are set aside on all: the logs of two machines are put together by the time of each line.
  A push does the same for any `.jsonl` there, such as the serving log; this lake's own serving log stays as it is.
- A load that was refused and later accepted stays accepted, whichever machine pushes last. A pull changes nothing else here.
- A push is refused if another machine pushed in between; run it again.
- Files under `fixed:` are written once, such as a ledger's. What is new goes in one commit, and a push is refused when the
  dataset holds one this lake lacks or has with other bytes: two machines then kept two ledgers, and one has to stay.
- Builds stay here, except [the served tables](#on-a-machine-without-earlier-builds) with `served: true`, and what `files:` lists.
  Neither `files:` nor `fixed:` can reach `raw/`, `landing/`, `manifests/` or `rejected/`: name the source under `sources:`, so
  its [terms](sources.md) are asked first.

### No key goes along

Every push looks through what it is about to send, before its first commit, and nothing turns that off. It looks at each text column
of a table, also inside lists, structs and JSON, and at every other file as text, inside gzip, bzip2, xz and zip too. One hit
and nothing of that dataset is sent:

```
covenant push: owner/shop-lake: nothing was sent, since marts.fct_reviews.body holds what looks like a Hugging Face token in 3 rows.
```

It names the table, the column and the kind, and never the value. Withdraw a real key first, then take it out where it comes from:
mend the contract or the SQL, build and push. The build with the key stays on this machine. What only looks like a key is
excused by one line under `not_secret`, with its place, its kind and the reason:

```yaml
remote:
  not_secret:
    - place: marts.fct_reviews.body         # or a file: builds/*/dbt/manifest.json
      kind: a password by its name          # as the refusal calls it
      reason: "the shop's word for its sauce"
  secret_shapes:                            # what a key looks like that only you know
    - {kind: a till's key, shape: '\btill-[0-9a-f]{8}\b'}
```

An excuse covers all of that kind in its place, so a real one there would go too: keep the place narrow. A push that looks there and
finds nothing of the kind says that the line can go.

- It knows keys by their shape: private keys, AWS, GitHub, GitLab, Google, Hugging Face, npm, PyPI, Slack and Stripe, `sk-` keys
  of model providers, signed web tokens, an address with a password in it, and a password or token with a digit after its
  name. A password that stands by itself has no shape, and is not found.
- A shape of your own is a regular expression as DuckDB reads them (RE2). One that fits an empty text is refused. Begin and end it with
  `\b`, not with `^` and `$`: a file is read in pieces.
- A Parquet file that can't be read refuses the push. A PDF, a DuckDB file or a damaged archive can't be looked into: it goes, and the
  push names it.
- 5 million rows with 1.4 GB of text take 12 seconds on four busy cores, where writing them as Parquet takes 19. What a dataset has
  already is not looked at again.
- If your own code sends files, have it call `covenant.lake.secrets.refuse(files, remote.not_secret, remote.secret_shapes)` first, with
  the names there and the paths here. `remote` is `project.config.remote`.

Another store is a class of your own with eight short methods ([`remote.py`](../src/covenant/lake/remote.py)), named as
`store: package.module:Class`.

Where the lake is a folder, such as a mounted disk or a copy to work on, subclass `covenant.lake.folder.Folder` and say in
`home(dataset)` where each dataset is. Push, pull and exports then work there as they do at Hugging Face.
