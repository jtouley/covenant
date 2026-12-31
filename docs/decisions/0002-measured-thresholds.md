# One comparison for a measured quality rule

Proposed for [#97](https://github.com/jtouley/covenant/issues/97). The first step depends on
the independent tests in [#120](https://github.com/jtouley/covenant/pull/120).

## Problem

A contract supplied an operator and one or two limits. The reader checked the limits, then
the query for a single load, the dbt test and the Python verdict after a build had to agree
on their meaning. Two lists paired the same ODCS names with SQL signs and Python functions.
Two pieces of code chose between a single comparison and a range by counting the limits.

## Decision

Keep the ODCS 3.2 fields. Read each measured rule into one immutable comparison. Pair each
sign with its Python operation. The operator determines the number of limits. Validate them
and keep their exact values and SQL spelling together. A range excludes both ends.
`mustNotBeBetween` is the complement, so it includes both ends.

The result type of a SQL query can be unknown until the query runs. Keep the existing policy
for comparing a measured FLOAT, DOUBLE or exact number at that point. A missing measurement,
severity and whether a build can be served remain decisions for the check.

## Cost and limits

Each rule keeps one comparison and its rendered limits. The internal check constructor takes
that comparison in place of two separate arguments. Generated SQL and contract files should
stay the same. The tests compare the load, the SQL used by dbt and the verdict after a build.
A malformed range fails while reading the contract.

Column bounds, lists, multiples and bands each need their own tests before adopting this form.
Keep the gate against other number renderers for last, when those callers have moved. This
decision adds no project setting and changes no source or published table.
