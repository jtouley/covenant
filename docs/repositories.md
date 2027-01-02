# One library for several repositories

covenant exists because four repositories had each grown their own copy of this:
[QuantFlux](https://github.com/jtouley/QuantFlux), [wine-registry](https://github.com/jtouley/wine-registry),
[coffee-data-tracker](https://github.com/jtouley/coffee-data-tracker) and
[health-data-registry](https://github.com/jtouley/health-data-registry). [migrating.md](migrating.md) says how
one moves over and how far each has got.

## The same versions

covenant's `pyproject.toml` is the one place the versions are chosen, and every repository on it gets the same ones:

- **The engines**, with covenant itself: DuckDB 2.0.1, dbt-core 1.12.8, dbt-duckdb 1.12.0, pyarrow 27.0.0, Python 3.13.
- **The tools**, with the extra `odcs-covenant[dev]`: ruff, mypy, pytest and its plugins, pre-commit, complexipy, vulture,
  actionlint, shellcheck and zizmor.

A project lists none of these itself. `covenant check` fails if one of its engines differs, naming both versions and the
fix. The package is `odcs-covenant`. A repository installs it from Git, by tag. An existing project adds:

```toml
dependencies = ["odcs-covenant"]

[tool.uv]
exclude-dependencies = ["dbt-core-experimental-parser"]
build-constraint-dependencies = [...]  # copy the list from covenant's pyproject.toml

[tool.uv.sources]
odcs-covenant = { git = "https://github.com/jtouley/covenant", tag = "v0.6.0" }
```

The last list holds what builds covenant and actionlint-py, which come without a wheel. `uv.lock` doesn't hold it, and uv
reads both lists from the root project only.

## Releases

A repository names a [release](https://github.com/jtouley/covenant/releases) by its tag, and `uv.lock` holds the commit. It
never follows `main`: the same commit of a repository would build something else the next day, and one bad change here would
reach every repository at once, with its scheduled jobs.

| Version | What it may do | What you do |
| --- | --- | --- |
| patch, 0.1.**1** | mend something; a contract that passed still passes, and generated files stay the same | merge it |
| minor, 0.**2**.0 | add something; until 1.0 also refuse a contract that passed, or write generated files anew | read [the changelog](../CHANGELOG.md), then `covenant generate` |
| major, **1**.0.0 | from 1.0 on, what a minor may do until then | the same |

Why the words of a contract are as they are, and when one may be added, is in [decisions](decisions/0001-contract-language.md). The words since then have one each: [rows that had to
go](decisions/0003-rows-that-had-to-go.md).

A fix for a hole in security comes as a patch, even where it refuses something that passed.

A change here that ships doesn't release itself. It is merged to `main` with bullets in a file of its own under
`changes/`, or its tests fail. When a release is wanted, a pull request raises the version and moves those bullets into
[the changelog](../CHANGELOG.md) under it; CI releases that version once every check has passed on `main`, and the release starts its upload
to PyPI ([pypi.yml](../.github/workflows/pypi.yml)). Nobody tags. A released version and its part of the changelog stay as
they are.

An install from `main` between releases still calls itself the last release's version (`covenant --version`). The commit tells
them apart: `uv.lock` holds it.

Dependabot raises the tag in `pyproject.toml` and `uv.lock`, and the commit of covenant's actions in `.github/workflows/`
where the tag stands beside it: `@<commit> # v0.6.0`. The [template](../src/covenant/template/dependabot.yml) has it look every
week, and lets covenant's releases skip the week that others wait.

Each release has the built package and signed provenance, which says what run built it from which commit:
`gh attestation verify FILE --repo jtouley/covenant`.

## The same checks

`covenant lint` holds the code checks that the four repositories each had some of. The commit hook and CI run that one
command, so they cannot disagree. The hook adds `--fix`, which lets ruff and sqlfluff correct what they can.

| Gate | Fails on |
| --- | --- |
| `lock` | a `uv.lock` that does not match `pyproject.toml` |
| `ruff`, `format`, `types` | what ruff and mypy find |
| `complexity` | a new or worsened function over 15 in cognitive complexity |
| `sprawl` | new dead code, a test importing another test, a fixture defined twice, and [where asked for](#tests-in-folders) a new test file directly in `tests/` |
| `copies` | a new copied block (jscpd; needs Node) |
| `workflows` | what actionlint, shellcheck and zizmor find: errors, an action not pinned to a commit, too many permissions |
| `openssf` | a missing or empty security policy or `dependabot.yml`, and no workflow that runs CodeQL or OpenSSF Scorecard |
| `boundary` | something built here that belongs in covenant (below) |
| `sql` | a dbt model in another layout or form than the [committed one](sql.md), a query or rule that stands twice, queries stacked on one another, and a model by hand that is no algorithm (a warning so far) |
| `contracts`, `versions` | `covenant check`, and a changed contract without its [version bump](#version-bumps) |
| `dead-fixtures` | a fixture no test uses. Runs only when named, because it collects every test |

Settings stay in each repository's `pyproject.toml` and `.jscpd.json`. Old findings can sit in `.sprawl-baseline.json` and
`.jscpd-baseline.json`, which only shrink: `covenant lint --fix` drops what is fixed, and adding to them takes
`--accept-new`. Both options act on the gates named, as in `covenant lint --fix sprawl copies`, and on all without a name, but
for `covenant lint --fix contracts`: that puts [words where SQL says the same](models.md#sql-that-a-word-says), and has to be named.
covenant's own baselines are empty.

`complexity` and `versions` compare with the commit a change started from: the pull request's base, else `origin/HEAD`,
`origin/main`, `origin/master`, or a local `main` or `master`. Where none of these is there, they fail, and `COVENANT_BASE`
names the branch or commit to use.

`contracts`, `sql` and `versions` judge every dbt project of the repository: each `covenant.yaml` that Git knows, also where the root has
none. Its paths start in its own folder where the project is complete there, or else in the repository's root. Where both
would do, or neither, the gate refuses and names the two.

A gate with nothing to judge says `skipped` and why. One that passes over something says so under its `ok`: a function an
ignore comment hides, or a finding this change adds to a baseline.

### Tests in folders

A repository can ask that every test file stand in a folder of its feature, as `tests/<feature>/test_*.py`. Name `root-tests`
among the checks, which then have to name all that run:

```toml
[tool.check_sprawl]
checks = ["test-imports", "fixture-dupes", "dead-code", "dead-fixtures", "root-tests"]
```

A `test_*.py` or `*_test.py` file directly in the tests root is then refused. `conftest.py` and helper modules may stay.
It looks in one root, `tests`, for those two file names: not a custom `python_files`, nor a further test root. The root is a
folder of the repository, such as `tests` or `src/tests`. One with no test file at any depth is refused where the repository has
some elsewhere.

```
root-tests: 1 new (move it into a folder of its feature under the tests root)
  + tests/test_new.py
```

Naming the check changes the settings, so record them once with `covenant lint --accept-new sprawl`. That also writes the
files already in the root to `.sprawl-baseline.json`, and whatever else `sprawl` finds new, printing each. From then on the
list only shrinks: a file that has moved fails until `covenant lint --fix sprawl` drops it. A new project has none.

A folder with no `__init__.py` is imported by pytest under the file's bare name, so keep test file names unique.
Give no test folder the name `build` or `dist`: pytest does not look in either, so its tests would not run.

### The tests of a change

    uv run covenant test

runs the tests of what differs from where the branch left main, uncommitted work included. The hook `covenant-test` runs it at
each push; `uv run pre-commit install` puts that hook in place. CI goes on running every test.

A test file is left out only where nothing leads from it to a changed file: no import, no module named in a string, no
command that runs one. Every test runs where that can't be told, and the first line says why: a workflow, a lock file, a
macro or other packaged data, a `conftest.py`, a deleted file, a module that no test is seen to use or that a data file names.
Tests that find files from where they stand (`Path(__file__)`) run on every change, and a document runs the tests that name
its kind. A library that every fixture loads gets little out of this: most changes to its modules still run most of its tests.

It does not follow a module loaded by a name that is put together as it runs. More arguments for pytest go in
`[tool.covenant_test]`, as in `pytest_args = ["-n", "auto"]`. `--list` names the tests and runs none, and `--base REF`
compares with another commit.

### Version bumps

A changed contract needs a higher version. [`change_classes.yaml`](../src/covenant/change_classes.yaml) says how much higher:

- **patch** for words, links and the `metadata_properties` that covenant.yaml names;
- **minor** for a rule, a new column or anything else that needs a new build;
- **major** for what a reader loses: a table or column taken out or renamed, another type, a column no longer required, a key
  or uniqueness dropped. Before 1.0.0 a minor bump does.

A larger bump always passes and a lower version never does. A project's own classes, in `contracts/_change_classes.yaml`,
count from the change after the one that adds them, and so do its `metadata_properties`.

### A review

A check judges what it was given; whether a contract says what the rows do is for a reader. `covenant skills --write` puts
[covenant-review](../src/covenant/skills/covenant-review/SKILL.md) into `.claude/skills/`, for a coding agent that reviews a pull
request here or in a repository built with covenant. It follows awkward rows through the change, holds it to the one way of doing each
thing, and has the parts of the dbt, DuckDB and ODCS reviews that apply. There is one copy, so a repository doesn't write review
rules of its own for this. What is missing in it is an issue here.

## Build with it, not onto it

What only one repository needs stays there: its contracts, its config, its own SQL, and an adapter type or source model
for a publisher nobody else reads. Anything a second repository could want is
[an issue here](https://github.com/jtouley/covenant/issues/new/choose), not code there. The `boundary` gate fails a
repository that

- imports a covenant module that isn't public (the list is in [`boundary.py`](../src/covenant/lint/boundary.py)), or patches
  one;
- finds contract files, runs dbt, or defines a generic dbt test itself;
- downloads files and fingerprints them itself, instead of naming them in a [catalog entry](sources.md).

Where the work can't wait, `covenant.yaml` lists the file with the issue that will replace it:

```yaml
workarounds:
  transform/macros/primes.sql: {issue: 7, reason: no contract rule for primes yet, kinds: [rules]}
```

An entry without an issue number is refused, and so is one that no longer excuses anything. The gate reads Python and SQL and
doesn't run it, so it catches drift, not someone set on getting round it; a Makefile, shell script or workflow that runs dbt
passes. Tests are left alone. It blocks a merge only where the repository's CI check is a required one.
