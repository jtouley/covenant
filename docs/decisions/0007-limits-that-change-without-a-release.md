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

**A project opens a limit by giving it a range**, under `limits:` in `covenant.yaml`. The range is in the repository. The value is
not: it comes from a **revision**, one file that the repository keeps wherever it likes. [Limits](../limits.md) shows both. A limit
that no project opens works as today. A setting that a contract reads is opened by its name, and its value is what dbt gets, so it
is part of the build id.

### Who does what

| covenant | The repository |
| --- | --- |
| The schema of the revision, and the words of `limit:` | Which limits are open, and their ranges |
| A loader: the declarations and a file's bytes in, values or a reason out | Where revisions are kept, and their history |
| Examples of a revision and of cases | Who may publish one |
| `covenant build --limits FILE`, and a check to run before publishing | Fetching the file before a build, and when an app reads it again |

covenant reads a file it is handed and talks to no store.

### What a build uses and writes down

A limit that covenant alone reads is no part of the build id. The guard already judges a build each time it is
about to serve it, also one that it kept: a held build is judged again under the next revision without running dbt.

A kept build writes no new `manifest.json` or line of `builds/runs.jsonl`. So each entry of the serving log that serves, holds or
drafts a build keeps the values, whose they are, and the revision's number, hash, `by`, `at` and `reason`, as does the line of
`runs.jsonl` of each run. `covenant serve` judges a draft by the values in the draft's entry.

### Cases

Each limit that a revision sets has cases in the repository, one that must pass and one that must be held at least
([Limits](../limits.md#cases-what-a-value-has-to-get-right)). A value is tested against them before it takes effect. They are in
Git and not beside the values: whoever publishes must not change what tests the value. A case is withdrawn by a reviewed change.

A report that suggests values and cases from a repository's own history is not built. Today `manifest.json` gives rows and filled
counts of each build and `runs.jsonl` what each run took; the rows gone and changed are in no record that leaves the machine.

### Who owns what

covenant: the formats, its defaults, the loader, the check and their examples. The repository: its ranges, values and cases, where
revisions are kept, and who may publish them or merge a change of a range or a case.

### What happens when

"The last values" are those of the highest revision number in the serving log and `runs.jsonl`. A revision is taken whole or
not at all.

| Case | What happens |
| --- | --- |
| The revision is sound | Its values are used |
| A value is out of range, a key that had a value is missing or one is unknown, a unit differs, or the file can't be read | The whole revision is refused; the last values are used, and the build says so |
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
- **A setting that a contract reads** makes another build when it changes.

## What else was considered

| Instead | Why not |
| --- | --- |
| Values in `vars:`, changed by pull request | That is today |
| An environment variable for each limit | No history, no check of the whole, and a change is a change of the deployment |
| A configuration service, or a table in one cloud | One more thing to run and secure, and the repositories run in different places |
| covenant fetches from the store itself | Storage would move into the library, with its keys |
| The range in the revision | Whoever may publish could widen it |
| `$name` in `covenant.yaml`, as a setting is | What dbt gets is part of the build id, and `build:` would hold text where a number is read |
| Stop on every refused revision | One typo would stop the weekly release |
| Every opened value in the build id | A gate limit changes no table, and each change would run dbt again |

## Who it touches

Nothing changes for a project that opens no limit. It is a new ability, so it takes a minor version.
