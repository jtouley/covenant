"""Run the formulas against answers supplied independently of the writer."""

import duckdb
import pytest

from covenant.operations import Column, Refused, Scope, read, sql

SCOPE = Scope({"": {"id": Column("INTEGER"), "period": Column("INTEGER")}}, key=("id",))


def expression(formula: str) -> str:
    return sql(read(formula, SCOPE), SCOPE)


def test_zero_needs_an_explicit_choice() -> None:
    with duckdb.connect() as con:
        rows = "from (values (5, 0), (7, 2), (9, NULL)) as t(id, period) order by id"
        with pytest.raises(duckdb.Error, match="divisor is zero"):
            con.execute(f"select {expression('id / period')} {rows}").fetchall()
        ratio = expression("id / nullif(period, 0)")
        assert con.execute(f"select {ratio} {rows}").fetchall() == [(None,), (3.5,), (None,)]


def test_previous_requires_an_order_that_resolves_ties() -> None:
    with pytest.raises(Refused, match="Add id to order by"):
        expression("lag(id) over (order by period)")
    previous = expression("lag(id) over (order by period, id)")
    with duckdb.connect() as con:
        for rows in ("(2, 12), (1, 12), (3, 11)", "(3, 11), (1, 12), (2, 12)"):
            query = f"select id, {previous} from (values {rows}) t(id, period) order by id"
            assert con.execute(query).fetchall() == [(1, 3), (2, 1), (3, None)]
