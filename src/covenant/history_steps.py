"""A history that goes on from the versions it holds (`incremental: true`, incremental.py).

`History.sql` works every version out from every load. This works out the same rows from the loads
that were not read yet and the versions that still hold: each of those stands at place 0, right
before the first new load, as if it had been in the load before. A version that ended earlier only
says that a key which comes now has been there. With no version held it is the same query as the one
in full, so there is one text for both.
"""

from covenant.history import FROM, MADE, TO, History
from covenant.incremental import LOADS, NEW_LOADS, PENDING, Incremental
from covenant.sqltext import literal, quote


def history_sql(one: Incremental, history: History) -> list[str]:
    """The model's SQL, below its first line."""
    files = f"{one.name}{NEW_LOADS}" if one.from_files else None
    rows, _, period = history.read(files)
    names = [quote(c.name) for c in one.table.columns if c.name not in MADE]
    scope = [*map(quote, history.per), *period]
    keys = [quote(c.name) for c in history.key]
    row = ", ".join([*keys, *scope])
    by = f"partition by {', '.join(scope)} " if scope else ""
    given = ", ".join([*("_period as __period" if n == "__period" else n for n in scope),
                       "_load as __load"])  # fmt: skip
    tracks = [quote(name) for name in history.tracks]
    same = (
        f"row({', '.join(tracks)}) is not distinct from lag(row({', '.join(tracks)})) over in_order"
    )
    changed = ", ".join(
        f"case when {quote(n)} is distinct from lag({quote(n)}) over in_order then {literal(n)} end"
        for n in history.tracks
    )
    twice = literal(f"{one.table.id}: {history.source.id} holds a key twice in one load")
    until = " and ".join(["until.__n = src.__last + 1", *(f"until.{n} = src.{n}" for n in scope)])
    lines = [
        "with every_row as (",
        rows,
        "),",
        f"every_load as (select {given} from {{{{ ref('{one.name}{LOADS}') }}}}),",
        f"new_loads as (select {given} from {{{{ ref('{one.name}{PENDING}') }}}}),",
        "-- Counted before the filter, so that a row the filter leaves out has ended.",
        "loads as (",
        f"  select *, row_number() over ({by}order by __load) as __n from new_loads",
        "),",
        "in_loads as (",
        f"  select {', '.join([*names, *period])}, __n, __load,",
        f"    null::{one.table.column(FROM).type} as __from, null::varchar as __began,",
        "    null::varchar[] as __differed",
        f"  from every_row join loads using ({', '.join([*scope, '__load'])}) where __kept",
        *_held(one, names, history),
        "),",
        "compared as (",
        "  select *,",
        "    __n - lag(__n) over in_order as __since,",
        f"    {same if tracks else 'true'} as __same,",
        f"    list_filter([{changed}]::varchar[], lambda name: name is not null) as __changed",
        "  from in_loads",
        f"  window in_order as (partition by {row} order by __n)",
        "),",
        "versions as (",
        "  select *, sum(__begins::integer) over in_order as __version",
        "  from (",
        f"    select *, case when __since = 0 then error({twice})",
        "      else __since is distinct from 1 or not __same end as __begins",
        "    from compared",
        "  )",
        f"  window in_order as (partition by {row} order by __n)",
        "),",
        "spans as (",
        f"  select *, max(__n) over (partition by {row}, __version) as __last from versions",
        "),",
        "ended as (",
        f"  select *, lead(__n) over (partition by {row} order by __n) as __following",
        "  from spans where __begins",
        ")",
        "select",
        ",\n".join(
            f"  CAST({_value(c.name, scope, keys, one)} AS {c.type}) AS {quote(c.name)}"
            for c in one.table.columns
        ),
        "from ended as src",
        f"left join loads as until on {until}",
        "-- A version that held before and still does is there already.",
        "where src.__from is null or until.__load is not null",
    ]
    return lines


def _held(one: Incremental, names: list[str], history: History) -> list[str]:
    """The versions that hold, where one of the new loads may end them."""
    there = "changed_columns" in [c.name for c in one.table.columns]
    differed = "held.changed_columns" if there else "null::varchar[]"
    if one.from_files:
        # The table does not say of which period a version is. The load it began with does.
        period, whose = ", began.__period", "new.__period = began.__period"
        join = f" join every_load as began on began.__load = held.{FROM}"
    else:
        period, join = "", ""
        whose = " and ".join(["true", *(f"new.{quote(n)} = held.{quote(n)}" for n in history.per)])
    return [
        "  {% if is_incremental() %}",
        "  union all by name",
        f"  select {', '.join(f'held.{n}' for n in names)}{period}, 0 as __n,",
        f"    held.{FROM} as __from, held.change as __began, {differed} as __differed",
        f"  from {{{{ this }}}} as held{join}",
        f"  where held.{TO} is null and exists (select 1 from new_loads as new where {whose})",
        "  {% endif %}",
    ]


def _value(name: str, scope: list[str], keys: list[str], one: Incremental) -> str:
    before = " and ".join(["true", *(f"known.{n} = src.{n}" for n in scope)])
    first = (
        "src.__n = 1 and not exists (select 1 from (from every_load except from new_loads) "
        f"as known where {before})"
    )
    there = " and ".join(f"held.{k} = src.{k}" for k in keys)
    join = ""
    if one.from_files:
        join = f" join every_load as began on began.__load = held.{FROM}"
        there += " and began.__period = src.__period"
    returned = (
        f"{{% if is_incremental() %}}when exists (select 1 from {{{{ this }}}} as held{join} "
        f"where {there}) then 'returned' {{% endif %}}"
    )
    made = {
        FROM: "coalesce(src.__from, src.__load)",
        TO: "until.__load",
        "is_current": "until.__load is null",
        "change": "case when src.__from is not null then src.__began when src.__since > 1 then "
        f"'returned' when src.__since = 1 then 'changed' {returned}when {first} then "
        "'first_load' else 'added' end",
        "changed_columns": "case when src.__from is not null then src.__differed when "
        "src.__since = 1 then src.__changed else [] end",
        "ending": "case when until.__load is null then null when src.__following = "
        "src.__last + 1 then 'changed' else 'removed' end",
    }
    return made.get(name, f"src.{quote(name)}")
