# Contributing

**You need something covenant does not do.** Open
[an issue](https://github.com/jtouley/covenant/issues/new/choose) before building it in your repository. Its number
is what a `workarounds:` entry in your `covenant.yaml` names until the general form is here.

**You have a change.** [CLAUDE.md](CLAUDE.md) has the rules a change is held to and what to run before a push. In short:

```sh
uv sync
uv run pre-commit install                             # hooks for each commit and each push
uv run pytest -n auto tests/contracts/test_guard.py   # how to run one test file while working on it; CI runs every test for a change to code
```

Before each push, a hook runs the test files you edited on the branch. Don't pick tests, and don't run the full suite
first: CI runs every test. If you installed the hooks before, run `uv run pre-commit install` again.

A change to what a repository gets leaves the version alone and says so in bullets in a new file, `changes/<slug>.md`.
A [release](docs/repositories.md#releases) is a pull request of its own, which moves those bullets into `CHANGELOG.md` under
the new version and deletes the files. Until its tag is there, merge nothing else that ships.
Tests use made-up data only. Copy-paste checks need Node 18 or later. A pull request passes when "CI result" and "Reviews" do.

**You found a vulnerability.** See [SECURITY.md](SECURITY.md); please do not open an issue.
