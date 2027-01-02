- **A build can now stop where it passed.** Columns of a rolled-up table with the same `last` or `first` and `by` could take
  their values from two different rows when the order tied, and every check passed. Now the build stops where rows tie and
  differ in what columns of one `where` take, or, for columns with another `where` each, such as `has` of itself, where no
  one of the tied rows holds the values they would take and they don't fill each other's gaps. Run `covenant generate`.
- **If your build stops:** the message names the table, its columns, the order and the source. Finish `by` with what says
  which row is later, such as the source's key, then `covenant generate` and build again; the build in use is served
  meanwhile. Where the key says nothing of which is newer, keep one row per key and time in the model before. See
  [rows that tie for `last` or `first`](docs/models.md#rows-that-tie-for-last-or-first).
