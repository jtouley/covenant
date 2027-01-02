- A build that covenant runs holds each generated table against the rows it was made from: a row that is lost,
  doubled or invented, or a column taken as it is that has another value, holds the build. It asks its own queries
  of the warehouse, from the contract's words, and shares no code with what writes a model.
- A table or a part of one that it cannot judge is named on stderr and in `compare.json`, beside the build, with
  why. That holds nothing. A planning or execution error holds the build. Only the error class is recorded.
- An incremental table is held like any other: the finished table, carried rows included, against its sources.
- Values that are worked out are not compared.
