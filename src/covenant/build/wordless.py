"""dbt, for a project with a model that is never stored (covenant.ephemeral).

DuckDB quotes the value that it could not read, and dbt writes that to the screen, to its log and to
run_results.json. Taking it out of three places afterwards would leave it on the disk for a while,
and for good where a build is stopped. So it is taken out where DuckDB hands it over: dbt is told
the kind of error and the column.

Run as `python -m covenant.build.wordless`, with dbt's own arguments.
"""

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from covenant.sqltext import without_values


@contextmanager
def _told(self: Any, sql: str, connection_name: str = "master") -> Iterator[None]:
    """What dbt-duckdb does with an error of a statement, less the words that may hold a value."""
    from dbt_common.exceptions import DbtRuntimeError

    try:
        yield
    except DbtRuntimeError:  # dbt's own, or one that came through here
        raise
    except Exception as exc:  # noqa: BLE001 - whatever it is, its words may hold a value
        said = without_values(str(exc))
    else:
        return
    # Out of the except, so that the one before is not told along with this one.
    self.rollback_if_open()
    raise DbtRuntimeError(said)


def main() -> None:
    from dbt.adapters.duckdb.connections import DuckDBConnectionManager

    # Another adapter version that has no such method would go on telling values.
    if "exception_handler" not in vars(DuckDBConnectionManager):
        sys.exit(
            "dbt-duckdb has no DuckDBConnectionManager.exception_handler, which covenant takes "
            "values out of errors with. Use the version that covenant is tested with"
        )
    DuckDBConnectionManager.exception_handler = _told  # type: ignore[method-assign]
    from dbt.cli.main import cli

    sys.exit(cli())


if __name__ == "__main__":
    main()
