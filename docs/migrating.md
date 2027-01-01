# Moving a repository to covenant

QuantFlux and wine-registry are moved in [QuantFlux#7](https://github.com/jtouley/QuantFlux/pull/7) and
[wine-registry#52](https://github.com/jtouley/wine-registry/pull/52), each of which says what was compared and how.

For the two that have not moved, `compat/` holds a `covenant.yaml`, and `compat/check.py --checkouts DIR` compares what
covenant generates with what each has committed:

| Repository | Commit | Result |
| --- | --- | --- |
| coffee-data-tracker | `7958800` | 18 tables; 18 base models the same; its views become contracts when it moves; 62 `text` and `custom` rules not run |
| health-data-registry | `5969ff8` | **not read**: its `transform/profiles.yml` leaves the time zone to the machine that builds |

"The same" compares parsed SQL, less two things: a model's `config()`, and the columns covenant adds to an order so that
rows that tie come out alike in every build. It is not a build on the real lake. Do that on a copy before the pull
request merges.

## The steps

0. Take the shared environment: depend on `odcs-covenant`, put `odcs-covenant[dev]` in the dev group, and
   remove the repository's own dbt, DuckDB, pyarrow, ruff, pytest, mypy, pre-commit and complexipy lines. Set
   `.python-version` and `requires-python` to 3.13, and use covenant's setup action in CI.
   Add `[tool.uv] exclude-dependencies = ["dbt-core-experimental-parser"]`, which uv reads from the root project only.
1. Start `covenant.yaml` from the one that `covenant init` writes in an empty folder, or for the two above from
   `compat/<repository>.yaml`. That file holds only what `compat/check.py` needs, so add what
   the repository also has: its adapters, source model, `remote:`, `ingest:` and `build:` settings.
2. `covenant generate --adopt` replaces the files the old generator wrote. Read the diff. Beside headers and tests, SQL
   changes in three places: a date with a year of two digits is no longer read, rows that tie in a `latest` are decided by
   their other columns, and with `read: typed` a cast that would change a whole number, a day, a flag, a time or its zone stops the build.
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
layers, versions and skills first, and keep their dbt run with `covenant gate` after it. Next, covenant can
[build the files they name](builds.md#a-project-that-loads-its-own-data). Moving their fetching to `covenant ingest` is a
later, separate step. coffee-data-tracker's marts have no contracts yet;
once they do, add `marts` and `public` to `contracted_layers`.

**health-data-registry** last. `covenant versions` reads its contracts with `compat/health-data-registry.yaml` as
its `covenant.yaml`, and can run beside that repository's own version check, which stays the gate
([health-data-registry#1364](https://github.com/jtouley/health-data-registry/pull/1364) sets it up that way, as advice
only). Where that repository has a `covenant.yaml` of its own, as #1364 gives it, its run reads the word list there and
not the one in `compat/`. The two checks are not equivalent:

- covenant accepts any bump at least as large as the change needs; that check refuses one the change's class does not
  allow, such as a minor bump for a changed description.
- covenant refuses every deletion and rename of a contract; that check refuses only some.
- covenant refuses a custom property that `custom_properties` does not list; that check has no such list.
- Only that check covers its earlier contract texts, owner decisions and hub-served rules, and requires a change to the
  change-class config to come alone.

It does not use covenant's skills. The contract checks can follow once `covenant generate` has written its macros. Its
generator (about 4,800 lines) does much that covenant does not: crosswalks, footnotes and flags,
place matching, suppression. Its 123 catalog files have their own shape. Move those one feature at a time,
each generalised here first, and after its open pull requests on those files are merged.
