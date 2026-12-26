"""Data products (ODPS v1.0.0 or v1.1.0) over the contracts (ODCS v3.2.0).

<products>/<id>.odps.yaml groups contracts into a data product: its input ports name the
contracts it reads, its output ports the tables it serves. Each file must pass the official ODPS
schema (standards.py), and then:

- every port's contractId names a table or a contract, and its version is that contract's
  version, so a contract change shows up as a product change. ODPS v1.1.0 allows an input port
  without a contractId, such as a publisher's site; it is no part of the lineage;
- every table of a served layer is the output of exactly one product;
- each generated output is built only from the product's inputs, and every input is used. What a
  hand-written model reads is not known here, so a product with one is not judged on that.

From QuantFlux's products.py.
"""

from dataclasses import dataclass
from typing import Any

from covenant.contracts import ContractError, Table, Tables
from covenant.generate import Resolver
from covenant.layers import reads
from covenant.project import Project, read_yaml
from covenant.standards import conform, product_kind


@dataclass(frozen=True)
class Product:
    id: str
    version: str
    # Table to its contract's version.
    inputs: dict[str, str]
    outputs: dict[str, str]
    document: dict[str, Any]


def _lineage(output: Table, inputs: set[str], resolver: Resolver) -> tuple[set[str], bool]:
    """The inputs an output reads, and whether all it reads is known."""
    reached: set[str] = set()
    pending, seen, known = [output], set(), True
    while pending:
        table = pending.pop()
        if table.id in seen:
            continue
        seen.add(table.id)
        if table.id in inputs and table is not output:
            reached.add(table.id)
        elif table.is_raw:
            raise ContractError(f"{output.id} reads {table.id}, which is not an input")
        elif table.hand_written:
            known = False
        else:
            pending += [resolver.model(name) for name in reads(table)]
    return reached, known


def _ports(document: dict[str, Any], kind: str, tables: Tables) -> dict[str, str]:
    """Each port's tables: the one it names, or every table of the contract it names."""
    named: dict[str, str] = {}
    for port in document.get(kind) or []:
        if (wanted := port.get("contractId")) is None:
            if kind == "outputPorts":
                raise ContractError(f"output port {port['name']} names no contractId")
            continue
        found = [t for t in tables.values() if t.id == wanted]
        found = found or [t for t in tables.values() if t.contract_id == wanted]
        if not found:
            raise ContractError(f"no contract {wanted}")
        if (given := port.get("version")) != found[0].version:
            raise ContractError(
                f"{wanted} is version {found[0].version}, not {given or 'left out'}"
            )
        named |= {t.id: t.version for t in found}
    return named


def _product(name: str, document: dict[str, Any], tables: Tables, resolver: Resolver) -> Product:
    if document["kind"] != "DataProduct" or name != f"{document['id']}.odps.yaml":
        raise ContractError("file name must be <id>.odps.yaml")
    inputs = _ports(document, "inputPorts", tables)
    outputs = _ports(document, "outputPorts", tables)
    if not outputs:
        raise ContractError("a product serves at least one output")
    used, all_known = set(), True
    for output in outputs:
        reached, known = _lineage(tables[output], set(inputs), resolver)
        used |= reached
        all_known &= known
    if all_known and (idle := set(inputs) - used):
        raise ContractError(f"inputs no output reads: {', '.join(sorted(idle))}")
    return Product(document["id"], str(document.get("version", "")), inputs, outputs, document)


def load_products(project: Project, tables: Tables) -> dict[str, Product]:
    """The project's data products by id; none when covenant.yaml names no products folder."""
    if project.config.products is None:
        return {}
    resolver = Resolver(tables)
    found: dict[str, Product] = {}
    served: dict[str, str] = {}
    for path in sorted((project.root / project.config.products).glob("*.odps.yaml")):
        document = read_yaml(path)
        conform(product_kind(document), document, path.name)
        try:
            product = _product(path.name, document, tables, resolver)
            for output in product.outputs:
                if (other := served.setdefault(output, product.id)) != product.id:
                    raise ContractError(f"{output} is already an output of {other}")
        except ContractError as exc:
            raise ContractError(f"{path.name}: {exc}") from exc
        found[product.id] = product
    unserved = {t.id for t in tables.values() if t.is_served} - set(served)
    if unserved:
        raise ContractError(f"no product serves {', '.join(sorted(unserved))}")
    return found
