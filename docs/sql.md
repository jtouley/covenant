# SQL

A table is config when you can say what it is without saying how to work it out: what one row is, which tables it comes from
and by which declared keys they join, which rows stay, which row wins, and for each column whether it is taken, renamed,
typed, defaulted, mapped, counted or summed, or follows a named rule. A [contract](contracts.md) says that, and covenant
writes the SQL. SQL by hand is for an algorithm, and then for that one step, in a model of its own.

`covenant lint sql` holds a repository to it, for the models by hand and for those covenant writes. It is one of the gates
of [`covenant lint`](repositories.md#the-same-checks), so the commit hook and CI run it, on every dbt project of the
repository: each has a `covenant.yaml`, and Git knows [where they are](repositories.md#the-same-checks). `covenant --config <file> lint sql` judges one. `covenant lint --fix sql` lays the
models by hand out and rewrites the forms that say the same. Where DuckDB would read another query after that, the file
stays as it was.

## What it finds

| Kind | A finding | What to do |
| --- | --- | --- |
| `repeated_query` | the same query in two places, in one model or in several, or a macro that writes a whole query called in two models | make it a model, built once; a variable or a macro where it reads nothing |
| `repeated_rule` | the same rule in two models, macros or contracts, or the text of one that [covenant.yaml names](models.md#rules) | make it a column of the model they read, or a model; a macro only where it can be neither |
| `stacked` | more queries selected one from another than `depth` | make the lower ones models |
| `by_hand` | a model by hand with no exception, or a contract's `expression` or `filter` over the limit | say it in a contract, or name why it is an algorithm |
| `form` | one of [the forms](#the-forms) written another way | write the form |
| `sqlfluff` | what [sqlfluff](https://docs.sqlfluff.com) finds with [covenant's configuration](../src/covenant/lint/sqlfluff.cfg) | `covenant lint --fix sql` |

**A query is the same** when DuckDB reads the same out of it. Its name, aliases of tables, layout, case, comments and the
order of its columns, conditions and groups don't count. A whole model is a query too: two models that say one thing are a
finding, and so is a model that a CTE of another repeats. Columns taken from one table without a condition are no finding,
and neither is an `exists` that only follows a key.

**A rule** decides something: a comparison with a limit or a set of values, `x is not true`, conditions that hold together
(also among others), `case`, `or`, `coalesce` with a value of its own, the row that wins, an aggregate with a `filter` or a
parameter, and a calculation of three steps or more. `x between 1 and 9` is `x >= 1 and x <= 9`, `10.0` is `10`, and the values
of `x in ('a', 'b')` may stand in any order. No rule
are how two tables are joined, `x is null`, a column compared with one value or with 0 or 1, `coalesce(x, 0)` and
`coalesce(x, '')`, a bare aggregate, and text put together. A macro is one place, whoever calls it.

**Behind a join**, `a.amount > 10` and `b.amount > 10` are two rules, and queries that differ in this are two queries. They
are one where `b` took its amount from `a`, which covenant follows through the models between them. A bare `amount` could be
either's, so it counts with both. In two models that share no table the same words are one rule: name an exception if the two
limits have nothing to do with each other.

The gate does not see

- a rule written in two ways that mean the same, such as `price > 100` and `not price <= 100`;
- two sets of values that differ in one, or a value that is a variable here and a number there;
- a rule in Python, or in dbt's tests, of which it judges the depth alone.

**Depth** is the longest line of queries that select one from another below a model's last `select`. A CTE is one, and so is
a query in brackets under `from`. A query inside a condition or a value is none, but what it reads counts as read by the
query it stands in. So 1, the limit, means CTEs that read tables only, and a last `select` over them. It counts a CTE that
reads itself once. A project can ask for less with `depth: 0`. For more there is no setting: each model or test takes an
[exception](#exceptions), which an owner of the repository has to agree to. dbt's own tests are held to this limit too, for a
check that nobody can follow is no check. Split one that stacks into several, or let it read a model.

**An expression in a contract** has no query in it, one `case` and not one in another, and at most 12 calls, casts,
comparisons, conjunctions and choices. Of the 158 expressions measured when the number was set, half had 2 of these, nine in
ten had 9 or fewer, and the longest 25.

**dbt is not run.** What only a build knows stands for itself: `ref`, `source`, `var`, and a call of a macro. A template is
read twice, with every variable set and with none, so that both sides of an `{% if %}` are read. A model that is no SQL
either way fails and is named. So is a macro, each by itself as dbt has it. What neither reading holds is not judged, and the
gate names the file and its lines: a branch such as `{% if x is none %}`, a statement given to `run_query`, or a piece of SQL
that no model calls. A macro that asks the database is named under the gate's `ok` with the reason, as is a file that sqlfluff
can't read and DuckDB can.

covenant's own models and macros are judged like yours, and a test in covenant holds every kind of them to it. What stands
twice in its macros alone is not told you, for you can't mend it. One exception
stands in its code: the model of a [`history`](models.md#what-changed-from-one-load-to-the-next) may stack queries. Each
step of it needs a window over the one before, and as tables every build would write them to be read once.

## Exceptions

An exception names a model, a test, or `macro <name>`, with the reason. One of kind `stacked` also says in `approved_by` who
agreed and when, such as `ana, 2026-05-30`. An agent asks; it doesn't write that by itself. An exception that excuses nothing any more is an error. There is no
baseline file.

```yaml
sql:
  exceptions:
    - {kind: by_hand, model: int_order_tree, what: recursive, reason: an order can be split any number of times}
    - {kind: repeated_rule, model: mart_returns, what: "amount > 100", reason: the limit of the returns desk is another one}
    - {kind: form, model: int_newest_price, what: one_row_per_key, reason: arg_max took 0.6 of the time on 40 million rows}
```

| Kind | `what` |
| --- | --- |
| `repeated_rule` | the rule as SQL |
| `by_hand` | `recursive`, `parsing` (takes text or nested data apart beyond what a contract can say), `files` (reads files that dbt is handed) or `package` (runs a rule of the project's Python package) |
| `form` | the form's name |
| `sqlfluff` | the rule's code |
| `repeated_query`, `stacked` | nothing |

The reason for a model by hand has to be true of it, or of a macro it calls: `recursive` has a recursive query, `files` a `read_…`
call, and `parsing` calls what takes a text, a list or JSON apart, such as `regexp_extract`, `string_split`, `unnest` or `strptime`.
`package` is a model in Python that imports one of `build.packages`. Whether a contract could say it as well is for a reviewer.
`parsing` also lets those longer expressions of a table's contract through that take a value apart.

A `noqa` comment does nothing, a `.sqlfluff` of the repository is not read, and a `-- sqlfluff:` line in a model is refused.
For more of sqlfluff's rules, list their codes under `more_rules`.

## When a repository takes this up

Whether code by hand may be there at all is `covenant check`'s
([code written by hand](contracts.md#code-written-by-hand)); `by_hand` asks why a model is an algorithm.

Each kind has its own switch, and each is an error unless covenant.yaml says otherwise. `by_hand` is a warning until
contracts can say all that such a model does; `by_hand: error` asks for it now. A repository with findings puts the kinds it
can't mend at once under `levels`, with the last day on which they are warnings. The gate prints the lines to put there.

```yaml
sql:
  levels: {stacked: {warn_until: 2027-03-31}, form: {warn_until: 2027-03-31}}
```

## The forms

There are many ways to write the same thing. covenant keeps one, for its own models and for those by hand, and it is the one
in the table [in the code](../src/covenant/sqlforms.py), which the gate reads and this section is written from.

**To change a form**, change that table, in a pull request to covenant that brings what "What would change it" asks for: the
two queries, the number of rows and of keys, DuckDB's version, and the times as a ratio, best of three or more. The
generators, the check and this page change with it, and every repository gets the form with the next release. A repository
on its own can only name an exception, with its own measurement as the reason.

The ratios below are of 8 million rows with 2 million keys, on DuckDB 2.0.1 with two threads, best of three.

### One row per key (`one_row_per_key`)

`qualify row_number() over (partition by <key> order by <when> desc, <key of the rows>) = 1`

- Why: One place says which row wins, and it wins whole. The order ends with columns no two rows share, so every build picks the same row.
- Refused: `distinct on`; `order by … limit 1`; a sample; `row_number()` compared outside `qualify`; `rank()` or `dense_rank()` in its place, which keep every row that ties; `any_value`, and `first` or `last` without an order, which give what came first (`min` says the same of a group that holds one value), and `mode`, which does so among the most frequent; several `arg_max` or `last` over one order, which pick a row in pieces; an [order that leaves ties](#an-order-that-leaves-ties). One column's newest value beside other aggregates is `last(x order by <when>, x)`, or `last(x order by <when>, <key>)` where a contract says the key. It gives what that row holds, empty or not. `arg_max` passes over the rows where `x` is empty: `filter (where x is not null)` says so.
- What would change it: Another form that picks the same rows in less than 0.8 of the time or memory. `distinct on` took 1.4 times as long, and `arg_max` 1.2 to 1.4 times. For one column `arg_max_null(x, (<when>, x))` took 1.3 to 1.7 times as long as `last`, which DuckDB works out by the same function over a shorter key.
- Found by: covenant's own check.

### A matching row is there, or is not (`present_or_absent`)

`exists (select 1 from … where …)`, `not exists (…)`

- Why: It says what it means, and an empty value on either side changes nothing.
- Refused: `in (select …)`; `not in (select …)`, which gives no row at all once one value is empty; `left join … where … is null`; `semi join` and `anti join`.
- What would change it: `exists` over 1.5 times as slow as a join on the rows of a real build. It is 1.3 times as slow as `left join … is null`, and as fast as `in`.
- Found by: covenant's own check.

### Values that may be empty, compared (`empty_values_compared`)

`a is distinct from b`, `a is not distinct from b`

- Why: Two empty values are the same, and no value stands in for them that the data may hold.
- Refused: `coalesce` on both sides of a comparison.
- What would change it: Nothing about speed, where it takes 1.15 times as long: the other gives other rows.
- Found by: covenant's own check.

### A value where there is none (`default`)

`coalesce(a, b)`

- Why: It is standard SQL, and takes any number of values.
- Refused: `ifnull`, `nvl`, `case when a is null then b else a end`.
- What would change it: Nothing: DuckDB plans both alike.
- Found by: sqlfluff's CV02, ST02.

### A choice between values (`choice`)

`case when … then … else … end`

- Why: A second condition is one more line and not a call in a call.
- Refused: `if(…)`, `iff(…)`.
- What would change it: Nothing: DuckDB plans both alike.
- Found by: covenant's own check.

### An aggregate of some of the rows (`conditional_aggregate`)

`sum(x) filter (where …)`, `count(*) filter (where …)`

- Why: The condition is apart from what is added up, and rows left out are not counted as empty.
- Refused: `sum(case when … then x end)`, `sum(if(…, x, null))`, `count_if(…)`; `sum(case when … then x else 0 end)`, which is `coalesce(sum(x) filter (where …), 0)`, as a sum of no row is empty. `avg(case when … then x else 0 end)` is another figure, since each 0 counts, and may stay.
- What would change it: `filter` slower than the `case` on the rows of a real build. It takes 0.8 of its time.
- Found by: covenant's own check.

### A type (`type`)

`cast(x as t)`; in the first typed layer `try_cast(x as t)`, where what fails is counted, and anywhere in a `case` that ends in `else error(…)`

- Why: It is standard SQL and says where it begins and ends. A cast that fails stops the build.
- Refused: `x::t`; `try_cast` in a later layer, where a bad value would be an empty one that nobody counts.
- What would change it: Nothing: DuckDB plans both alike.
- Found by: covenant's own check and sqlfluff's CV11.

### Not equal (`not_equal`)

`<>`

- Why: It is standard SQL.
- Refused: `!=`.
- What would change it: Nothing: DuckDB plans both alike.
- Found by: sqlfluff's CV01.

### What rows are grouped and ordered by (`names_of_columns`)

`group by order_id, day`

- Why: A column that is added or moved changes no number, and the grain can be read.
- Refused: `group by 1, 2`, `group by all`, `order by 1`, `order by all`.
- What would change it: Nothing: DuckDB plans both alike.
- Found by: covenant's own check and sqlfluff's AM06.

### Rows of several queries, one below the other (`rows_below_each_other`)

`union all by name`

- Why: Columns are matched by what they are called, and no row goes missing.
- Refused: `union all` by place; a bare `union`, which drops rows that are alike; group for that. DuckDB takes no `by name` in a recursive query, so that one matches by place.
- What would change it: Nothing about speed: the others give other rows.
- Found by: covenant's own check.

### Values that differ (`distinct`)

`select distinct` over one relation

- Why: Over a join it hides that the join gives a row twice.
- Refused: `select distinct` over a join: make the join give one row, or use `exists`.
- What would change it: Nothing: it is a question of what is right.
- Found by: covenant's own check.

### The columns a model gives (`columns_named`)

Each one named in the last `select`, or in the query it selects `*` from

- Why: What a model gives is read in the model, and does not change with what it reads.
- Refused: `select *` from another model as the last word.
- What would change it: Nothing: DuckDB plans both alike.
- Found by: sqlfluff's AM04.

### The order of a model's rows (`no_order`)

None. Who reads a model orders what it reads

- Why: A table keeps no order that a reader may rely on, and sorting costs memory.
- Refused: `order by` at the end of a model, without a `limit`.
- What would change it: A file whose readers skip row groups by that order, with the time they save.
- Found by: covenant's own check.

### A join (`join`)

`inner join b on a.x = b.x`, `left join`, `cross join`, `asof join`

- Why: Each side keeps its own column, and what is joined is written out.
- Refused: `using (…)`, `natural join`, `right join`, a bare `join`, a comma.
- What would change it: Nothing: DuckDB plans both alike.
- Found by: covenant's own check and sqlfluff's ST07, CV08, AM05, AM08.

### How it is laid out (`layout`)

Lower case; four spaces; a comma at the end of a line; `as` before each alias; lines of 120 characters at most in SQL written by hand

- Why: There is one, and `covenant lint sql --fix` writes it.
- Refused: Any other.
- What would change it: Nothing.
- Found by: sqlfluff's LT01, LT02, LT04, LT05, CP01, CP03, CP04, CP05, AL01, AL02.

## An order that leaves ties

Where two rows are equal in an order, DuckDB gives whichever it met first, and the next build may give the other. This is
asked of whatever takes a row, or a number, by its place:

- `row_number()`, also as a column, `ntile`, `lag`, `lead`, `first_value`, `last_value`, `nth_value`, and any window counted
  in `rows`;
- `limit`, and a `limit` without an order;
- `arg_max(x, y)`, `last(x order by y)` and their like;
- `list`, `array_agg` and `string_agg` with an `order by`, and `string_agg(…)` and `list(…)[1]` without one.
  A list that is only sorted, counted or searched, as in `list_sort(list(x))`, needs none;
- `asof join`, which takes one of the rows that are equally near.

An order leaves no ties if it holds, together with what the rows are partitioned or grouped by, a key of the rows it reads.
That is the primary key or a `unique` and required column in the contract of the model it reads, what a query below groups by, all the
columns of a `select distinct`, or what that query keeps one row for. A join that adds no row changes nothing in this, but a
`select` with `unnest` gives a row several times, and no key holds after it. The
value itself will do where only that is taken: `first_value(x) over (partition by k order by x)`.

Where nothing says what is unique, an order is believed. Only one that has a single term and picks a row, in `qualify`,
`limit` or `[1]`, is refused even then. `rank()` as a column gives equal rows the same number, so it is let be. So is a sum
over an `order by` without `rows`, which counts all the rows that tie.

The SQL [in a contract](contracts.md#sql-in-a-contract) is held to this before a model is written from it.
