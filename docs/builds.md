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
  stays. `failure.json` in its folder says why. A rule of severity `warning` is only reported, and a value outside a
  column's `enum` [warns by default](contracts.md). A table whose source has no file yet is built empty, and the build says
  that its rules judged nothing: `no_data` in `quality.json`, not `pass`.
- **No silent loss.** A build is held when over 1% of a served table's earlier rows are gone, or hold other values that no
  contract explains. Rows are matched by the primary key; without one, by all they hold. The message ends in the command
  that serves that one build: `covenant build --accept-shrink BUILD --reason WHY`.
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

A column that moves with every build, such as a count of weeks, would make every row a changed one. Say so in its contract,
with the reason: `{property: expectedToChange, value: "one more each week it is listed"}`. The guard then leaves that column
out when it counts changed rows, and `covenant diff` names it. In the build that brings the property the column still counts,
so no edit excuses the change it arrives with. A key can't have it. Rollbacks go by the other columns too.

What a contract explains is named in the log:

> passed its tests [let through: marts.fct_daily_sales changed 9 of 18 rows (50.0%): fct_daily_sales changed how it is made]

A publisher's restated file that arrives with such an edit passes too: nothing can tell the two apart. `covenant diff` says
how many rows changed.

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
the build in use, its manifests and `served.duckdb`, a copy of the served tables. Good to know:

- A pull takes them only into a lake without a build of its own, and only if every table that the build served is there with
  the digest its manifest gives. A damaged copy is refused: delete that build's folder in the dataset and push again from a
  machine that has it.
- `covenant rollback` can't go to a build whose served tables alone are here. If a bad file is found there, set it aside and
  build, or roll back on a machine that has the whole build.
- The same files built again there must give the same tables. The last digit of a `DOUBLE` sum may differ, and so may a
  column that is `expectedToChange`; the dataset then keeps the copy it has.
- A served view is run anew for the copy. If its sum of a `DOUBLE` then ends in another digit, the push of this dataset is
  refused, after the others went: serve it as a table.
- Staging and intermediate tables are not kept, so they are not compared there.
- A push is refused if another machine served or took back a build that this lake's log lacks. Pull into a new lake, and
  build there. It is also refused if this lake's log says that another build than `LATEST` was served last: name the right one
  with `covenant rollback`, which also takes the build in use then.
- A machine that keeps its lake pulls no serving log from there. Let one machine build for a dataset.
- Every served build adds its copy to the dataset's history.

## Settings

```yaml
build:
  served_layers: [marts]        # guarded against loss; without it, the last layer dbt builds
  shrink_limit: 0.01
  pinned: [semantic]            # other folders that decide what a build is
  command: shop-build           # what builds here, if not covenant build
  memory_limit: 6GB
  time_limit_s: 3600            # dbt is stopped after this; without it, never
```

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
nothing else of the lake is in reach. Three more things can be given:

- `vars`: dbt variables. They are part of the build's id.
- `paths`: variables that name a file or a folder of this machine. What is in it is part of the id, and where it lies is not.
- `leave_out`: models to do without, with your own tests that read them. One that a contract promises is refused, and so is one
  that a contract's rule reads.

The files are linked there only while dbt runs, so whatever reads them, or a folder under `paths`, has to be a table:
`materialized: table` under `raw:`. A view of them is refused. Keys inside `vars` have to be text.

Name your command under `build.command`, so that messages point to it. A bad file is taken out by your own code: the next
build is then another one. If other tables came with the bad build, that one is held once, as after a mended contract.

Without this, run `dbt build` yourself, then `covenant gate
--target DIR`, which judges the rules and promises nothing else above. The gate reads the record of dbt's last command, so `dbt run`
and then `dbt test` leaves it no model built. It holds a run whose files are not the ones the contracts give
now, one without a model or a test the contracts ask for, and one made with `--empty` or `--sample`.

If you run dbt by hand on another file than covenant.yaml, name its full path in `COVENANT_CONFIG`.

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

Another store is a class of your own with eight short methods ([`remote.py`](../src/covenant/lake/remote.py)), named as
`store: package.module:Class`.
