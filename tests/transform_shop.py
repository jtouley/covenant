"""The shop of incremental_shop.py with rows that functions of its own package give, one of which
reads a whole table beside its rows."""

import sys

import pytest
from conftest import Shop
from incremental_shop import FROM_INPUTS, KEY, MARK, contract

RULES = '''\
"""The shop's own rules. Nothing here knows of dbt or of a contract."""

from shop_rules.words import LEAD


def marked(row):
    """What an answer says, word by word."""
    words = (row["answer"] or "").split()
    return {"answer": row["answer"] and LEAD + row["answer"].upper(), "words": [*words, None],
            "best": {"word": words[0], "size": len(words[0])} if words else None}


def placed(kinds):
    """Whether a status is one of the list, with the list's own word for it."""
    said = {row["kind"]: row["said"] for row in kinds.to_pylist()}
    return lambda row: {"said": said.get(row["status"])}

'''
WORDS = 'LEAD = ""\n'
LISTS = "kind,said,place\nplaced,Placed,0\nshipped,Shipped,1\nreturned,Returned,2\n"
GIVEN = {
    "marked": "shop_rules.rules:marked",
    "placed": "shop_rules.rules:placed",
}
KEPT = ("incremental", FROM_INPUTS)


def calls(name: str, **more: object) -> tuple[str, object]:
    return "transform", {"callable": name, **more}


BESIDE = {"kinds": {"model": "kinds", "columns": ["kind", "said"]}}
INPUTS = [KEY, "ordered_on DATE", "status VARCHAR", "amount DECIMAL(18, 2)", "answer VARCHAR"]
MODELS = {
    "int_marked": (
        [KEY, "answer VARCHAR", "words VARCHAR[]", MARK, "best STRUCT(word VARCHAR, size BIGINT)"],
        [KEPT, calls("marked")],
    ),
    "int_placed": ([KEY, "said VARCHAR", MARK], [KEPT, calls("placed", beside=BESIDE)]),
}


def package(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    """The shop's own package, which its builds hash and can import."""
    files = {"__init__": "", "words": WORDS, "rules": RULES}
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
    shop.write("seeds/kinds.csv", LISTS)
    kinds = ["kind VARCHAR*", "said VARCHAR!", "place BIGINT"]
    shop.write(
        "contracts/kinds.odcs.yaml", contract("kinds", kinds, ("seed", "kinds.csv"), layer="")
    )
    for name, (fields, given) in {"int_inputs": (INPUTS, []), **MODELS}.items():
        text = contract(name, fields, *given)
        shop.write(f"contracts/models/{name}.odcs.yaml", text)
    shop.sync()
    return shop
