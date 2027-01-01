# For every coding agent

Before you start, read [CLAUDE.md](CLAUDE.md): it holds this repo's own rules, whichever agent you are.

Then read the shared working agreement, `rules/AGENTS.md` in the private repo jtouley/playbook, and use its `skills/` for
reviews and fixes. It isn't on the web: use
`gh api repos/jtouley/playbook/contents/<path> -H 'Accept: application/vnd.github.raw'`, or attach the repo. If you can't
read it, say so and follow this repo's own rules, which win wherever they are stricter or state an exception.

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
    uv run covenant test                   # the tests of what changed
    uv run pre-commit run --all-files      # what a push is checked with, as in CLAUDE.md
