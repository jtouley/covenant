"""What a contract promises and no check of a build holds.

A table that says neither a key nor a grain may get a row twice, and every total over it is wrong
without a word. So `covenant check` refuses it, until the contract says what one row is, or why no
column can say it:

    customProperties:
    - {property: noKey, value: "the till sends a sale again after a timeout"}

It is an error, or a warning up to a day that covenant.yaml gives:

    sql: {levels: {untested: {warn_until: 2027-03-31}}}
"""

import datetime as dt

from covenant.contracts import Rule, Table, Tables
from covenant.project import Project
from covenant.quality import built


def says_its_rows(table: Table) -> bool:
    """Whether a check would tell a row that is there twice."""
    if table.key or table.custom("grain") is not None:
        return True
    if any(column.unique and column.never_empty for column in table.columns):
        return True
    return any(_allows_no_double(rule) for rule in table.table_rules)


def _allows_no_double(rule: Rule) -> bool:
    """Whether it holds a build for a single row that is there twice, as a key does."""
    if rule.metric != "duplicateValues" or rule.severity != "error":
        return False
    return rule.operator == "mustBe" and rule.comparison.values == (0,)


def found(tables: Tables) -> list[str]:
    return [
        f"{table.relative_path}, {table.id}: nothing says what one of its rows is, so no check "
        "would find one that is there twice. Give the columns of its primaryKey, or say why it "
        "has none: noKey: <reason>"
        for table in built(tables)
        if not (table.is_earlier or table.custom("noKey") is not None or says_its_rows(table))
    ]


def told(project: Project, tables: Tables) -> tuple[list[str], list[str]]:
    """What is refused, and what is only a warning so far."""
    listed = found(tables)
    return ([], listed) if project.config.sql.warns("untested", dt.date.today()) else (listed, [])
