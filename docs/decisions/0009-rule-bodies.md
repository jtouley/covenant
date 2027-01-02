# ADR: a shared rule's body is a strict formula

Draft, under [typed operations](0007-typed-operations.md). The owner approved it on 2 January 2027 with the change under
"Limits". Nothing reads `body:` yet.

## Decision

A named rule declares its body as a formula. covenant reads it into the same typed operations as a column's formula and
writes the SQL. Names, types, calls, guard and fingerprints stay. `macro:` remains only for an approved exception:
recursion, or a call to the project's own Python.

```yaml
rules:
  name_key:
    arguments: {name: VARCHAR}        # the formula calls them so
    returns: VARCHAR
    replacements: {name_steps: {file: ontology/names.yaml, key: steps}}   # only where needed
    body: trim(replace_listed(lower(name), 'name_steps'))
```

- **Replacements from a file:** `replace_listed(text, 'name_steps')`, the pairs in order, each everywhere. A pattern that
  DuckDB or Python cannot read, or would read differently, is refused. A changed file changes the rule.
- **First rule that matches:** `case`. No `else` is empty. Where nothing may fall through, `else error('...')`.
- **Lists of the project** reach a formula as `$setting`.
- **Stale output:** `covenant build` refuses. A repository that runs dbt itself runs `covenant generate --check` in CI,
  and covenant refuses there too where it can (`Unchanged`, `reuse_sql`, app queries). Not built.

## Limits

No rule is pushed into an extra table or an arbitrary split to satisfy a column's limit. Two kinds, both settings with a
default:

- a **hard** limit that protects the machine against runaway expansion;
- a **maintainability** limit that only points at rules worth simplifying, set for shared rules apart from columns and
  backed by measurements of real rules (parts, cases, depth, expanded size, run time). No value is proposed yet.

## What the reader does not yet take

115 rules of three repositories were written out in this form. The reader of `typed-operations` (commit 9dc91ef) took
68 of the 114 bodies it was given and refused 46. Before a repository can switch, each of these needs an operation, a
rule of the reader, or another spelling in the body:

- a list as a `$setting`;
- a pattern that is not a constant (rules that take the pattern as an argument);
- `least_present`, beside `greatest_present`;
- joining the items of a list (`join_present(between, list)` is what it asks for, and an empty list then reads empty);
- a negative whole number as a constant, and some types it cannot infer through lists and maps.
