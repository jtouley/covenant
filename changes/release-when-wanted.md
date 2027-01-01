- A change to covenant is released when a release is wanted, no longer each by itself. Until then `main` holds it and a
  file under `changes/` says it; [an install from `main`](docs/repositories.md#releases) has the last release's version.
- The `covenant-review` skill asks for a change's words in such a file. Run `covenant skills --write` where the repository
  keeps covenant's skills.
