# ADR: declared checks that the standard has no field for

Under decision "typed operations" (PR #188). Approved by the owner on 2 January 2027 with one change, made below: parts of a total are never taken from an enum. Nothing is built yet. Range, allowed values, required, unique and missing codes stay ODCS; these checks are only for the rest.

## Form

`type: custom`, `engine: covenant`, on the table, and exactly one word under `implementation`: `band` (today's), `row`, `same` or `total`. A running total is not a check word (below). Any unknown key is refused. Other engines cannot run these.

`when:` and `holds:` are strict formulas (the typed operations' reader), read strictly in a check even without `formulas: strict`. `when` picks the rows; where it is unknown, the row is unknown.

## Four outcomes

Each rule ends in one outcome, with the words of the draft decision on publication evidence (#210):

| Outcome | In records | When | `severity: error` | `severity: warning` |
|---|---|---|---|---|
| Passed | `passed` | at least one row or group was judged, and none failed or lacked evidence | publishes | publishes |
| Failed | `failed` | a row or group breaks the rule | holds | told |
| Insufficient evidence | `insufficient_evidence` | an input is empty, `when` is unknown, or something required or expected is not there | holds | told |
| Does not apply | `not_applicable` | `when` is false wherever there are rows, or there is nothing the rule is about | publishes | publishes |

Failed comes before insufficient evidence. Insufficient evidence and does not apply are never counted as passed, and are counted apart. A query that cannot run is an error, recorded with its cause, and holds as it does today.

## What must be there

An empty table is not one case. What was left out on purpose does not apply. What the contract requires and cannot be found is insufficient evidence. Otherwise taking away the last part would lift the hold that taking away the total had put on.

- A rule about each row (`row`, `same` and a grouped `total` without `expect`) is about the rows that are there. On an empty table it does not apply, and it cannot see a group that is gone. It makes no claim that there are rows.
- A `total` without `by` is one grand total, and the rule requires it. No rows, no total row or no part: insufficient evidence. Rows that `when` all leaves out, on purpose: does not apply.
- **Expected groups are named by keys of another table**: `expect: {from: area_weeks}` on `same` or `total` reads the columns of `by` from that table. An expected group with no row at all is insufficient evidence, beside any group that passes. One whose rows `when` all leaves out does not apply. An expected table with no row is insufficient evidence. To leave a population out on purpose, leave it out of `when` or of the expected keys. A group that nobody expected is judged like any other.
- **That a table has rows at all** is ODCS's own check beside these, `metric: rowCount` with `mustBeGreaterThan: 0`. The two are recorded apart and decide together: the build publishes only if neither holds it. On an empty table the row rule does not apply and the count fails. A rule that does not apply never makes up for another.

```yaml
- name: reprints_agree
  type: custom
  engine: covenant
  severity: error
  implementation:
    same:
      by: [area, week]
      columns: [value]
      expect: {from: area_weeks}
```

The cases are tests by these names: `test_an_empty_table`, `test_a_total_missing_with_its_parts_there`, `test_a_condition_that_is_false`, `test_a_condition_that_is_unknown`, `test_a_missing_expected_group_beside_a_good_one` and `test_a_true_zero_total` (a total of 0 whose parts are all there and add to 0 passes).

## Three words

| | `row`: something about one row | `same`: rows of a group agree | `total`: parts make up a total |
|---|---|---|---|
| Takes | `when`, `filled: [..]`, `empty: [..]`, `holds`, `across` | `by`, `columns`, `when`, `expect` | `of`, `by`, `across`, `relation: equals` or `at_most`, `within`, `group`, `when`, `expect` |
| Covers | a <= b; a ratio; parts side by side in one row; a value there when another says so | one column settles another; printed again must agree | parts in rows |
| Empty | `filled` empty or `empty` filled: failed. Other formula result unknown: insufficient evidence | an empty cell is a value: empty beside 5 disagrees | empty total or part: insufficient evidence |
| Missing part | with `across`, an absent row is an empty value | a reprint that is absent is not seen; one row alone: does not apply | no total row, or a written part with no row: insufficient evidence. With `at_most` and parts that cannot be below 0, already over: failed |
| Ties | with `across`, two rows for one name: failed | none | two total rows: failed |
| Rounding | none added; write the tolerance | exact | exact; `within` is required for `DOUBLE` |
| Cannot see | a wrong value that still fits; rows that never came | all copies wrong alike | errors that cancel; one lost row among several under the same part value; a whole group gone |

`across` turns the rows of a group into one row, so a ratio may stand in rows: `across: {column, value, by, as: {name: label or labels}}`. Labels not named are not read.

## Facts that belong to the data, not to a check

Both are `customProperties`, since ODCS has no field. Serving needs them too.

- **Running total**, on the column: `{property: runningTotal, value: {over: month_start, restarts: current_season}}`. The check follows from it, with severity `warn` (publishers revise). A series is the key without `over`. Lower than the last filled step: failed. Equal: passed. An empty step: insufficient evidence; the next is compared with the last filled one. Two values at one step: failed. One step: does not apply. Serving reads the latest step and never adds them. It cannot see a total that froze.
- **Which rows are totals, and what makes them up**, written out. Where a column's value marks the total, on that column: `{property: totals, value: {value: All, parts: ['Under 18', '18 and over']}}`, or `groups: {five_year: [..], broad: [..]}` where more than one set makes it up, each by itself (`group:` in a check picks one). Where no single value marks it (`2019-2023` beside single years), the table's `totalRows` condition, which health already writes, says which rows are totals, and the check writes the parts as a condition.
- **Parts are never "every other value".** An enum says what is a member, not that the members split the whole: with All, Under 18, 18 and over and 65 and over, adding all but All counts some people twice. A contract with a total and no written parts is refused, naming the column and `parts`.
- **Deriving the parts** is allowed only when declarations establish all four: the parts exclude each other, they cover the total, the measure adds up over that dimension, and the rows are comparable. Today no contract can: neither ODCS nor any health property states exclusivity or coverage. So the first version has no derived way.

## Five rules of health that wait for this

```yaml
- name: rates_match_counts
  type: custom
  engine: covenant
  severity: warning
  implementation:
    row:
      across:
        column: statistic
        value: value
        by: [table_title, place, sex, race, age_group, transmission, population_group, year]
        as: {rate: rate, n: count, pop: [population, estimated population]}
      when: rate is not null
      filled: [n, pop]
      holds: abs(rate - 100000 * n / nullif(pop, 0)) <= 0.051 + 50000 * n / nullif(pop * pop, 0)
- name: repeated_rows_agree
  type: custom
  engine: covenant
  severity: warning
  implementation:
    same:
      when: >-
        statistic in ('count', 'population', 'estimated population', 'rate') and sex = 'All'
        and race = 'All' and age_group = 'All' and transmission = 'All' and population_group = 'All'
      by: [place, statistic, year]
      columns: [value]
- name: only_case_count_rows_have_outcomes
  type: custom
  engine: covenant
  severity: error
  implementation:
    row:
      when: summary_table <> 'PathogenCaseCounts'
      empty: [hospitalized, deaths, outbreak_associated, travel_associated]
- name: case_count_rows_have_outcomes
  type: custom
  engine: covenant
  severity: error
  implementation:
    row:
      when: summary_table = 'PathogenCaseCounts'
      filled: [hospitalized, deaths, outbreak_associated, travel_associated]
- name: site_and_age_rows_name_theirs
  type: custom
  engine: covenant
  severity: error
  implementation:
    row:
      holds: >-
        (summary_table = 'PathogenBySite') = (site is not null)
        and (summary_table = 'PathogenByAge') = (age_group is not null)
- name: percent_matches_counts
  type: custom
  engine: covenant
  severity: error
  implementation:
    row:
      when: percent_resistant is not null
      filled: [resistant_isolates, isolates_tested]
      holds: abs(percent_resistant - 100.0 * resistant_isolates / nullif(isolates_tested, 0)) <= 0.06
- name: weeks_run_sunday_to_saturday
  type: custom
  engine: covenant
  severity: warning
  implementation:
    row:
      when: period_group = 'By Week'
      filled: [week_ending_date]
      holds: >-
        dayofweek(week_ending_date) = 6 and week_ending_date = end_date
        and date_diff('day', start_date, end_date) = 6
```

Three more such rules are `row` too. Two that ask a yearly row to cover its calendar year: `filled: [year]` under `when: period_group = 'By Year'`. One that holds a heading to the place of its code: today's `ends_with(...)` formula; an unlisted code then gives insufficient evidence, not a silent pass.

Parts in rows, not one of the five: `total: {of: cases, across: summary_table, group: site, by: [year, pathogen], relation: equals}`. That the sites add up is health's observation, not CDC's rule: `warn`.

**Tried:** I wrote the five as SQL by hand and ran them on health's rows, which are few. None failed and none was unknown. The rate rule: 114 groups in each of its two tables. The reprint rule: 18 reprinted groups agree in each, 120 are printed once. The case-count rules: 5 rows. The percent and week rules: 1 row each. Faults planted by hand earlier are caught by these definitions as read, not as run: no code exists.

## Today's SQL checks each takes over

Sorted by script from the form of the SQL. **An upper bound:** only the five above were translated.

| | health (1,205) | four other repositories together (173) |
|---|---|---|
| `row` | 369 | 95 |
| `row` with `across` | 15 | 0 |
| `same` | 6 | 5 |
| `total` | 55 | 1 |
| running total, on the column | 1 | 0 |
| **these** | **446** | **101** |
| one column, no condition (standard or derived) | 354 | 11 |
| duplicate keys (`primaryKey`, `unique`) | 162 | 1 |
| a figure with a limit: rows, members, share filled | 204 | 17 |
| other, or not read | 39 | 43 |

Rules in dbt or pytest are not counted.

**Not covered:** every member present in each group; more than one row compared in order (gaps, jumps); joins to another table; a share of a group's sum.

## Decided by the owner

- The four outcomes are kept apart in reports and counts.
- Insufficient evidence follows the check's severity: `error` is a required guarantee and `warning` an advisory one. A converted rule that passes today over an empty cell says so; `when: x is not null` keeps the old reading. How many rules that is has not been counted.
