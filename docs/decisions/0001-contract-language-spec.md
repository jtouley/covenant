# Spec: contract language v0.5.0

## Rules for every word

- One spelling and one form of SQL. A mistake in a contract is refused with the file, the reason and the fix, before a build starts.
- **`on` always reads the same way:** the other table's column on the left, this table's on the right. In the drafts `joins` and `matching` read opposite ways. Neither has been released, so `matching` is turned round now.
- An empty list, such as `grain: []`, means something different from leaving the word out. Every check has to know that, and so does the version check, which drops empty lists today.
- Every example on this page becomes a test.

## New words

### 1. `pairs`: every match, one row each

`joins` finds one row or none. `pairs` makes a row for every match.

```yaml
- {property: source, value: int_wines}
- property: pairs
  value: {review: {model: int_reviews, on: {maker_key: maker_key}}}
- {property: filter, value: "starts_with(place, review.place)"}
```

```sql
select src.wine_id, review.review_id
from int_wines as src
inner join int_reviews as review on src.maker_key = review.maker_key
where starts_with(src.place, review.place)
```

- A row without a match is left out, and an empty value matches nothing.
- Both tables need a key that a build enforces. The new table's key has to hold both, judged by where each column comes from, not by its name. A key column that `on` makes equal counts once.
- `on: {}` needs a `filter` that compares a column of one side with a column of the other, such as `first_seen <= run.day`. `src.active and run.active` is refused, because it pairs everything with everything.
- `joins` may stand beside it. `grain`, `latest`, `elements`, `history`, `incremental`, `derivedOutput`, `previous`, `next` and a stacked `source` may not: those are a second step.
- The build's record tells the rows in, the pairs out and the most matches for one row.
- **For:** seven of wine's models, one of coffee's.

### 2. `seed`: a small list kept in Git

```yaml
id: flavor_lexicon
customProperties:
- {property: seed, value: flavor_lexicon.csv}
schema:
- name: flavor_lexicon
  properties:
  - {name: note, physicalType: VARCHAR, primaryKey: true, required: true, description: The tasting note as written.}
  - {name: category, physicalType: VARCHAR, required: true, description: The flavour group it belongs to.}
```

- A seed is a kind of table of its own, with no layer and no publisher. Any contract may read it by name.
- The file lies in the project's seed folder. covenant reads it as text and types it as it types raw files, so `001` stays `001`. dbt's own seeds guess types, so they aren't used.
- `covenant check` refuses a missing, extra or repeated column, text that isn't UTF-8, and a name that is already taken.
- The file is part of the build's id, and the build reads exactly the file that was hashed. If it changes midway, the build stops.
- An edited seed explains changed rows, as an edited contract does. The limit on lost rows still holds.
- **For:** eight of coffee's models and four of its tests. Coffee's crawler reads the same lists before any build exists, so it gets the same reader.

### 3. `served`: the table as people read it now

```yaml
- {property: source, value: {served: public_coffee}}
```

Coffee compares this week's catalog with the last one people saw. The earlier build therefore decides the result, so it counts as an input like any other.

| Case | What happens |
| --- | --- |
| No build was ever served | No rows, and the state is "first build" |
| The served table is empty | No rows, and the state is "there" |
| The served build lacks the table or a column | The column is empty and the state names what is missing. A missing key column stops the build. |
| The copy should be there but isn't | The build stops, unless the contract says `mayBeGone` and why. The state is then "gone", never "first build". |
| A value doesn't fit today's type | The build stops |

- **Models can read the state** in a generated table, `covenant_served`, with a row for each compared table and column. Coffee's gate and its report on missing columns need it.
- **The build's id holds the earlier build's id** and the hash of each table read from it.
- **Running again changes nothing.** If everything else is the same as in the build in use, that build is kept. Without this rule, each run would compare a build with itself and serve a new one.
- **`--rebuild` uses the earlier build that was recorded.** If it's gone, covenant says that the build can't be repeated.
- Only a table that is served and kept can be read this way. It may be a later table than the one that reads it, because it comes from an earlier build. Nothing made from it may be `incremental`.
- **For:** seven of coffee's models.

## Existing words that do more

### 4. `latest` works on any source

```yaml
- {property: latest, value: {key: [roaster_id], order: [decided_at desc, batch_id desc]}}
```

- The source no longer needs a declared key. covenant then checks that the order decides. Rows that tie and are the same count as one. Rows that tie and differ stop the build, with how many there are. covenant never picks a winner by itself.
- Coffee's views settle such ties today by silently sorting over all other columns. A contract that has to keep that result writes those columns into `order`, where anyone can see them.
- The order may use a joined or worked-out column, but not one that needs a window. Such a table can't be `incremental`, because a change in the other table could change the winner.
- A key part may be empty when its column in this table says `keyMayBeEmpty` and why. All empty ones then form one group.
- `filter` acts before the choice. Dropping a record whose latest version is a deletion takes a second model. The other way round, deleted records would come back.
- **For:** coffee's staging views, and the models that read them.

### 5. `grain: []`: one row for the whole table

- Every column has to be a figure over all rows, or a fixed value. A plain column is refused, because it would give one row for each row of the source.
- An empty source gives one row with a count of 0. Other figures are empty unless the column has a `default`.
- `joins: {run: {model: int_build_run, on: {}}}` reaches that row. It is allowed only for a table with `grain: []`. If `keep` removed the row, the joined columns are empty and no row is lost.
- **For:** 11 of coffee's models and five of its tests.

### 6. `asofJoin` looks back too

```yaml
- property: asofJoin
  value: {model: int_connectors, equal: [roaster_id], before: run_date, key: probed_on}
```

| Word | Rows that count | Which one | A row that finds none |
| --- | --- | --- | --- |
| `after` | later | the first | kept |
| `on_or_after` | the same day or later | the first | the contract says which |
| `before` | earlier | the last | kept |
| `on_or_before` | the same day or earlier | the last | kept |

- `unmatched: drop` leaves out a row that finds none. The default is `keep`.
- Today `on_or_after` alone leaves rows out, without saying so. It has to say `unmatched` from now on, and `covenant lint --fix contracts` writes `drop` where it stands today. No existing table changes.
- `equal: []` is allowed. The other table then has one row for each date.
- **For:** one of coffee's models.

### 7. A column that is handed on needs only its name

```yaml
properties:
- {name: roaster_id, primaryKey: true, primaryKeyPosition: 1, required: true}
- {name: country}
```

| Taken from the column below | Always written here |
| --- | --- |
| Type, with its scale and inner fields | Key and `unique` |
| Description | `required` |
| Allowed values | Relationships |
| Classification | Quality rules, and limits such as a minimum |

- This holds for a column that is handed on as it is, or by a plain `from`. A column that is worked out, mapped, a figure of a group or given a default says its own type and description. What a column says again word for word is refused, and `covenant lint --fix contracts` takes it out. In a stacked source, all parts have to agree.
- `required` is never taken over, because a join can leave a column empty.
- A column with a limit writes its type here too, because ODCS reads the limit by the type beside it.
- **Versions** are compared on the full contracts, before and after, for every table. A type or an allowed value that changes below needs a new version in each table that carries it. A corrected description doesn't. Neither does writing the same contract shorter.
- The full contracts go into the facts file that repositories already read, not into more files in Git.
- **For:** up to 1,614 columns in coffee, wine and QuantFlux.

### 8. A rule can list what breaks it

```yaml
quality:
- id: positive_price
  description: A recorded price per 100 g is above zero.
  dimension: conformity
  severity: error
  type: sql
  query: select coffee_id from {object} where price_per_100g <= 0
  mustBe: 0
  customProperties:
  - {property: listsBroken, value: true}
```

- The query selects the whole key of each broken row. covenant counts all of them for `mustBe` and keeps the first 20, in key order.
- The keys stay in a file on the machine that built. They never go into a log, the build's manifest or anything that is pushed.
- Nothing is listed where the project already hides values: a private project, a private source, or any table marked `keepNoCopy`. The same goes for a `derivedOutput` table.
- `covenant check` runs the query on empty tables and refuses it if a row comes back. That catches a `count(*)` written by mistake. A misspelled property of a rule is refused too.
- **covenant's own checks list theirs without being asked:** keys, `required`, allowed values, limits and relationships. The same 20 rows, the same file and the same privacy apply. Only a rule that someone writes needs the word, because covenant can't know whether its query selects keys. (Added on 28 December 2026.)
- **For:** 25 of coffee's tests.

## An app can run generated SQL

### 9. `queries`: the same steps, over rows that aren't in a table

```yaml
# covenant.yaml
queries:
  wine_portrait:
    model: int_portraits
    inputs:
      int_portrait_subjects: given
      int_review_words: {served: mart_review_words}
      int_page_evidence: empty
```

- **Each input says where its rows come from:** the app gives them, a served table has them, or there are none. Wine needs all three. Page evidence belongs to wines in the cellar and must never reach an outside wine.
- The shared steps end at one row for each subject. `mart_wine_summaries` only renames it for the cellar.
- The query is put together from the SQL that dbt compiled, so rules and settings are the build's own.
- It is stored with the columns and types it takes and gives, in one folder with the tables of that build. The app opens one build for each question and stops with a clear message if the two don't fit.
- **Wine has to change for this.** It moves its tables into place one by one today. It needs a folder for each build and one pointer to the build in use.
- `covenant check` refuses an input that nothing reads, a step that reaches a table the app doesn't have, and a Python, `incremental`, `history` or `served` step on the way.
- A test runs the query on the build's own rows and compares it with the table.
- **For:** wine's portraits. Health has its own version in `live.py`.

A prototype gave the same answers as today for 67,210 questions about invented wines. It didn't test an installed app without its source files, or a question asked while a new build goes live. Those are part of the third workflow below. Until it passes, wine's present SQL stays.

## What goes away

| Removed | Replaced by |
| --- | --- |
| `views:` and `staging.yml`, a second language that only coffee uses | A contract for each of the 12 views. A contract may list `leavesOut`: then every column of the source is either taken or named there, as the views check today. |
| A hand-written `row_number() = 1` with `keep` | `latest`, where both choose among the same rows. The best three of a group, or a rank that another model reads, stay as they are. |
| `parsing` and `files` as reasons for SQL by hand | Contracts. They go only once wine's three hardest cases give the same rows: `int_first_lines`, `stg_page_windows` and `int_review_colours`. |

## What is mended

Each repair starts with a test that fails today.

| Fault | After |
| --- | --- |
| A table that reads itself with `from` joins each row to itself. In a trial, 113 of 767 rows were silently wrong. | Refused, unless `joins` names the way |
| A relationship declared on the table's own column is ignored | Used, if the column is handed on as it is. Refused for a worked-out column. |
| `mapped` can't read a column of its own table | It can, in any order. A circle is refused. |
| A table whose key only warns can't be joined | Allowed if `grain` or `latest` makes exactly those columns unique. A grain of shop and week says nothing about shop alone. |
| A rule's variable inside quotes fails with a misleading message | The message names the file, the variable and the fix |
| The version check doesn't see an empty list | It does |
| A data product names one missing input at a time, and only once a model is converted | It names all of them at once, with the path to each |

## Faster builds

**Skip what didn't change.** Where a program runs dbt itself into the same warehouse each time, as wine does, a model runs only if something it's made from changed. `covenant build` makes a new warehouse each time and never skips.

Before it ships, it has to notice a file that changes while dbt runs, and new data in DuckDB's write-ahead file. Skipped and full builds of wine are compared after each of 30 changes, among them a deletion, a late correction, an interrupted build and a failing test.

covenant's own way of making tables is cut. It was faster in a small test, but not in a real build of coffee or wine.

Wine on a small invented cellar, in seconds of processor time. These are single runs on a busy machine, so they show a direction and no more:

| Build | `main` | Contracts, before skipping | Contracts, now |
| --- | --- | --- | --- |
| A new bottle | 8.0 | 14.5 | 10.2 |
| The next day | 9.5 | not measured | 8.4 |
| First build after an update | 10.4 | 17.3 | 17.6 |

### Slow builds warn

- Each build logs its time, processor time, memory and the time of every model, in a log beside the builds. They are no part of the build's id.
- covenant warns when a build takes over 20% and over 2 seconds more processor time than usual. Usual is the middle one of the last five good builds of the same kind on the same kind of machine. With fewer than five, it only logs.
- The warning names the models that slowed down. The build is still served and the exit code stays 0.
- A skipped check, old data or a half-written warehouse still fails, however fast the build was.

## Three workflows that have to pass

They use the features together. Each runs on copies, from an empty start, twice in a row, after a failure, and after going back to an earlier build.

| Workflow | It passes when |
| --- | --- |
| **Coffee's weekly crawl score** | The same roasters count each week as today, also those no longer tried. Nothing from a later week reaches an earlier one. |
| **Coffee's comparison with the last release** | The same inputs and the same earlier build give the same flags and decisions. Another earlier build never reuses them. |
| **Wine's portraits, in the cellar and outside it** | Both give today's answers, also when there is none. The app runs without the source files. One question never mixes two builds. |

## Comparing old and new

- Columns, their order, types and keys are compared first. Then all rows, in both directions, with repeated rows counted.
- The new contracts are compared with coffee #365 and wine #126, the last green drafts with the old SQL. The whole stack is then compared with `main`.
- Each comparison notes the commit of the repository and of covenant, the versions, the day and the earlier build.
- Only these differences are allowed, each checked on its own column, never with a general tolerance:

| Repository | Difference |
| --- | --- |
| coffee | A figure on exactly half a unit rounds up. This covers prices per 100 g, market figures, shots, bags and crawl scores. |
| coffee | A bag of 0 g or a dose of 0 has no figure. It was infinite. |
| wine | A critic's same years, spelled two ways: always the same one is named |
| wine | Two equal buying statements with different lists: always the smaller one counts |
| wine | An order expected on a day that doesn't exist, such as 31 February, can be overdue |

## Order of work

1. **Get to a sound start.** covenant #39 goes green and is read on its own. Coffee and wine use the same covenant commit. The four wine tables that differ today are explained.
2. **Mend** the seven faults.
3. **Build** words 1 to 8 and the removals. Each gets one real model and one contract that has to be refused.
4. **Build** `queries`, the skipping and the build log. These touch what is served, so they are reviewed apart from the language.
5. **Pass the three workflows.** The list of words is then closed.
6. **Write the contracts**, one layer at a time. A wrong word can still be mended, with a small failing example. A new one stops the work and goes to the owner.
7. **Rehearse** the whole stack once on a copy of the real data, including going back to the earlier release. QuantFlux's contracts are tried against it in a copy, without changing its repository.
8. **Release** v0.5.0 once. The language is frozen from here. Each repository's own session reviews and merges its part.

QuantFlux's update and health's move are not in this work. Each needs the owner's own yes.

## Done means

- [ ] The three workflows pass on the commit that is released.
- [ ] The check refuses any SQL by hand that isn't in [the decision's list](0001-contract-language.md#what-stays-by-hand).
- [ ] Rows are the same as before, but for the differences listed above.
- [ ] Each rule that guarded something before still does, with the same severity.
- [ ] No test or data check was loosened to get there.
- [ ] Going back to the release before works, with its data and its query.
- [ ] covenant, coffee and wine pass all their checks on Linux, and covenant on Mac too.
