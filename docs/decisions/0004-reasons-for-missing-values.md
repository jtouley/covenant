# ADR: a missing value keeps its reason

Proposed on 1 January 2027. It counts as decided when the owner merges it. 0002 and 0003 are in open pull requests.

## The fault it prevents

A publisher that withholds a figure writes a code in its place: `S` for suppressed, `U` for unavailable. covenant reads such a code as
missing (`missingCodes`) and forgets which one it was. From there a withheld count, a place that doesn't report and an empty cell look the
same, and a total skips all three. Tried with v0.5.0, in a project whose contracts let an amount be missing: of a day with two orders, one
of them withheld, `sum` gave the amount of the other as the day's sales. Nothing said that a part was missing.

health-data-registry keeps the reason from the raw file to the published table. covenant has to do so before health can move.

## Decision

One new word, `reasonFor`, on a text column. It names the column whose missing values it explains, or a list
of them.

```yaml
- name: cases
  physicalType: BIGINT
- name: cases_why
  physicalType: VARCHAR
  enum:                                   # the standard's own field for a code and its meaning
  - {value: S, label: suppressed}
  - {value: U, label: unavailable}
  customProperties:
  - {property: reasonFor, value: cases}
```

| Where | What covenant does |
| --- | --- |
| **The publisher's file** | Both columns read the cell of `cases`. A code of the `enum` leaves `cases` missing and stands in `cases_why`. So `missingCodes` is not said as well. |
| **An empty cell** | Both stay empty. Nobody gave a reason, and covenant makes none up. |
| **In a number, a date or a time, a text without a digit that is not in the list,** such as a new code | `cases` is missing, `cases_why` holds the text as it was sent, and the check of the `enum` tells of it: a warning, or a held build where `enum_severity` is `error`. |
| **Any other text that is no value,** such as `1,005` or `<5`, and any unlisted text for another type, such as a BOOLEAN, a list, an object or JSON | Refused, as today, since it may be a value. With `tolerateUnreadable` and its reason it is kept in `cases_why` too. |
| **A later table that is made from `cases`,** taken as it is, mapped or in an `expression` | It takes `cases_why` too, or names it under `leavesOut`. Else the contract is refused. The same goes for a column that a join brings. |
| **What is worked out of `cases`,** such as a rate | The table takes the reason too, and the column says one of two things. It may be missing with that reason: `reasonFor: [cases, rate]`. Or it is never missing: `required: true`, which each build checks, and nothing more is asked of it. |
| **What is made from a column that is never missing, from a count, or from a measure that says `has cases`** | Needs no reason: these are said to be of the known values. So does a later table that reads such a column. |
| **A fixed `default`** on `cases`, or on what is made from it | Refused, since a withheld figure would become a number |
| **A key that finds another row:** `matching`, `joins`, `asofJoin` and a declared foreign key | What is taken from that row, or asked of it, is worked out of the key as above. Where the key is withheld, no row is found, which looks the same as no match. |
| **The rows that are served now,** as a source | They keep their reasons too |
| **A `measure` of `cases`,** such as its sum, average or largest | Refused, unless its `where` says `has cases`. Whoever adds up only what is known says so. |
| **A text column**, such as a place whose name is withheld | The same. Any text that is not in the list is a value. |
| **Every table with both** | A row that holds a value and a reason fails the build |

A figure that somebody may take for a total then looks like this, with words that exist:

```yaml
- name: known_cases
  customProperties:
  - {property: measure, value: {sum: cases, where: [has cases]}}
- name: places_withheld
  customProperties:
  - {property: measure, value: {count: rows, where: [has cases_why]}}
```

A publisher may have a column of its own for it, and that may also say that a figure *was* published (`Not Suppressed`). Then the word goes
on the column of the first table after it, whose `mapped` turns such a code into nothing.


**Why a new code doesn't stop the load.** CDC's [vaccination coverage for flu](https://data.cdc.gov/d/vh55-3he6) was built both ways on
1 January 2027. Of its 252,501 rows, 108 hold `NR â€`, a code whose mark was garbled by the publisher and which no list has. When any unlisted
text stopped the load, those 108 kept the other 252,393 from being served. Now the build is served with a warning, and every value and
reason is equal to what health-data-registry's own SQL gives. A figure in another form still stops it: taken for a reason, it would be
a number that is there and that nobody sees.

## Does it meet the freeze

[ADR 0001](0001-contract-language.md) asks for ten models in one repository that today's words can't describe. Counted in health's
contracts on 1 January 2027:

| What | How many |
| --- | --- |
| Sources with a column that explains another | 62 of 186 |
| Such columns | 139: 47 read the same cell as their value, 92 a cell of their own |
| Published tables that say per row whether a figure was published | 135 of 224, in 296 columns |
| Values that a table takes from such a source | 138, and every one brings its reason or its status |

Today's words can *write* the reason, as a second column that reads the same cell, and a `CASE` in each table. They can't hold a table to
it. In health that `CASE` stands 263 times beside a value. coffee, wine and QuantFlux have no such codes, so nothing changes for them.

The standard has no field for it. `enum` has the codes with their meanings, and is used. `missingValues` of a quality rule counts codes
and doesn't keep them.

## What it doesn't protect from

- **What an `expression` does with the gap.** A table whose SQL reads `cases` has to take the reason as well, and `coalesce(cases, 0)` still
  makes a number of a withheld one. Where that column is one the reason names, the check that no row holds both fails the build. Nor is a `filter` judged, or a `where` that asks for one value: both pass over what is missing.
- **A model whose SQL is written by hand, or whose rows a function gives** (`transform`). It has the check that no row holds both, and
  nothing else.
- **The other side of a match.** Where the key in the other table is the one that is withheld, its row matches nothing.
- **What a required column holds where a value is withheld.** `coalesce(cases, 1)`, the `false` of a `matching` or a `default` of a join
  stands there like any other value. The reason beside it says that the value or the key was withheld, and a later table that takes that
  column alone doesn't see it.
- **A key that only a `filter`, `pairs` or a `matching` of the whole table reads.** A row with a withheld one is passed over.
- **A reason that is wrong at the publisher.** covenant keeps what was sent.
- **Working a withheld figure out** from a total and its other parts. What may be added up, and next to what, is a decision of its own.
- **A note on a figure that was published,** such as "fewer than 10 samples". That is no reason for a missing value. It stays a column
  with an `enum`, as today.

## Alternatives considered

| Alternative | Why not |
| --- | --- |
| A status column that covenant writes, as health has | It says in a sentence what `cases`, `cases_why` and the `enum` say already. 108 of the 296 say only that the cell was empty. Health can still write one with an `expression`. |
| One column that holds the figure and the code, as an object | Every reader would have to take it apart, and the standard's rules for a number wouldn't apply |
| Codes with a meaning inside `missingCodes` | The meanings would stand outside the standard, and the reason would still have no column |
| A reason of covenant's own for an empty cell | It could be the publisher's code for something else, and it claims what nobody said |
| A total is missing as soon as one part is | Safe, but in many tables no total would be left. So the contract has to say it, either way. |
| A list of reasons that covenant knows, the same for all | Publishers differ: one code means "no cases" at one and "not reported" at another. The rule is covenant's, the meaning is the repository's. |

## Cost

- A contract gets one column more for each value with codes. In health those columns exist.
- A table that is made from such a value and leaves the reason out is refused when the word arrives below it. That is the point, and
  `leavesOut` is the way out.
- Should more than one reason stand in one cell, such as `S*`, it is a code of its own in the list.
- It needs no other part of v0.6.0. Limits and numbers in rules ([#97](https://github.com/jtouley/covenant/issues/97)) are not touched.

## Done when

- Each row of the first table has a test, and so has each way around it that the review finds.
- Three of health's sources are read by both, from the same files: `cdc_heptracker` (codes in the cell), `cdc_atlasplus_sti` (a column of
  its own) and `cdc_lyme_county` (a withheld place). Every value and every reason is the same, or the difference is explained.
