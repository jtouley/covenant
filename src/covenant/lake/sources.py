"""The source catalog, and the adapter types that read its entries.

Each `<catalog>/<id>.yaml` declares one source: where it is, how it is read, and what its
publisher allows. Five fields are needed; a project keeps any others of its own under `meta`.

    id: noaa-stations
    title: Weather stations
    endpoint_template: https://example.org/stations/{period}.csv
    adapter: file
    source: {format: csv, period: year, since: 2020-01-01}

`source:` holds the adapter type's own settings. Two types are built in (covenant.adapters):
`file` and `json_api`. A project registers more by listing its modules under `adapters:` in
covenant.yaml; a new kind of source is a registered AdapterType, never a branch on a name.

From QuantFlux's registry.py; the registration is health-data-registry's.
"""

import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from importlib import import_module
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, HttpUrl, SerializeAsAny, WithJsonSchema, model_validator

from covenant.contracts import Table, Tables
from covenant.lake.store import Accepted, Load, RawFetch
from covenant.project import Ingest, Project, Strict, load_named, read_yaml

BUILT_IN = ("covenant.adapters.file", "covenant.adapters.json_api")
USER_AGENT_ENV = "COVENANT_USER_AGENT"

Scope = dict[str, str]  # what one load asks for: a period, and whatever else its type needs
Get = Callable[[str], RawFetch]


class Request(Strict):
    """What every request of a source carries besides its URL.

    `secret` holds query parameters added to the request only, never recorded. `keys` are header
    values that are a key, so that one is known where a publisher repeats it in a link; a header
    whose own name says so (Authorization, X-Api-Key) need not be listed.
    """

    headers: dict[str, str] = {}
    secret: dict[str, str] = {}
    keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class Asked:
    """What a run was asked for on the command line."""

    items: tuple[str, ...] = ()
    start: date | None = None
    end: date | None = None
    # The first period to look at, of those not yet held.
    since: date | None = None

    def __post_init__(self) -> None:
        if self.start and self.end and self.start > self.end:
            raise ValueError(f"the first day, {self.start}, is after the last, {self.end}")


@dataclass(frozen=True)
class Context:
    """What an adapter type is given: one source, its contract tables, and the lake."""

    lake: Path
    source: "Source"
    tables: tuple[Table, ...] = ()
    ingest: Ingest = field(default_factory=Ingest)
    env: Mapping[str, str] = field(default_factory=lambda: os.environ)
    # The limits a load is judged by, where the project publishes one of a load (limits.py).
    judged_by: Mapping[str, Any] | None = None

    @property
    def config(self) -> Any:
        """The source's own settings, as its adapter type's config model."""
        return self.source.config

    def headers(self) -> dict[str, str]:
        """What every request says, whichever type sends it. The agent may name a contact, so it
        can come from the environment and stay out of a public repository."""
        agent = self.env.get(USER_AGENT_ENV) or self.ingest.user_agent
        return {"User-Agent": agent, "Accept-Encoding": "identity"}


def _nothing_missing(_context: Context, _until: date) -> list[str]:
    return []


def _any_period(_context: Context, _period: str) -> None:
    return None


@dataclass(frozen=True)
class AdapterType:
    """One adapter type: its settings, and how a load is fetched, then accepted."""

    name: str
    config_model: type[Strict]
    # The loads a run is asked for, as scopes. Each holds at least a period, if a build reads it.
    jobs: Callable[[Context, Asked], list[Scope]]
    # Fetch every response of one load. Reads a page only to find the next.
    pages: Callable[[Context, Scope, Get], list[RawFetch]]
    # Check one load's saved responses, then write its manifest (accept.accept_load does both).
    accept: Callable[[Context, Scope, list[RawFetch]], Accepted]
    # Headers and keys, from the environment. Refuses a missing required one.
    request: Callable[[Context], Request]
    # How many responses one load is, where that is known before the first.
    expected: Callable[["Source"], int | None] = lambda _source: None
    # The periods up to a day that the lake should hold and does not, where the type can tell.
    missing: Callable[[Context, date], list[str]] = _nothing_missing
    # Refuse a name that is no period of the source, before a file is taken in under it.
    check_period: Callable[[Context, str], None] = _any_period
    # The periods the publisher's index lists, where the type has one.
    listing: Callable[[Context, Get], list[str]] | None = None
    # What an accepted load writes. Only a Load is read by a build; another class is for a
    # source the project reads with its own code.
    manifest: type[Accepted] = Load

    @property
    def read_by_builds(self) -> bool:
        return issubclass(self.manifest, Load)


TYPES: dict[str, AdapterType] = {}


def register(kind: AdapterType) -> AdapterType:
    held = TYPES.get(kind.name)
    if held is not None and held.pages.__module__ != kind.pages.__module__:
        raise ValueError(f"adapter type {kind.name} is registered twice")
    TYPES[kind.name] = kind
    return kind


def _types() -> dict[str, AdapterType]:
    for module in BUILT_IN:
        import_module(module)
    return TYPES


class Terms(Strict):
    """What the publisher's own terms let the project do, as read on a day."""

    read_on: date
    # Whether a copy may be kept at all. Without that nothing is fetched, taken in or backed up,
    # and only a new reading of the terms changes it.
    may_store: bool
    # Each page read, and the sentence the answer rests on.
    basis: tuple[str, ...] = Field(min_length=1)


class Source(Strict):
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]+$")
    title: str = Field(min_length=1)
    endpoint_template: str
    adapter: str
    # The adapter type's own settings, checked by its config model.
    source: Annotated[SerializeAsAny[Strict], WithJsonSchema({"type": "object"})]
    # The one host requests go to; read from the endpoint.
    host: str = ""
    source_url: HttpUrl | None = None
    license_url: HttpUrl | None = None
    access: Literal["public", "private"] = "public"
    # Left out where nobody has written down a reading; the caveats may then say what is known.
    terms: Terms | None = None
    max_bytes: int = Field(default=32 * 1024 * 1024, gt=0, le=2 * 1024 * 1024 * 1024)
    max_seconds: int = Field(default=60, gt=0, le=3600)
    requests_per_second: float = Field(default=1, gt=0, le=10)
    # Seconds between requests, on top of requests_per_second, for limits counted per minute.
    min_interval_seconds: float = Field(default=0, ge=0, le=120)
    # A period that is loaded again at least this often, in days (`covenant status`).
    refresh_days: int | None = Field(default=None, gt=0)
    # A tool reads this source straight from the lake, with no build in between. So a load is only
    # accepted when it passes every error rule of its contracts (covenant.lake.typed).
    judged: bool = False
    caveats: tuple[str, ...] = ()
    # Whatever else the project records about the source. The library does not read it.
    meta: dict[str, Any] = {}

    @property
    def config(self) -> Any:
        """The `source:` block, as the adapter type's config model."""
        return self.source

    @model_validator(mode="before")
    @classmethod
    def read_source_block(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        kind = _types().get(str(data.get("adapter")))
        if kind is None:
            raise ValueError(f"No adapter type is named {data.get('adapter')!r}")
        block = data.get("source") or {}
        if not isinstance(block, kind.config_model):
            block = kind.config_model.model_validate(block)
        host = data.get("host") or HttpUrl(str(data.get("endpoint_template"))).host
        return {**data, "source": block, "host": host}

    @model_validator(mode="after")
    def validate_endpoint(self) -> "Source":
        endpoint = HttpUrl(self.endpoint_template)
        if endpoint.scheme != "https" or endpoint.host != self.host:
            raise ValueError("Endpoint must use HTTPS and match the declared host")
        if endpoint.username or endpoint.password or endpoint.port != 443:
            raise ValueError("Endpoint must use standard HTTPS without credentials")
        return self


def barred(source: Source) -> str | None:
    """Why no copy of the source may be kept, or None."""
    if source.terms is None or source.terms.may_store:
        return None
    return (
        f"{source.id}: its publisher's terms, read {source.terms.read_on}, do not allow a stored "
        "copy; see terms in its catalog entry"
    )


def refuse_barred(sources: Iterable[Source]) -> None:
    if refused := [why for source in sources if (why := barred(source))]:
        raise ValueError("; ".join(refused))


def adapter_type(source: Source) -> AdapterType:
    return _types()[source.adapter]


def _source_model(project: Project) -> type[Source]:
    named = project.config.source_model
    if named is None:
        return Source
    found = load_named(named, "source_model")
    if not (isinstance(found, type) and issubclass(found, Source)):
        raise ValueError(f"source_model {named} is not a subclass of covenant's Source")
    return found


def load_catalog(project: Project) -> dict[str, Source]:
    if project.config.catalog is None:
        raise ValueError("covenant.yaml names no catalog folder")
    project.load_adapters()
    model = _source_model(project)
    sources: dict[str, Source] = {}
    for path in sorted((project.root / project.config.catalog).glob("*.yaml")):
        try:
            source = model.model_validate(read_yaml(path))
        except ValueError as exc:
            raise ValueError(f"{project.relative(path)}: {exc}") from exc
        if path.stem != source.id:
            raise ValueError(f"Catalog filename does not match source ID: {path.name}")
        sources[source.id] = source
    if not sources:
        raise ValueError(f"No source is declared in {project.config.catalog}/")
    return sources


def context(project: Project, source: Source, tables: Tables, lake: Path | None = None) -> Context:
    """What the source's adapter type needs, with the raw contracts that read the source."""
    reads = tuple(
        t for t in tables.values() if t.reads_text and t.custom("catalogSource") == source.id
    )
    lake = lake or project.lake()
    if any(key.startswith("ingest.") for key in project.config.limits):
        from covenant.limits import for_loads  # which needs the lake's store

        project = project if project.used_limits else for_loads(project, lake, source.id)
    used = project.used_limits.record() if project.used_limits else None
    return Context(lake, source, reads, project.config.ingest, judged_by=used)
