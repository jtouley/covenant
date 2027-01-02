# For every coding agent

Playbook governs shared workflows and wins on conflict. Read `rules/AGENTS.md` in the private jtouley/playbook
repository via an attached checkout or `gh api repos/jtouley/playbook/contents/rules/AGENTS.md -H 'Accept: application/vnd.github.raw'`.
If unavailable, report it and continue local checks. Defer merges until the agreement is available.
Read [CLAUDE.md](CLAUDE.md) for project requirements.

## Tests

Each test file stands in the folder of what it is about, and none in the root of `tests/`, which `root-tests`
refuses:

| Folder | Its tests are about |
| --- | --- |
| `building/` | running a build, what it takes to be served, and what is kept of earlier ones |
| `contracts/` | what a contract may say, and how it changes |
| `tables/` | the models that contracts become, and the rows they give |
| `quality/` | whether values keep their promises |
| `storage/` | the lake: fetching, reading and keeping it elsewhere |
| `lint/` | the gates |
| `project/` | the commands, the docs, the environment and the layout of these folders |

`conftest.py` and helper modules stay in `tests/`. Keep file names unique across folders. Call no folder `build`,
`dist`, which pytest passes over, or `lake`, which the commit hook refuses. A file that is moved or renamed is also
changed in `BUILDS`, `KEPT` and `STEPS` in `.github/workflows/ci.yml` and in `[tool.mutmut]` in `pyproject.toml`,
where it is named there; `tests/project/test_layout.py` checks that each name there exists.

    uv run covenant lint sprawl            # placement, dead code and the rest of sprawl
    uv run pytest -n auto tests/lint/      # one folder's tests
    uv run pre-commit run --all-files      # what a push is checked with, as in CLAUDE.md

Run the test files of what you work on. CI runs every test on each push to a pull request, so a full run on your machine is
not asked for.
