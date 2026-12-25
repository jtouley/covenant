# __NAME__ working agreement

This project builds with [covenant](https://github.com/jtouley/covenant), the library it shares with other
repositories. What is this project's own: contracts, `covenant.yaml`, SQL in a layer's folder, and adapter types
for publishers only it reads.

1. **Change a contract, then run `covenant generate`.** Never edit a generated file.
2. **What covenant lacks is an issue in jtouley/covenant, not code here.** That covers a rule type, a generator
   feature, a file format, a build or CI step. If the work can't wait, list the file under `workarounds:` in
   `covenant.yaml` with the issue's number; the `boundary` gate asks for it.
3. **Versions come from covenant.** Never pin dbt, DuckDB or a development tool here.
4. Synthetic data only in Git. No lake files, keys or contact details.

Before a push: `uv run pre-commit run --all-files`.
