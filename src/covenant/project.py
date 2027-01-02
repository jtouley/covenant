"""covenant.yaml: what one repository's project is made of.

Everything that differs between two repositories using this library is here or in their
contracts, never a branch in the library. Unknown keys are refused, so a typo is an error.
"""

import datetime as dt
import json
import math
import os
import re
from collections.abc import Mapping
from decimal import Decimal
from functools import cached_property
from importlib import import_module, metadata
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, get_args
from urllib.parse import unquote, urlsplit

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

CONFIG_FILE = "covenant.yaml"
if TYPE_CHECKING:
    from covenant.rules import Rules

NAME = r"^[a-z][a-z0-9_]*$"
Materialized = Literal["view", "table"]
EPHEMERAL = "ephemeral"
Share = Annotated[float, Field(gt=0, lt=1)]
# A folder under models/: names with one slash between them, so none is written in two ways and
# none leads out of the dbt project.


def _folder(text: str) -> str:
    if not re.fullmatch(r"\w[\w.-]*(/\w[\w.-]*)*", text):
        raise ValueError(f"{text!r} is no folder below models/, such as staging or base/generated")
    return text


Folder = Annotated[str, AfterValidator(_folder)]


# libyaml's safe loader where PyYAML has it, as its wheels do: the same rules, much faster.
def _of_another_base(node: yaml.ScalarNode, held: float) -> yaml.MarkedYAMLError:
    return yaml.MarkedYAMLError(
        problem=f"{node.value} would be read as {held}, since YAML takes it for a number of "
        "another base. Write the number as it is counted, or in quotes if it is a code or a time",
        problem_mark=node.start_mark,
    )


class _Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):  # type: ignore[misc]
    """YAML as people write it: a key given twice is refused, where PyYAML keeps the last one, and
    only true and false are flags, as in YAML 1.2, so `off`, `no` and a code `NO` are words. A
    number that a float can't hold is refused too, where PyYAML rounds it: it may be a limit. So is
    one that YAML counts to another base: 010 is 8 there, and 1:30 is 90."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key, _ in node.value:
            if isinstance(key, yaml.ScalarNode) and key.tag != "tag:yaml.org,2002:merge":
                # As Python holds it: 1 and 1.0 are one key there.
                if (held := self.construct_object(key)) in seen:
                    raise yaml.MarkedYAMLError(
                        problem=f"{key.value} is given twice", problem_mark=key.start_mark
                    )
                seen.add(held)
        made: dict[Any, Any] = super().construct_mapping(node, deep)
        return made

    def exact_float(self, node: yaml.ScalarNode) -> float:
        held: float = self.construct_yaml_float(node)
        written = node.value.replace("_", "")
        # .inf is none that has digits.
        if ":" in written:  # 1:30.5 is one to the base of 60
            raise _of_another_base(node, held)
        if math.isfinite(held) and Decimal(written) != Decimal(repr(held)):
            raise yaml.MarkedYAMLError(
                problem=f"{node.value} has more digits than a number here can hold, and would be "
                f"read as {held!r}. Write it with fewer, or in quotes where text may stand",
                problem_mark=node.start_mark,
            )
        return held

    def plain_int(self, node: yaml.ScalarNode) -> int:
        held: int = self.construct_yaml_int(node)
        if not re.fullmatch("[-+]?(0|[1-9][0-9_]*)", node.value):
            raise _of_another_base(node, held)
        return held

    def whole_moment(self, node: yaml.ScalarNode) -> Any:
        if re.search(r"[.][0-9]{6}[0-9]*[1-9]", node.value):
            raise yaml.MarkedYAMLError(
                problem=f"{node.value} is finer than a microsecond, which YAML would cut off. "
                "Write it in quotes",
                problem_mark=node.start_mark,
            )
        return self.construct_yaml_timestamp(node)


_Loader.add_constructor("tag:yaml.org,2002:timestamp", _Loader.whole_moment)
_Loader.add_constructor("tag:yaml.org,2002:float", _Loader.exact_float)
_Loader.add_constructor("tag:yaml.org,2002:int", _Loader.plain_int)


_BOOL = "tag:yaml.org,2002:bool"
_Loader.yaml_implicit_resolvers = {
    first: [(tag, pattern) for tag, pattern in resolvers if tag != _BOOL]
    for first, resolvers in _Loader.yaml_implicit_resolvers.items()
}
_Loader.add_implicit_resolver(
    _BOOL, re.compile("(true|True|TRUE|false|False|FALSE)$"), list("tTfF")
)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RawLayer(Strict):
    """How the models over raw tables (one per raw contract table) are written."""

    # null: contract only. The tables are declared and checked, and the project loads them itself.
    dir: Folder | None = "staging"
    schema_: str | None = Field(default="staging", alias="schema")
    prefix: str = "stg_"
    # text: every field arrives as the publisher's text and is typed here, with TRY_CAST.
    # typed: the files already carry types (Parquet written by the project itself).
    read: Literal["text", "typed"] = "text"
    # With `typed`, a dbt macro of your own that gives a table's relation: {{ <macro>('<table>') }}.
    # Without one, covenant reads the Parquet files that the build was given for the table.
    macro: str | None = None
    # Set, the generated schema file gives each model this and its schema. Unset, dbt_project.yml
    # decides both, and its schema must be the one named here.
    materialized: Materialized | None = None
    # With `typed`, cast each column to its contract's type instead of taking it as it is.
    cast: bool = True
    # Whether a required column is a not_null constraint too: DuckDB then stops the model that would
    # break it, where a test finds out once the table is there.
    constraints: bool = False

    @model_validator(mode="after")
    def reader(self) -> "RawLayer":
        if self.read != "typed" and self.macro is not None:
            raise ValueError("raw.macro goes with read: typed, and only with it")
        _tables_only(self)
        return self


class ModelLayer(Strict):
    """A layer of model contracts. `dir: null` is contract only: dbt builds nothing for it."""

    dir: Folder | None
    schema_: str | None = Field(default=None, alias="schema")
    prefix: str = ""
    # ephemeral: never stored (ephemeral.py).
    materialized: Literal["view", "table", "ephemeral"] | None = None
    # Whether hand-written models here may read the lake, as a second staging layer does.
    reads_lake: bool = False
    # As under raw.
    constraints: bool = False

    @model_validator(mode="after")
    def holds_constraints(self) -> "ModelLayer":
        _tables_only(self)
        return self


class Seeds(Strict):
    """The small lists that a project keeps in Git (seeds.py): the folder of their files, and the
    folder under models/ and the schema of the tables that covenant makes of them."""

    files: Folder = "seeds"
    dir: Folder = "seeds"
    schema_: str = Field(default="seeds", alias="schema", pattern=NAME)


# The tables that hold what was served when a build began (served.py).
EARLIER = Seeds(dir="covenant_served", schema="covenant_served")


def _tables_only(layer: RawLayer | ModelLayer) -> None:
    if layer.constraints and layer.materialized in ("view", EPHEMERAL):
        said = "a view" if layer.materialized == "view" else "a model that is never stored"
        raise ValueError(f"{said} holds no constraints; set materialized: table, or leave them out")


class Reference(Strict):
    """A dbt model or seed a quality rule may read as {<name>}, such as a calendar."""

    model: str = Field(pattern=NAME)
    schema_: str = Field(alias="schema")
    columns: dict[str, str] = Field(min_length=1)


class Crawl(Strict):
    """How a load saves its place and goes on."""

    time_limit_s: float = Field(default=18000, gt=0)
    # Bounded: how often a publisher is asked again, and how soon.
    retry_waits_s: list[Annotated[float, Field(ge=60, le=3600)]] = Field(
        default=[300, 900], max_length=3
    )
    resume_within_s: float = Field(default=3600, gt=0, le=86400)


class Required(Strict):
    """Fields this project's contracts must fill in beyond what the standard and the library
    ask. A dot goes one level down: description.usage."""

    contract: list[str] = []
    table: list[str] = []
    rule: list[str] = []
    # Of each column of a raw table; a customProperty by its name, such as sourceField.
    raw_column: list[str] = []


class Ingest(Strict):
    crawl: Crawl = Crawl()
    # The least share of the accepted copy's rows a new load of its period may hold.
    row_drop_refuse_fraction: Share = 0.5
    # Whether `covenant ingest --file` may take in a file the publisher did not send itself.
    by_hand: Literal["allow", "refuse"] = "allow"
    user_agent: str = "covenant"


class Build(Strict):
    # A served table that loses more than this share of its rows waits for the owner.
    shrink_limit: Share = 0.01
    # An optional column of a served table warns when the share of rows that it is filled in fell by
    # this much of itself: a quarter, as when one of four sources stops giving it.
    fill_limit: Share = 0.25
    # The layers whose tables are served, so guarded against shrinking. Unset, the last one of
    # `layers:` that dbt builds.
    served_layers: list[str] = []
    memory_limit: str = Field(default="6GB", pattern=r"^[0-9]+(MB|GB)$")
    # How many models and tests dbt runs at once, which share that memory and the disk. Unset, the
    # `threads` of profiles.yml.
    threads: int | None = Field(default=None, ge=1)
    # How long dbt may take before it is stopped; unset, as long as it needs.
    time_limit_s: float | None = Field(default=None, gt=0)
    # `with` runs a test right after its model and skips what depends on one that failed; `after`
    # builds every model first and then runs every test (build/steps.py).
    tests: Literal["with", "after"] = "with"
    # The dbt tag of nodes that run last and never decide whether a build passes.
    report_only: str | None = Field(default=None, pattern=r"^[\w-]+$")
    # Whether a build runs dbt's unit tests, which judge the SQL over rows written by hand and say
    # nothing of its data. A project whose CI runs them may leave them out.
    unit_tests: bool = True
    # Whether a program that runs dbt itself, into a warehouse that stays, may run the SQL that dbt
    # made the last time where only data changed (build/prepared.py).
    reuse_sql: bool = False
    # dbt tests that must have run and passed before a build is served. One that warned, or was
    # turned off, leaves the build recorded and not servable.
    servable_if: list[str] = []
    # Tests of the project's own that a build may do without where they can't be evaluated, such as
    # by hand without the day of the build, and why. Any other one that fails a build holds it then.
    may_skip: dict[str, Annotated[str, Field(min_length=10)]] = {}
    # The environment variable that names the commit where no git checkout is, as in an image.
    commit_from: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    # Whether what is printed holds names and numbers only: dbt's own words, which may repeat a
    # value, then go to a file beside the build.
    private: bool = False
    # The only databases that dbt may write, and folders in which covenant may build (only_into.py).
    only_into: list[Annotated[str, Field(pattern=r"^[\w-][\w.-]*(/[\w-][\w.-]*)*$")]] = []
    # The project's own Python packages, whose code is part of what a build is.
    packages: list[Annotated[str, Field(pattern=NAME)]] = []
    # Other folders whose files decide what a build is, such as a semantic layer.
    pinned: list[str] = []
    # The command this project builds with, where its own code checks more and then calls
    # covenant.build.run.build. Messages name it, and `covenant build` leaves the build to it.
    command: str | None = Field(default=None, min_length=1)


class Export(Strict):
    """Files that a push writes for a repository's own readers (lake/exports.py): some tables, or
    what a function of its own gives."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    path: str = ""
    # By name in the warehouse, such as marts.*.
    tables: list[str] = []
    # `package.module:function`, which is given an exports.Event and a folder.
    files: str | None = Field(default=None, pattern=r"^[\w.]+:\w+$")
    when: Literal["release", "run"] = Field(default="release", alias="with")

    @model_validator(mode="after")
    def one_way(self) -> "Export":
        if bool(self.files) == bool(self.path or self.tables) or bool(self.path) != bool(
            self.tables
        ):
            raise ValueError("an export gives a path and its tables, or a function under files")
        if self.path:
            try:
                named = {name: self.path.format(**{**_PLACES, name: "?"}) for name in _PLACES}
            except (KeyError, IndexError, ValueError):
                raise ValueError(
                    f"{self.path!r}: a path is written with {{table}}, {{schema}}, {{build}} and "
                    "{date}"
                ) from None
            if named["table"] == self.path.format(**_PLACES):
                raise ValueError(f"{self.path!r} lacks {{table}}, so two tables would share it")
        return self


_PLACES = dict.fromkeys(("table", "schema", "build", "date"), "x")


class Dataset(Strict):
    """What one dataset of the remote keeps: all there is of some sources, or some files, or what a
    machine without earlier builds needs to compare a new one with."""

    sources: list[str] = []
    files: list[str] = []
    # Files that are written once and never changed or lost, such as a ledger's.
    fixed: list[str] = []
    # The served tables of the build in use, and the serving log (build/kept.py).
    served: bool = False
    # What else goes there with each build, for the project's own readers.
    exports: list[Export] = []

    @model_validator(mode="after")
    def one_kind(self) -> "Dataset":
        if bool(self.sources) == bool(self.files or self.fixed or self.served):
            raise ValueError("a dataset holds sources or files, one of the two")
        if self.exports and not self.served:
            raise ValueError("exports go with the builds, so to a dataset with served: true")
        return self


class NotSecret(Strict):
    """A place whose text looks like a key and is none (lake/secrets.py)."""

    # `schema.table.column`, or the path of a file there; a `*` stands for any text, as in
    # `builds/*/manifest.json`.
    place: str = Field(pattern=r"^[^*?\[]{3}")
    # As the refusal calls it, such as `a password by its name`.
    kind: str
    reason: str = Field(min_length=10)


class SecretShape(Strict):
    """What a key looks like that only this project knows (lake/secrets.py)."""

    # As the refusal is to call it, such as `a till's key`.
    kind: str = Field(pattern=r"^\w[\w' -]+$")
    # A regular expression as DuckDB reads them (RE2).
    shape: str

    @field_validator("kind")
    @classmethod
    def is_new(cls, given: str) -> str:
        from covenant.lake.secrets import KINDS

        if given in KINDS:
            raise ValueError(f"{given!r} is a kind that covenant looks for already")
        return given

    @field_validator("shape")
    @classmethod
    def tells_something(cls, given: str) -> str:
        import duckdb

        # A file is read a byte to a letter, so another letter would be found in tables alone.
        if not given.isascii():
            raise ValueError(f"{given!r}: a shape is written in plain letters (ASCII)")
        try:
            with duckdb.connect() as con:
                (fits,) = con.execute("SELECT regexp_matches('', ?)", [given]).fetchall()[0]
        except duckdb.Error as exc:
            raise ValueError(
                f"{given!r} is no regular expression that DuckDB reads (RE2, so without (?=...)): "
                f"{exc}"
            ) from None
        if fits:
            raise ValueError(f"{given!r} fits a text without a letter, so it would find all")
        return given


class Remote(Strict):
    """Where the lake is kept off this machine (lake/remote.py). Always private."""

    # `huggingface`, or a store of the project's own: `package.module:Class`.
    store: str = Field(pattern=r"^(huggingface|[\w.]+:\w+)$")
    # The account that holds the datasets; unset, the one the key belongs to.
    owner: str | None = Field(default=None, pattern=r"^[\w.-]+$")
    datasets: dict[Annotated[str, Field(pattern=r"^[\w.-]+$")], Dataset] = Field(min_length=1)
    # What a push may send although it looks like a secret.
    not_secret: list[NotSecret] = []
    # What it may not, beside the kinds that covenant knows.
    secret_shapes: list[SecretShape] = []

    @model_validator(mode="after")
    def kinds_are_known(self) -> "Remote":
        from covenant.lake.secrets import KINDS

        own = [one.kind for one in self.secret_shapes]
        if len(set(own)) != len(own):
            raise ValueError("secret_shapes: a kind is given twice; join its shapes with |")
        for excuse in self.not_secret:
            if excuse.kind not in (*KINDS, *own):
                raise ValueError(
                    f"{excuse.kind!r} is no kind of secret: {', '.join((*KINDS, *own))}"
                )
        return self

    @model_validator(mode="after")
    def each_source_once(self) -> "Remote":
        listed = [source for held in self.datasets.values() for source in held.sources]
        if len(set(listed)) != len(listed):
            raise ValueError("a source is in one dataset only")
        return self


WorkaroundKind = Literal["internals", "patches", "contracts", "dbt", "rules", "downloads"]
WORKAROUND_KINDS: tuple[str, ...] = get_args(WorkaroundKind)


class Workaround(Strict):
    """A file that does for itself what covenant should do for every repository
    (lint/boundary.py), until the issue that asks for it is done."""

    issue: int = Field(gt=0)
    reason: str = Field(min_length=10)
    kinds: list[WorkaroundKind] = Field(min_length=1)


SqlKind = Literal["repeated_query", "repeated_rule", "stacked", "by_hand", "form", "sqlfluff"]
SQL_KINDS: tuple[SqlKind, ...] = get_args(SqlKind)
# Why a model may be written by hand: each is an algorithm, which no contract can say.
ByHand = Literal["recursive", "parsing", "files", "package"]
# What an exception says beside the kind and the model.
_WHAT: dict[SqlKind, str] = {
    "repeated_rule": "the rule as SQL",
    "by_hand": f"one of {', '.join(get_args(ByHand))}",
    "form": "the form's name",
    "sqlfluff": "the rule's code",
}


class SqlException(Strict):
    """A model that may break a rule of the `sql` gate, and why. One that breaks none is refused."""

    kind: SqlKind
    # A model's name, or `macro <name>`.
    model: str = Field(min_length=1)
    what: str | None = None
    reason: str = Field(min_length=10)
    # Who agreed that queries may stack here, and when: that takes a person's word.
    approved_by: str | None = Field(default=None, min_length=5)

    @model_validator(mode="after")
    def says_what(self) -> "SqlException":
        asked = _WHAT.get(self.kind)
        if (asked is None) != (self.what is None):
            raise ValueError(
                f"an exception of kind {self.kind} says in `what` {asked}"
                if asked
                else f"an exception of kind {self.kind} has no `what`"
            )
        if self.kind == "by_hand" and self.what not in get_args(ByHand):
            raise ValueError(f"{self.what} is no reason to write a model by hand: {asked}")
        if (self.kind == "stacked") != (self.approved_by is not None):
            raise ValueError(
                "an exception of kind stacked says in `approved_by` which owner of the repository "
                "agreed to it, and when; no other kind does"
            )
        return self


OfContracts = Literal["expression", "untested", "synonyms"]
# The level of `synonyms` that weighs a finding by whether its contract changed (synonyms.py).
IF_CHANGED = "error_if_changed"


class WarnUntil(Strict):
    """What a kind finds is a warning up to and with this day, and an error after it."""

    warn_until: dt.date


class SqlRules(Strict):
    """The `sql` gate of `covenant lint` (lint/sql.py)."""

    # How many queries may select one from another below a model's last one. A project may ask for
    # fewer; for more, each model takes an exception of its own.
    depth: int = Field(default=1, ge=0, le=1)
    # `warn` for `by_hand` is the default, until contracts can say all that such a model does.
    # `expression`, `untested` and `synonyms` are of the contracts, and `covenant check` holds them
    # to those (roads.py, untested.py, synonyms.py). `error_if_changed` is the default of
    # `synonyms` and for it alone.
    levels: dict[
        SqlKind | OfContracts, Literal["error", "warn", "error_if_changed"] | WarnUntil
    ] = {}
    # More of sqlfluff's rules, by code.
    more_rules: list[Annotated[str, Field(pattern=r"^[A-Z]{2}\d{2}$")]] = []
    exceptions: list[SqlException] = []

    @model_validator(mode="after")
    def warnings_end(self) -> "SqlRules":
        lasting = ("by_hand", "synonyms")
        if endless := [
            k for k, level in self.levels.items() if level == "warn" and k not in lasting
        ]:
            raise ValueError(
                f"levels: {', '.join(endless)} may be a warning up to a day: {{warn_until: <date>}}"
            )
        if other := [k for k, v in self.levels.items() if v == IF_CHANGED and k != "synonyms"]:
            raise ValueError(f"levels: {', '.join(other)} may not be {IF_CHANGED}: synonyms may")
        return self

    def warns(self, kind: SqlKind | OfContracts, today: dt.date) -> bool:
        level = self.levels.get(kind, "warn" if kind == "by_hand" else "error")
        return today <= level.warn_until if isinstance(level, WarnUntil) else level == "warn"


class Setting(Strict):
    """A value the project keeps as a dbt variable, or a list of some, which contracts name `$name`
    (settings.py)."""

    type: str
    # The variable, if it has another name; `pages.may_differ` is a value inside one.
    var: str | None = Field(default=None, pattern=r"^[A-Za-z_]\w*(\.\w+)*$")
    # Whether an empty one, null or '', is a null and no fault: what only some builds are given.
    may_be_empty: bool = False

    @field_validator("type")
    @classmethod
    def is_of_plain_values(cls, given: str) -> str:
        from covenant.column_types import canonical, is_nested

        kind = canonical(given)
        if is_nested(one := kind.removesuffix("[]")) or one == "JSON":
            raise ValueError(
                f"{given} is no type of a setting: it is one value, or a list such as VARCHAR[]. "
                "What has more to it belongs in a table"
            )
        return kind


class NamedRule(Strict):
    """A macro of the dbt project that contracts call as a function of that name (rules.py)."""

    arguments: list[str] = Field(min_length=1)
    returns: str
    macro: str = Field(pattern=r"^[A-Za-z_]\w*$")
    # The dbt variables that it asks for, each a text or a list of texts. Any other is refused.
    variables: list[str] = []
    description: str = Field(min_length=10)

    @field_validator("returns")
    @classmethod
    def is_a_type(cls, given: str) -> str:
        from covenant.column_types import canonical

        return canonical(given)

    @field_validator("arguments")
    @classmethod
    def are_types(cls, given: list[str]) -> list[str]:
        return [cls.is_a_type(one) for one in given]


class ArrowSchemas(Strict):
    """A mapping of each table's name to its pyarrow.Schema, in the project's code."""

    schemas: str = Field(pattern=r"^[\w.]+:\w+$")
    # Whether a required column is one whose field is not nullable. `ignore` is for code that leaves
    # every field nullable, so that older files read back.
    nullable: Literal["compare", "ignore"] = "compare"


class ServedRows(Strict):
    served: str


class Query(Strict):
    """What an app asks with the SQL of a model and of those before it (queries.py)."""

    model: str
    # Where the rows of each model come from that the query starts at.
    inputs: dict[str, Literal["given", "empty"] | ServedRows] = Field(min_length=1)


class Config(Strict):
    version: Literal[1]
    name: str = Field(pattern=NAME)
    contracts: list[str] = ["contracts/*.odcs.yaml", "contracts/models/*.odcs.yaml"]
    dbt: str = "transform"
    products: str | None = None
    catalog: str | None = None
    lake: str = "lake"
    # An environment variable of the project's own that names the lake, as COVENANT_LAKE does.
    lake_env: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]*$")
    raw: RawLayer = RawLayer()
    seeds: Seeds = Seeds()
    layers: dict[str, ModelLayer] = {
        "intermediate": ModelLayer(dir="intermediate", schema="intermediate"),
        "marts": ModelLayer(dir="marts", schema="marts"),
    }
    # Whether a model may read only its own layer and earlier ones (layers.py). `off` is for a
    # project on its way in.
    layering: Literal["enforce", "off"] = "enforce"
    # A model that may break the layering for now, and why. One that breaks nothing is refused.
    layer_exceptions: dict[str, Annotated[str, Field(min_length=10)]] = {}
    # Layers whose every model has a contract; unset, the served ones.
    contracted_layers: list[str] | None = None
    # Contract tables this project's dbt does not read.
    exclude_tables: list[str] = []
    # customProperties the project's own code reads. Any other unknown one is refused.
    custom_properties: list[str] = []
    # Those of them that say nothing a reader or a build relies on, such as a link: a change to one
    # needs a patch version. It counts from the change after the one that adds it here.
    metadata_properties: list[str] = []
    # The Arrow schemas the project's own code writes, which `covenant check` compares with the
    # contracts.
    arrow: ArrowSchemas | None = None
    # Where `covenant generate` writes what the contracts say as JSON, for code without covenant.
    facts: str | None = Field(default=None, pattern=r"^\w[\w.-]*(/\w[\w.-]*)*\.json$")
    required: Required = Required()
    # Whether a contract holds one table, and the file, the contract and the table share a name.
    one_table_per_contract: bool = False
    # Where a file by hand may stand. With `refuse` it is in no folder that covenant generates into
    # unless by-hand.yaml names it; with `allow` it may stand in a layer's folder. Neither lets code
    # pass unapproved (byhand.py).
    handwritten: Literal["refuse", "allow"] = "refuse"
    references: dict[str, Reference] = {}
    # The project's own packages that answer readers, where SQL text counts as code by hand.
    answering: list[Annotated[str, Field(pattern=NAME)]] = []
    # More DuckDB functions contract SQL may call. None may read a file, a URL or the catalog.
    sql_functions: list[str] = []
    # Regular expressions that contracts name, as `elements` with `read: matches`, `capture` and
    # `found` do. One longer than this hides a parser: read the text in two steps.
    patterns: dict[
        Annotated[str, Field(pattern=NAME)], Annotated[str, Field(min_length=1, max_length=200)]
    ] = {}
    # Severity of the generated check that a column holds only its enum's values.
    enum_severity: Literal["error", "warning"] = "warning"
    # One dbt test per rule, or one that runs all of a table's rules in one query: dbt spends far
    # longer on each test than DuckDB does, so a project that builds while someone waits wants that.
    tests_per: Literal["rule", "table"] = "rule"
    # A catalog source that no contract reads for now, and why. One that is read is refused.
    uncontracted_sources: dict[str, Annotated[str, Field(min_length=10)]] = {}
    # Modules that register this project's own adapter types when imported.
    adapters: list[str] = []
    # A subclass of covenant.lake.sources.Source with fields of the project's own, checked like
    # the rest: `package.module:Class`. Without one, such fields go under a source's `meta`.
    source_model: str | None = Field(default=None, pattern=r"^[\w.]+:\w+$")
    workarounds: dict[str, Workaround] = {}
    ingest: Ingest = Ingest()
    build: Build = Build()
    remote: Remote | None = None
    # What the `sql` gate of `covenant lint` lets through, and why.
    sql: SqlRules = SqlRules()
    settings: dict[Annotated[str, Field(pattern=r"^[A-Za-z_]\w*$")], Setting] = {}
    rules: dict[Annotated[str, Field(pattern=NAME)], NamedRule] = {}
    queries: dict[Annotated[str, Field(pattern=NAME)], Query] = {}
    # The functions of the project's own packages that `transform` in a contract may name, each
    # as <module>:<function>.
    transforms: dict[
        Annotated[str, Field(pattern=NAME)], Annotated[str, Field(pattern=r"^[\w.]+:\w+$")]
    ] = {}

    @field_validator("references")
    @classmethod
    def leaves_the_table_its_name(cls, given: dict[str, Reference]) -> dict[str, Reference]:
        if "object" in given:
            raise ValueError("in a quality rule {object} is the table itself; rename yours")
        return given

    @field_validator("settings")
    @classmethod
    def leaves_the_build_its_name(cls, given: dict[str, Setting]) -> dict[str, Setting]:
        if "build_id" in given:
            raise ValueError("$build_id is covenant's own, the id of the build; rename yours")
        return given

    @model_validator(mode="after")
    def layers_named(self) -> "Config":
        for own, word in (("raw", "raw"), ("seed", "seeds")):
            if own in self.layers:
                raise ValueError(f"the {own} layer is configured under {word}:, not layers:")
        if EARLIER.dir in self.layers:
            raise ValueError(f"{EARLIER.dir} is covenant's own layer; rename yours")
        if "served_layers" not in self.build.model_fields_set:
            last = [name for name, layer in self.layers.items() if layer.dir][-1:]
            object.__setattr__(self, "build", self.build.model_copy(update={"served_layers": last}))
        if unknown := set(self.build.served_layers) - set(self.layers):
            raise ValueError(f"build.served_layers names no layer: {', '.join(sorted(unknown))}")
        if unknown := set(self.metadata_properties) - set(self.custom_properties):
            raise ValueError(
                f"metadata_properties names {', '.join(sorted(unknown))}, which custom_properties "
                "does not list"
            )
        named = {*(self.contracted_layers or [])}
        if unknown := named - {"raw", *self.layers}:
            raise ValueError(f"no layer is named {', '.join(sorted(unknown))}")
        built: list[RawLayer | ModelLayer] = [self.raw, *self.layers.values()]
        folders = [self.seeds.dir, EARLIER.dir, *(layer.dir for layer in built if layer.dir)]
        if len(set(folders)) != len(folders):
            raise ValueError("two layers share a folder")
        return self


class Project:
    """A repository's root and its covenant.yaml."""

    def __init__(self, root: Path, config: Config) -> None:
        self.root = root.resolve()
        self.config = config

    @cached_property
    def rules(self) -> "Rules":
        """The rules that contracts call, with the text of their macros."""
        from covenant.rules import Rules

        return Rules(self)

    @classmethod
    def load(cls, root: Path | str = ".", config: Path | None = None) -> "Project":
        base = Path(root).resolve()
        path = config or base / CONFIG_FILE
        if not path.is_file():
            raise ValueError(f"no {CONFIG_FILE} in {base}: run this from the project's root")
        try:
            settings = Config.model_validate(read_yaml(path))
        except ValidationError as exc:
            raise ValueError(f"{path.name}: {_said(exc)}") from None
        project = cls(base, settings)
        project.config_path = path
        return project

    @classmethod
    def of_package(cls, package: str, distribution: str | None = None) -> "Project":
        """The project an installed package belongs to, for a repository whose code runs away from
        its checkout. Its files are the checkout's when the package runs from one (src/<package>),
        else the copies its wheel carries inside the package. The checkout is then the folder the
        wheel was built from, where uv recorded one, so a build can name its commit."""
        home = Path(str(files(package)))
        if (home.parents[1] / CONFIG_FILE).is_file():
            return cls.load(home.parents[1])
        project = cls.load(home)
        try:
            record = metadata.distribution(distribution or package).read_text("direct_url.json")
        except metadata.PackageNotFoundError:
            return project
        url = urlsplit(str(json.loads(record or "{}").get("url") or ""))
        folder = Path(unquote(url.path))
        if url.scheme == "file" and folder.is_dir():
            project.checkout = folder
        return project

    config_path: Path | None = None
    # The git checkout the project's files came from, where `root` is a copy inside an installed
    # package. A build records its commit and uv.lock.
    checkout: Path | None = None

    @property
    def dbt_dir(self) -> Path:
        return self.root / self.config.dbt

    @property
    def models_dir(self) -> Path:
        return self.dbt_dir / "models"

    @cached_property
    def python_models(self) -> frozenset[str]:
        """The dbt models written in Python, by name."""
        return frozenset(path.stem for path in self.models_dir.rglob("*.py"))

    def contract_paths(self) -> list[Path]:
        found: dict[Path, None] = {}
        for pattern in self.config.contracts:
            for path in sorted(self.root.glob(pattern)):
                found[path] = None
        return list(found)

    def lake(self) -> Path:
        """$COVENANT_LAKE or the project's own `lake_env`, a full path, else the configured
        folder of this project."""
        for name in ("COVENANT_LAKE", self.config.lake_env):
            if name and (given := os.environ.get(name)):
                path = Path(given).expanduser()
                if not path.is_absolute():
                    raise ValueError(f"{name} must be a full path")
                return path.resolve()
        return self.root / self.config.lake

    def load_adapters(self) -> None:
        for module in self.config.adapters:
            load_named(module, "adapters")

    def relative(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.root).as_posix()
        except ValueError:
            return path.name


def load_named(target: str, setting: str) -> Any:
    """What a setting of covenant.yaml names: `package.module`, or `package.module:Name`."""
    module, _, name = target.partition(":")
    try:
        found = import_module(module)
        return getattr(found, name) if name else found
    except (ImportError, AttributeError) as exc:
        raise ValueError(f"{CONFIG_FILE}, {setting}: {target} can't be loaded: {exc}") from exc


def _said(exc: ValidationError) -> str:
    """What pydantic found, one fault a line, without its links."""
    return "\n".join(
        f"{'.'.join(map(str, fault['loc'])) or 'the file'}: "
        f"{fault['msg'].removeprefix('Value error, ')}"
        for fault in exc.errors(include_url=False)
    )


def parse_yaml(text: str, name: object) -> Any:
    """The one reader of YAML. Every fault is a ValueError that names the file and the line."""
    try:
        return yaml.load(text, Loader=_Loader)  # noqa: S506 - a safe one
    except yaml.MarkedYAMLError as exc:
        at = f", line {exc.problem_mark.line + 1}" if exc.problem_mark else ""
        raise ValueError(f"{name} is not valid YAML{at}: {exc.problem}") from None
    except yaml.YAMLError as exc:  # a character YAML does not allow
        raise ValueError(f"{name} is not valid YAML: {str(exc).splitlines()[0]}") from None


def read_as_dbt(path: Path) -> Any:
    """A file of a dbt project as dbt reads it, to see what it holds. read_yaml is stricter, and
    would refuse a project that dbt takes, as one with a variable `010`."""
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)  # dbt's own
    try:
        return yaml.load(path.read_text(encoding="utf-8"), Loader=loader)  # noqa: S506 - a safe one
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ValueError(f"{path} can't be read as dbt reads it: {exc}") from None


def dbt_variables(dbt_dir: Path, said: Mapping[str, Any]) -> dict[str, Any]:
    """The `vars:` of a dbt project as dbt reads them: those of its vars.yml, or else those of its
    dbt_project.yml, which says `said`. dbt refuses them in both."""
    file = dbt_dir / "vars.yml"
    kept = read_as_dbt(file) if file.is_file() else None
    held = (kept or {}).get("vars") or said.get("vars") or {}
    return {str(name): value for name, value in held.items()}


def read_yaml(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path} is not UTF-8 text: {exc.reason} at byte {exc.start}") from None
    return parse_yaml(text, path)
