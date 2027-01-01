# ADR: limits that change without a release

Proposed on 1 January 2027, for [#139](https://github.com/jtouley/covenant/issues/139). It counts as decided when the owner merges it.
Nothing of it is built.

## Context

A limit decides when something stops, warns, waits, tries again or is cut short. Changing one today takes a pull request: in
`covenant.yaml` or the catalog where a project can set it, in the library where it can't. A [setting](../models.md#settings)
already keeps a value outside a contract, but that value stands in `dbt_project.yml`, unless the project's own program gives it
to the build.

Few of the numbers have a measurement behind them. Tests show that the loss limit of a served table counts exactly, and none
shows that 1% is the right number. This ADR gives a value a place to say what it rests on. It doesn't make up that evidence.

Two kinds of number stay as they are:

- **Facts** of DuckDB, dbt, a format or arithmetic, such as 38 digits or 2^53.
- **Promises** of a contract, such as a band, `mayLose` or a latency. They are versioned with the contract on purpose.

Two repositories ask for this: [wine-registry#163](https://github.com/jtouley/wine-registry/issues/163), for how much one program
may save, and [coffee-data-tracker#425](https://github.com/jtouley/coffee-data-tracker/issues/425), for the pace of its crawlers.

## Decision

**A project opens a limit by giving a setting a range.** The range is in the repository. The value is not: it comes from a
**revision**, one file that the repository keeps wherever it likes. A limit that no project opens works as today.

In `covenant.yaml`:

```yaml
settings:
  opt_outs_a_build:
    type: INTEGER
    limit: {unit: names, from: 1, to: 50, evidence: "jtouley/coffee-data-tracker#413"}
  shrink_limit:
    type: DOUBLE
    limit: {unit: share, from: 0.005, to: 0.05, evidence: "why these two ends"}
build:
  shrink_limit: $shrink_limit
```

The revision, `limits.yaml`:

```yaml
schema: 1
number: 12
by: owner
at: 2027-01-01T09:14:00Z
reason: more roasters asked to be left out in one week
limits:
  - {key: opt_outs_a_build, value: 25, unit: names, evidence: "jtouley/coffee-data-tracker#413"}
  - {key: shrink_limit, value: 0.01, unit: share, evidence: "why this value"}
```

The numbers in both are examples, and none was measured.

| Word | In `covenant.yaml` | In the revision |
| --- | --- | --- |
| key | the setting's name | the same name |
| value | never | yes |
| unit | yes | the same, or the revision is refused |
| allowed range | `from` and `to`, both included | never |
| evidence | why the range | why this value |

- **Nothing new in contracts.** A contract says `$opt_outs_a_build`, as it can today. So this adds no word to the
  [language](0001-contract-language.md).
- **In `covenant.yaml`,** `build.shrink_limit`, `build.fill_limit` and `build.time_limit_s` may say `$name` at first. Others follow
  when a repository asks. A range has to lie within what covenant accepts there today.
- **One value only.** An opened setting that also stands in `vars:`, or in what a build is given, is refused.

### Who does what

| covenant | The repository |
| --- | --- |
| The schema of the revision, and the words of `limit:` | Which limits are open, and their ranges |
| A loader: the declarations and a file's bytes in, values or a reason out | Where revisions are kept, and their history |
| Example files, each with the outcome a loader must give | Who may publish one |
| `covenant build --limits FILE`, and a check to run before publishing | Fetching the file before a build, and when an app reads it again |

covenant reads a file it is handed and talks to no store.

### What a build uses and writes down

An opened limit is of one of two kinds, by who reads its name. A name that is both is refused.

| | A setting that a contract reads | A gate limit: `shrink_limit`, `fill_limit`, `time_limit_s` |
| --- | --- | --- |
| Who gets the value | dbt, or `takenOut`, as a variable | covenant alone |
| What it can change | the rows of a table, or which lost rows are excused | whether a build is served, or how long dbt may run |
| Build id | part of it, so another value is another build | not part of it |
| An incremental table whose SQL reads it | worked out again | unchanged |

**A setting** reaches dbt as `Staged(vars=...)` gives one today. The generated SQL already asks for it by name, so nothing is
generated again. `takenOut.names` changes no table, but it is a dbt variable today and stays part of the id.

**A gate limit** rebuilds nothing. `covenant.yaml` holds `$shrink_limit` and not the number, so another number leaves the file and
the id as they were. The guard already judges a build each time it is about to serve it, also one that it kept. So a held build is
judged again under the next revision without running dbt. Opening the limit, or changing its range, is an edit of `covenant.yaml`
and so another build, as any edit of that file is today.

Each record holds the values, and the revision's number, hash, `by`, `at` and `reason`:

- A run of dbt writes them in its `manifest.json` and its line of `builds/runs.jsonl`.
- A build that was kept runs no dbt, so neither is written again. Each entry that serves, holds or drafts a build therefore keeps
  them too, in `builds/serving_log.jsonl`. That is the record of what a build was judged by.
- `covenant serve` judges a stored draft by the values in the draft's entry, not by the newest revision.

The screen and `diff.json` say each value that differs from the last one used.

A running build keeps what it read. The next one takes the new revision. A program that stays up calls the loader again, as often as
it chooses, and keeps what it has counted.

### What happens when

"The last values" are those of the newest entry of the serving log that served a build and holds any. A revision is taken whole
or not at all.

| Case | What happens |
| --- | --- |
| The revision is sound | Its values are used |
| A value is out of range, a key is missing or unknown, a unit differs, or the file can't be read | The whole revision is refused; the last values are used, and the build says so |
| Its number is lower than the last one used | The same |
| No file, or the store can't be reached | The last values are used, and the build says so |
| A file is refused, and there are no last values | The build stops |
| No file, and no value was ever published | The default |
| A last value is outside today's range | The build stops |

covenant's defaults stand in one shipped file, `src/covenant/limits.yaml`, with each limit's unit, range and evidence. The limits
move into it in steps, each at today's value: first the loss, fill and time limits of a build and the row drop of a load. Where a
repository has published no value, the default is used, and the build says so. A default never replaces a published value.

### Who changed what, and going back

Each revision says `by`, `at` and `reason`, and the store keeps each one. covenant copies these words and can't tell whether they are
true, so the proof of who wrote it is the store's.

To go back, publish the old values under a new number. History is never rewritten. `covenant rollback` serves an older build and
publishes nothing, and the last values stay as they were.

### Where revisions can live

No new service is needed.

- **coffee** has an admin with sign-in, a database that keeps each version of its rule settings with who, when and why, refuses two
  edits of one version, and can't be rewritten through the admin. It hands the build job an immutable file with its hash. Limits can
  take the same road. The admin doesn't write the lake, so the file goes beside the decisions it already exports.
- **A job on GitHub Actions or a Hugging Face Space** that has the Hub key can read one file in the private dataset the repository
  already has. Each commit keeps the time and the account. Where several people share a key, only `by` tells them apart.

coffee's manual weekly workflow has the Hub key and no access to the admin's files. Unless coffee also writes the revision where it
can read it, that run uses the last values.

## What the values rest on

Measured on 1 January 2027, for the three limits that decide what is served. A step is one table between two published versions
that follow each other. The number is how many steps of ordinary publishing a limit would have held.

| What was measured | Steps | 0.1% | 0.5% | 1% | 2% | 5% | 10% |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **Rows gone or changed** (`shrink_limit`) | | | | | | | |
| [airport-codes](https://github.com/datasets/airport-codes), 86,000 rows | 40 | 1 | 0 | 0 | 0 | 0 | 0 |
| [S&P 500 list](https://github.com/datasets/s-and-p-500-companies), 503 rows | 40 | 34 | 11 | 7 | 7 | 4 | 4 |
| [health-data-registry](https://huggingface.co/datasets/jtouley/health-data-registry), 9 releases | 260 | 5 | 3 | 3 | 3 | 2 | 1 |
| **A column's filled share falls** (`fill_limit`) | | | | | | | |
| airport-codes and S&P 500 | 80 | 0 | 0 | 0 | 0 | 0 | 0 |
| health-data-registry | 348 | 1 | 1 | 1 | 1 | 1 | 1 |
| **A table has fewer rows** (the nearest to `row_drop_refuse_fraction`) | | | | | | | |
| airport-codes | 40 | 0 | 0 | 0 | 0 | 0 | 0 |
| S&P 500 list | 40 | 4 | 0 | 0 | 0 | 0 | 0 |
| health-data-registry | 392 | 0 | 0 | 0 | 0 | 0 | 0 |

- **`shrink_limit`, 1%: how big ordinary change is depends on the table.** A large reference table stays under 0.1% in all but one
  step. In the list of 503 rows a single row is 0.2%, and 4 of its 7 steps over 1% rewrote every value of one column into another
  format and back, which are the steps one wants held. The 3 of health's steps over 1% are publishers revising recent figures.
  The data does not pick 1% over 0.5% or 2%.
- **`fill_limit`, 25%: nothing supports it.** One ordinary fall was large: a column that marks figures as provisional fell by 52% as
  figures became final. The other falls were under 0.1%.
- **`row_drop_refuse_fraction`, 0.5: nothing supports it.** No table here lost more than 0.2% of its rows in a step. These are
  built tables, not the raw loads that ingest compares.

What is known of real losses says more about the size of a table's parts than about a number:

- In coffee-data-tracker, 4 of 1,900 roasters each have more than 1% of the rows of `public_coffee`
  ([ADR 0003](0003-rows-that-had-to-go.md)). So `shrink_limit` 1% does not hold the loss of any one of the others.
- Four stores there went from a full catalog to an empty one
  ([#375](https://github.com/jtouley/coffee-data-tracker/pull/375)). The rows are not given, so which limits would have held it
  can't be told.

What this leaves out: coffee's published dataset can't be read without credentials. The health releases are few, span weeks in
which its code changed too, 44 table steps over 100,000 rows were not compared row by row, and 88 have no key to match rows by.
The columns that say when a run fetched
a document are left out. Counted, they change every row on each load, and 70 or more steps are held at every limit. None of those
contracts marks them with `expectedToChange` today, which a project would have to do.

## What this doesn't protect from

- **A limit loosened without review.** Whoever may publish can go to the loosest end of the range. That is why the range is in the
  repository and changes by pull request. Set it to what you would approve without looking.
- **A bad value inside the range.** It passes. The build names it, and going back is one more revision.
- **A tightening that is refused.** The build goes on with the looser values it had, and only says so.
- **A false `by`.** See above.

## What the issue asks and this can't give

- **Every change at once.** A batch build takes a new revision when it next starts.
- **No redeploy in every program.** One that reads its configuration once has to be changed to read again. wine-registry reads each
  YAML file once. coffee's crawler fixes how many requests run at once when it
  starts.
- **A longer window that counts the past.** wine-registry drops saves older than its longest window, so a longer one counts only what
  is still kept.
- **No pull request at all.** Opening a limit, or widening its range, takes one.
- **A measurement for each value.** Each opened limit needs one, and a test on both sides of it. Most don't exist yet.
- **No number left in the code, at once.** The limits move into covenant's file group by group.

## What it costs

- **A default still stands in** for a limit that nobody published a value for.
- **Two places to look.** The range is in the repository and the value is not.
- **A setting that a contract reads** still makes another build when it changes, and works out again each incremental table whose
  SQL reads it.

## What else was considered

| Instead | Why not |
| --- | --- |
| Values in `vars:`, changed by pull request | That is today |
| An environment variable for each limit | No history, no check of the whole, and a change is a change of the deployment |
| A configuration service, or a table in one cloud | One more thing to run and secure, and the repositories run in different places |
| covenant fetches from the store itself | Storage would move into the library, with its keys |
| The range in the revision | Whoever may publish could widen it |
| A second dictionary of limits beside `settings:` | Two ways to name one value |
| Stop on every refused revision | One typo would stop the weekly release |
| Every opened value in the build id | A gate limit changes no table, and each change would run dbt again |

## Who it touches

Nothing changes for a project that opens no limit. It is a new ability, so it takes a minor version.
