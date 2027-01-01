# Limits that change without a release

covenant's defaults stand in one file that ships with it, [limits.yaml](../src/covenant/limits.yaml). A project overrides one with a
number in `covenant.yaml`. To change a value without a change to the code, it opens the limit and publishes the value.

## Opening a limit

```yaml
limits:
  build.shrink_limit: {unit: share, from: 0.005, to: 0.05, evidence: "what the owner would take without looking"}
```

`from` and `to` are the values that may be published, both ends included. `build.shrink_limit`, `build.fill_limit`,
`build.fewest_missing`, `build.time_limit_s`, `ingest.row_drop_refuse_fraction`, `ingest.crawl.time_limit_s` and `ingest.crawl.resume_within_s` can be
opened. A crawl's two take a `covenant ingest --limits FILE` as the row drop does, and their cases give `seconds`: held where a
run or a saved page of that age is over the value. A project's own limit has a name without a dot and may
give a `default:`.

The row drop of a load is the least share of the accepted copy's rows that a new load of its period may hold. `covenant ingest
--limits FILE` takes its value, and each load's manifest keeps what took it, which is where the next load reads the last published
one. Its cases give `rows`, those of the accepted copy, and `rows_after`.

### A setting that a contract reads

A [setting](models.md#settings) can be opened by its name, such as how many names a `takenOut` may excuse:

```yaml
settings:
  opt_outs_a_build: {type: INTEGER}
limits:
  opt_outs_a_build: {unit: names, from: 1, to: 60, default: 25, evidence: "why these"}
```

It has to be a number, with a `default:`. The build gives the value to dbt as the setting's variable, so take that variable out of
`dbt_project.yml` and out of what the build is given: a setting has one value only. Another value is another build, and dbt runs
again. Its cases give an `amount`, such as the names that a list gone wrong would hold:

```yaml
schema: 1
cases:
  - {limit: opt_outs_a_build, name: a-busy-week, expect: passes, amount: 20, from: "constructed"}
  - {limit: opt_outs_a_build, name: a-list-gone-wrong, expect: held, amount: 500, from: "constructed"}
```

## Publishing a value

A revision is a file that the project keeps wherever it likes:

```yaml
schema: 1
number: 1
by: owner
at: 2027-01-01T09:00:00Z
reason: more roasters asked to be left out in one week
limits:
  - {key: build.shrink_limit, value: 0.02, unit: share, evidence: "why this value"}
```

`covenant build --limits FILE` takes it whole or not at all. A value that covenant alone reads is no part of the build id: a held
build is judged again under the next revision without another dbt run.

## Cases: what a value has to get right

A project keeps them in `limits_cases.yaml` beside `covenant.yaml`. Copy this and put your own numbers in:

```yaml
schema: 1
cases:
  - {limit: build.shrink_limit, name: one-store-lost, expect: held, rows: 10000, gone: 300, changed: 0, from: "constructed"}
  - {limit: build.shrink_limit, name: weekly-revisions, expect: passes, rows: 10000, gone: 0, changed: 40, from: "constructed"}
  - {limit: build.fill_limit, name: a-source-stops, expect: held, rows: 1000, rows_after: 1000, filled: 800, filled_after: 400, from: "constructed"}
  - {limit: build.fill_limit, name: a-few-blanks, expect: passes, rows: 1000, rows_after: 1000, filled: 800, filled_after: 780, from: "constructed"}
  - {limit: build.time_limit_s, name: a-hung-run, expect: held, seconds: 14400, from: "constructed"}
```

A value is tested against them before it takes effect, by `covenant build --limits FILE` and by `covenant limits check FILE`, which
is run before publishing. A revision that lets a loss through or holds an ordinary change is refused, the refusal names the case,
and the old values stay. Each limit that a revision sets needs a case that must pass and one that must be held. The values that a
build uses without a new file are tested too, and one that fails a case stops the build: publish another value.

A case holds numbers only. `gone` and `changed` are rows of one served table, `filled` is how many rows fill an optional column, and
a project's own limit gives `amount` (its opening says `holds: above` or `below`). For `build.fill_limit`, `held` means warned of.

The file is in Git and not beside the values, so whoever publishes can't change what tests the value. To take a case out of use,
mark it `withdrawn: {by: ..., at: 2027-01-01, reason: ...}` in a change that is reviewed. A build warns of a case that is gone
without that mark.

## What a build uses

| The project | The value |
| --- | --- |
| Published nothing | the number in `covenant.yaml`, else covenant's default |
| Published a value, and the file is sound | the published one |
| Published a value, and the file is missing, refused or older | the last published one, and the build says why |

A default never replaces a published value. To go back to it, publish `{key: build.shrink_limit, default: true}`. A file that is
refused while nothing was ever published stops the build, as does a published value that `covenant.yaml` no longer allows.

Each build prints the values and whose they are. `builds/serving_log.jsonl` and `builds/runs.jsonl` keep them, with the revision's
number, hash, `by`, `at` and `reason`, and the next build reads the last published values there. `covenant serve` judges a draft
by the values of the draft's own entry.
