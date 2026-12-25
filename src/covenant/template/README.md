# __NAME__

Data contracts in, a tested warehouse out, with [covenant](https://github.com/jtouley/covenant).
The example loads a made-up shop's orders and serves sales by day.

```sh
uv sync
uv run covenant ingest shop-orders 2026-01 --file sample/2026-01.csv
uv run covenant build
uv run covenant status
```

| You edit | For |
| --- | --- |
| `covenant.yaml` | the layers, once: their folder, schema and materialization |
| `catalog/*.yaml` | where each source is and how it is read |
| `contracts/*.odcs.yaml` | each raw table: columns, types, rules |
| `contracts/models/*.odcs.yaml` | each model: its layer, its source, its SQL expressions, its rules |
| `products/*.odps.yaml` | which tables are promised to whom |

`uv run covenant generate` writes `transform/macros/covenant/` and the files under `transform/models/` that say
so in their first line; never edit those. A model whose contract names no `source` is yours to write there.
`lake/` holds the publishers' files and every build, and stays out of Git.

To add a source: a catalog file, a contract for it, then `uv run covenant generate` and
`uv run covenant ingest`. Before a pull request: `uv run covenant lint`. `uv run pre-commit install` runs it on
every commit; the copy-paste check needs Node 18 or later.

Dependabot opens a pull request for each release of covenant, whose
[CHANGELOG](https://github.com/jtouley/covenant/blob/main/CHANGELOG.md) says what it asks of you. After one that changes
generated files, run `uv run covenant generate`.
