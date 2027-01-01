"""The medallion: each model stands in one layer, and reads only its own layer or earlier ones.

    seeds              the project's own small lists (seeds.py), which any layer may read
    covenant_served    the rows that people read when a build began (served.py), for any layer too
    lake     (bronze)  the publishers' files, as sent. No dbt model writes here
    raw      (silver)  one typed model per raw contract; the only layer that reads the lake
    layers   (silver, gold)   the `layers:` of covenant.yaml, in the order they are listed

A generated model is checked through its contract. Hand-written dbt models are checked too, by
the ref(), source() and lake calls in their files, so SQL in a mart cannot go round the layers. A
table named by its schema, or a ref() of something other than a name, hides from dbt what a model
reads, so it is refused.
A model of a layer in `contracted_layers` (the served ones by default) has a contract: nothing is
served whose shape and quality no contract promises. A model that must break the rule for now is
named under `layer_exceptions`, with the reason.
"""

import re
from pathlib import Path

from covenant import stacked, transform
from covenant.contracts import FILES_MACRO, Table, Tables
from covenant.project import EARLIER, Project
from covenant.words import models

_TEXT = r"'(?:[^']|'')*'|\"[^\"\n]*\""
_COMMENT = r"\{#.*?#\}|/\*.*?\*/|--[^\n]*"
# A dash in a text starts no comment, and a quote in a comment no text: the first of them decides.
_COMMENTS = re.compile(f"({_TEXT})|{_COMMENT}", re.DOTALL)
REF = re.compile(r"\bref\(\s*(?:['\"][^'\"]+['\"]\s*,\s*)?['\"]([^'\"]+)['\"]\s*[,)]")
_SOURCE = re.compile(r"\bsource\(")
_REF_CALL = re.compile(r"\bref\(")
_BY_SCHEMA = re.compile(r'\b(?:from|join)\s+"?(\w+)"?\s*\.\s*"?(\w+)', re.IGNORECASE)


def uncommented_file(path: Path) -> str:
    return _COMMENTS.sub(lambda m: m[1] or " ", path.read_text(encoding="utf-8"))


def reads(table: Table) -> list[str]:
    """The models that a model is built from, by name, as far as its contract says."""
    if table.is_raw or table.is_seed or table.is_earlier:
        return []
    if table.calls_python:
        return [*transform.models(table)]
    if table.hand_written:
        given = table.custom("incremental")
        return [str(given["from"])] if isinstance(given, dict) and "from" in given else []
    names = [table.source] if table.source else []
    names += [*stacked.models(table), *models(table)]
    return list(dict.fromkeys(names))


class Medallion:
    def __init__(self, project: Project, tables: Tables) -> None:
        self.project, self.tables = project, tables
        config = project.config
        self.names = ["seed", EARLIER.dir, "raw", *config.layers]
        self.folders: dict[str, str] = {config.seeds.dir: "seed", EARLIER.dir: EARLIER.dir}
        if config.raw.dir:
            self.folders[config.raw.dir] = "raw"
        self.folders |= {layer.dir: name for name, layer in config.layers.items() if layer.dir}
        self.of_model = {t.model_name: t.layer for t in tables.values()}
        self.contracted = {*tables, *self.of_model}

    def rank(self, layer: str) -> int:
        return self.names.index(layer)

    def layer_of(self, path: Path) -> str | None:
        """The layer of the deepest configured folder that holds a model file."""
        folder = path.relative_to(self.project.models_dir).parent
        for parent in [folder, *folder.parents]:
            if parent.as_posix() in self.folders:
                return self.folders[parent.as_posix()]
        return None

    def problems(self) -> list[str]:
        files = self._files()
        for name, (_, layer) in files.items():
            if layer is not None:
                self.of_model.setdefault(name, layer)
        broken: dict[str, list[str]] = {}
        for table in self.tables.values():
            for read in reads(table):
                said = self._later(table.id, table.layer, read) or self._lake(table, read)
                if said:
                    broken.setdefault(table.model_name, []).append(said)
        for name, (path, layer) in sorted(files.items()):
            if problems := self._file_problems(name, path, layer):
                broken.setdefault(name, []).extend(problems)
        excused = self.project.config.layer_exceptions
        idle = sorted(set(excused) - set(broken))
        found = [f"layer_exceptions names {name}, which breaks no rule" for name in idle]
        found += self._rings()
        return found + [p for name in broken if name not in excused for p in broken[name]]

    def _files(self) -> dict[str, tuple[Path, str | None]]:
        """Each hand-written model file under models/, with its layer."""
        from covenant.generate import is_generated

        generated = {t.model_name for t in self.tables.values() if not t.hand_written}
        found = {}
        for path in sorted(self.project.models_dir.rglob("*")):
            if path.suffix in (".sql", ".py") and not is_generated(path):
                if path.stem in generated:
                    continue  # generated by an earlier tool: generate.sync says what to do
                found[path.stem] = (path, self.layer_of(path))
        return found

    def _later(self, name: str, layer: str, read: str) -> str | None:
        other = self.of_model.get(read)
        if other is None or self.rank(other) <= self.rank(layer):
            return None
        return f"{name} ({layer}) reads {read}, which is in the later layer {other}"

    def _lake(self, table: Table, read: str) -> str | None:
        """A contract that reads raw files itself, in a layer that does not read the lake."""
        config = self.project.config
        source = next((t for t in self.tables.values() if read in (t.model_name, t.id)), None)
        if source is None or not source.is_read_from_files or table.is_raw:
            return None
        if config.layers[table.layer].reads_lake:
            return None
        return (
            f"{table.id} reads the files of {source.id}, and {table.layer} models do not read the "
            "lake. Say `reads_lake: true` of a layer that does"
        )

    def _rings(self) -> list[str]:
        """Generated models that read each other in a ring."""
        found: list[str] = []
        graph = {t.model_name: reads(t) for t in self.tables.values()}
        done: set[str] = set()

        def visit(name: str, path: tuple[str, ...]) -> None:
            if name in path:
                found.append(f"models read each other: {' -> '.join([*path, name])}")
            elif name not in done:
                for read in graph.get(name, []):
                    visit(read, (*path, name))
                done.add(name)

        for name in graph:
            visit(name, ())
        return found

    def _hidden(self, where: str, text: str) -> list[str]:
        """Tables read by their schema, which dbt then does not know the model is built from."""
        config = self.project.config
        ours = {"raw", config.raw.schema_, config.seeds.schema_, EARLIER.schema_}
        ours |= {layer.schema_ for layer in config.layers.values()}
        return [
            f"{where} reads {schema}.{table} by its schema: dbt then builds the two in any order. "
            "Read it with ref()"
            for schema, table in dict.fromkeys(_BY_SCHEMA.findall(text))
            if schema.lower() in ours
        ]

    def _calls_raw(self, text: str) -> bool:
        macro = self.project.config.raw.macro or FILES_MACRO
        return re.search(rf"(?<!macro )\b{macro}\(", text) is not None

    def past_the_models(self) -> list[str]:
        """The dbt tests and macros that read the lake themselves: what they read is typed by no
        contract, and dbt does not know that they read it."""
        from covenant.generate import is_generated

        macro = self.project.config.raw.macro or FILES_MACRO
        return [
            f"{self.project.relative(path)} calls {macro}(), which reads "
            "the lake past the contracts; read the raw model with ref()"
            for folder in ("tests", "macros")
            for path in sorted((self.project.dbt_dir / folder).rglob("*.sql"))
            if not is_generated(path) and self._calls_raw(uncommented_file(path))
        ]

    def _file_problems(self, name: str, path: Path, layer: str | None) -> list[str]:
        where = self.project.relative(path)
        config = self.project.config
        if layer is None:
            return [f"{where} is in no layer's folder"]
        text = uncommented_file(path)
        named = REF.findall(text)
        found = [self._later(name, layer, read) for read in dict.fromkeys(named)]
        found += self._hidden(where, text)
        if len(named) != len(_REF_CALL.findall(text)):
            found.append(
                f"{where}: write the model's name inside ref(), so that a check can read it"
            )
        if (
            (_SOURCE.search(text) or self._calls_raw(text))
            and layer != "raw"
            and not config.layers[layer].reads_lake
        ):
            found.append(f"{where} reads the lake, which {layer} models do not")
        contracted = config.contracted_layers
        if contracted is None:
            contracted = config.build.served_layers
        if layer in contracted and name not in self.contracted:
            found.append(f"{where} is in {layer} and has no contract")
        return [f for f in found if f]
