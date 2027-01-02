- `covenant check` now asks for `synonyms` on each table with a `context` and each column that is a `measure` or `dimension`, in
  contracts of ODCS v3.2.0. It reports one name given to two tables or two columns, and a synonym that is the thing's own name.
- A finding is an error in a contract that is new or changed since the base branch, and a warning in the rest. Where the base
  can't be read and there is a finding, the check fails. `sql: {levels: {synonyms: warn}}` in `covenant.yaml` makes all of them
  warnings.
