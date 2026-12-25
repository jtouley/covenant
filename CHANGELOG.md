# Changelog

What each release asks of a repository on covenant. [Releases](docs/repositories.md#releases) says what the numbers promise.

## v0.3.0

A half cent now goes the same way on every DuckDB version ([#33](https://github.com/jtouley/covenant/issues/33)). To take it,
run `covenant generate` once: it adds `macros/covenant/round.sql`.

- **`{{ covenant_round(value, 2) }}`** rounds as a decimal and gives a `DOUBLE` back. DuckDB's own `round` of the `DOUBLE`
  6.795 is 6.80 in 2.0.0 and 6.79 in 2.0.1. [Why](docs/contracts.md#rounding)
- **A contract's `expression` that rounds a `DOUBLE`** to a number of decimals is refused. The message says how to write it.
- **`covenant check` names the lines** of SQL written by hand that do so. It warns and refuses nothing, since it can't know
  the types there.

## v0.2.0

For a repository that writes its own lake, and for jobs that start on an empty machine. Nothing has to change to take it. The
next build has a new id, as after any new version.

- **covenant builds files you staged yourself** ([#3](https://github.com/jtouley/covenant/issues/3)): `build(project, staged=...)`
  gives them the same id, gate, serving log and rollback as files it brought in.
  [How](docs/builds.md#a-project-that-loads-its-own-data)
- **A job on an empty machine holds a build that lost rows** ([#25](https://github.com/jtouley/covenant/issues/25)), with
  `served: true` on a dataset under `remote:`. [How](docs/builds.md#on-a-machine-without-earlier-builds)
- **`expectedToChange` on a column** that moves with every build, such as a count of weeks
  ([#26](https://github.com/jtouley/covenant/issues/26), its first question).
  [What it leaves out](docs/builds.md#when-other-values-are-let-through)
- **`build.time_limit_s`** stops a dbt that hangs. dbt now also keeps the lock when the process that started it is stopped, so
  the next build waits for it.

## v0.1.0

The first release. From contracts, a catalog and one `covenant.yaml`, covenant fetches files, writes and runs the dbt project,
checks every rule, and serves a build only if it holds. The [README](README.md) shows it; [docs/](docs/) has the rest.

**If you were on a commit of `main` before this one:**

1. Name the tag in `pyproject.toml`: `odcs-covenant = { git = "https://github.com/jtouley/covenant", tag = "v0.1.0" }`, then
   `uv lock`. Use covenant's actions at this release's commit, with `# v0.1.0` after it.
2. Run `covenant generate`. Staging files change: a number is read only up to what its type holds, and a zone or a part of a
   second that a type would drop stops the build.
3. Expect the release gate to hold more. A changed contract explains other values only in the tables built from its own; a table
   that a rollback took back stays out; rows without a key are compared too. [Builds](docs/builds.md) says how to let one through.
4. A figure of a `derivedOutput` is refused if its column comes from comparing a key with a few fixed values.

**Not there yet:**

- A build of covenant's own for a repository that stages its own files:
  [#3](https://github.com/jtouley/covenant/issues/3).
- On a machine that keeps no earlier build there is nothing to compare a new one with:
  [#25](https://github.com/jtouley/covenant/issues/25).
- Two gaps in what the gate sees, a table without a key and a late correction to an old file:
  [#29](https://github.com/jtouley/covenant/issues/29).
