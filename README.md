# covenant

Data contracts in, a tested DuckDB warehouse out.

You describe each table once, in an [ODCS](https://github.com/bitol-io/open-data-contract-standard) data contract (a
YAML file with its columns, types and rules). covenant fetches the publishers' files, writes the dbt project from the
contracts, runs every rule, and puts a new build into use only if the checks pass.

It is for batch files and JSON APIs on one machine, Linux or macOS. **Pre-alpha:** no release yet, so a project pins a
commit.

[Start](#start-a-project) · [How it works](#how-it-works) · [What a build promises](#what-a-build-promises) ·
[When a file is bad](#when-a-file-is-bad) · [Private copies](#keep-the-lake-off-this-machine) · [Commands](#commands) ·
[Several repositories](#one-library-for-several-repositories) · [Limits](#limits)

## Start a project

You need [uv](https://docs.astral.sh/uv/) 0.11.32 or later (it brings Python 3.13) and Git. The copy-paste check also
needs Node 18 or later.

```sh
mkdir my_project && cd my_project && git init
uvx --from git+https://github.com/jtouley/covenant covenant init my_project
uv sync
uv run covenant ingest shop-orders 2026-01 --file sample/2026-01.csv
uv run covenant build
```

`init` writes into the current folder and overwrites nothing. You get a made-up shop's orders, a contract for each
layer, CI, a security policy and the [odcs-skills](https://github.com/jtouley/odcs-skills) for coding agents.
Replace the example with your own. To see what was built:

```sh
uv run python -c "
import duckdb; from pathlib import Path
served = Path('lake/builds/LATEST').read_text().strip()
print(duckdb.connect(f'lake/builds/{served}/warehouse.duckdb', read_only=True).sql('from marts.fct_daily_sales limit 3'))"
```

```
┌────────────┬────────┬───────────────┐
│ ordered_on │ orders │     sales     │
│    date    │ int64  │ decimal(38,2) │
├────────────┼────────┼───────────────┤
│ 2026-01-03 │      2 │        229.24 │
│ 2026-01-04 │      1 │         78.15 │
│ 2026-01-05 │      1 │        180.83 │
└────────────┴────────┴───────────────┘
```

`uv run pre-commit install` turns on the checks for each commit. The package is not on PyPI; its name is
`odcs-covenant`.

## How it works

You write three kinds of file, and covenant does the rest.

**A catalog entry** says where a source is and how to read it (`catalog/shop-orders.yaml`):

```yaml
id: shop-orders
title: Orders exported by the shop, one file a month
endpoint_template: https://example.com/exports/orders-{period}.csv
adapter: file            # or json_api: pages by link, cursor or offset
source: {format: csv, period: month, since: 2026-01-01}
```

**A contract** says what a table holds. This one is read from that source, one column shown:

```yaml
customProperties:
- {property: catalogSource, value: shop-orders}
- {property: member, value: file}
schema:
- name: orders
  properties:
  - name: ordered_on
    physicalType: DATE
    required: true
    customProperties:
    - {property: sourceField, value: order_date}   # the publisher's own name for it
```

A contract for a later table names its `layer` and the `source` table it is built from, and optionally a `filter`, a
`grain`, a `latest`-row rule, a join, and an SQL `expression` per column. From those covenant writes the dbt model, its
enforced types, its tests and its documentation. Leave out `source` and you write the SQL yourself, with the contract
still enforced on it. `covenant init` writes a full example of each, and the top of
[`contracts.py`](src/covenant/contracts.py) lists every property. One it does not know is refused.

**`covenant.yaml`** says how the tables are layered, once:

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
layer's folder. An exception goes under `layer_exceptions:` with its reason, and is refused once it excuses nothing.

Contract SQL is parsed before it runs. An expression or a filter reads only declared columns: no files, no settings, and
unless you add them under `sql_functions:`, neither the clock nor `random()`. A quality rule may also read the project's
other tables and today's date.

## What a build promises

A build is one DuckDB file, `lake/builds/<id>/warehouse.duckdb`. `lake/builds/LATEST` names the one in use; "serving" a
build means moving that name. These hold for `covenant build`:

- **Same inputs, same build.** The id is the hash of the files read, the catalog, contracts and dbt project, the code and
  the versions. `--rebuild` builds again and compares every table.
- **A broken rule keeps a build out.** If an `error` rule fails, or could not run, the build fails and the one in use stays.
- **No silent loss.** A build waits for `--accept-shrink --reason` when over 1% of a mart's earlier rows are gone, or,
  if no contract changed, over 1% hold other values. Rows are matched by the primary key; without one, only their number
  is compared.
- **Every move is logged.** `covenant rollback BUILD --reason` serves an earlier build, and the one it replaced does not
  come back by itself.

A value outside a column's `enum` only warns by default, because publishers add codes. `enum_severity: error` makes it
fail the build. Each rule is a dbt test of its own. dbt is slow to start one, so `tests_per: table` runs a table's rules in
one query and still names each that breaks: a project with 361 rules went from 12 to 3 seconds in dbt.

## When a file is bad

Files are saved before they are checked, so nothing is lost when a check is wrong.

- A load that breaks its contract, or has under half the rows of its period's accepted copy, is refused and named, and no build
  reads it. `covenant ingest SOURCE --reparse LOAD` checks it again from disk; add `--accept-drop WHY` to take a smaller one.
- `covenant ingest SOURCE --reject VERSION --reason WHY` sets an accepted file aside and `--restore` takes it back. Do this
  after a rollback: a new build would read the bad file again.

## Keep the lake off this machine

A publisher may never send yesterday's file again, so `remote:` names where copies go:

```yaml
remote:
  store: huggingface            # needs the extra odcs-covenant[huggingface]
  datasets:
    shop-lake-orders: {sources: [shop-orders]}
    shop-lake-records: {files: ["builds/serving_log.jsonl"]}
```

`covenant push` sends what a dataset lacks and `covenant pull` adds what this lake lacks. They use `HF_TOKEN` or a saved
`hf auth login`. A public dataset is refused, both ways. A pull overwrites nothing, a log is never replaced by a shorter
one, and a push is refused if another machine pushed in between. Builds stay here unless `files:` lists them. Another
store is a class of your own with seven short methods ([`remote.py`](src/covenant/lake/remote.py)),
named as `store: package.module:Class`.

## Commands

Run each with `uv run`; `--help` has the options.

| | |
| --- | --- |
| `covenant init NAME` | start a project in this folder |
| `covenant draft` | print a first contract from a publisher's CSVW metadata, to review |
| `covenant generate` | write the dbt files from the contracts |
| `covenant check` | versions, contracts, catalog, layers, products, generated files and skills all agree |
| `covenant versions --base REF` | every changed contract has the version bump its change needs |
| `covenant skills --write` | install or update the odcs-skills |
| `covenant lint` | the code gates below |
| `covenant ingest SOURCE` | fetch what is missing; `PERIOD --file F` for one fetched by hand |
| `covenant build`, `diff`, `rollback` | build and serve, compare two builds, go back |
| `covenant gate --target DIR` | judge a dbt run you made yourself; it serves nothing and logs nothing |
| `covenant push`, `pull` | keep the lake in private datasets off this machine |
| `covenant status` | what is held, missing and served |

A source that is neither a file nor a JSON API gets an adapter type of your own: list its module under `adapters:` in
`covenant.yaml`. A key's environment variable is named in the catalog; covenant never records its value in a URL, a header or
an error. A response is stored as sent, so a publisher that repeats your key in one puts it in the lake.

## One library for several repositories

covenant exists because four repositories had each grown their own copy of this:
[QuantFlux](https://github.com/jtouley/QuantFlux), [wine-registry](https://github.com/jtouley/wine-registry),
[coffee-data-tracker](https://github.com/jtouley/coffee-data-tracker) and
[health-data-registry](https://github.com/jtouley/health-data-registry). [docs/migrating.md](docs/migrating.md) says how
one moves over and how far each has got.

### The same versions everywhere

covenant's `pyproject.toml` is the one place the versions are chosen, and every repository on it gets the same ones:

- **The engines**, with covenant itself: DuckDB 2.0.1, dbt-core 1.12.8, dbt-duckdb 1.12.0, pyarrow 27.0.0, Python 3.13.
- **The tools**, with the extra `odcs-covenant[dev]`: ruff, mypy, pytest and its plugins, pre-commit, complexipy, vulture,
  actionlint, shellcheck and zizmor.

A project lists none of these itself. `covenant check` fails if one of its engines differs, naming both versions and the
fix. `uv lock --upgrade-package odcs-covenant` moves a project to the newest; change the commit of covenant's actions in
`.github/workflows/` to match. An existing project adds:

```toml
dependencies = ["odcs-covenant"]

[tool.uv]
exclude-dependencies = ["dbt-core-experimental-parser"]

[tool.uv.sources]
odcs-covenant = { git = "https://github.com/jtouley/covenant" }
```

### The same gates everywhere

`covenant lint` holds the code checks that the four repositories each had some of. The commit hook and CI run that one
command, so they cannot disagree. The hook adds `--fix`, which lets ruff correct what it can.

| Gate | Fails on |
| --- | --- |
| `lock` | a `uv.lock` that does not match `pyproject.toml` |
| `ruff`, `format`, `types` | what ruff and mypy find |
| `complexity` | a new or worsened function over 15 in cognitive complexity, compared with the merge base |
| `sprawl` | new dead code, a test importing another test, a fixture defined twice |
| `copies` | a new copied block (jscpd; needs Node) |
| `workflows` | what actionlint, shellcheck and zizmor find: errors, an action not pinned to a commit, too many permissions |
| `openssf` | a missing security policy, dependency updates, CodeQL or OpenSSF Scorecard workflow |
| `boundary` | something built here that belongs in covenant (below) |
| `contracts`, `versions` | `covenant check`, and a changed contract without its version bump |
| `dead-fixtures` | a fixture no test uses. Runs only when named, because it collects every test |

Settings stay in each repository's `pyproject.toml` and `.jscpd.json`. Old findings can sit in `.sprawl-baseline.json` and
`.jscpd-baseline.json`, which only shrink: `covenant lint --fix` drops what is fixed, and adding to them takes
`--accept-new`. covenant's own are empty.

### Build with it, not onto it

What only one repository needs stays there: its contracts, its config, its own SQL, and an adapter type or source model
for a publisher nobody else reads. Anything a second repository could want is
[an issue here](https://github.com/jtouley/covenant/issues/new/choose), not code there. The `boundary` gate fails a
repository that

- imports a covenant module that isn't public (the list is in [`boundary.py`](src/covenant/lint/boundary.py)), or patches
  one;
- finds contract files, runs dbt, or defines a generic dbt test itself.

Where the work can't wait, `covenant.yaml` lists the file with the issue that will replace it:

```yaml
workarounds:
  transform/macros/primes.sql: {issue: 7, reason: no contract rule for primes yet, kinds: [rules]}
```

An entry without an issue number is refused, and so is one that no longer excuses anything. The gate reads code and doesn't
run it, so it catches drift, not someone set on getting round it. Tests are left alone. It blocks a merge only where the
repository's CI check is a required one.

## Limits

- DuckDB through dbt-duckdb only, one build at a time per lake.
- Sources are HTTPS on one host each, at most 32 MiB a response unless the entry raises it (2 GiB is the most). Files can be
  CSV, TSV, JSON lines or Parquet, zipped or not, and unzipped JSON.
- ODCS rules of type `text` and `custom` are counted by `covenant generate` and never run.
- `covenant build` needs files covenant ingested. A project that loads its own runs dbt itself, then `covenant gate`, which
  has none of the promises above but the rules.
- Old builds are kept until you delete them.

## Help, security and licence

[CONTRIBUTING.md](CONTRIBUTING.md) says where to ask and how to change something, [SECURITY.md](SECURITY.md) how to report
a vulnerability. Apache-2.0; [NOTICE](NOTICE) credits what came from where.
