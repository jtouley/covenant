"""dbt, for a project with a model that is never stored (covenant.ephemeral).

DuckDB quotes the value that it could not read, a model in Python raises what it likes, and dbt
writes that to the screen, to its log and to run_results.json. Taking it out of three places
afterwards would leave it on the disk for a while, and for good where a build is stopped. So it is
taken out where it is handed to dbt, which is told

- of a statement, DuckDB's kind of error and the column;
- of a model in Python, the class of what it raised and the line of the model;
- what covenant itself says of a failure, which it words without a value: a function of `transform`
  that failed (callables.py), and a rule that had nothing to judge or gave no number.

Each bears a mark by which the build knows it for covenant's (mark.py). The key to it comes on
standard input, so that neither the environment nor a file has it when the project's own code runs.

Run as `python -m covenant.build.wordless`, with dbt's own arguments.
"""

import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import TracebackType
from typing import Any

import duckdb

from covenant.build.mark import marked
from covenant.sqltext import NO_NUMBER, NO_VALUE, without_values

# What DuckDB makes of error('...') in SQL.
_RAISED = "Invalid Input Error: "
# How covenant's own begin (macros/odcs_check.sql, quality.py), with what is told of each. What
# stands behind these words is not: a test by hand may begin with them too and go on with a value.
_OWN = {NO_VALUE: NO_VALUE, NO_NUMBER: NO_NUMBER, "no number (": NO_NUMBER}


def _of_a_statement(exc: Exception) -> str:
    """What may be told of an error of a statement."""
    if not isinstance(exc, duckdb.Error):
        return f"a statement could not be run ({type(exc).__name__})"
    said = str(exc)
    for begin, own in _OWN.items():
        if said.startswith(f"{_RAISED}{begin}"):
            return own
    return without_values(said)


def _of_a_model(exc: BaseException, name: str, code: str) -> str:
    """What may be told of what a model in Python raised. dbt's own code stands below its."""
    line, trace = "", exc.__traceback__
    while trace is not None:
        line, trace = _line(trace, name, code) or line, trace.tb_next
    return f"the model raised {type(exc).__name__}{line}"


def _line(trace: TracebackType, name: str, code: str) -> str:
    own = trace.tb_frame.f_globals.get("__name__") == name
    return f", line {trace.tb_lineno}" if own and trace.tb_lineno <= code.count("\n") + 1 else ""


def _telling(key: str) -> Callable[..., Any]:
    """What dbt-duckdb does with an error of a statement, less the words that may hold a value."""
    from dbt_common.exceptions import DbtRuntimeError

    class Told(DbtRuntimeError):
        """What came through here already."""

    @contextmanager
    def told(self: Any, sql: str, connection_name: str = "master") -> Iterator[None]:
        try:
            yield
        except Told:
            raise
        except Exception as exc:  # noqa: BLE001 - whatever it is, its words may hold a value
            said = _of_a_statement(exc)
        else:
            return
        # Out of the except, so that the one before is not told along with this one.
        self.rollback_if_open()
        raise Told(marked(said, key))

    return told


def _running(run: Callable[..., Any], key: str) -> Callable[..., Any]:
    """How dbt-duckdb runs a model in Python, less the words of what that raises."""
    from dbt_common.exceptions import DbtRuntimeError

    from covenant.callables import Transform
    from covenant.generate import MARK as GENERATED

    made: dict[str, str] = {}  # the last failure of each table's function, as covenant words it
    failed = Transform._failed

    def heard(self: Transform, what: str, at: str) -> Exception:
        found = failed(self, what, at)
        made[self.table] = str(found)
        return found

    Transform._failed = heard  # type: ignore[method-assign,assignment]

    def told(self: Any, parsed_model: dict[str, Any], compiled_code: str) -> Any:
        name = str(parsed_model["name"])
        try:
            return run(self, parsed_model, compiled_code)
        except KeyboardInterrupt:
            raise
        except BaseException as exc:  # noqa: BLE001 - as sys.exit(row)
            # dbt-duckdb raises a text of its own in the place of what the model raised.
            raised = (exc.__context__ if isinstance(exc, DbtRuntimeError) else None) or exc
            ours, words = made.get(name), str(raised)
            # A model by hand may call covenant's code too, with a value for a name.
            generated = GENERATED in compiled_code.lstrip().partition("\n")[0]
            said = ours if generated and ours and ours in words else None
            said = said or _of_a_model(raised, str(parsed_model["alias"]), parsed_model["raw_code"])
        raise DbtRuntimeError(marked(said, key))

    return told


def _put(holder: type, name: str, make: Callable[[Any], Any]) -> None:
    # Another adapter version that has no such method would go on telling values.
    if name not in vars(holder):
        sys.exit(
            f"dbt-duckdb has no {holder.__name__}.{name}, which covenant takes "
            "values out of errors with. Use the version that covenant is tested with"
        )
    setattr(holder, name, make(vars(holder)[name]))


def main() -> None:
    from dbt.adapters.duckdb.connections import DuckDBConnectionManager
    from dbt.adapters.duckdb.impl import DuckDBAdapter

    key = "" if sys.stdin.isatty() else sys.stdin.read().strip()
    _put(DuckDBConnectionManager, "exception_handler", lambda _: _telling(key))
    _put(DuckDBAdapter, "submit_python_job", lambda run: _running(run, key))
    from dbt.cli.main import cli

    sys.exit(cli())


if __name__ == "__main__":
    main()
