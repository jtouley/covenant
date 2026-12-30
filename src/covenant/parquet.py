"""The decimals of a Parquet file that DuckDB would round.

Parquet and Arrow hold decimals of more digits than a DECIMAL of DuckDB has, and DuckDB 2.0.1 reads
such a column as DOUBLE without a word: two prices a cent apart come out as one. No cast can bring
back what was lost, so a file is refused before a row of it is read. DuckDB itself is asked how it
would read each column. Once it has wider decimals it says so, and nothing is refused any more.
"""

from collections.abc import Iterable, Iterator
from pathlib import Path

import duckdb

from covenant.sqltext import DIGITS, file_literal

MAGIC = b"PAR1"  # with which every Parquet file begins, whatever it is called
_IS_DECIMAL = "(converted_type = 'DECIMAL' OR starts_with(logical_type, 'Decimal'))"
_IS_ROUNDED = f"{_IS_DECIMAL} AND NOT starts_with(duckdb_type, 'DECIMAL')"


def rounded(con: duckdb.DuckDBPyConnection, files: Iterable[Path]) -> dict[tuple[Path, str], str]:
    """Each column with a decimal that DuckDB would round, or that has one in it, by its file and
    its name, and what to say of it. A file that DuckDB can't read at all is left to its reader."""
    listed = list(files)
    if not listed:
        return {}
    try:
        found = con.execute(
            f"SELECT DISTINCT file_name FROM parquet_schema({_named(listed)}) WHERE {_IS_ROUNDED}"
        ).fetchall()
    except duckdb.Error:
        if len(listed) == 1:
            return {}
        return {at: said for one in listed for at, said in rounded(con, [one]).items()}
    return {at: said for (name,) in found for at, said in _columns(con, Path(name))}


def is_parquet(file: Path) -> bool:
    with file.open("rb") as held:
        return held.read(len(MAGIC)) == MAGIC


def _named(files: Iterable[Path]) -> str:
    return f"[{', '.join(map(file_literal, files))}]"


def _columns(con: duckdb.DuckDBPyConnection, file: Path) -> Iterator[tuple[tuple[Path, str], str]]:
    """The columns of one file. Its schema lists every part right after what it is in."""
    parts = con.execute(
        "SELECT name, coalesce(num_children, 0), precision, scale, duckdb_type, "
        f"coalesce({_IS_ROUNDED}, false) FROM parquet_schema({_named([file])}) ORDER BY column_id"
    ).fetchall()
    left = 0  # the parts of this column that are still to come
    for name, inside, digits, decimals, read, lost in parts[1:]:
        if left == 0:
            column, left = name, 1
        left += inside - 1
        if lost:
            yield (
                (file, column),
                f"{column} holds a decimal of {digits} digits, {decimals} of them behind the "
                f"point, and DuckDB {duckdb.__version__} would read it as {read} and round it. "
                f"Write it with {DIGITS} digits at most, or as text",
            )
