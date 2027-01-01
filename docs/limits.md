# Limits that change without a release

covenant's defaults stand in one file that ships with it, [limits.yaml](../src/covenant/limits.yaml). A project overrides one with a
number in `covenant.yaml`. To change a value without a change to the code, it opens the limit and publishes the value.

## Opening a limit

```yaml
limits:
  build.shrink_limit: {unit: share, from: 0.005, to: 0.05, evidence: "what the owner would take without looking"}
```

`from` and `to` are the values that may be published, both ends included. `build.shrink_limit`, `build.fill_limit` and
`build.time_limit_s` can be opened. A project's own limit has a name without a dot and may give a `default:`.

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

`covenant build --limits FILE` takes it whole or not at all. A value is no part of the build id: a held build is judged again under
the next revision without another dbt run.

A published value is checked for its unit and range only. Nothing yet tests it against cases that must pass or be held, so don't
take it as checked.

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
