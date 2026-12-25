# covenant working agreement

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
6. **`src/covenant/skills/` is a copy.** Change jtouley/odcs-skills, then copy it and set `COMMIT` in
   `skills_sync.py`.
7. **One environment, chosen in `pyproject.toml`:** uv always, DuckDB 2.0.1 or newer always, each engine and
   tool at one exact version. Raise a version here, never in a repository.
8. A new contract property needs a class in `change_classes.yaml`; a test checks it.
9. **A `workarounds:` entry in a repository is a request to this one.** Do the general form here, release it,
   then take the entry and its code out there.
10. **Gates live in `covenant/lint`,** not in a workflow or a hook, so every repository gets them. The two
   baselines here stay empty: fix the finding.

## Before a push

    uv run pre-commit run --all-files                     # every gate; `covenant lint` alone is quicker
    uv run pytest -n auto --ignore tests/test_build.py    # seconds
    uv run pytest -n auto tests/test_build.py             # real dbt builds, half a minute

A change to generation also needs `uv run python compat/check.py --checkouts DIR`, with the four
repositories checked out in DIR. A difference there is a change to every one of them: explain it or undo it.
