# Contributing

**You need something covenant does not do.** Open
[an issue](https://github.com/jtouley/covenant/issues/new/choose) before building it in your repository. Its number
is what a `workarounds:` entry in your `covenant.yaml` names until the general form is here.

**You have a change.** [CLAUDE.md](CLAUDE.md) has the rules a change is held to and what to run before a push. In short:

```sh
uv sync
uv run pre-commit install
uv run pytest -n auto tests/contracts/test_guard.py   # the test files that your change touches; CI runs them all
```

A change to what a repository gets says so under `## Unreleased` in `CHANGELOG.md` and leaves the version alone; a
[release](docs/repositories.md#releases) is a pull request of its own.
Tests use made-up data only. Copy-paste checks need Node 18 or later. A pull request passes when "CI result" and "Reviews" do.

**You found a vulnerability.** See [SECURITY.md](SECURITY.md); please do not open an issue.
