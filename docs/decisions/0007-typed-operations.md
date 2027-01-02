# ADR: declare each fact once and compile through shared typed operations

Decided on 2 January 2027.

## The fault it prevents

Two rows tie for the latest week. One says 120, provisional. The other says 125, revised.
Choosing a value and a note separately can produce 125, provisional. Both columns have valid types
and the row never existed. Copying that query into a contract leaves the fault intact.

The same problem arises when a project describes a calculation separately in a model, a check and
the code that answers a question. Each copy can give a different meaning to an empty value or a tie.

## Decision

This sets the direction for new work and migration. It changes no accepted syntax or runtime behaviour
on merge. [ADR 0001](0001-contract-language.md) still governs admission of new contract words.
An internal operation needs no corresponding public word.

Use the first form that fully expresses the intent.

1. **Declare the fact once.** Use the pinned Open Data Contract Standard (ODCS) for the data and the
   Open Data Product Standard (ODPS) for the product and its ports. Reference the contract from the
   product. A fact that also affects serving, such as which row is a total, belongs with the data.
2. **Derive what follows.** A declared lower bound gives a check. A rate alone gives neither its
   denominator nor its scale. Require the missing facts before deriving a calculation. A description
   can help a reviewer find a fact. It cannot authorise an inference on its own.
3. **Name a shared rule once.** Compile its declared steps for its callers. Keep domain choices in
   the project. Sharing a rule alone gives no reason to store an intermediate table.
4. **Use a strict formula for a remaining calculation**, even a short one. Parse the whole formula,
   resolve every reference, check types and accept only known operations. Refuse an unknown function,
   ambiguous column or unsupported syntax with its location and a remedy. Never pass unparsed text
   through to SQL.
5. **Keep handwritten project SQL only where these forms fail and the exception is permitted.**
   After the freeze, decision 5 of [ADR 0001](0001-contract-language.md) still limits exceptions to
   recursion or a call to the project’s own Python package. Refuse other unsupported calculations
   and raise the gap with covenant. For a permitted exception, isolate the smallest step and record
   the unsupported behaviour, alternatives tried, tests and owner approval. Revisit approval when
   the step or a helper it relies on changes. The existing [SQL gates](../sql.md) still apply.

### One meaning for each operation

Declarations, named rules and formulas compile to the same typed operations. The backend writes SQL.
For example, in `(current - previous) / previous` the subtraction and division follow the same type,
null and zero-divisor rules as a derived change measure. A formula is still a decision someone maintains.

Define each operation's input and result types and applicable behaviour for nulls, empty values,
ordering, ties and errors in one place. Where intent matters, require an explicit choice or refuse.
For latest, select the whole eligible row. Reject unresolved conflicting ties. A declared precedence
must resolve the conflict even after input reordering. The last week observed and the week of the last
published number may legitimately require separate selections.

### Check the result independently

Use native ODCS constraints and library checks first. For an extra assertion that only serves validation,
ODCS 3.2.0 allows a structured `implementation` under `type: custom` with `engine: covenant`.
covenant must validate its contents. Other engines cannot assume they understand them.

Derive preservation checks from what an operation may change. For a rename, compare corresponding
source and output rows in both directions, including multiplicity. Dropping one row and repeating
another defeats a count check. For latest, verify the selected values occur together in an eligible
source row and that no eligible row outranks it. Use the original inputs and an independent comparison.
Replaying the same generated expression can repeat its mistake.

Keep independent assertions. Missing evidence never counts as a pass. A required guarantee that cannot
be checked blocks the build. An empirical expectation can warn. Source comparison cannot establish
that a publisher supplied the right value.

## Consequences and migration

A free SQL fragment is convenient but can bypass type and policy checks. Giving each SQL operation its
own configuration key makes authors restate the calculation. A shared compiler costs more to test because
a change can reach every caller.

Review conversions against the old result and independent examples, including nulls, ties, reordered
inputs and a dropped row replaced by a duplicate. Investigate differences, including unstable old results,
before switching. A converter cannot approve its own output. For new sources use known answers and
planted faults. Retire an old check only after showing its replacement catches the faults it protected
against. Report separately which author decisions disappeared, which changed spelling and which still
need an exception.
