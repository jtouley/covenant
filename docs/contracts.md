# Contracts, the catalog and layers

You write three kinds of file, and covenant does the rest. `covenant init` writes a full example of each.

## A catalog entry

It says where a source is and how to read it (`catalog/shop-orders.yaml`). [Sources](sources.md) has the rest.

```yaml
id: shop-orders
title: Orders exported by the shop, one file a month
endpoint_template: https://example.com/exports/orders-{period}.csv
adapter: file            # or json_api: pages by link, cursor or offset
source: {format: csv, period: month, since: 2026-01-01}
```

## A contract

It says what a table holds. This one is read from that source, one column shown:

```yaml
customProperties:
- {property: catalogSource, value: shop-orders}
- {property: member, value: file}
schema:
- name: orders
  properties:
  - name: ordered_on
    physicalType: DATE
    required: true
    customProperties:
    - {property: sourceField, value: order_date}   # the publisher's own name for it
```

A contract for a later table names its `layer` and the `source` table it is built from, and optionally a `filter`, a
`grain`, a `latest`-row rule, a join, and an SQL `expression` per column. From those covenant writes the dbt model, its
enforced types, its tests and its documentation. Leave out `source` and you write the SQL yourself, with the contract
still enforced on it. The top of [`contracts.py`](../src/covenant/contracts.py) lists every property. One it does not
know is refused.

A `sourceField` may also be a fact about the file instead of a field in it: `file:last_modified`, when the publisher's
server says it last changed the file, and `file:retrieved_at`.

ODCS rules of type `text` and `custom` are counted by `covenant generate` and never run.

## `covenant.yaml`

It says how the tables are layered, once:

```yaml
raw: {dir: staging, schema: staging, prefix: stg_, materialized: table}
layers:
  intermediate: {dir: intermediate, schema: intermediate, prefix: int_, materialized: view}
  marts: {dir: marts, schema: marts, materialized: table}
```

| Layer | Holds | Written by |
| --- | --- | --- |
| the lake (bronze) | the publishers' files, byte for byte, named by their hash | `covenant ingest` |
| staging (`raw:` above) | those files typed as the contract says; all rows, or the latest per key if the contract asks | generated |
| intermediate (silver) | one row per thing: latest, joined, derived | generated, or your SQL |
| marts (gold) | what people read, at a declared grain | generated, or your SQL |

The names, order and number of layers are yours. `covenant check` holds every model to them, hand-written SQL included:
no model reads a later layer, only the first reads the lake (`reads_lake: true` allows another), and each sits in its
layer's folder. An exception goes under `layer_exceptions:` with its reason, and is refused once it excuses nothing.

## SQL in a contract

It is parsed before it runs. An expression or a filter reads only declared columns: no files, no settings, and unless you
add them under `sql_functions:`, neither the clock nor `random()`. A quality rule may also read the project's other tables
and today's date.

## Rules that only warn

A value outside a column's `enum` warns by default, because publishers add codes. `enum_severity: error` makes it fail the
build.

Each rule is a dbt test of its own. dbt is slow to start one, so `tests_per: table` runs a table's rules in one query and
still names each that breaks: a project with 361 rules went from 12 to 3 seconds in dbt.
