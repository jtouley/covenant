- `covenant check` asks every served table for `synonyms`, with a `context` or without one, and says how many served columns have no
  `semanticType` and so were not asked. A field in a list of lists is read too
  ([#176](https://github.com/jtouley/covenant/issues/176)).
- A change of `synonyms` alone is `metadata`: a patch version. It was `schema`.
