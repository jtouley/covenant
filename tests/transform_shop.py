"""The shop of incremental_shop.py with rows that functions of its own package give: one for each
form that a function may have, and one that reads a whole table beside its rows."""

import sys

import pytest
from conftest import Shop
from incremental_shop import FROM_INPUTS, KEY, MARK, contract

RULES = '''\
"""The shop's own rules. Nothing here knows of dbt, of Arrow or of a contract but `louder`."""

import pyarrow as pa
import pyarrow.compute as pc

from shop_rules.words import LOUD


def marked(row):
    """What an answer says, word by word."""
    words = (row["answer"] or "").split()
    return {"answer": row["answer"] and row["answer"].upper(), "words": [*words, None],
            "best": {"word": words[0], "size": len(words[0])} if words else None}


def louder(batch):
    """The rows the other way round, which is as good an order as any."""
    batch = batch.take(pa.array(range(batch.num_rows))[::-1])
    said = pc.if_else(pc.is_valid(batch["answer"]), LOUD, "-")
    return pa.record_batch({"answer": said, "order_id": batch["order_id"]})


def runs(rows):
    """How the orders of one status went, the last of them first."""
    dearest, count, first = None, 0, None
    for count, row in enumerate(rows, 1):
        first = first or row["order_id"]
        dearest = row["amount"] if dearest is None else max(dearest, row["amount"])
    return {"orders": count, "newest": first, "dearest": dearest}


def placed(kinds):
    """Whether a status is one of the list, with the list's own word for it."""
    said = {row["kind"]: row["said"] for row in kinds.to_pylist()}
    return lambda row: {"said": said.get(row["status"])}

'''
WORDS = 'LOUD = "LOUD"\n'
LISTS = """\
def kinds():
    for place, kind in enumerate(("placed", "shipped", "returned")):
        yield {"kind": kind, "said": kind.title(), "place": place}
"""
GIVEN = {
    "marked": {"row": "shop_rules.rules:marked"},
    "louder": {"batch": "shop_rules.rules:louder"},
    "runs": {"group": "shop_rules.rules:runs"},
    "placed": {"row": "shop_rules.rules:placed"},
    "kinds": {"source": "shop_rules.lists:kinds"},
}
KEPT = ("incremental", FROM_INPUTS)
MADE = {"int_marked", "int_louder", "int_runs", "int_placed"}  # those that keep rows


def calls(name: str, **more: object) -> tuple[str, object]:
    return "transform", {"adapter": "python", "callable": name, **more}


BESIDE = {"kinds": {"model": "int_kinds", "columns": ["kind", "said"]}}
IN_GROUPS = {"by": ["status"], "order": ["ordered_on desc", "order_id"]}
INPUTS = [KEY, "ordered_on DATE", "status VARCHAR", "amount DECIMAL(18, 2)", "answer VARCHAR"]
MODELS = {
    "int_marked": (
        [KEY, "answer VARCHAR", "words VARCHAR[]", MARK, "best STRUCT(word VARCHAR, size BIGINT)"],
        [KEPT, calls("marked")],
    ),
    "int_louder": ([KEY, "answer VARCHAR!", MARK], [KEPT, calls("louder")]),
    "int_runs": (
        ["status VARCHAR*", "orders BIGINT!", "newest VARCHAR", "dearest DECIMAL(18, 2)", MARK],
        [KEPT, calls("runs", **IN_GROUPS)],
    ),
    "int_placed": ([KEY, "said VARCHAR", MARK], [KEPT, calls("placed", beside=BESIDE)]),
    "int_kinds": (["kind VARCHAR*", "said VARCHAR!", "place INTEGER"], [calls("kinds")]),
}


def package(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    """The shop's own package, which its builds hash and can import."""
    files = {"__init__": "", "words": WORDS, "lists": LISTS, "rules": RULES}
    for name, text in files.items():
        shop.write(f"shop_rules/{name}.py", text)
    monkeypatch.syspath_prepend(shop.root)
    monkeypatch.setenv("PYTHONPATH", str(shop.root))
    for name in [name for name in sys.modules if name.partition(".")[0] == "shop_rules"]:
        monkeypatch.delitem(sys.modules, name)


def furnish(shop: Shop) -> Shop:
    """Give the shop its functions, and the contracts that name them."""
    shop.edit("covenant.yaml", lambda c: c.update(transforms=GIVEN))
    shop.edit("covenant.yaml", lambda c: c.setdefault("build", {}).update(packages=["shop_rules"]))
    for name, (fields, given) in {"int_inputs": (INPUTS, []), **MODELS}.items():
        text = contract(name, fields, *given)
        shop.write(f"contracts/models/{name}.odcs.yaml", text)
    shop.sync()
    return shop
