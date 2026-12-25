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

`covenant generate` writes `transform/models/` and `transform/macros/covenant/`; never edit those.
`lake/` holds the publishers' files and every build, and stays out of Git.

To add a source: a catalog file, a contract for it, then `covenant generate` and `covenant ingest`.
Before a pull request: `covenant check` and `covenant versions --base origin/main`.
