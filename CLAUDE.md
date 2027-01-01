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

    uv run pre-commit run --all-files                     # every gate but dead-fixtures, which CI runs
    uv run pytest -n auto tests/contracts/test_guard.py   # the test files that the change touches

Those are the tests of each module you changed and of what calls it: `grep -l` for its names in `tests/`. For a macro, or SQL that
covenant writes, `tests/building/test_build.py` and `tests/tables/test_generate.py` are among them. CI runs every test on each push, in minutes. So
push to a draft, watch it, and mend what turns red before anything else goes on top. Nothing merges, and no repository goes live on
a commit, until "CI result" is green on that very commit.

A change to generation also needs `covenant generate --check` in QuantFlux and wine-registry, and for the two that have not
moved `uv run python compat/check.py --checkouts DIR`. A difference is a change to every one of them: explain it or undo it.

## Before a pull request leaves draft

A reader who did not write the change reviews it once with
[covenant-review](src/covenant/skills/covenant-review/SKILL.md): a fresh agent that gets the skill and the number of the
pull request, and nothing else. Its findings go on the pull request, and one round of fixes follows. Another repository sends
no code here: it opens an issue.

## A release

CI releases; nobody tags. A change to what ships (`src/`, the `[project]` part of `pyproject.toml`, `.github/actions/`) raises
the version in the same commit, and a test fails without it. [docs/repositories.md](docs/repositories.md#releases) says which
number. With it go `uv lock`, a part for the version at the top of `CHANGELOG.md`, and the tag in the README and
docs/repositories.md, which another test compares.

Once "CI result" passes on `main`, the same run builds, signs, tags and releases that version. CI also runs every day, so a run
that GitHub had no machine for is made up for. A tag is never moved: mend a
release with the next one.

## How a change lands

Every change is a pull request. The orchestrator merges it: the main session in charge of this repository, never one that another
session started. It takes "CI result" green on that very commit and a final review by someone who didn't write the change. The
orchestrator asks the owner first only for what the owner alone can do, such as a GitHub setting or a secret. Never a force-push,
before or after.
