# ADR: finish the contract language once, then freeze it

Approved by the owner on 28 December 2026. What is built follows [the spec](0001-contract-language-spec.md).

## What the owner decided

| Question | Decision | What it means |
| --- | --- | --- |
| **1. Wine's seven portrait steps.** The build runs them for the wines in the cellar. The app runs the same SQL when someone asks about any other wine. | They become contracts, and the app runs the SQL that covenant wrote (spec, item 9). Today's SQL stays until that has passed its test in the real app. | Nobody who uses the app notices. There are about 360 fewer lines of SQL by hand. The usual build of a large cellar takes about 2 seconds longer, and wine has to change how it puts new tables into use. |
| **2. Four features that only health needs:** numbers with commas or percent signs, dates with fractions of a second, joins by a second unique column, and labels taken from a list of allowed values | They are left out now and decided when health moves | Less to build and to test. No model of coffee, wine or QuantFlux needs them. |

| **3. Coffee's handwritten parts, looked at again** on 29 December 2026, after two outside reviews of what was to stay by hand | Every part was built another way and measured. What proved equal goes in before the release (below). | One of coffee's models stays by hand, `int_run_walk`. |

Agreed on 26 December 2026: the 330 tables that health builds only on request wait for health's own ADR, and a slow build only warns.

## Context

Four repositories should describe their tables in ODCS contracts, and covenant should write the SQL. So far each missing feature was found while converting a model, which stopped the conversion and changed covenant again. This time every remaining model was read first.

| Repository | Written by hand | Fits the language today | Needs something new | Stays by hand | Dropped |
| --- | --- | --- | --- | --- | --- |
| coffee-data-tracker | 89 | 35 | 43 | 8 | 3 |
| wine-registry | 25 | 23 | 0 | 2 | 0 |
| QuantFlux | 0 | – | – | – | – |
| health-data-registry | 15 | 10 | 4 | 1 | 0 |

- **Only a few models are real algorithms.** Wine's settings called 14 of its models algorithms. Two are. The other 12 can be described.
- **Health already generates its SQL.** Its own generator writes 663 of its 678 models. Most of them fit covenant's language as it is.
- **QuantFlux has no SQL by hand**, but it is pinned to covenant v0.1.0. The stricter checks refuse 30 of its 44 generated models. For 16 of them an automatic fix is meant to be enough, which hasn't been tried on all of them. The other 14 need changes by hand.
- **Half of the contract text is repetition.** In coffee, wine and QuantFlux, 1,614 of 3,245 columns are handed on from the table below with the same type, and most repeat the description word for word.

The counts come from reading each model. For 13 of wine's models, contracts were also tried and gave the same rows on invented data. The rest is judgement until a contract is built.

## Decision

1. **Finish the language in covenant v0.5.0 before converting more models.** That is three new words (`pairs`, `seed`, `served`), five that do more, three removals, seven repairs, and a way for an app to run generated SQL. The spec gives each one.
2. **Close the list of words once three complete workflows pass:** coffee's weekly crawl score, coffee's comparison with its last release, and wine's portraits. One model per feature isn't enough, because most faults show where features meet.
3. **Then write the contracts one layer at a time.** covenant generates the SQL, and each layer is compared with the old rows. A wrong word can still be mended. A new one stops the work and goes to the owner.
4. **Freeze the language with the release,** after coffee and wine are converted and proven. From then on a new word needs its own ADR and at least three models in two repositories, or ten in one, that today's words can't describe. Mending a fault or a privacy problem is always allowed.
5. **From then on, SQL by hand fails the check.** Two reasons are accepted: recursion, and a call to the project's own Python package.
6. **Test the whole stack on a copy of the real data, then release once.** The work is reviewed in parts before that, because covenant's change alone is over 25,000 lines. Each repository's own session reviews and merges its part.
7. **A slow build warns, it never fails.** The build is still served, and CI stays green.

### What stays by hand

| Repository | Models | Reason |
| --- | --- | --- |
| coffee | `int_run_walk` | Each week is judged by the weeks counted before it |
| wine | `int_buying_families`, `int_taste_versions` | Links followed any number of times |
| health | `fct_dataset_place_year_coverage` | Walks up through every parent of a place |

Health's row matters only once health moves, and this ADR doesn't authorise that move. Its ADR also decides on the four features left out here, the 330 tables built on request, and six generated staging models that label page text by the first pattern that fits.

### Added on 30 December

These came from trying to replace each part that coffee kept by hand. Each gave the same rows as the code it replaces, on invented data.

| Added | Why |
| --- | --- |
| `transform`: covenant writes the dbt model around a function of the project's package | Six Python models needed the same 60 to 100 lines each to read, type and keep their rows. The rules stay Python, because a crawler and jobs call them too. |
| A layer that is never stored | An address is looked up once and may stand in no table |
| The nearest row, more than once, and a join by any unique column | Coffee's usage needs two nearest rows. It is one of the four features that decision 2 had left for health. |
| `rounded`, and a `where` that gives a column its value | The same SQL stood in contracts again and again: about 100 figures of the rows that hold a value, in all four repositories, and about 24 roundings in two |
| `band`, a checked `latency`, `noKey`, and tests that passed without looking | Coffee did the first two by hand. The other two are faults: a check could be silent, or a table could hold a row twice, and nobody was told. |

Tried and left out: a join by "contains" and a running median, with one use each. So was a trace of one private column through all SQL, which is 573 lines for one column. A function that is given a whole batch, or a group of rows, had no use left once the one that is given a row was there.

## Alternatives considered

| Alternative | Why not |
| --- | --- |
| Keep adding words as models need them | This is what made it slow. Every addition stops two repositories and makes them update again. |
| Freeze the language as it is today | Wine would manage, with more tables. Up to 43 of coffee's models would stay by hand. |
| Freeze it before converting | The conversion is what shows whether the words are right. So the list closes first, and the freeze comes with the release. |
| Build every word the audit named | Many serve one model, or say what an existing word already says. The next table lists those left out. |
| Let contracts read coffee's staging views as they are | That keeps two languages for the same thing. Turning the 12 views into contracts removes one. |
| Allow several steps in one contract | Fewer tables and faster builds, but it brings back the stacked queries that the owner ruled out. |
| Keep wine's portrait SQL by hand | It works and it's fast. This is what happens if the app's test in decision 1 fails. |
| Work out every outside wine's portrait during the build | Answers take 16 milliseconds, not about 120, but the usual build takes 41 seconds, not 27. |

### Left out on purpose

| Wanted | What happens instead |
| --- | --- |
| The four features that only health needs | They wait for health's ADR (decision 2) |
| A faster way to make tables | Cut. It was faster in a small test, but not in a real build. |
| Matching city names by similarity | Coffee has it as a setting that is off, because it was wrong more often than right. The setting and its model are removed, and its documents are corrected. |
| Columns to rows | A `source` that names the same model once per column |
| Look up each item of a list | `elements`, then `grain`, or a named rule |
| Rows from a list in the settings | A `seed` file |
| Read a file outside the lake | A raw contract |
| Running totals, shares of a group | An `expression`, or a table and a join |
| Longer expressions than 12 parts | A helper column |

## Consequences

- **Better:** a business rule or a column description stands once. A model can't quietly drift from its contract, because the SQL comes from it.
- **Better:** repositories update covenant once, not once per feature.
- **Cost:** more tables. Wine's 23 models need about 90 contracts with today's words. `pairs` saves about 16 of those. Very small steps are the price of never stacking queries, and the build log shows what they cost.
- **Cost:** contracts already written need small fixes, among them each `matching`, which is turned round. The ones that repeat a column's type and description get shorter.
- **Cost:** a small fix to a rule can change many tables. The version check therefore compares the full contracts of every table.

### Risks

| Risk | What is done about it |
| --- | --- |
| Single rows in four of wine's internal tables differ today, cause unknown | Explained before anything new is built |
| The drafts of covenant, coffee and wine are not all green, and use different covenant commits | They go green on one commit first |
| Rows change without anyone noticing | Old and new are compared in both directions. The spec lists the five differences that are allowed, and any other one stops the work. |
| A model shows a gap after the freeze | It stays by hand with its reason, until an ADR says otherwise |
| QuantFlux can't use the release | Its contracts are tried against it in a copy before the release |
| Wine's builds stay slower. On a small cellar a new bottle takes 10.2 seconds of processor time, against 8.0 on `main`. | Measured again on a quiet machine and reported to the owner. It doesn't hold up the release. |
