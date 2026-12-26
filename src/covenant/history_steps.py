"""A history that goes on from the versions it holds (`incremental: true`, incremental.py).

`History.sql` works every version out from every load. This works out the same rows from the loads
that were not read yet and the versions that still hold: each of those stands at place 0, right
before the first new load, as if it had been in the load before. A version that ended earlier only
says that a key which comes now has been there. Where nothing is held, all loads are new and it is
the query in full, so there is one text for both.
"""

from covenant.contracts import Column
from covenant.history import FROM, TO, History
from covenant.incremental import LOADS, PENDING, Incremental
from covenant.sqltext import quote


def history_sql(one: Incremental, history: History) -> list[str]:
    """The model's SQL, below its first line: the versions that the new loads begin or end."""
    if one.from_files:
        relation = f"{{{{ source('raw', '{history.raw_loads}') }}}}"
    else:
        relation = _new_rows(one, history)
    return [
        # Which first takes out the versions that no longer hold, or that dbt by hand left.
        f"-- depends_on: {{{{ ref('{one.name}{PENDING}') }}}}",
        *history.loads(relation, history.own),
        *_standing(one, history),
        *history.versions("standing"),
        "select",
        ",\n".join(history.named(_value(c, one, history), c) for c in one.table.columns),
        "from ended as src",
        f"left join {history.until('src.__last')}",
        "-- A version that held before and still does is there already.",
        "where src.__n > 0 or until.__load is not null",
    ]


def _new_rows(one: Incremental, history: History) -> str:
    """The source's rows in the loads that were not read yet."""
    per = [(one.table.column(name), name) for name in history.per]
    same = [f"cast(sent.{quote(c.source_field)} as {c.type}) = given.{quote(n)}" for c, n in per]
    same.append(f"sent.{quote(str(history.seen))} = given._load")
    return (
        f"(\n    select sent.* from {{{{ ref('{one.source}') }}}} as sent\n"
        "    where\n      exists (\n"
        f"        select 1 from {{{{ ref('{one.name}{PENDING}') }}}} as given\n"
        f"        where {' and '.join(same)}\n      )\n  )"
    )


def _began(one: Incremental, loads: str) -> list[str]:
    """The join that says of which period a version is: the load it began with does."""
    return [f"inner join {loads} as began on began._load = held.{FROM}"] if one.from_files else []


def _loads(one: Incremental) -> str:
    return f"{{{{ ref('{one.name}{LOADS}') }}}}"


def _standing(one: Incremental, history: History) -> list[str]:
    """The rows of the new loads, with the versions that hold where such a load may end them."""
    names = [f"held.{quote(c.name)}" for c in history.own]
    names += ["began._period as __period"] if one.from_files else []
    whose = " and ".join(
        ["true", *(f"new.{n} = {'began._period' if one.from_files else f'held.{n}'}"
                   for n in history.whose)]
    )  # fmt: skip
    differed = "changed_columns" in [c.name for c in one.table.columns]
    return [
        "standing as (",
        "  select",
        "    *,",
        "    cast(null as varchar) as __began,",
        "    cast(null as varchar[]) as __differed",
        "  from held",
        "  {% if is_incremental() %}",
        "  union all by name",
        "  select",
        *(f"    {name}," for name in names),
        f"    held.{FROM} as __load,",
        "    0 as __n,",
        "    held.change as __began,",
        f"    {'held.changed_columns' if differed else 'cast(null as varchar[])'} as __differed",
        "  from {{ this }} as held",
        *(f"  {line}" for line in _began(one, _loads(one))),
        f"  where held.{TO} is null and exists (select 1 from loads as new where {whose})",
        "  {% endif %}",
        "),",
    ]


def _value(column: Column, one: Incremental, history: History) -> str:
    """A version that held before keeps how it began. Of a new one the table says whether its key
    was there, and the loads whether there was one before."""
    if column.name == "changed_columns":
        made = history.value(column)
        return f"case when src.__n = 0 then src.__differed else {made} end"
    if column.name != "change":
        return history.value(column)
    keys = [f"held.{quote(c.name)} = src.{quote(c.name)}" for c in history.key]
    keys += ["began._period = src.__period"] if one.from_files else []
    known = [
        f"known.{'_period' if one.from_files else name} = src.{name}" for name in history.whose
    ]
    known.append("known._load < src.__load")
    lines = [
        "CAST(",
        "    case",
        "      when src.__n = 0 then src.__began",
        "      when src.__since > 1 then 'returned'",
        "      when src.__since = 1 then 'changed'",
        "      {% if is_incremental() %}",
        "      when",
        "        exists (",
        "          select 1 from {{ this }} as held",
        *(f"          {line}" for line in _began(one, _loads(one))),
        f"          where {' and '.join(keys)}",
        "        )",
        "        then 'returned'",
        "      {% endif %}",
        "      when",
        "        exists (",
        f"          select 1 from {_loads(one)} as known",
        f"          where {' and '.join(known)}",
        "        )",
        "        then 'added'",
        "      else 'first_load'",
        f"    end AS {column.type}",
        "  )",
    ]
    return "\n".join(lines)


def ended_at_once(one: Incremental, history: History) -> str:
    """How many loads ended more of the rows held before than the contract allows. `History.lost`
    counts in the source, of which this table does not read all. Here its own versions say it, and
    the loads beside it say of which period each is."""
    limit = history.may_end
    if limit.rows is None and limit.share is None:
        return "select 0"
    most = f"{limit.rows}" if limit.rows is not None else f"{limit.share} * __held"
    loads = f"{quote(one.table.schema)}.{quote(f'{one.name}{LOADS}')}"
    began = "".join(f" {line}" for line in _began(one, loads))
    whose = "began._period as __period, " if one.from_files else ""
    whose += "".join(f"held.{quote(name)}, " for name in history.per)
    scope = "".join(f"{name}, " for name in history.whose)
    by = f"partition by {scope[:-2]} " if scope else ""
    return "\n".join(
        [
            "with moves as (",
            f"  select {whose}held.{FROM} as __load, 1 as __more, 0 as __gone",
            f"  from {{object}} as held{began}",
            "  union all by name",
            f"  select {whose}held.{TO} as __load, -1 as __more,",
            "    case when held.ending = 'removed' then 1 else 0 end as __gone",
            f"  from {{object}} as held{began} where held.{TO} is not null",
            "),",
            "by_load as (",
            f"  select {scope}__load, sum(__more) as __more, sum(__gone) as __gone",
            f"  from moves group by {scope}__load",
            ")",
            "select count(*) from (",
            f"  select __gone, sum(__more) over ({by}order by __load",
            "    rows between unbounded preceding and 1 preceding) as __held",
            "  from by_load",
            f") where __gone > {most}",
        ]
    )
