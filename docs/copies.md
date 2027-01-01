# Copies off this machine

How to keep the lake and what is served in private datasets, look for keys before anything leaves, go on with a build on a
machine that has none, and have a server take up each new one.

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

Every push looks through what it is about to send, before its first commit, and nothing turns that off. It looks at the name of each
column of a table, at its text and bytes, also inside lists, structs and JSON, and at the notes in its metadata. It looks at every other
file as text, inside gzip, bzip2, xz, zip and tar too, and at what each file is called. One hit and nothing of that dataset is sent:

```
covenant push: owner/shop-lake: nothing was sent, since marts.fct_reviews.body holds what looks like a Hugging Face token in 3 rows.
```

It names the table, the column and the kind, and never the value: `<hidden 3f2a>` stands for a name that looks like a key itself, each
with a mark of its own. One that looks like a password is `<hidden>` alone, since a guess could be tried against a mark.
Withdraw a real key first, then take it out where it comes from: mend the contract or the SQL, build and push. The build with the
key stays on this machine. What only looks like a key is excused by one line under `not_secret`, with its place, its kind and the
reason:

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
- A Parquet file that can't be read refuses the push. What can't be looked into goes, and the push names it: a PDF, a DuckDB file, a
  damaged archive, a file packed more than three times over or with lz4, zstd, 7z or rar, and a Parquet file inside an archive. What
  an archive holds beside such a file is still looked at.
- It can't tell a packed file that begins after other bytes, or a value in a column of bytes that is packed or in UTF-16, from other
  bytes, so it names none of those.
- 5 million rows with 1.4 GB of text take 12 seconds on four busy cores, where writing them as Parquet takes 19. What a dataset has
  already is not looked at again.
- If your own code sends files, have it call `covenant.lake.secrets.refuse(files, remote.not_secret, remote.secret_shapes)` first, with
  the names there and the paths here. `remote` is `project.config.remote`.

Another store is a class of your own with eight short methods ([`remote.py`](../src/covenant/lake/remote.py)), named as
`store: package.module:Class`.

Where the lake is a folder, such as a mounted disk or a copy to work on, subclass `covenant.lake.folder.Folder` and say in
`home(dataset)` where each dataset is. Push, pull and exports then work there as they do at Hugging Face.
## On a machine without earlier builds

A scheduled job that starts empty has nothing to compare with. It serves what passes its rules, and says so: `No earlier
build is here to compare with, so lost or changed rows would not show`. Pull the serving log before you build, and at least
tables that were [rolled back](builds.md#after-a-rollback) stay out. A rollback logged by an older covenant names only the build:
keep that folder.

To hold lost and changed rows there too, keep the served tables in a private dataset of their own:

```yaml
remote:
  store: huggingface
  datasets:
    shop-lake-served: {served: true}
```

The job then runs `covenant pull --if-there`, `covenant build` and `covenant push`. The dataset holds the serving log and, of
each build that was in use at a push or [waited to be served](builds.md#a-draft), its manifests under `builds/<id>/` and [one Parquet file per served table](#the-tables-of-every-build). Good
to know:

- A pull takes them only into a lake without a build of its own, and only if every table that the build served is there with
  the digest its manifest gives. A damaged copy is refused: delete `builds/<id>/` and each folder `build=<id>` in the dataset, and
  push again from a machine that has that build. While a build runs here, a pull brings none.
- The tables come first, and the serving log and `LATEST` last, once the build is whole here. After a pull that failed, or where
  the log names a build in use and `LATEST` is gone, `covenant build` refuses: it would compare with nothing. Pull again. Where no
  copy of that build is left, `covenant build --draft WHY` and `covenant serve BUILD --reason WHY` go on without one.
- Any machine can go back: `covenant pull --build previous`, then `covenant rollback previous --reason WHY`, then `covenant
  push`. An id works in place of `previous`, which is the build that was in use last before this one, without those that you took
  back, that read a file you set aside since, or that lack a test they need. A pull also passes over one that was never pushed and
  names the one it brought; go back to that by its id. The copy is checked against its manifest first.
- A served table with `{property: keepNoCopy, value: "a person may ask for their rows to be deleted"}` is never copied, nor
  [exported](builds.md#files-for-your-own-readers). There only its number of rows is compared. If the contract says so only after a build
  was made, the next push and every pull leave the table out of that build as well, and `not_kept.json` in its folder names it.
- **What was sent before stays in the dataset**, in the files of earlier builds, in earlier exports and in the store's history:
  covenant deletes nothing there. The push names such files. Delete them at the store, and also from its history: on Hugging
  Face a deleted file can still be read in earlier commits until you squash them or delete the dataset.
- The same files built again there must give the same tables. The last digit of a `DOUBLE` sum may differ, and so may a
  column that is `expectedToChange`; the dataset then keeps the copy it has.
- A served view is run anew for the copy. If its sum of a `DOUBLE` then ends in another digit, the push of this dataset is
  refused, after the others went: serve it as a table.
- Staging and intermediate tables are not kept, so they are not compared there.
- A draft, a held or an earlier build that was made from a source whose [terms](sources.md#publishers-terms) allow no copy is left out, and the push
  names it. If the build in use is one, nothing of this dataset is sent.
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

### The tables of every build

In the dataset each table has a folder under its schema's, with one in it for each day and in that one for each build that was pushed:

```
builds/LATEST                 the build in use
builds/<id>/manifest.json     what it read, and the digest of each table
served/marts/fct_daily_sales/build_date=2026-03-01/build=<id>/data.parquet
                              a served table
incremental/intermediate/int_orders/build_date=2026-03-01/build=<id>/data.parquet
                              what the next build goes on from
```

DuckDB, Spark and Athena read a table's folder as one table, with `build_date` and `build` as columns:

```sql
select build_date, build, count(*)
from read_parquet('served/marts/fct_daily_sales/*/*/*.parquet', hive_partitioning = true, union_by_name = true)
where build_date >= '2026-03-01'
group by all
```

- `build_date` is the day in UTC on which the build was made, not a day in the data. An id doesn't tell which build came first, and a
  filter on the day leaves the other files unread.
- Two builds may have different columns. `union_by_name = true` puts them together and leaves `null` where a build has none; without
  it DuckDB stops at the first file that differs.
- Drafts and builds that were taken back are there too. `builds/LATEST` names the one in use: `where build = '<id>'`.
- A table with a column of its own named `build` or `build_date` needs `hive_partitioning = false`, or the folder's name takes that
  column's place.
- Nothing else may lie under `served/` and `incremental/`: a push refuses a dataset that holds other files there, and `files:`,
  `fixed:` and `exports:` that would write there.
- In a lake a build stays one folder, `builds/<id>/`, with its tables in it. A program there asks `latest_build` for the file.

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
so no answer waits for that; only a lake without a build that will do is filled first. `look()` asks now. `state()` has the
build's id and date, when the dataset was last asked, and as `problem` why nothing newer was taken. Its `refusal` is set where the
contracts here refuse a newer build: the code or the build then has to change. It stays through an outage of the store, until a
look succeeds.

For a server in another language, a timer can run `covenant pull --newer`, which looks once and exits 1 when it could take
nothing. The file is then `builds/<id>/served.duckdb`, with the id that `builds/LATEST` names.

- A newer build is held against its manifest and swapped in whole: `LATEST` moves last. Each build is a file of its own, so a query
  under way ends on the one it opened. Open the file for each answer, not once for the server's life.
- **Whatever goes wrong, the build in use stays**: a store that doesn't answer, a dataset that is public, a copy that is cut short or
  holds other rows.
- A build that lacks a table or a column of the server's own contracts, or has it in another type, is refused before its tables are
  fetched. So is one whose contract has another major version. More columns do no harm.
- Newer is what the publisher's serving log says, not a date. So a rollback there is followed, and an older copy of the dataset
  is not. A lake that served a build of its own is left alone: go back where the builds are made, and push.
- Several servers of one machine may share a lake on its own disk. One brings the build, and the others find it. Give each machine a
  lake of its own: on a network disk nobody has shown that the locks hold.
- The builds that following brought are taken away again, but for the one in use and the one before. Each goes a day after it was
  either, so a slow query ends well, and none while a running `Following` still answers from it. So the disk holds what the
  publisher pushes in a day, and two more. `builds/followed.jsonl` lists them. Builds made here, or pulled with `--build`, stay.
- A look that was killed is finished by the next, which also takes away what it left.
- It sends nothing, and never changes what the publisher serves.
