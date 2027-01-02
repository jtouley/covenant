- `elements` reads a text: `read: lines` gives a row for each line, and `read: matches` one for each match of a pattern, or its
  `group`.
- `patterns:` in covenant.yaml names regular expressions of at most 200 characters.
- Two column words use them: `capture` gives what a pattern finds first, and `found` whether it finds anything.
- Nothing that was generated before changes. Run `covenant generate` once you use them.
