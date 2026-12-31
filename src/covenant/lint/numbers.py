"""Keep the rendering of contract numbers in the threshold policy.

Track contract fields through local assignments. Ordinary row values, type widths and
rendered SQL are different inputs. This is a source check, not a Python interpreter.
"""

import ast
import re
from collections.abc import Collection, Iterator
from pathlib import Path

from covenant.lint.base import skip
from covenant.thresholds import OPERATORS

_FIELDS = frozenset(
    {
        *OPERATORS,
        "enum",
        "fixed",
        "where",
        "bounds",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "validValues",
        "missingValues",
        "logicalTypeOptions",
        "threshold",
        "thresholds",
        "limit",
        "bound",
        "factor",
        "times",
        "share",
        "mads",
        "least",
        "at",
    }
)
_CAST = re.compile(r"\b(?:try_)?cast\s*\(|::\s*(?:u?\w*int|float|double|decimal|numeric)", re.I)
_RENDER = {"float", "repr", "literal", "number", "plainly", "format", "cast", "try_cast"}


def _source(node: ast.expr, names: Collection[str]) -> bool:
    if isinstance(node, ast.Name):
        return node.id in names
    if isinstance(node, ast.Attribute):
        return (
            (node.attr == "value" and _source(node.value, names))
            or node.attr in _FIELDS
            or node.attr == "values"
            and "comparison" in ast.unparse(node)
        )
    if isinstance(node, ast.Subscript):
        key = node.slice
        if isinstance(key, ast.Constant):
            return key.value in _FIELDS or _source(node.value, names)
        return _source(node.value, names) or (
            isinstance(key, ast.Attribute) and key.attr == "operator"
        )
    if isinstance(node, ast.Call):
        return _called(node, names)
    if isinstance(node, (ast.BinOp, ast.UnaryOp, ast.IfExp, ast.BoolOp, ast.Tuple, ast.List)):
        return any(_source(x, names) for x in ast.iter_child_nodes(node) if isinstance(x, ast.expr))
    return False


def _called(node: ast.Call, names: Collection[str]) -> bool:
    if not node.args:
        return False
    key = node.args[0]
    if isinstance(node.func, ast.Attribute) and node.func.attr == "get":
        return isinstance(key, ast.Constant) and key.value in _FIELDS
    return (
        isinstance(node.func, ast.Name)
        and node.func.id in {"str", "int", "float", "repr", "Decimal"}
        and _source(key, names)
    )


def _raw(scope: ast.AST) -> set[str]:
    names = (set(_FIELDS) - {"fixed", "where"}) | {"limits", "lower_bound", "upper_bound"}
    for node in sorted(ast.walk(scope), key=lambda n: getattr(n, "lineno", 0)):
        if (
            isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr))
            and node.value
            and _source(node.value, names)
        ):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(
                n.id for target in targets for n in ast.walk(target) if isinstance(n, ast.Name)
            )
        if (
            isinstance(node, ast.For | ast.comprehension)
            and _source(node.iter, names)
            and isinstance(node.target, ast.Name)
        ):
            names.add(node.target.id)
    return names


def _bypass(node: ast.AST, names: Collection[str], aliases: set[str]) -> bool:
    if isinstance(node, ast.Call):
        name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
        if (
            name == "format"
            and isinstance(node.func, ast.Attribute)
            and not _CAST.search(ast.unparse(node.func))
        ):
            return False
        if name in aliases:
            return any(
                _source(arg, names) for arg in [*node.args, *(kw.value for kw in node.keywords)]
            )
    if isinstance(node, ast.JoinedStr):
        cast = _CAST.search(ast.unparse(node))
        return any(
            isinstance(v, ast.FormattedValue)
            and (cast or v.conversion == ord("r"))
            and _source(v.value, names)
            for v in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.left, ast.Constant):
        return bool(_CAST.search(str(node.left.value)) and _source(node.right, names))
    return False


def _lines(tree: ast.Module) -> Iterator[int]:
    aliases = _RENDER | {
        a.asname
        for a in ast.walk(tree)
        if isinstance(a, ast.alias) and a.asname and a.name in _RENDER
    }
    for scope in ast.walk(tree):
        if isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef):
            names = _raw(scope)
        elif isinstance(scope, ast.Assign | ast.AnnAssign):
            names = set(_FIELDS)
        else:
            continue
        for node in ast.walk(scope):
            if isinstance(node, ast.expr) and _bypass(node, names, aliases):
                yield node.lineno


def run(root: Path) -> int:
    folder = root / "src/covenant"
    if not folder.is_dir():
        return skip("no covenant source")
    bad = set()
    for path in folder.rglob("*.py"):
        if path.parent == folder and path.name in {"thresholds.py", "sqltext.py"}:
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        for line in _lines(tree):
            bad.add(f"{path.relative_to(root)}:{line}: use thresholds.py for contract numbers")
    for finding in sorted(bad):
        print(finding)
    return int(bool(bad))
