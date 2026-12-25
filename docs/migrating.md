# Moving a repository to covenant

`compat/` holds a `covenant.yaml` for each of the four repositories, and `compat/check.py` compares what
covenant generates with what each has committed. On each one's `main` of 25 December 2026:

| Repository | Result |
| --- | --- |
| QuantFlux | 34 tables; all 69 generated files the same, apart from the header line, the plugin's name and one test argument |
| wine-registry | 22 tables; 10 base models the same; all 394 enforced column types the same |
| coffee-data-tracker | 18 tables; 18 base and 9 staging models the same; 62 `text` and `custom` rules not run |
| health-data-registry | 281 contracts load and their SQL passes the guard; **models not generated**; 160 dbt-expectations rules not run |

"The same" compares parsed SQL. It is not a build on the real lake, which has not been tried for any of
them. Do that on a copy before the pull request merges.

## The steps

0. Take the shared environment: depend on `odcs-covenant`, put `odcs-covenant[dev]` in the dev group, and
   remove the repository's own dbt, DuckDB, pyarrow, ruff, pytest, mypy, pre-commit and complexipy lines. Set
   `.python-version` and `requires-python` to 3.13, and use covenant's setup action in CI.
   Add `[tool.uv] exclude-dependencies = ["dbt-core-experimental-parser"]`, which uv reads from the root project only.
1. Start `covenant.yaml` from `compat/<repository>.yaml`. That file holds only what `compat/check.py` needs, so add what
   the repository also has: its adapters, source model, `remote:`, `ingest:` and `build:` settings.
2. `covenant generate --adopt` replaces the files the old generator wrote. Read the diff: it should be
   headers and tests, not SQL.
3. Replace the repository's own lint scripts with `covenant lint`: one local hook in
   `.pre-commit-config.yaml` (copy covenant's), and covenant's lint action in CI. It needs a `.jscpd.json` and the two
   baselines, `.sprawl-baseline.json` and `.jscpd-baseline.json`; copy the template's where there are none, then
   `covenant lint --accept-new` records what is there today. The `openssf` gate asks for a `SECURITY.md`, a
   `dependabot.yml` and the CodeQL and Scorecard workflows; the template has each.
4. Delete the modules covenant replaces. Before each goes, find where its rules, commands and tests now live.
5. Build old and new from the same inputs and compare the tables.
6. Clear `layer_exceptions` over time. Each names a model that reads a later layer, or reads the lake outside the first.

## Each repository

**QuantFlux** first; it is the closest. covenant replaces its contract, generation, quality, guard, lake,
backup and build modules, about 4,800 lines. Its catalog files stay as they are: its adapter types
(`massive`, `alpaca`, `fred`, `sec_dataset`, `https_json`) are registered with covenant, and its own catalog
fields are a `source_model`. covenant reads its load manifests, and its builds from before a build's
id was a hash. The SEC documents and FRED series, which its own code reads and no contract does, keep manifests
of their own (`AdapterType.manifest`).
`quantflux_exec` is not touched.

**wine-registry** and **coffee-data-tracker** load their own files, so they take contracts, generation,
layers, versions and skills now, and keep their dbt run with `covenant gate` after it. Moving their
fetching to `covenant ingest` is a later, separate step. coffee-data-tracker's marts have no contracts yet;
once they do, add `marts` and `public` to `contracted_layers`.

**health-data-registry** last. It can use the version check and the skills today, and the contract checks once
`covenant generate` has written its macros. Its
generator (about 4,800 lines) does much that covenant does not: crosswalks, footnotes and flags,
place matching, suppression. Its 123 catalog files have their own shape. Move those one feature at a time,
each generalised here first, and after its open pull requests on those files are merged.
