<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/jtouley/covenant/main/assets/mark-dark.svg">
  <img src="https://raw.githubusercontent.com/jtouley/covenant/main/assets/mark-light.svg" height="64" alt="A sheet cut in two along a jagged line; the halves fit.">
</picture>

# covenant

[![CI](https://github.com/jtouley/covenant/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/jtouley/covenant/actions/workflows/ci.yml?query=branch%3Amain)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/jtouley/covenant/badge)](https://scorecard.dev/viewer/?uri=github.com/jtouley/covenant)

**Data contracts in, a tested DuckDB warehouse out.**

You write down what each table holds, once, in a data contract: its columns, types and rules, as
[ODCS](https://github.com/bitol-io/open-data-contract-standard) YAML, an open standard. covenant fetches the files, writes
the [dbt](https://docs.getdbt.com/) project that turns them into tables, runs every rule, and decides whether the new
warehouse replaces the old one.

**Pre-alpha.** Until 1.0 a minor version may ask you to change something; the [changelog](https://github.com/jtouley/covenant/blob/main/CHANGELOG.md) says what.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/jtouley/covenant/main/assets/pipeline-dark.svg">
  <img src="https://raw.githubusercontent.com/jtouley/covenant/main/assets/pipeline-light.svg" alt="covenant pipeline: contracts and sources to build, check, and serve or refuse">
</picture>

## A bad file

A shop's contract says no amount is below 0:

```yaml
- name: amount
  physicalType: DECIMAL(18, 2)
  required: true
  logicalTypeOptions: {minimum: 0}
```

The shop sends January again, now with an amount of -171.27. `covenant build` ends with:

```
Refused: build-c648d2b3… is still served.
  orders.between_amount: Every amount is at least 0. 1 breaks this.
  …
  New: shop-orders 2026-01. If it is a bad file: covenant ingest shop-orders --reject 2026… --reason WHY
```

covenant wrote that test from `minimum: 0`. Whoever reads the warehouse still has the last good build.

![covenant refusing a bad file and rebuilding cleanly](https://raw.githubusercontent.com/jtouley/covenant/main/assets/demo.gif)

## Start

You need [uv](https://docs.astral.sh/uv/) 0.11.32 or later and Git, on Linux or macOS. uv brings Python 3.13.

```sh
mkdir my_project && cd my_project && git init
uvx --from git+https://github.com/jtouley/covenant@v0.5.0 covenant init my_project
uv sync
uv run covenant ingest shop-orders 2026-01 --file sample/2026-01.csv
uv run covenant build
```

That took a made-up shop's orders from its file to sales by day:

| ordered_on | orders | sales |
| --- | --- | --- |
| 2026-01-03 | 2 | 229.24 |
| 2026-01-04 | 1 | 78.15 |
| 2026-01-05 | 1 | 180.83 |

[Builds](https://github.com/jtouley/covenant/blob/main/docs/builds.md) shows how to query it. To see the refusal above, spoil the file:

```sh
sed '4s/171/-171/' sample/2026-01.csv > bad.csv
uv run covenant ingest shop-orders 2026-01 --file bad.csv
uv run covenant build
```

Then replace the shop's files with [your own](https://github.com/jtouley/covenant/blob/main/docs/contracts.md).

## What it does

- **Keeps what publishers send.** Files and JSON API pages are stored byte for byte before anything checks them.
- **Writes the dbt project.** Models, types, tests and docs come from the contracts. Write a model's SQL yourself where
  you need to; its contract still applies.
- **Refuses a bad build.** A broken rule, or more than 1% of a served table's rows gone, leaves the last good build in
  place. Every switch of build is logged and can be undone. A rule can be set to warn instead.
- **Repeats.** A build is named by the hash of all it was made from: files, contracts, code and versions.
- **Copies the lake somewhere private,** on Hugging Face or a store of your own.

## What it is not for

Streams, warehouses other than DuckDB, or multi-machine builds.

- **vs. [datacontract-cli](https://github.com/datacontract/datacontract-cli):** checks tables built elsewhere, across ~20
  databases; covenant builds the tables from contracts and gates serving.
- **vs. plain [dbt](https://docs.getdbt.com/):** you write models and tests by hand and bring ingestion and serving;
  covenant generates the dbt project from ODCS contracts, keeps raw bytes, and moves `LATEST` only when every rule passes.

## Documentation

| Page | Covers |
| --- | --- |
| [Contracts](https://github.com/jtouley/covenant/blob/main/docs/contracts.md) | the four files you write, layers, what is checked |
| [Models](https://github.com/jtouley/covenant/blob/main/docs/models.md) | saying what a table is without SQL |
| [Sources](https://github.com/jtouley/covenant/blob/main/docs/sources.md) | fetching, formats, publishers' terms, bad files |
| [Builds](https://github.com/jtouley/covenant/blob/main/docs/builds.md) | what a build promises, reading it, going back |
| [Copies](https://github.com/jtouley/covenant/blob/main/docs/copies.md) | private copies, other machines, servers |
| [Commands](https://github.com/jtouley/covenant/blob/main/docs/commands.md) | all of them |
| [SQL](https://github.com/jtouley/covenant/blob/main/docs/sql.md) | the forms, and what `covenant lint sql` finds |
| [Several repositories](https://github.com/jtouley/covenant/blob/main/docs/repositories.md) | versions, code checks, what belongs here |
| [Moving a repository](https://github.com/jtouley/covenant/blob/main/docs/migrating.md) | the steps |

[Questions and requests](https://github.com/jtouley/covenant/issues) · [Contributing](https://github.com/jtouley/covenant/blob/main/CONTRIBUTING.md) ·
[Security](https://github.com/jtouley/covenant/blob/main/SECURITY.md) · Apache-2.0, with [credits](https://github.com/jtouley/covenant/blob/main/NOTICE)
