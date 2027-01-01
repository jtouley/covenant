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

A value reaches dbt by the setting's variable, as `Staged(vars=...)` gives one today. The generated SQL already asks for it by name,
so nothing is generated again.

The values of the opened limits that a build uses are part of its id, so another value is another build. Beside them its manifest and
its line in `builds/runs.jsonl` keep the revision's number, hash, `by`, `at` and `reason`. The screen and `diff.json` say each value
that differs from the build in use.

A running build keeps what it read. The next one takes the new revision. A program that stays up calls the loader again, as often as
it chooses, and keeps what it has counted.

### What happens when

"The last values" are those that the build in use wrote down. A revision is taken whole or not at all.

| Case | What happens |
| --- | --- |
| The revision is sound | Its values are used |
| A value is out of range, a key is missing or unknown, a unit differs, or the file can't be read | The whole revision is refused; the last values are used, and the build says so |
| Its number is lower than the last one used | The same |
| No file, or the store can't be reached | The last values are used, and the build says so |
| Any of these, and there are no last values | The build stops |
| A last value is outside today's range | The build stops |

No default stands in. covenant's own defaults stay for limits that nobody opened.

### Who changed what, and going back

Each revision says `by`, `at` and `reason`, and the store keeps each one. covenant copies these words and can't tell whether they are
true, so the proof of who wrote it is the store's.

To go back, publish the old values under a new number. History is never rewritten. `covenant rollback` serves an older build and
publishes nothing; that build's values are then the last ones.

### Where revisions can live

No new service is needed.

- **coffee** has an admin with sign-in, a database that keeps each version of its rule settings with who, when and why, refuses two
  edits of one version, and can't be rewritten through the admin. It hands the build job an immutable file with its hash. Limits can
  take the same road. The admin doesn't write the lake, so the file goes beside the decisions it already exports.
- **A job on GitHub Actions or a Hugging Face Space** that has the Hub key can read one file in the private dataset the repository
  already has. Each commit keeps the time and the account. Where several people share a key, only `by` tells them apart.

coffee's manual weekly workflow has the Hub key and no access to the admin's files. Unless coffee also writes the revision where it
can read it, that run uses the last values.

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
- **No number left in the code.** covenant keeps a default for each limit that a project did not open.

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
| Keep the values out of the build id | A build that was kept would be served again under a limit it was not judged by |

## Who it touches

Nothing changes for a project that opens no limit. It is a new ability, so it takes a minor version.
