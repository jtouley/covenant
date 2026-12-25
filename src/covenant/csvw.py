"""A draft raw contract from a publisher's CSVW table metadata (`covenant draft`).

CSVW is the W3C's way to describe a CSV file's columns; some publishers ship it with their files.
The draft is a starting point: review every type, description and key against real files, and write
the purpose, usage and limitations, before marking it active.

From QuantFlux's contracts.py.
"""

from collections.abc import Mapping
from typing import Any

# CSVW base type -> the physical and logical types a column of it is stored as.
TYPES = {
    "string": ("VARCHAR", "string"),
    "NMTOKEN": ("VARCHAR", "string"),
    "NUMBER": ("DECIMAL(38, 6)", "number"),  # not CSVW's own word, but used
    "decimal": ("DECIMAL(38, 10)", "number"),
    "double": ("DOUBLE", "number"),
    "number": ("DOUBLE", "number"),  # CSVW's name for a double
    "integer": ("BIGINT", "integer"),
    "nonNegativeInteger": ("BIGINT", "integer"),
    "boolean": ("BOOLEAN", "boolean"),
    "datetime": ("TIMESTAMP", "timestamp"),
    "dateTime": ("TIMESTAMP", "timestamp"),
    "dateTimeStamp": ("TIMESTAMP WITH TIME ZONE", "timestamp"),
}
TODO = "TODO"


def _column(column: Mapping[str, Any], key: list[str], date_format: str) -> dict[str, Any]:
    name = str(column["name"])
    datatype = column.get("datatype") or "string"
    base = str(datatype["base"] if isinstance(datatype, Mapping) else datatype)
    custom = [{"property": "sourceField", "value": name}]
    if base == "date":
        physical, logical = "DATE", "date"
        custom.append({"property": "dateFormat", "value": date_format})
    elif base in TYPES:
        physical, logical = TYPES[base]
    else:
        raise ValueError(f"{name}: no type is known for CSVW's {base}")
    drafted: dict[str, Any] = {
        "name": name.lower(),
        "physicalType": physical,
        "logicalType": logical,
        "required": bool(column.get("required")),
        "description": str(column.get("dc:description") or column.get("titles") or TODO),
    }
    if name in key:
        drafted |= {"primaryKey": True, "primaryKeyPosition": key.index(name) + 1}
    return drafted | {"customProperties": custom}


def draft(
    metadata: Mapping[str, Any], member: str, contract_id: str, source: str, date_format: str
) -> dict[str, Any]:
    """The contract of one table of the metadata, by the file name it is listed under."""
    table = next((t for t in metadata.get("tables", []) if t["url"] == member), None)
    if table is None:
        raise ValueError(f"the metadata describes no table {member}")
    schema = table["tableSchema"]
    key = schema.get("primaryKey") or []
    key = [key] if isinstance(key, str) else list(key)
    return {
        "apiVersion": "v3.2.0",
        "kind": "DataContract",
        "id": contract_id,
        "name": f"{source} {member}",
        "version": "0.1.0",
        "status": "draft",
        "description": {"purpose": TODO, "usage": TODO, "limitations": TODO},
        "customProperties": [
            {"property": "catalogSource", "value": source},
            {"property": "member", "value": member},
        ],
        "schema": [
            {
                "name": contract_id,
                "physicalName": contract_id,
                "physicalType": "table",
                "description": TODO,
                "dataGranularityDescription": TODO,
                "properties": [_column(c, key, date_format) for c in schema["columns"]],
            }
        ],
    }
