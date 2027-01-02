- A `dateFormat` may name a fraction of a second: `%S.%f`, `%S.%g` or noughts, as in `%S.000`.
- A `DATE` column whose `dateFormat` has a time of day now reads only midnight. A value with another time was cut to its day
  without a word; now it can't be read. Where such a time is sent, the build says what to write: a `TIMESTAMP`
  where the text has the year first (`2026-01-02 13:45:00`), and else a `VARCHAR` whose day the next table reads, as
  docs/contracts.md shows under "A day that is sent with a time". Neither takes a `dateFormat`. Run `covenant generate`.
