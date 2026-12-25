"""What the lake holds, what is missing or late, and which build is served."""

from datetime import UTC, date, datetime

from covenant.build import release
from covenant.contracts import load_tables
from covenant.lake import store
from covenant.lake.landing import landings
from covenant.lake.sources import adapter_type, context, load_catalog
from covenant.project import Project

SHOWN = 5


def lines(project: Project, today: date) -> list[str]:
    tables, lake, out = load_tables(project), project.lake(), []
    catalog = load_catalog(project) if project.config.catalog else {}
    for source in catalog.values():
        held = store.newest_per_period(lake, source.id)
        missing = adapter_type(source).missing(context(project, source, tables, lake), today)
        said = f"{source.id}: {len(held)} period(s) held"
        if held:
            newest = max(e.retrieved_at for e in held)
            age = (datetime.now(UTC) - newest).days
            said += f", last loaded {newest:%Y-%m-%d}"
            if source.refresh_days is not None and age > source.refresh_days:
                said += f", LATE ({age} days; due every {source.refresh_days})"
        if missing:
            more = f" and {len(missing) - SHOWN} more" if len(missing) > SHOWN else ""
            said += f"; missing {', '.join(missing[:SHOWN])}{more}"
        out.append(said)
        last = next(iter(reversed(list(landings(lake, source.id)))), None)
        if last and last[1]["problem"]:
            out.append(f"  last load {last[0]} was refused: {last[1]['problem']}")
    served = release.latest_id(lake / "builds")
    out.append(f"served: {served or 'no build yet'}")
    log = release.serving_log(lake / "builds")
    if log and log[-1]["action"] == "hold":
        out.append(f"  {log[-1]['build_id']} is held: {log[-1]['reason']}")
    return out
