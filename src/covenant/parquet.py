"""The decimals of a Parquet file that DuckDB would round.

Parquet and Arrow hold decimals of more digits than a DECIMAL of DuckDB has, and DuckDB 2.0.1 reads
such a column as DOUBLE without a word: two prices a cent apart come out as one. No cast can bring
back what was lost, so a file is refused before a row of it is read. DuckDB itself is asked how it
would read each column. Once it has wider decimals it says so, and nothing is refused any more.

TODO(jtouley/covenant#90): this file can go once DuckDB releases them (duckdb/duckdb#26955).
"""

import re
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path

import duckdb

from covenant.sqltext import DIGITS, WIDER, UnsupportedPrecision, file_literal, quote

MAGIC = (b"PAR1", b"PARE")  # with which every Parquet file begins; the second is encrypted
_UNKNOWN = (
    "DuckDB can't list its columns, so nothing says which it would round. Write the file whole, "
    "with a column in it and without encryption"
)
_IS_DECIMAL = "(converted_type = 'DECIMAL' OR starts_with(logical_type, 'Decimal'))"
_IS_ROUNDED = f"{_IS_DECIMAL} AND NOT starts_with(duckdb_type, 'DECIMAL')"


def check_whole(files: Mapping[Path, str]) -> None:
    """Refuse a file, of those that are Parquet, with a decimal in it that DuckDB would round. Each
    goes by the name that is given for it, as what it is called says nothing of what is in it."""
    held = {path.resolve(): name for path, name in files.items() if _is_parquet(path)}
    with duckdb.connect() as con:
        for (path, _), said in rounded(con, held).items():
            raise UnsupportedPrecision(f"{held[path]}: {said}")


def rounded(con: duckdb.DuckDBPyConnection, files: Iterable[Path]) -> dict[tuple[Path, str], str]:
    """Each column with a decimal that DuckDB would round, or that has one in it, by its file and
    the name DuckDB gives it, and what to say of it. A file whose columns DuckDB can't list, as one
    that is encrypted, has one without a name."""
    listed = list(files)
    if not listed:
        return {}
    try:
        found = con.execute(
            f"SELECT DISTINCT file_name FROM parquet_schema({_named(listed)}) WHERE {_IS_ROUNDED}"
        ).fetchall()
    except duckdb.Error:
        if len(listed) == 1:
            return {(listed[0], ""): _UNKNOWN}
        return {at: said for one in listed for at, said in rounded(con, [one]).items()}
    return {at: said for (name,) in found for at, said in _columns(con, Path(name))}


def kept_whole(columns: Mapping[str, str], what: str) -> str:
    """The columns of a relation, given with their types, as a query selects them for a copy in
    Parquet. It has no type for a whole number of 128 bits, which DuckDB would write as a DOUBLE,
    nor for a zone beside a time of day, and holds an interval to the thousandth of a second."""
    return ", ".join(_whole_in(name, kind, what) for name, kind in columns.items())


def _whole_in(name: str, kind: str, what: str) -> str:
    own = quote(name)
    if kind in ("HUGEINT", "UHUGEINT"):
        return f"CAST({own} AS DECIMAL({DIGITS}, 0)) AS {own}"
    if kind in ("INTERVAL", "TIME WITH TIME ZONE"):
        return f"CAST({own} AS VARCHAR) AS {own}"
    if found := re.search("U?HUGEINT|INTERVAL|TIME WITH TIME ZONE", kind.replace("STAMP WITH", "")):
        raise ValueError(
            f"{what}.{name} is {kind}, and a copy in Parquet can't hold its {found[0]} as it is. "
            "Give it a type such as BIGINT or DECIMAL(38, 0)"
        )
    return own


def _is_parquet(file: Path) -> bool:
    with file.open("rb") as held:
        return held.read(4) in MAGIC


def _named(files: Iterable[Path]) -> str:
    return f"[{', '.join(map(file_literal, files))}]"


def _columns(con: duckdb.DuckDBPyConnection, file: Path) -> Iterator[tuple[tuple[Path, str], str]]:
    """The columns of one file. Its schema lists every part right after what it is in."""
    parts = con.execute(
        "SELECT coalesce(num_children, 0), precision, scale, duckdb_type, "
        f"coalesce({_IS_ROUNDED}, false) FROM parquet_schema({_named([file])}) ORDER BY column_id"
    ).fetchall()
    called = con.execute(
        f"DESCRIBE FROM read_parquet({file_literal(file)}, hive_partitioning = false)"
    ).fetchall()
    names = iter([row[0] for row in called])  # two that differ in case alone are renamed
    left = 0  # the parts of this column that are still to come
    for inside, digits, decimals, read, lost in parts[1:]:
        if left == 0:
            column, left = next(names), 1
        left += inside - 1
        if lost:
            yield (
                (file, column),
                f"{column} holds a decimal of {digits} digits, {decimals} of them behind the "
                f"point, and DuckDB {duckdb.__version__} would read it as {read} and round it. "
                f"Write it with {DIGITS} digits at most, or as text "
                f"({WIDER})",
            )
