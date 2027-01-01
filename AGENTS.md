# For every coding agent

Before you start, read [CLAUDE.md](CLAUDE.md): it holds this repo's own rules, whichever agent you are.

Then read the shared working agreement, `rules/AGENTS.md` in the private repo jtouley/playbook, and use its `skills/` for
reviews and fixes. It isn't on the web: use
`gh api repos/jtouley/playbook/contents/<path> -H 'Accept: application/vnd.github.raw'`, or attach the repo. If you can't
read it, say so and follow this repo's own rules, which win wherever they are stricter or state an exception.

## Tests

Each test file belongs to a feature: a new one goes in `tests/<feature>/test_*.py`, as the lint tests in
`tests/lint/` do. `conftest.py` and helper modules stay in `tests/`. The files still in the root are listed under
`root-tests` in `.sprawl-baseline.json`; the list only shrinks. Keep file names unique across folders. A file that
is moved or renamed is also changed in `BUILDS`, `KEPT` and `STEPS` in `.github/workflows/ci.yml` and in
`[tool.mutmut]` in `pyproject.toml`, where it is named there.

    uv run covenant lint sprawl            # placement, dead code and the rest of sprawl
    uv run covenant lint --fix sprawl      # drops a moved file from the list
    uv run pytest -n auto tests/lint/      # one feature's tests
    uv run pre-commit run --all-files      # what a push is checked with, as in CLAUDE.md
