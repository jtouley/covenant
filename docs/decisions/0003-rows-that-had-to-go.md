# ADR: rows that were taken out on purpose

Proposed on 1 January 2027, for [#118](https://github.com/jtouley/covenant/issues/118). It counts as decided when the owner merges it.
ADR 0002 is the one on [measured limits](https://github.com/jtouley/covenant/issues/79), still in review.

## Context

A build is held when a served table loses more than 1% of the rows it had. That protects people from a load that quietly lost data. It
can't tell that loss from one that was asked for, such as a shop that asks to be left out of a public dataset.

In coffee-data-tracker's release of 22 December 2026, 4 of the 1,900 roasters each have more than 1% of the rows of `public_coffee`,
and 8 have more than 1% of `public_price_event`. Leaving out 20 in one week passes the limit for `public_roaster`. Each time the
build would be held, and **the shop would stay public until a person serves the build by hand**.

Today's words can't say it. `mayLose` with a higher limit lets the same number of rows vanish by accident, every week and for everybody.

**The freeze.** [ADR 0001](0001-contract-language.md#decision) asks for three models in two repositories before there is a new word,
and always allows mending a privacy problem. This is one: a request to be left out is carried out late.

## Decision

A new word on a served table, `takenOut`:

```yaml
customProperties:
  - property: takenOut
    value:
      list: int_opted_out               # the model that names who was taken out, one or more rows each
      on: {roaster_id: roaster_id}      # the list's column: this table's column
      names: $opt_outs_a_build          # a number or a setting; more names than this in one build excuse nothing
      reason: a roaster may ask to be left out, and then none of its rows is published
```

**A lost row is excused only if all of this holds.** Otherwise it counts as lost, as it does today.

1. Its primary key is in the build in use and not in the new one. A table without a primary key can't have the word.
2. Its name is in the list, in the new build's own copy of it.
3. The new table holds no row of that name. If some are left, nobody was taken out, so the rows that went are a loss.
4. No more names than `names` took rows out of this table in this build. Above that, none is excused.
5. The new table isn't empty.

**How many may go is a number or a [setting](../models.md#settings).** A setting gets its value from the program that makes the build, so
the owner can change it, or have it worked out from the requests on record, without a new contract. It is the value that dbt's `var()`
gives a model of the project, whether or not a model asks for it. The build writes it into its manifest and is judged by that, since
the project's files may say something else by the time a draft is served. Where the build wrote down no whole number of 0 or more that
the setting's type holds, nothing is excused.

**The limit stays as it is, for the rows that are left to judge.** With 1,000 rows, 300 of them taken out and 8 others lost, the build
is judged as if the table had held 700: 8 of 700 is 1.1%, so it is held. Measured against 1,000 it would be 0.8%, and a large
request would hide a small loss. Rows that hold other values are judged against those 700 too.

**What can't be looked up excuses nothing.** That is so if the list isn't in the new build, if either column is missing or of another
type, or if a key stands twice. The message then says why.

**The record tells it.** The build's `diff.json`, its screen, `covenant diff` and the serving log give the rows taken out, the number
of names and the reason, also when they are few. They never give the names.

## What this doesn't protect from

- **A wrong name in the list.** covenant sees that a name is there, not that somebody asked. Up to `names` wrong names would pass. So
  the list should come straight from the record of requests, and `names` should be near the most that one week can bring.
- **A change to a row that stays.** An average over all shops moves when one leaves. That counts as changed, against `mayChange`.
- **A column that only those who left had filled.** It holds nothing now, and the build is held for that unless the column says
  `mayEmpty`.
- **A table without the name in a column of its own.** Nothing in it is excused.

## What else was considered

| Instead | Why not |
| --- | --- |
| A higher `mayLose` | It lets accidental losses through, all the time |
| Accepting each such build by hand | That is today, and the shop stays public until somebody does |
| Comparing with the old build after leaving the names out of it | The same sum, but the record would no longer tell that rows went |
| Excusing whatever a changed list or contract explains | A faulty list could then empty most of a table |
| No cap on the names | A fault that marks everybody would be served |
| A condition in SQL in place of a list | Free SQL can name any row, and the list couldn't be counted or checked by itself |
| No key needed, by counting rows for each name | New rows of others could then hide lost ones |

## Who it touches

Nothing changes for a table without the word. It comes with the repairs of v0.5.1, though a new word is for a minor version by
rights: what passed still passes, no generated file changes for it, and until it is there an opt-out waits for somebody to serve a
build by hand. The word is no part of how a table is made, so a contract that takes it needs only a patch version.
