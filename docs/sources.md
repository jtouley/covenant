# Sources

`covenant ingest SOURCE` loads every period not yet held. Where a source's files have names and no pattern (`period: item`),
say which: `--list` prints what the publisher's index lists, `--new` fetches those not yet held, or name them.
`covenant ingest SOURCE PERIOD --file F` takes a file you fetched by hand through the same checks.

A year, month or day is loaded once it is over and `settles_days` more have passed (1 unless the entry says otherwise). Days
are UTC's on every machine; for a publisher far west of it, raise `settles_days` by one. A period loaded before that, by its
name, is asked for again once it is over. `--since DAY` looks no further back for what is missing; `--start` and `--end` load
what lies between them again.

A source is HTTPS on one host, at most 32 MiB a response unless its entry raises `max_bytes` (2 GiB is the most). One that
is neither a file nor a JSON API gets an adapter type of your own: list its module under `adapters:` in `covenant.yaml`.

A key's environment variable is named in the catalog. covenant never records its value in a URL, a header or an error. A
response is stored as sent, so a publisher that repeats your key in one puts it in the lake. A URL is recorded without
any parameter that looks like a key. It is requested without those that can only be one, such as `api_key` or
`password`: name yours under `query_env` or `headers_env`, which is known however a link spells it. `key`, `token` and a
signature are sent as they stand, since they may name a file, a place in a list or a link the publisher signed. covenant
quiets the loggers `httpx` and `httpcore`. A program that turns them up again gets each address without its query.

covenant does not read a site's `robots.txt`: whoever adds a source checks it, with the terms.

A publisher that answers 429, or 503 with a `Retry-After`, is asked again when it says. If that is over five minutes away the
run ends, and until then no run on this lake asks that host. To ask sooner, delete `lake/crawl_state/quiet/HOST`.

## A file you loaded by hand

Its manifest says `by_hand` with the file's name, so provenance does not pass it off as sent by the publisher: `source_url` is
the address it stands for, and `retrieved_at` is when you loaded it. `covenant status` counts such files. To take none in,
set this in `covenant.yaml`:

```yaml
ingest:
  by_hand: refuse
```

Files loaded by hand before covenant kept that mark do not carry it; their landing files do.

## Formats

CSV, TSV, JSON lines, Parquet or JSON; `zip: true` reads any but JSON from a zip archive. For delimited files, `delimiter`, `quoted`, `encoding`
and `skip_lines` say how one is written. For a file that is not quite a table:

| Setting | For |
| --- | --- |
| `one_table: true` | an archive whose single file has a new name each time |
| `row_count_line: 'Trailer record count ([0-9]+)'` | a line under the rows that counts them. A file with another count is refused |
| `text_field: DESCRIPTION` | a delimiter inside unquoted free text. The surplus ones become spaces |

The last two need `quoted: false`. The file in the lake stays as sent. A header that names a contracted field twice, in any case, is refused.
So is a Parquet file that holds one as a decimal of more than 38 digits, which DuckDB 2.0.1 would round without a word.

A time with a zone is read in UTC on every machine. A file in an archive may unpack to 20 times `max_bytes`; for one that
needs more, raise `max_bytes`.

A list or an object of a JSON source is kept as JSON, its keys in order and each number with the digits that were sent. DuckDB's `->>`
and `->` read such a number as a `DOUBLE`, so `1.50` comes out as `1.5` and `12345678901234567.89` as `12345678901234568.0`. Where the digits
count, take it as a decimal: `from_json(held, '{"price": "DECIMAL(19, 2)"}').price`.
A page of a JSON API that lacks the contracted list is refused, since error messages look like that. If the publisher leaves
the list out of an empty last page, say `last_page_may_lack_list: true`. Paging by offset goes on until a page is empty. Give
`total`, with `total_of: load`, wherever the publisher says how many records there are: without it nothing notices that pages
are missing.

## A JSON API

`next` says how a page leads to the next one, and every page is kept as it was sent:

```yaml
adapter: json_api
endpoint_template: https://api.example.com/v1/orders?day={start}
source:
  period: day
  since: 2026-01-01
  headers_env: {X-Api-Key: SHOP_API_KEY}   # the name of an environment variable, never the key
  next: {cursor: next_page_token, parameter: page_token}
  max_pages: 2000                          # 500 unless you say more
  total: count                             # the field that says how many records a page holds
```

| `next` | The publisher |
| --- | --- |
| `{link: next_url}` | sends the address of the next page in this field |
| `{cursor: next_page_token, parameter: page_token}` | sends a token in the first, and wants it back as the second |
| `{offset: offset, limit: limit, size: 1000}` | takes the number of records to pass over, and how many to send |

## How fast, how much, how often

A catalog entry may say, beside `max_bytes`:

| Setting | For |
| --- | --- |
| `requests_per_second: 1` | at most 10 |
| `min_interval_seconds: 0` | at least this long from the start of one request to the next, for a limit that counts by the minute. The slower of the two holds |
| `max_seconds: 60` | how long one request may take |
| `refresh_days:` | how often it is to be loaded again. `covenant status` says LATE after that |
| `license_url:`, `caveats: []` | what a reader of the data should know |
| `meta: {}` | whatever else you record. covenant doesn't read it |

And `covenant.yaml`, for all sources:

```yaml
ingest:
  user_agent: shop-data                    # covenant unless you say. COVENANT_USER_AGENT wins
  row_drop_refuse_fraction: 0.5            # a load with less than this of the accepted copy's rows is refused
  crawl: {time_limit_s: 18000, retry_waits_s: [300, 900], resume_within_s: 3600}
```

A crawl that breaks off asks again after each of `retry_waits_s`, and a later run goes on where it stopped if that is no longer
ago than `resume_within_s`.

## Publishers' terms

`terms:` records what you read, and whether a copy may be kept:

```yaml
terms:
  read_on: 2026-12-25
  may_store: false
  basis: ["https://example.com/terms: no part may be stored or archived."]
```

With `may_store: false` covenant fetches nothing, takes in no file and backs none up. `covenant push` sends no table of a build
that was made from the source either, and names the build: a draft or an earlier one is left out, and where it is the one in use
the whole dataset is refused. A build whose source the catalog no longer has is treated the same, since its terms can't be asked.
`covenant status` names the source and says so if a copy is still in the lake.

## When a file is bad

Files are saved before they are checked, so nothing is lost when a check is wrong.

- **Refused at the door.** A load that lacks a contracted field, holds no rows, or has under half the rows of its period's
  accepted copy, in all or in one table, is named, and no build reads it. `covenant ingest SOURCE --reparse LOAD` checks it
  again from disk; `--accept-drop WHY` takes a smaller one. `held_at` a moment before that still leaves the load out.
- **Refused by the build.** A value that breaks a rule is found when dbt runs, and [the build](builds.md) is refused.
- **Set aside by you.** `covenant ingest SOURCE --reject VERSION --reason WHY` hides an accepted file, and `--restore VERSION
  --reason WHY` brings it back. Do this after a rollback: a new build would read the bad file again.
- **Sent again after that.** The same bytes for the same period are not taken in again. `covenant ingest` says so and ends with
  0: you have decided, builds go on with the file before it, and a nightly job should not fail each night until the publisher
  mends the file. Given by hand with `--file`, or with `--reparse`, they are refused and the command ends with 1.

A run that finds an index page with no link `index_pattern` matches fails too: the publisher has renamed its files, or sent
another page. A name with anything but letters, digits, `.`, `_` and `-`, or with more than 64 of them, cannot be held: `--new` reports
it, loads the others and ends with 1 until `index_pattern` leaves it out.

## A source read without a build

A tool may need an index the moment it is published. `judged: true` in the entry accepts a load only if it passes every error
rule of its contracts, and refuses one that ends before the copy of its period held. To tell where a copy ends, one of its
tables needs a `DATE` or `TIMESTAMP` in its key; `covenant check` names a source that has none. The tool then reads the same
typed table that was judged:

```python
from covenant.lake.store import held_at
from covenant.lake.typed import typed

entry = held_at(
    context.lake, "stress-index", as_of
)  # what was held and accepted then, less what was set aside by then
with typed(context, entry) as con:
    rows = con.execute("select day, value from staging.stg_stress_index order by day").fetchall()
```

Its rules may read its own tables and the seeds under `references:`, nothing a build makes.
