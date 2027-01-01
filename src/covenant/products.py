"""Data products (ODPS v1.0.0 or v1.1.0) over the contracts (ODCS v3.2.0).

<products>/<id>.odps.yaml groups contracts into a data product: its input ports name the
contracts it reads, its output ports the tables it serves. Each file must pass the official ODPS
schema (standards.py), and then:

- every port's contractId names a table or a contract, and its version is that contract's
  version, so a contract change shows up as a product change. ODPS v1.1.0 allows an input port
  without a contractId, such as a publisher's site; it is no part of the lineage;
- every table of a served layer is the output of exactly one product;
- each output is built only from the product's inputs, and every input is used. Of a hand-written
  model only the ref() calls in its file are known, so a product with one is not judged on inputs
  that no output reads.

From QuantFlux's products.py.
"""

from dataclasses import dataclass
from typing import Any

from covenant.contracts import ContractError, Table, Tables
from covenant.joins import Resolver
from covenant.layers import REF, reads, uncommented_file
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


@dataclass
class _Lineage:
    """What an output reads."""

    reached: set[str]  # of the inputs
    missing: dict[str, str]  # each raw table that is no input, and the way to it
    known: bool = True  # whether that is all it reads


def _lineage(output: Table, inputs: set[str], tables: Tables, resolver: Resolver) -> _Lineage:
    found = _Lineage(set(), {})
    by_model = {t.model_name: t for t in tables.values()}
    pending: list[tuple[Table, tuple[str, ...]]] = [(output, (output.id,))]
    seen: set[str] = set()
    while pending:
        table, way = pending.pop(0)  # the nearest first, so the shortest way is told
        if table.id in seen:
            continue
        seen.add(table.id)
        if table.id in inputs and table is not output:
            found.reached.add(table.id)
            continue
        if table.is_seed or table.is_earlier:
            continue  # the project's own list or release, so nobody else's input
        if table.is_raw:
            found.missing[table.id] = " < ".join(reversed(way))
            continue
        read = [resolver.model(name) for name in reads(table)]
        if table.hand_written:
            found.known = False
            read += [by_model[name] for name in refs(table) if name in by_model]
        pending += [(above, (*way, above.id)) for above in read]
    return found


def refs(table: Table) -> list[str]:
    """The models that a hand-written model's file names."""
    files = sorted(table.project.models_dir.rglob(f"{table.model_name}.*"))
    text = "\n".join(uncommented_file(path) for path in files if path.suffix in (".sql", ".py"))
    return list(dict.fromkeys(REF.findall(text)))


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
    read = [_lineage(tables[output], set(inputs), tables, resolver) for output in outputs]
    if missing := {name: way for one in read for name, way in one.missing.items()}:
        listed = "; ".join(f"{name} ({missing[name]})" for name in sorted(missing))
        raise ContractError(f"its outputs read what is no input: {listed}. Add an input port each")
    used = {name for one in read for name in one.reached}
    if all(one.known for one in read) and (idle := set(inputs) - used):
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
