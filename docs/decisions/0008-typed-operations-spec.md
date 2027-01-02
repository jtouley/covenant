# Strict formulas: how they are written, refused and switched on

The spec of [ADR 0008](0008-typed-operations.md), approved by the owner on 2 January 2027. Nothing here can be written in a contract yet.

## The one rule that protects today's contracts

A strict formula never gives a value that differs, without saying so, from what the same text gives today. It gives today's value, or it is refused with the spelling to write, or it stops the build. Nothing changes for a project that has not switched.

## How a formula is written

As today: DuckDB's expression syntax, in `expression`, `filter`, the `values` of a source and a rule's body. covenant parses all of it into typed operations and writes the SQL from those. The text itself never reaches the SQL.

A bare spelling is accepted where its meaning cannot matter, and refused where it can. `required: true` on every input, or a constant divisor, settles it without a word.

| intent | write | bare form, refused when it can matter |
|---|---|---|
| join only if all parts are there | `a \|\| b` | |
| join the parts that are there; none: empty | `join_present(', ', a, b)` | `concat_ws`, `concat`, where every part may be empty (none there gives '' today). One `required` part: kept as written |
| greatest or least of those there | `greatest_present(a, b)`, `least_present(a, b)` | `greatest`, `least` over a value that may be empty. All `required`: kept as written |
| greatest only if all are there | `greatest_all(a, b)` | |
| divide; zero divisor gives empty | `a / nullif(b, 0)` | |
| divide; zero divisor stops the build | `a / b` | (today: inf or NaN; now a stop) |
| a part of a text, empty where there is none | `capture(x, 'pattern', 1)`, `part(x, '-', 2)` | `regexp_extract`, `split_part` ('' today) |
| replace all / the first | `regexp_replace(x, p, r, 'g')` / `... , 'first')` | three arguments |
| unreadable value stops / gives empty | `cast(x as T)` / `try_cast(x as T)` | |
| drop a fraction | `round(x)`, `floor(x)`, then cast | a cast to a whole number that would lose one stops the build, judged on the value as written |
| `=`: an empty side is unknown / counts as a value | `=` / `is not distinct from` | |
| range with both ends; an empty end is unknown | `x between lo and hi` | |
| range where an empty end is open | `within_open(x, lo, hi)` | |
| a window with an order | write its frame: `rows between ...` | no frame |
| one row of a group | the words `latest`, `measure: {last: ...}` | `arg_max`, `first`, `any_value` (refused already) |

A tie between rows is settled by a declared order or it stops the build, for one selected value as for a whole row: tied rows that hold the same value give it, and tied rows that differ are refused.

Unchanged because the name already says it: `trim` (spaces only), `coalesce` (`''` counts as there), `case` (first true branch; no `else` is empty), `and`/`or`/`not` (unknown stays unknown), `count`/`sum` (skip empties; no rows give 0 / empty), `round` (half away from zero, as `rounded`).

A lambda (`list_filter(x, lambda v: ...)`) is an operation whose body is read like any formula. The rare functions (similarity of texts and vectors, hashes, JSON paths, formats, padding) are operations too, under their DuckDB names. `error('...')` is the operation that stops. `$setting` stays, typed as the setting is. A call of a project rule is typed by the rule's `arguments` and `returns`.

## What is refused, and what it says

Each refusal names the model, column, line and position, quotes the part, and gives one remedy.

| found | message |
|---|---|
| a function with no operation | `covenant has no operation for median_abs(). Write it from the operations it has, or raise the gap with covenant.` |
| a name that is no column, or is two | `region is a column of both src and hosts. Write src.region.` |
| types that do not meet | `amount is a VARCHAR and 0 a number. Write cast(amount as BIGINT) > 0.` |
| `concat_ws` over values that may be empty | `concat_ws gives '' where nothing is there. Write join_present(), which gives no value.` |
| `greatest` over a value that may be empty | `b may be empty. Write greatest_present(a, b) to pass over it, or greatest_all(a, b) to give no value.` |
| no frame | `this sum() runs over the rows that tie too. Write the frame: rows between unbounded preceding and current row.` |
| an order that can tie | as today: `two rows of X can tie. Add id to order by.` |
| a query inside, `{{ }}`, a second statement | `a formula reads its own row or group. Put this in a model of its own.` |
| a rule body that cannot be read | the same messages, at the macro's file and line. Only recursion and a call to the project's own Python may stay by hand, approved. |

## Switching, and what happens meanwhile

- `covenant.yaml`: `formulas: strict`, one key for the project. Absent means today's reading: the same checks, the same SQL, byte for byte.
- A new project from covenant's template starts with `formulas: strict`.
- `covenant formulas` (a report, changes nothing): for each formula, `reads as today`, `write: <new spelling>` or `refused: <why>`.
- `covenant formulas --fix` writes the spelling that keeps today's value (`concat_ws` becomes `join_present` only with your yes, since `''` becomes empty; otherwise `coalesce(join_present(...), '')`). It writes contracts, not meaning: you read the diff.
- Then set the key, generate, and compare rows old against new on the repository's own data. Investigate every difference before merging. The converter cannot approve itself.
- v0.6.0 repositories upgrade and see no change. The new names (`join_present`, `within_open`, ...) exist only where the key is set.
- The key is a way to migrate, not a second language. All five repositories switch before v0.7.0 is called ready; then strict is how covenant reads, and the key and the old reading are deleted in that release. The old reading is built so that it comes out in one piece, and `covenant formulas` shows what is left in each repository.
- The reader has a hard limit on the text and on the SQL it writes, against runaway expansion. It is a protection, not a style rule. Shared rules get a size limit of their own.

## The only exits

Recursion, and a call to the project's own Python package (ADR 0001, decision 5), each approved. A rare function is not a reason: it gets an operation.

## Operations that the rules of two projects need

| need | written as (DuckDB's name unless said) |
|---|---|
| a number as hex text; pad on the left; repeat a text | `to_hex`, `lpad`, `repeat` |
| change one field of a structure; a map from pairs | `struct_update`, `map_from_entries` |
| a text made safe to stand inside a pattern | `regexp_escape` |
| median of a list | `list_median` |
| replace by an ordered list of pattern and replacement pairs from a project file | `replace_listed(text, 'name')`, covenant's own name; the rule declares `replacements: {name: {file, key}}`. Refused where DuckDB and Python read a pattern differently |

## What it will cost the repositories (counted on today's 3,242 formulas)

Measured with `required: true` read from the contracts: of 108 formulas that join parts (`concat`, `concat_ws`, `array_to_string`), 42 to 46 can have no part at all and need the new spelling; the others keep theirs. Of 22 with `greatest`/`least`, 21 still have a value that may be empty. So the DuckDB names are kept where `required` decides, and the new names are needed all the same.

Upper bounds for the rest: a missing part of a text 49, division 40, a lost fraction 29, replace first 6, unconverted join 6, window frame 5. With the 42 to 46 joins and 21 `greatest`/`least`: about 200 formulas, 6%.

## Settled

A bare `a / b` stops the build on zero, and `nullif(b, 0)` gives an empty result; there is no setting for it. One key for a project: two readings at once would be two meanings again. All 54 operations are in scope, built directly or from others. The new names are `join_present`, `within_open`, `part` and `replace_listed`; `capture` is already a word since #177 and means the same.
