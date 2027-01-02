- `Query.ask` takes `files`, the Parquet file of each served table that it reads. covenant asks on a connection of its
  own that is allowed no path of the computer; see [asking](docs/builds.md#an-app-that-asks-with-the-builds-own-sql).
- `Kept(query)` asks the same files again and again on one locked connection.
- However it is asked, a query is one `SELECT` that reads its inputs, calls functions that are known to have no side
  effect, and is refused otherwise before it runs, with the query and the step. A build refuses such a `queries` model.
  [What a query may hold](docs/builds.md#what-a-query-may-hold) lists it.
- A question is stopped after `time_limit_s` (30), and on a connection of covenant's own past `memory_limit` or
  `max_temp_directory_size` (`2GB` each). The message names the argument to raise.
- With `con`, a query reaches what that connection does. Ask a query that came from elsewhere with `files`.
- Through `files`, a column of a type that Parquet does not keep, such as `HUGEINT` or `INTERVAL`, is refused by name.
- From the build's own file, a view or a table with a generated column is not read.
- covenant depends on `fsspec`.
