# ADR: decide what evidence a build needs before publication

Proposed on 2 January 2027 for [#203](https://github.com/jtouley/covenant/issues/203) and [#204](https://github.com/jtouley/covenant/issues/204).
Builds on the [decision on typed operations](https://github.com/jtouley/covenant/blob/d97b63bc5f7b4335f5fddd3b11caa20bfa9bfd9e/docs/decisions/0007-typed-operations.md).

## The fault it prevents

A comparison can pass for doubled rows while loss is still unknown. A swapped column can survive both the generator and its own checks.

## Decision

Before executing a build, derive the obligations of each output from its contract and the operations
that produce it. Record what each obligation covers, why it applies and whether it is required or
advisory. A missing implementation cannot quietly reduce a required guarantee to a warning.

For each obligation, keep one outcome in the build record and show it in the publication decision.

| Outcome | Evidence | Effect on a required guarantee |
| --- | --- | --- |
| Passed | The comparison ran over the required scope and held. | Allows publication. |
| Failed | A counterexample exists. | Holds publication. |
| Does not apply | A declared prerequisite is demonstrably false. | Record why the obligation is absent. |
| Insufficient evidence | Required inputs or coverage are missing. | Holds publication. |

An advisory finding is visible and cannot supply a required pass. Preserve execution errors as errors
with their cause. An empty input can prove equality of two empty sets. It cannot prove a required total
exists. A comparison that cannot establish applicability has insufficient evidence.

### Two tests of different claims

- Compare the output to its inputs independently of the SQL generator. For a join, check loss and
  duplication separately. If only duplication can be checked, a required loss check still holds the
  build. Keep the prior build served.
- Check the declaration itself with expected answers written independently. Suppose areas A and B
  report 43 and 17 this year and 35 and 25 last year. Both totals are 60. Swapping the columns can
  pass every comparison derived from the wrong binding. Expected rows A = 43 and B = 17 catch it.

Record coverage by published result and by source. Link an external reference to the period and
population it covers. A publisher total verifies that total alone. Protect private inputs in reports.

## Consequences and migration

A single green status for a partially checked table hides gaps. Requiring every conceivable check
would block legitimate transformations. Inventory existing obligations and uncovered outputs before
rollout. Show missing independent examples and external references as coverage gaps. Make them blocking
where a contract or release policy requires them. Preserve existing blocking checks throughout.

Exercise a partial join, a missing baseline, a failed query and a deliberately wrong binding in a
held-out fixture. Verify the report and served pointer together. See #195 for the source comparison.
