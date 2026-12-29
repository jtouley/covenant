"""A shop whose silver keeps the rows whose input is as it was, in every way a contract may ask for
it. Orders come one file a month, each with every change of status, and customers answer a question
about an order whenever they like, in files of their own."""

import yaml
from conftest import Shop, custom

ANSWERS = "shop-answers"
SALES = "contracts/models/fct_daily_sales.odcs.yaml"
INPUTS = """\
with newest as (
    select * from {{ ref('stg_orders') }}
    qualify row_number() over (partition by order_id order by updated_at desc) = 1
),
said as (
    select * from {{ ref('stg_answers') }}
    qualify row_number() over (partition by order_id order by answered_at desc) = 1
)
select newest.order_id, newest.ordered_on, newest.status, newest.amount, said.answer
from newest
left join said on newest.order_id = said.order_id
"""
SEEN = """\
select
    left(order_id, 1) as shop,
    order_id,
    date_trunc('day', answered_at) as seen_at,
    max(answer) as answer
from {{ ref('stg_answers') }}
group by left(order_id, 1), order_id, date_trunc('day', answered_at)
"""
# What a model makes of a row. `score` stands for the hard work.
SCORE = "cast(length(coalesce(answer, status)) * amount as decimal(18, 2)) as score"
MADE = f"order_id, ordered_on, {SCORE}, answer"
IN_SQL = f"select\n    {MADE},\n    input_hash\nfrom {{{{ ref('int_scored__pending') }}}}\n"
IN_PYTHON = """
import pyarrow as pa

KINDS = pa.schema([("order_id", pa.string()), ("answer", pa.string()), ("input_hash", pa.string())])


def model(dbt, session):
    rows = dbt.ref("int_graded__pending")
    made = [
        {"order_id": order, "answer": answer and answer.upper(), "input_hash": mark}
        for order, answer, mark in rows.project("order_id, answer, input_hash").fetchall()
    ]
    return pa.Table.from_pylist(made, KINDS)
"""


def contract(name: str, fields: list[str], *customs: tuple[str, object], layer="intermediate"):
    """A field is `name TYPE`, with a * for a part of the key and a ! where it is required."""
    kinds = {"DATE": "date", "TIMESTAMP": "timestamp", "BOOLEAN": "boolean", "VARCHAR[]": "array"}
    kinds |= {"BIGINT": "integer", "INTEGER": "integer", "TIME": "time"}
    columns = []
    for place, text in enumerate(fields, 1):
        column, kind = text.rstrip("*!").split(" ", 1)
        logical = "number" if kind.startswith("DECIMAL") else kinds.get(kind, "string")
        logical = "object" if kind.startswith("STRUCT") else logical
        made = {"name": column, "physicalType": kind, "logicalType": logical, "description": "d"}
        if kind == "VARCHAR[]":
            made["items"] = {"logicalType": "string", "physicalType": "VARCHAR"}
        if text[-1] in "*!":
            made["required"] = True
        if text[-1] == "*":
            made |= {"primaryKey": True, "primaryKeyPosition": place}
        columns.append(made)
    given = ([("layer", layer)] if layer else []) + list(customs)
    return yaml.safe_dump(
        {
            "apiVersion": "v3.2.0", "kind": "DataContract", "id": name, "version": "1.0.0",
            "status": "active",
            "customProperties": [{"property": p, "value": v} for p, v in given],
            "schema": [{"name": name, "physicalType": "table", "description": "d",
                        "properties": columns}],
        },
        sort_keys=False,
    )  # fmt: skip


HISTORY = [
    *("order_id VARCHAR*", "updated_at TIMESTAMP*", "valid_from TIMESTAMP*", "status VARCHAR"),
    *("amount DECIMAL(18, 2)", "valid_to TIMESTAMP", "is_current BOOLEAN", "change VARCHAR"),
    *("ending VARCHAR", "changed_columns VARCHAR[]"),
]
FROM_INPUTS = {"from": "int_inputs", "fingerprint": "input_hash"}
KEY, MARK = "order_id VARCHAR*", "input_hash VARCHAR!"


def keep_latest(d) -> None:
    """Have a contract with `latest` keep its rows."""
    custom(d, "incremental", {"fingerprint": "input_hash"})
    d["schema"][0]["properties"].append(
        {"name": "input_hash", "physicalType": "VARCHAR", "logicalType": "string",
         "required": True, "description": "Of what the row is made from."}
    )  # fmt: skip


def beside_a_plain_one(shop: Shop, name: str, field: str, expression: str) -> None:
    """Two tables that keep their rows: int_plain, and this one with a column that is worked out."""
    newest = {"key": ["order_id"], "order": ["updated_at desc"]}
    given = [("source", "stg_orders"), ("latest", newest),
             ("incremental", {"fingerprint": "input_hash"})]  # fmt: skip
    for made, more in {"int_plain": [], name: [field]}.items():
        text = contract(made, [KEY, "status VARCHAR", *more, MARK], *given)
        shop.write(f"contracts/models/{made}.odcs.yaml", text)
    shop.edit(
        f"contracts/models/{name}.odcs.yaml",
        lambda d: custom(d["schema"][0]["properties"][2], "expression", expression),
    )


def furnish(shop: Shop) -> Shop:
    """Give a scaffolded shop its answers and its incremental tables."""
    catalog = yaml.safe_load((shop.root / "catalog/shop-orders.yaml").read_text())
    shop.write(f"catalog/{ANSWERS}.yaml", yaml.safe_dump(catalog | {"id": ANSWERS, "caveats": []}))
    fields = ["order_id VARCHAR*", "answered_at TIMESTAMP*", "answer VARCHAR"]
    customs = [("catalogSource", ANSWERS), ("member", "file")]
    shop.write("contracts/answers.odcs.yaml", contract("answers", fields, *customs, layer=""))
    shop.edit("covenant.yaml", lambda c: c.update(handwritten="allow"))
    shop.edit("contracts/models/int_orders.odcs.yaml", keep_latest)
    for move in ("mayLose", "mayChange"):
        shop.edit(SALES, lambda d, move=move: custom(d, move, ANY))
    shop.write("transform/models/intermediate/int_inputs.sql", INPUTS)
    models = {
        "int_scored": (
            [KEY, "ordered_on DATE", "score DECIMAL(18, 2)", "answer VARCHAR", MARK],
            [("incremental", FROM_INPUTS)],
        ),
        "int_graded": ([KEY, "answer VARCHAR", MARK], [("incremental", FROM_INPUTS)]),
        "int_order_history": (
            HISTORY,
            [("source", "stg_orders"), ("history", {"from": "snapshots", "mayEnd": MOST}),
             ("incremental", True)],
        ),
        "int_seen_history": (
            ["shop VARCHAR*", KEY, "valid_from TIMESTAMP*", "answer VARCHAR", *HISTORY[5:]],
            [("source", "int_seen"),
             ("history", {"from": "snapshots", "seen": "seen_at", "per": ["shop"], "mayEnd": ANY}),
             ("incremental", True)],
        ),
    }  # fmt: skip
    for name, (columns, given) in models.items():
        shop.write(f"contracts/models/{name}.odcs.yaml", contract(name, columns, *given))
    seen = ["shop VARCHAR*", KEY, "seen_at TIMESTAMP*", "answer VARCHAR"]
    shop.write("contracts/models/int_seen.odcs.yaml", contract("int_seen", seen))
    shop.write("transform/models/intermediate/int_seen.sql", SEEN)
    shop.write("transform/models/intermediate/int_scored.sql", IN_SQL)
    shop.write("transform/models/intermediate/int_graded.py", IN_PYTHON)
    shop.sync()
    return shop


ANY = {"limit": "not judged", "reason": "a test takes what it likes"}
MOST = {"limit": "95%", "reason": "a test takes nearly what it likes"}


def answers(*rows: tuple[str, str, str]) -> bytes:
    lines = ["order_id,answered_at,answer", *(",".join(row) for row in rows)]
    return ("\n".join(lines) + "\n").encode()
