# ADR: a shared rule's body is a strict formula

Draft, under [typed operations](0008-typed-operations.md). The owner approved it on 2 January 2027 with the change under
"Limits". Nothing reads `body:` yet.

## Decision

A named rule declares its body as a formula. covenant reads it into the same typed operations as a column's formula and
writes the SQL into a macro of the dbt project that it generates. Names, types, calls and guard stay. `macro:` remains only for an approved exception:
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
## How a change reaches indirect callers

A body, its replacements and its calls all end in the text of the generated macro, and a model calls that macro. So a
caller is affected when a macro it reaches changes, even where the text of its own formula is the same.

| what changes | how it reaches the macro |
| --- | --- |
| the pairs of a replacement list, or their order | written into the macro in the file's order |
| a `$setting`, a project's list among them | the macro asks for its dbt variable by name; the value is not written in |
| a rule that another rule calls | the caller's macro calls the inner rule's macro |

- **Fingerprint of an incremental table:** it already holds a hash of each macro the table's model reaches, followed
  through the macros those call, and of each dbt variable they ask for (`build/decided.py`). So the first and third row
  change the macro's hash and the second the variable's, and the table's rows are worked out again. A table that
  reaches none of them keeps its rows. Editing `covenant.yaml` itself, a body included, still counts for every table,
  as today.
- **Stale output:** `covenant generate --check` compares the generated macro with the body and the files, so a changed or
  reordered list is refused although every formula reads the same. `covenant build` refuses the same way today.
- **A repository that runs dbt itself:** `covenant.build.unchanged` rests on the files of the dbt project, and a
  replacement file stands outside them: without a new generate it would reuse the old result. It is to run the same
  check before it trusts its record, and refuse. Not built. Such a repository also runs `generate --check` in CI.
- **Version report:** `covenant versions` reads contracts, and a changed rule or list changes none, so it says nothing
  of this today and this decision asks for no version bump. The upgrade report of #211, proposed and not built, is
  where it is told: *affected* is every table that reaches a macro that differs between base and head, through other
  rules too, and names the callers it cannot follow (a macro by hand, Python); *changed* is the rows that differ on the
  same inputs. See #159 and #205.

### Tests to add

The project: `name_key` replaces `a` by `b` and then `b` by `c`, from a file, and drops the words of `$skip`;
`display_key` calls `name_key`; an incremental served table calls only `display_key`; `inventory` calls neither.

- `test_a_reordered_replacement_list_reaches_the_caller_of_a_caller`: only the file's order is reversed. `generate
  --check` fails; after generating, the input `a` gives `b` where it gave `c`, and the served table is worked out again.
- `test_a_changed_setting_reaches_the_caller_of_a_caller`: `$skip` changes, no file is regenerated, and the served
  table is worked out again.
- `test_a_changed_list_leaves_an_unrelated_table_as_it_was`: in both cases `inventory`'s model and fingerprint are the
  same and its rows are taken over.
- `test_a_reused_run_refuses_a_stale_rule`: after the order is reversed without a generate, `unchanged` refuses.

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
