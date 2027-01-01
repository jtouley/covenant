# Security policy

## Report a vulnerability

Please do not describe it in a public issue or pull request. Report it on the repository's **Security** tab with
[**Report a vulnerability**](https://github.com/jtouley/covenant/security/advisories/new), saying what is affected and
how to reproduce it. If that button is missing, open an issue titled "Security contact request" with no details.

One person maintains covenant. Expect a first answer within 14 days.

## What counts

- **Contract SQL that gets past the guard** (`covenant/guard.py`): it may read declared columns and call a fixed list of
  functions, and nothing else: no files, other tables, settings or network.
- **A secret that is stored or shown.** API keys come from the environment and must not reach the lake, a log or an error.
- **A public dataset that is written to or read from.** `covenant push` and `pull` refuse one that is not private.
- **An archive or path that writes outside the lake**, or a build that is served though a rule failed.
- **The actions in `.github/actions/`,** which run in other repositories' CI.

A repository's own Python (its adapter types, its source model) and its hand-written SQL run with the rights of
whoever runs `covenant`. Do not run it on a repository you do not trust.

## Versions

Only the newest [release](https://github.com/jtouley/covenant/releases) is supported. A fix comes as a patch release: raise the tag
to get it. [Releases](docs/repositories.md#releases) says how.
