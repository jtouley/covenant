# ADR: what a figure may be added up across

On hold since 1 January 2027. The two words would refuse nothing that health builds today: 2 of its 702 SQL files add up. Health's sums are
made when a question is asked, and its own code refuses the wrong ones there, so the words wait for the package for queries
([#43](https://github.com/jtouley/covenant/issues/43)), which would read them. A second repository, or a model built by covenant that
adds such figures up, would reopen it. 0002, 0003 and 0004 are in open pull requests.

## The fault it prevents

CDC's [hepatitis table](https://data.cdc.gov/d/jkcx-ndu8) counts the same cases once for the nation, once by state, and again by sex, age
and each other grouping. Added up, its case rows of Acute Hepatitis B for 2023 make 32,193. CDC's own `Total` row says 2,214. Nothing in a
contract can say this. `{sum: reported_count}` with `grain: [condition, year]` is a valid figure, and the table would be served.

health-data-registry refuses such a sum when a question is answered. Only counts are summed, a running total is read at one value, nothing
is added across a column whose values overlap, and total rows are left out unless a figure asks for them. covenant has no word for any of it.

## Decision

Two new words. covenant enforces the rule. The contract says what it means for its publisher.

| Word | On | Value |
| --- | --- | --- |
| `sumWithin` | a number column | `never`, or columns of the table: a sum of it is right only within one value of each. `[]` is none: it adds up. |
| `totalRows` | a table | a true or false column: true where the row already adds up other rows |

```yaml
customProperties:
- {property: totalRows, value: is_total_row}
schema:
- name: fct_hepatitis
  properties:
  - name: reported_count
    customProperties:
    - {property: sumWithin, value: [condition, grouping, stratum, case_or_death]}
  - name: rate
    customProperties:
    - {property: sumWithin, value: never}
```

A unit that differs from row to row needs no word of its own: the column that holds the unit stands in the list.

A later table that adds up over the years is then written so, with words that exist:

```yaml
- {property: filter, value: "is_total_row and case_or_death = 'Case'"}
- {property: grain, value: [condition, grouping, stratum]}
# and on the new column
- {property: measure, value: {sum: reported_count}}
```

| What a later table does | What `covenant generate` does |
| --- | --- |
| Adds up a `never` column, by `measure` or by `sum(...)` in an `expression`, over a window too | Refuses it |
| Adds up a column with a list | Each column of the list is in `grain`, or has one value: in the `where` of the `measure`, or in an `and` part of the `filter` written `column = value`. Else it refuses, and names the columns. |
| The sum it makes | Takes over the listed columns that are in its `grain`. Nothing is said again. |
| Takes the column as it is, by its name, `sourceField` or `from` | Takes the rule with it. The listed columns come along too, or the `filter` holds them to one value. Else it refuses. |
| Works something else out of it: `expression`, `mapped`, `average`, `max`, a row before | The new column says its own `sumWithin`, `[]` where it adds up. Else it refuses, since covenant can't know what SQL made. A count needs none. |
| Makes a `measure`, or an aggregate, from a table with `totalRows` | It says which rows: `is_total_row` or `not is_total_row` in `where` or as an `and` part of `filter`, or the flag in `grain`. Else it refuses, a count too. |
| Takes rows of such a table one for one | It takes the flag and says `totalRows`, or its `filter` has one of those two parts. Else it refuses. |
| **Adds up total rows on purpose** | `filter: is_total_row`, or `where: [is_total_row]`. The listed columns still apply. |

A build checks one thing: the column that `totalRows` names is true or false in every row, never empty.

Both words stand in the file that `facts:` names, so a program that answers questions reads the same declaration as the build.

## Does it meet the freeze

[ADR 0001](0001-contract-language.md) asks for ten models in one repository that today's words can't describe. Today's words can write the
flag and the filter. They can't hold a table to either. Counted on 1 January 2027 (health at `daa5c20`, the others on `main`):

| Repository | What has the need |
| --- | --- |
| health | 114 of 224 published tables name total rows, 112 of them by a column `is_total_row`. 140 of 186 semantic models have a column that nothing is added across. 17 of its 60 sums read total rows on purpose. 35 unit columns in 27 tables differ by row, judged by the wording of the unit. |
| QuantFlux | One semantic model says that shares and values are never added across `period_of_report`. One contract adds up `cash_amount` under `currency = 'USD'`. 10 of 55 tables have a ratio or a price per share, going by the column names. |
| coffee | 22 of 294 tables have a price per 100 g, a median, a ratio or an average. No column is a `measure` of a sum. |
| wine | 9 of 35 contracts have a strength, a rating, a score or a share. No column is a `measure` of a sum. |

Health alone meets it. Three models in two repositories would be a weak claim: coffee and wine would use neither word today.

Nor would these words refuse anything that health builds today. 2 of its 702 SQL files add up: one keeps `cases` and `deaths` apart, and one
counts problem rows. Its sums happen when a question is asked. The words protect the tables that are written next, and they move the
declaration to where covenant and health's own query layer read the same one.

## Twelve of health's tables, on paper

| Table | Health says | With the words |
| --- | --- | --- |
| `fct_cdc_heptracker` | total rows; never across condition, grouping, stratum, case or death | Yes, as above |
| `fct_cdc_nndss_weekly` | week counts never across conditions; year to date at one week; 52-week maximum never | Yes: `[condition]`, `[condition, mmwr_week]`, `never`. The note that weeks undercount a year is not said. |
| `dim_census_state_pop_age` | never across sex or origin; national sums read total rows | Yes: `[sex, hispanic_origin]`, and `filter: is_total_row` |
| `dim_census_county_pop` | never across summary level; state rows are total rows | Yes: `[summary_level]`, and `totalRows` |
| `fct_cdc_abcs_group_a_strep` | rates, shares and counts in one column; no sum | Yes: `never` |
| `fct_cdc_abcs_pneumococcal_serotypes` | never across site; one sum reads `All_Sites` | Yes: `[site]`, and `filter: is_total_row` |
| `fct_nchs_resp_deaths_pct` | deaths add across weeks, percents don't; never across cause or group | Yes: `[cause, group_kind, demographic_group]` on the counts, `never` on the percent |
| `fct_cdc_beam_report` | isolates at one pathogen and source; outbreaks count in every state | Yes: `[pathogen, source_type]`, `[place]`, and `never` on the national count |
| `fct_cdc_haicviz_cdi` | counts and rates in one column; counts are summed | **Half:** `[topic, view, epi_class]` keeps them apart, and still lets rates of one topic be added. A column of counts alone does it. |
| `fct_mdhhs_sti_trends` | counts and rates in one column; no sum | Yes: `never` |
| `fct_hhs_hospital_capacity_facility` | averages per day; counts with hidden small figures | Yes: `never`, and `[hospital_name]` |
| `detroit_covid19_weekly` | never added across `measure` | Yes: `[measure]`. Its own SQL is by hand and is not judged. |

Health's raw contracts give total rows as a condition, 80 of them. Such a condition becomes a column in the first table after the raw one.

## What it doesn't protect from

- **A column that says nothing.** It adds up as today. Health can ask for a word on every figure in a test of its own.
- **Queries that covenant didn't write:** a question, a dashboard, a model whose SQL is by hand or whose rows a function gives.
- **The first table after a raw one,** until it has made the flag.
- **Averages and medians across groups** that should not be mixed. Only sums are judged.
- **Counts and rates in one column,** as above. In health's semantic models 13 columns are a count in some rows and not in others.
- **A `filter` written another way,** such as `column in ('a')` or `not (is_total_row or ...)`. It is not read, so the table is refused.
- **Totals that are joined,** or that `latest`, `keep` or `pairs` chooses from.
- **A flag or a list that is wrong.** No build adds the parts up against a total: a publisher doesn't always say that they make it.

## Alternatives considered

| Alternative | Why not |
| --- | --- |
| A kind of figure: count, rate, estimate, and so on | Health has ten. covenant would only ask of each whether it adds up, and along what. |
| Every number column has to say whether it adds up | It fails closed, and it stops three repositories that have no such tables. |
| A unit on each column, which covenant compares | The list holds the unit column already. Units are the repository's words. |
| `where` leaves total rows out by itself | Rows would be left out without anybody saying so |
| Judge any `filter` | SQL has too many ways to say one thing. Two forms are read. |
| Leave it in health's semantic layer | A table built by covenant would pass it by, as would another repository |

## Cost

- A list is repeated on each count that shares it. Health's semantic models declare 135 counts and 249 other figures.
- health renames its `totalRows` values: a column name, and no `none` where there are no total rows.
- QuantFlux says `sumWithin: [currency]` only if it wants the rule. Its table passes as written.
- A table that is made from such a column may have to name its own rule, also where it is `[]`.

## Done when

- Each row of the table of refusals has a test, and so has each way around it that the review finds.
- Both words have a class in `change_classes.yaml`.
- `fct_cdc_heptracker` and `dim_census_state_pop_age` are read with the words, and one refused and one allowed table stand on each.
