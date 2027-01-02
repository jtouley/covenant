- A rule with `engine: covenant` on a column was never run, and nothing said so. It is now refused: put it on the table, with
  `of` naming the column. The same rule on the table of an export is refused too.
- `covenant generate` now names the rules on a table that dbt builds nothing for (`dir: null`), which are not run.
  `engine: Covenant` in any other spelling is refused.
- `covenant generate` now counts the `custom` and `text` rules of an export among those it does not run.
