# ADR: decide which rows may leave a served table

Proposed on 2 January 2027 for [#200](https://github.com/jtouley/covenant/issues/200).
Builds on the [decision on typed operations](https://github.com/jtouley/covenant/blob/d97b63bc5f7b4335f5fddd3b11caa20bfa9bfd9e/docs/decisions/0007-typed-operations.md).

## The fault it prevents

A rolling window can lose a third of its rows legitimately. A missing row in a history of 1,000 can pass a 1% limit.

## Decision

Compare the candidate with the snapshot in use when it is published. Check which identities may leave
before judging how many left. Within a build, keep comparing each transformation with its inputs.
The two comparisons answer different questions.

Derive a retention obligation only from an explicit promise and a stable key at the declared grain.
Use the key, multiplicity and protected values. A primary key alone says nothing about retention.
A date column alone says nothing about expiry.

| Promise | What the comparison must establish |
| --- | --- |
| Append-only history | Each earlier row survives exactly once with its original values. |
| Rolling window | A row may expire only outside the interval computed from the declared reporting period, calendar and endpoints. |
| Revisable history | A correction is allowed only where the declared policy covers it and the required evidence is present. |

For a three-day inclusive window ending 4 January, the earlier rows are 1, 2 and 3 January.
Only 1 January may expire. Two copies of 4 January cannot cover a missing 2 January.
A replay in February uses the same reporting date. Check new-period completeness separately.

Apply [required removals](0003-rows-that-had-to-go.md) first. Keep their evidence separate from
expiry. Record allowed departures by reason and apply the existing [loss and change limits](../builds.md)
to the remaining unexplained differences using the existing baseline convention. A volume override
cannot waive a required identity check. A table without a retention promise keeps the existing guards.

## Consequences and migration

On the first publication, record that there is no prior snapshot. For a required comparison, a missing
expected baseline, key or cutoff is insufficient evidence and holds publication. Recheck against the
current snapshot after rollback or a competing switch. Respect privacy restrictions in diagnostics.

A lower global percentage would still miss substitutions and hold valid expiry. Comparing identities
costs an extra read. Measure that cost and replay the window above, a correction and an opt-out before
enabling a new promise. Review changes to the policy alongside the rows they would admit.
Any new contract word follows [ADR 0001](0001-contract-language.md).
