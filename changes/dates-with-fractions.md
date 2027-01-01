- A `dateFormat` may name a fraction of a second: `%S.%f`, `%S.%g` or noughts, as in `%S.000`.
- A `DATE` column whose `dateFormat` has a time of day now reads only midnight. A value with another time was cut to its day
  without a word; now it can't be read. Where such a time is sent, make the column a `TIMESTAMP`. Run `covenant generate`.
