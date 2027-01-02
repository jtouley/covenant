- **A build can now stop where it passed.** Columns of a rolled-up table with the same `last` or `first`, `by` and `where`
  could take their values from two different rows when the order tied, and every check passed. Rows that tie there and differ
  in what is taken now stop the build, and the message names the columns and what to add to `by`. An order that holds the
  source's whole primary key, and columns with another `where`, such as `has` of each column itself, ask nothing. See
  [rows that tie for `last` or `first`](docs/models.md#rows-that-tie-for-last-or-first). Run `covenant generate`.
