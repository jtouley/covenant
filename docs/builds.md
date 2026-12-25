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

- **Same inputs, same build.** The id is the hash of the files read, the catalog, contracts and dbt project, the code and
  the versions. The code includes your Git commit and any uncommitted change, so a commit gives a new id even when the
  tables come out the same. `--rebuild` builds again and compares every table.
- **A broken rule keeps a build out.** If an `error` rule fails, or could not run, the build is refused and the one in use
  stays. `failure.json` in its folder says why. A rule of severity `warning` is only reported, and a value outside a
  column's `enum` [warns by default](contracts.md).
- **No silent loss.** A build waits for `--accept-shrink --reason` when over 1% of a mart's earlier rows are gone, or,
  if no contract changed, over 1% hold other values. Rows are matched by the primary key; without one, only their number
  is compared.
- **Every move is logged.** `covenant rollback BUILD --reason` serves an earlier build, and the one it replaced does not
  come back by itself.

One build runs at a time for a lake. Old builds are kept until you delete them.

`covenant build` needs files covenant ingested. A project that loads its own runs dbt itself, then `covenant gate --target
DIR`, which judges the rules and promises nothing else above.

## A private copy

A publisher may never send yesterday's file again, so `remote:` names where copies go:

```yaml
remote:
  store: huggingface            # needs the extra odcs-covenant[huggingface]
  datasets:
    shop-lake-orders: {sources: [shop-orders]}
    shop-lake-records: {files: ["builds/serving_log.jsonl"]}
```

`covenant push` sends what a dataset lacks and `covenant pull` adds what this lake lacks. They use `HF_TOKEN` or a saved
`hf auth login`.

- A public dataset is refused, both ways. A missing one is made private by the first push; a pull of it is refused.
- Every raw file is hashed before it goes and after it comes. A damaged one is refused by name.
- Files set aside on one machine are set aside on all: the logs of two machines are put together by the time of each line.
  A push does the same for any `.jsonl` there, such as the serving log; this lake's own serving log stays as it is.
- A load that was refused and later accepted stays accepted, whichever machine pushes last. A pull changes nothing else here.
- A push is refused if another machine pushed in between; run it again.
- Builds stay here unless `files:` lists them. `files:` can't reach `raw/`, `landing/`, `manifests/` or `rejected/`: name
  the source under `sources:`, so its [terms](sources.md) are asked first.

Another store is a class of your own with seven short methods ([`remote.py`](../src/covenant/lake/remote.py)), named as
`store: package.module:Class`.
