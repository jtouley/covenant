- `covenant test` runs the tests of what a branch changes since it left main, and every test where that can't be told
  ([how](docs/repositories.md#the-tests-of-a-change), [#132](https://github.com/jtouley/covenant/issues/132)).
- A new project runs it at each push. One that is there already adds the `covenant-test` hook from the
  [template](src/covenant/template/pre-commit-config.yaml), and then `uv run pre-commit install` once more.
