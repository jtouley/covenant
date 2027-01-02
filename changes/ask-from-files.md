- `Query.ask` takes `files`, the Parquet file of each served table that it reads. covenant asks on a connection of its
  own, which reaches those files and nothing else; see [asking](docs/builds.md#an-app-that-asks-with-the-builds-own-sql).
- However it is asked, each step of a query and the query as a whole are one `SELECT` that only reads, and its names and
  types are names and types. Anything else is refused before it runs, with the query and the step. A step that calls
  `query()` or `json_execute_serialized_sql()`, or a `PIVOT` without `IN`, is refused too.
- A connection that covenant opens for a question is locked, and in UTC.
- With `con`, a query reaches what that connection does. Ask a query that came from elsewhere with `files`.
