# covenant

Write data contracts; get a tested warehouse. covenant reads [ODCS](https://github.com/bitol-io/open-data-contract-standard)
contracts and one config file, and does the rest: it fetches the files, writes the dbt project,
runs the quality rules, and serves a build only if it passes.

It is the shared library behind four repositories that had each grown their own copy:
[QuantFlux](https://github.com/jtouley/QuantFlux),
[health-data-registry](https://github.com/jtouley/health-data-registry),
[wine-registry](https://github.com/jtouley/wine-registry) and
[coffee-data-tracker](https://github.com/jtouley/coffee-data-tracker). None of them has moved to it
yet; [docs/migrating.md](docs/migrating.md) says what each needs.

## Start a project

```sh
uvx --from git+https://github.com/jtouley/covenant covenant init my_project
uv sync
uv run covenant ingest shop-orders 2026-01 --file sample/2026-01.csv
uv run covenant build
```

That gives a working project with a made-up source, a contract for each layer, a data product, a dbt
project, CI and the [odcs-skills](https://github.com/jtouley/odcs-skills) for coding agents. Replace the
example with your own. The package is not on PyPI; its distribution name is `odcs-covenant`.

## One environment

Everything runs through [uv](https://docs.astral.sh/uv/). covenant's `pyproject.toml` is the one place the
versions are chosen, and every repository on it gets the same ones:

| | |
| --- | --- |
| Python 3.13; DuckDB 2.0.1, never older; dbt-core, dbt-duckdb and pyarrow | by depending on `odcs-covenant` |
| ruff, pytest, mypy, pre-commit, complexipy, vulture, actionlint, shellcheck | by naming `odcs-covenant[dev]` in the dev group |
| uv, the CI setup and the CI gates | with `uses: jtouley/covenant/.github/actions/{setup,lint}@<commit>` |

`covenant check` fails where a repository runs anything else, or has no `uv.lock`. To upgrade, change
covenant, then run `uv lock --upgrade-package odcs-covenant` in each repository.

covenant is a pure-Python wheel. A repository names it as a git source, and `uv.lock` records the exact
commit, so an upgrade here reaches nobody until that repository asks for it:

```toml
dependencies = ["odcs-covenant"]

[tool.uv.sources]
odcs-covenant = { git = "https://github.com/jtouley/covenant" }
```

## One set of gates

`covenant lint` holds the code checks that the four repositories each had some of. The commit hook and CI run
that one command, so they cannot disagree. The settings stay in each repository's `pyproject.toml`.

| Gate | Fails on |
| --- | --- |
| `lock` | a `uv.lock` that does not match `pyproject.toml` |
| `ruff`, `format`, `types` | what ruff and mypy find |
| `complexity` | a new or worsened function over 15 in cognitive complexity, compared with the merge base |
| `sprawl` | new dead code, a test importing another test, a fixture defined twice |
| `copies` | a new copied block (jscpd; needs Node) |
| `workflows` | what actionlint, shellcheck and zizmor find in the workflows: errors, an action not pinned to a commit, too many permissions |
| `openssf` | a missing security policy, dependency updates, CodeQL or OpenSSF Scorecard workflow |
| `boundary` | something built here that belongs in covenant (below) |
| `contracts`, `versions` | `covenant check`, and a changed contract without its version bump |
| `dead-fixtures` | a fixture no test uses; by name only, because it collects every test |

Old findings can sit in `.sprawl-baseline.json` and `.jscpd-baseline.json`. The baselines only shrink:
`covenant lint --fix` drops what is fixed, and adding to them takes `--accept-new`. covenant's own are empty.

## Build with it, not onto it

What only one repository needs stays there: its contracts, its config, its own SQL, and an adapter type or
source model for a publisher nobody else reads, each named in `covenant.yaml`. Anything a second repository
could want is [an issue here](https://github.com/jtouley/covenant/issues/new/choose), not code there. The
`boundary` gate fails a repository that

- imports a covenant module that isn't public, or patches one;
- finds contract files, runs dbt, or defines a generic dbt test itself.

Where the work can't wait, `covenant.yaml` lists the file with the issue that will replace it:

```yaml
workarounds:
  transform/macros/primes.sql: {issue: 7, reason: no contract rule for primes yet, kinds: [rules]}
```

An entry without an issue number is refused, and so is one that no longer excuses anything. The gate reads
code and doesn't run it, so it catches drift, not someone set on getting round it. It blocks a merge only
where the repository's CI check is a required one.

## How the layers are kept

The medallion is declared once, in `covenant.yaml`, and nowhere else:

```yaml
raw: {dir: staging, schema: staging, prefix: stg_, materialized: table}
layers:
  intermediate: {dir: intermediate, schema: intermediate, prefix: int_, materialized: view}
  marts: {dir: marts, schema: marts, materialized: table}
```

| Layer | Holds | Written by |
| --- | --- | --- |
| lake (bronze) | the publishers' files, byte for byte, named by their hash | `covenant ingest` |
| staging | those files typed as the contract says; no row dropped | generated |
| intermediate (silver) | one row per thing: latest, joined, derived | generated, or your SQL |
| marts (gold) | what people read, at a declared grain | generated, or your SQL |

Names, order and number of layers are yours. `covenant check` holds every model to them, hand-written
SQL included:

- only the first layer reads the lake;
- no model reads a later layer, and no two models read each other;
- a model sits in its layer's folder, and has a contract where the layer asks for one.

An exception is listed by model name with its reason, and is refused once it excuses nothing.

## What a contract drives

A raw contract names its source and file, and each column's type, keys, `required`, `enum` and rules. A
model contract names its layer and source, and optionally a filter, a grain, a latest-row rule, joins,
and an SQL expression per column. From those covenant writes the dbt model, its enforced column types,
its tests and its documentation. Leave out `source` and you write the SQL yourself, with the contract
still enforced on it.

Contract SQL is parsed before it runs. It may only read declared columns with functions known to give
the same answer twice: no files, no other tables, no `random()`, no `current_date`.

## What a build guarantees

- **Same inputs, same build.** The build id is the hash of the files, contracts, code and versions it
  used. `--rebuild` proves it by building again and comparing every table.
- **Bad data is never served.** A failed `error` rule, or a rule that did not run, holds the build. What
  was being served stays.
- **No silent loss.** If a mart loses over 1% of its rows, or they change with no contract change to
  explain it, the build waits for `--accept-shrink --reason`.
- **Every move is logged.** `covenant rollback BUILD --reason` serves an earlier build, and a build that was
  rolled back does not come back by itself.

A value outside a column's `enum` only warns by default, because publishers add codes. Set
`enum_severity: error` to hold the build instead.

## Keep the lake off this machine

A publisher may never send yesterday's file again, so `remote:` names where copies go:

```yaml
remote:
  store: huggingface            # needs the extra odcs-covenant[huggingface]; the key is HF_TOKEN
  datasets:
    shop-lake-orders: {sources: [shop-orders]}
    shop-lake-records: {files: ["builds/serving_log.jsonl"]}
```

`covenant push` sends what a dataset lacks and `covenant pull` adds what this lake lacks. Every dataset must be
private: a public one is refused, both ways. Nothing is overwritten by a pull, no log is replaced by a shorter one,
and a push from another machine in between is refused. Another store is a class of your own with seven short
methods, `store: package.module:Class` (`covenant/lake/remote.py`).

## Commands

| | |
| --- | --- |
| `covenant init NAME` | start a project |
| `covenant generate` | write the dbt files from the contracts |
| `covenant check` | contracts, layers, products, generated files and skills all agree |
| `covenant versions --base REF` | every changed contract has the version bump its change needs |
| `covenant skills --write` | install or update the odcs-skills |
| `covenant lint` | the code gates above |
| `covenant draft` | a first contract from a publisher's CSVW metadata, to review |
| `covenant ingest SOURCE` | fetch what is missing; `--file` for one fetched by hand |
| `covenant build`, `diff`, `rollback` | build and serve, compare, go back |
| `covenant gate --target DIR` | judge a dbt run you made yourself |
| `covenant push`, `pull` | keep the lake in private datasets off this machine |
| `covenant status` | what is held, missing and served |

Two kinds of source are built in: `file` (CSV, TSV, JSON, JSON lines, Parquet, zipped or not, by period
or from an index page) and `json_api` (paged by link, cursor or offset). Register your own by listing
its module under `adapters:` in `covenant.yaml`. A type may name a manifest class of its own, for a source your
code reads and no contract does. API keys are named in the catalog and read from the
environment; they are never written to the lake, the logs or an error.

## Limits

- DuckDB through dbt-duckdb only.
- ODCS rules of type `text` and `custom` are listed by `covenant generate` and not run.
- `covenant build` needs files covenant ingested. A project that loads its own runs dbt itself, then
  `covenant gate`.
- One build at a time per lake, on one machine (Linux or macOS).

## Licence

Apache-2.0. [NOTICE](NOTICE) credits what came from where.
