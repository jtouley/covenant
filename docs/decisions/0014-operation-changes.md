# ADR: trace changes in operation semantics to published results

Proposed on 2 January 2027 for [#205](https://github.com/jtouley/covenant/issues/205).
Builds on the [decision on typed operations](https://github.com/jtouley/covenant/blob/d97b63bc5f7b4335f5fddd3b11caa20bfa9bfd9e/docs/decisions/0007-typed-operations.md).

## The fault it prevents

An upgrade can change a result on an input absent from every current fixture. A clean replay alone cannot tell an owner which callers are exposed.

## Decision

Treat an observable change in a typed operation as a compatibility event. Record its meaning alongside
the operation definition. Include accepted types, result type and precision, null and empty inputs,
ordering, ties and error behaviour. Use the same definitions for strict formulas, named rules and
derived calculations. Keep the existing build identity and contract version checks.

For an upgrade, compare the old and proposed meanings and trace callers through named rules, helpers,
models and product output ports. Include indirect callers even when the formula text is unchanged.
Use a stable operation identity and a reviewed record of the changed behaviour. A file hash can
identify changed code but cannot say whether a result changed.

Report two answers separately.

1. Which outputs can be affected, why, and which callers or dependencies could not be resolved?
2. Which results actually changed on the same inputs, which boundary cases were exercised, and
   which comparisons could not run?

### Example

A shared ratio rule once returned null on zero and now refuses. A daily report calls it directly.
A weekly export calls it through another named rule. Both are exposed even if only the daily report
has fixtures. Inventory has no dependency.

| Caller | Ordinary replay | Boundary case |
| --- | --- | --- |
| Daily report | Same rows, all denominators positive | 5 divided by 0 changes from null to refusal |
| Weekly export | Inputs missing | Untested |
| Inventory | Outside the dependency path | No ratio obligation |

Where a missing result is intended, make that choice explicit and compare again. Keep a conflicting
tie as a refusal until precedence is declared. A compatibility report cannot authorise a change.

## Consequences and migration

Replay alone misses dormant branches. Dependency analysis alone overstates observed differences.
Keep both kinds of evidence with the versions and input identities used. Exercise direct and nested
calls with an independent expected answer. Record unresolved impact before approving an upgrade.
A required comparison without evidence holds publication.

Use [the existing version workflow](../repositories.md) for affected contracts. Document how to
restore the previous runtime pin and compatible served snapshot together, then repeat the comparison.
Reuse the replay and dependency work in #34, #64, #76 and #159.
