# Commands

Run each with `uv run`; `--help` has the options.

| | |
| --- | --- |
| `covenant init NAME` | start a project in this folder: all of it, or nothing where a file is in the way |
| `covenant draft` | print a first contract from a publisher's CSVW metadata, to review |
| `covenant generate` | write the dbt files from the contracts |
| `covenant check` | versions, contracts, catalog, layers, products, generated files and skills all agree |
| `covenant versions --base REF` | every changed contract has the [version bump](repositories.md#version-bumps) its change needs |
| `covenant skills --write` | install or update the skills for coding agents: [covenant-review](repositories.md#a-review) and the [odcs-skills](https://github.com/jtouley/odcs-skills) |
| `covenant test` | [the tests of what changed](repositories.md#the-tests-of-a-change), or every test; `--list` only names them |
| `covenant lint` | the [code checks](repositories.md#the-same-checks); `covenant lint ruff types` runs only those |
| `covenant ingest SOURCE` | fetch what is missing; `PERIOD --file F` for one fetched by hand |
| `covenant build`, `diff`, `rollback` | build and serve, compare two builds, go back |
| `covenant serve BUILD` | serve a [draft](builds.md#a-draft) or a held build; `serve LATEST` writes the exports once more |
| `covenant gate --target DIR --warehouse FILE` | judge a dbt run you made yourself; it serves nothing and logs nothing. Without the file, or `COVENANT_WAREHOUSE`, some tests that [never looked](builds.md#a-test-that-passed-without-looking) go unseen |
| `covenant push`, `pull` | keep the lake in [private datasets](copies.md#a-private-copy) off this machine |
| `covenant status` | what is held, missing and served; with `--check`, exits 1 on a problem |
