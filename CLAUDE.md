# covenant working agreement

@AGENTS.md

One library for contract-driven ELT, used by several repositories. A change here reaches all of them.

## Rules

1. **Nothing of one project's.** No source, vendor, place or domain word in `src/`. If a repository needs
   something special, it is a config key, a registered adapter type, or its own SQL.
2. **Declared once.** A layer, type, rule or name has one home: `covenant.yaml` or a contract. Generated files
   repeat it; people never do.
3. **Fail closed.** What cannot be checked is refused, naming the file and the fix. A rule that did not run is
   never a pass.
4. **Raw bytes are kept as sent,** saved before they are checked.
5. **Synthetic data only** in tests and the template. No secrets, no real data, no contact details.
6. **The odcs folders in `src/covenant/skills/` are a copy.** Change jtouley/odcs-skills, then copy it and set
   `COMMIT` in `skills_sync.py`. `covenant-review` beside them is written here, and is the one place that says how a
   change to covenant or to a repository built with it is reviewed.
7. **One environment, chosen in `pyproject.toml`:** uv always, DuckDB 2.0.1 or newer always, each engine and
   tool at one exact version. Raise a version here, never in a repository.
8. A new contract property needs a class in `change_classes.yaml`; a test checks it.
9. **A `workarounds:` entry in a repository is a request to this one.** Do the general form here, release it,
   then take the entry and its code out there.
10. **Gates live in `covenant/lint`,** not in a workflow or a hook, so every repository gets them. The two
   baselines here stay empty: fix the finding.

## How covenant writes

The README is the front door: under 600 words, one idea, one real refusal, a start that works. Everything else goes in
`docs/`. What the tool prints follows the same rules, since a refusal is what people see most.

- Say what happens, in the contract's own words: `Every amount is at least 0. 1 breaks this.`, then dbt's name for it.
- Refuse plainly, and say what still works and what to do. No apology, no exclamation mark, no emoji.
- No claim without its number or its command. Name what covenant is not for.
- The name is lower case. The mark is one sheet cut into two halves that fit, as deeds once were so that each half
  proved the other: here the contract and the data. One colour, no slogan on it, no vows, seals or handshakes.

## Before a push

Before each push, the `edited-tests` hook runs the test files edited on the branch. Don't pick tests, and don't run the
full suite first: CI runs every test for a change to code. The other hooks run at each commit, and
`uv run pre-commit run --all-files` runs them on every file. Run `uv run pre-commit install` once in each clone.
The required release check is "CI result".

A change to generation also needs `covenant generate --check` in QuantFlux and wine-registry, and for the two that have not
moved `uv run python compat/check.py --checkouts DIR`. A difference is a change to every one of them: explain it or undo it.

## Review criteria

Use [covenant-review](src/covenant/skills/covenant-review/SKILL.md) for the independent review before leaving draft.

## A release

CI releases; nobody tags. A change to what ships (`src/`, the `[project]` part of `pyproject.toml`, `.github/actions/`) says
what it does in bullets in a new file `changes/<slug>.md`, and leaves the version alone. A test fails without it.

When a release is wanted, one pull request of its own raises the version, moves those bullets to a part `## vX.Y.Z` at the top
of `CHANGELOG.md` and deletes the files, with `uv lock` and the tag in the README and docs/repositories.md; tests compare them.
[docs/repositories.md](docs/repositories.md#releases) says which number. Merge nothing else that ships until its tag is there.

Once "CI result" passes on `main`, the same run builds, signs, tags and releases that version. CI also runs every day, so a run
that GitHub had no machine for is made up for. A tag is never moved and a released part of `CHANGELOG.md` never changed: mend a
release with the next one.
