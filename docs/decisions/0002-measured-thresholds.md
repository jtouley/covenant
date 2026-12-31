# One numeric policy for contract checks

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

This decision adds no project setting and changes no source or published table.

## Column bounds

Keep the checked SQL predicate and the dbt argument on the same immutable column limit.
The generator reads the cached limits on the column. It no longer opens the contract a
second time to choose how to spell a number. Only inclusive numeric bounds use dbt's
generic range test. Exclusive bounds remain separate predicates. A multiple uses the
same exact decimal formatter as other written values.

Order a measured range using the decimal values of its two SQL literals. Comparing
a Python float with an integer directly could accept an inverted range near 1e23
or reject a valid one. This changes which contracts pass validation there.

## Lists, multiples and history

The column keeps the prepared list by spelling and purpose for its own lifetime. Validation,
the count and the query for broken rows share that list. Missing codes need their own
entry because a code the column cannot hold never matches. Reject unsupported numeric
missing codes while reading the contract. A list uses the widest whole and fractional
parts across its entries and the column. A multiple uses the smallest exact step the
column can represent. The SQL renderer and the precision checks live in thresholds.py.

A table keeps the bands it has checked. Each factor carries its width and the two
same-scale SQL literals used on opposite sides of a comparison. Check the input width
before multiplying in a local decimal context. The type of a window over prior builds
still depends on the measurements in that window and is checked at runtime.

This costs one cached entry per distinct list and one prepared band per rule. It removes
repeated list conversion in the quality checks and repeated factor formatting in bands.
The mutation job follows the moved functions.

## Measures and enforcement

A latency promise keeps the same comparison as a measured rule. This removes a conversion
to DOUBLE that lost large whole limits. A measure's `where` keeps the spelling of an
integer after checking its width. Fixed values still have to round-trip through their
declared type. A quantile position is a DOUBLE argument to DuckDB.

Run `covenant lint numbers` to check the Python source. The default lint run includes it.
Use thresholds.py for contract decisions and sqltext.py for primitive SQL spelling.
The gate follows known contract fields, local assignments and iteration into conversions
and SQL casts. It leaves observations and already prepared predicates alone. New contract
keys need coverage in the gate. Dynamic lookups and values passed between functions
under unrelated names still require review and the independent comparison tests in #92.
