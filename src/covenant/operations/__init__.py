"""Typed operations: what a formula says, as a tree that covenant writes SQL from (ADR 0008).

`read` takes the whole of a formula into the tree or refuses it, and `sql` writes DuckDB's SQL from
the tree alone, so no text of a formula reaches a model. Each operation's types, and what it does
with an empty value, an order, a tie and an error, stand once, in `table`. Nothing calls this yet.
"""

from covenant.operations.read import read
from covenant.operations.tree import Column, Node, Refused, Rule, Scope
from covenant.operations.write import latest, sql

__all__ = ["Column", "Node", "Refused", "Rule", "Scope", "latest", "read", "sql"]
