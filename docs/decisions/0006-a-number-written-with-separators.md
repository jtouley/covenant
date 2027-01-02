# ADR: a number written with separators

Decided on 1 January 2027.

## The fault it prevents

A publisher writes `1,005` for a thousand and five. covenant refuses it, which is safe, and no word says how to read it
([#138](https://github.com/jtouley/covenant/issues/138)). Today the raw table can keep the text, and the first table after it can take
the commas out: `try_cast(replace(count, ',', '') as bigint)`. That reads `1,00` as 100, and nothing tells of it.

## Decision

One new word, `thousandsSeparator`, on a number column that reads the publisher's text. Its only value is `","`.

```yaml
- name: reported_count
  physicalType: BIGINT
  customProperties:
  - {property: sourceField, value: count}
  - {property: thousandsSeparator, value: ","}
```

A text counts as grouped when it is a sign or none, one to three digits of which the first is not 0, then at least one group of a comma and
three digits, then decimals or none. Its commas are taken out, and it is read as any number is. Blanks around it are trimmed first.

| The publisher writes | Read as |
| --- | --- |
| `1,005`, `1,000,000`, `-1,005`, `+1,005` | the number |
| `1005`, `5` | the number, as today: one publisher writes both |
| `1,614.0` | 1614.0, and 1614 in a whole-number column |
| `1,005.5` | 1005.5. A whole-number column refuses it. |
| `1,005.567` in a `DECIMAL(18, 2)` | 1005.57, rounded as a number without a comma is |
| `1,00`, `12,34`, `,005`, `1005,000`, `0,005`, `01,005` | refused |
| `1,005.`, `1,005e3`, `1,005%`, `(1,005)`, `<1,000`, `1 005`, `1.005,5` | refused |

**Beside the other words:**

| Word | What happens |
| --- | --- |
| `missingCodes` | Compared first, with the text as the publisher sends it. A code `9,999` is a code. |
| `reasonFor` | A grouped number is a value, so it gives no reason. `1,00` has a digit and stops the load, as any other form does. |
| `tolerateUnreadable` | As today: what is refused is kept as missing and warned of |
| `minimum`, `maximum`, rules | Judge the number |
| `DATE`, text, true or false, JSON, a model's column, a seed, `raw: {read: typed}` | The word is refused |
| A raw table that covenant doesn't read (`raw: {dir: null}`) | It loads. The word says how the publisher writes the number, and changes nothing that covenant does |

## Does it meet the freeze

[ADR 0001](0001-contract-language.md) asks for ten models in one repository. At health `daa5c20`, 22 of 186 raw contracts say
`thousandsSeparator: ","`, on 26 columns: 14 `DOUBLE` and 12 `BIGINT`. None of coffee's, wine's or QuantFlux's contracts asks for it.

Today's words can *write* the reading, as the expression above. They can't hold it to whole groups of three.

**Measured** on 1 January 2027 on 52 files from data.cdc.gov, 2,064,404 rows: the datasets that health's contracts name and that have no
more than 300,000 rows. Eight larger ones were not read.

| Form with a comma | How many | Where |
| --- | --- | --- |
| Whole groups of three, no decimals | 457 | `jkcx-ndu8`, `count`: 1,005 to 22,793 |
| Whole groups of three, with decimals | 1 | `8w4j-reb4`, `coverage_estimate`: `1,614.0` |
| Any other grouping, a sign, a percent sign | 0 | |

`jkcx-ndu8` also writes 1,305 numbers of a thousand or more without a comma. The rule above, tried as SQL on both columns with DuckDB
2.0.1 and covenant's own pattern of a number, read all 44,754 numbers there as the same value with the commas taken out, and nothing else as
a number.

`1,614.0` is a coverage in percent, of 79 people. It can't be right, and the word reads it as written. A `maximum: 100` finds it.

## Health's contracts, on paper

| Contracts | What their column says beside the comma | With the word |
| --- | --- | --- |
| `cdc_heptracker` | codes `—`, `U`, `N`, `S`, `UR` | Yes, with `reasonFor` |
| `cdc_mmp_by_group`, `_characteristics`, `_services`, `_trends` | codes `—`, `–` | Yes |
| `cdc_nndss_annual_tables` | codes `—`, `N`, `U` | Yes |
| `cdc_flu_vaccine_effectiveness`, `cdc_sti_state_rates` | code `n/a`, code `NA` | Yes |
| `cdc_tb_age_group`, `_race_ethnicity`, `_reporting_areas` | nothing | Yes |
| `cdc_nursing_home_vax_coverage` | nothing | Yes. `1,614.0` is read. |
| `detroit_dhd_covid_demographics`, `_vax_michigan`, `_zip` | nothing | Yes |
| `mdhhs_imm_report_cards`, `_sti_county`, `_sti_trends`, `_sti_trends_2015_2024`, `_vpd_annual` | nothing | Yes |
| `mdhhs_hiv_trends`, `_trends_2015_2024` | `percentSign` on the same column | **No** |

20 can say what they say today and 2 can't. Only the two `cdc_` files above were read; the rest stands on the contracts.

## What it doesn't protect from

- **A comma that is the decimal point.** `1,5` is refused, but `1,500` is read as fifteen hundred. The contract says which the publisher means.
- **A figure that is wrong at the publisher,** as `1,614.0` above.
- **Commas inside text,** such as `1,204 (3.5)` or a range. The column stays text.
- **Percent signs, currency signs, spaces or apostrophes as separators.** They are refused as today.

## Alternatives considered

| Alternative | Why not |
| --- | --- |
| Read whole groups of three without being told | In some countries the comma is the decimal point |
| Take out every comma | `1,00` would be 100 |
| A space and an apostrophe too, as health's own word allows | No contract of health uses them |
| A word that is only true, such as `groupedDigits` | It hides which character is meant, and health already writes this one |
| A `numberFormat` with a layout | More to say and to check, for one form that was found |
| `percentSign` in the same change | Two contracts need it. ADR 0001 names it with the comma, so the freeze's ten are counted for the comma alone. |

## Cost

- One property, with a class in `change_classes.yaml` beside `missingCodes`.
- Health's contracts keep their line. The two with a percent sign stay on health's own staging.
- Health's word reads `0,005` as 5, and covenant would refuse it. None of the 52 files read here holds one.

## Done when

- Each row of the first two tables has a test.
- `cdc_heptracker` and `cdc_nursing_home_vax_coverage` are read by covenant and by health from the same files, with every value and code equal.
