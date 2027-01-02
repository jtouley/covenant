"""The docs name all there is: each command, setting and property, and no page that is not there."""

import re
from pathlib import Path

import pytest
from pydantic import BaseModel

from covenant import cli, contracts
from covenant.lake.sources import Source
from covenant.project import Config

pytestmark = pytest.mark.smoke  # a pull request of docs alone runs no other test of them
ROOT = Path(__file__).parents[2]
PAGES = [ROOT / "README.md", ROOT / "CHANGELOG.md", ROOT / "SECURITY.md", ROOT / "CONTRIBUTING.md"]
PAGES += sorted((ROOT / "docs").rglob("*.md"))
DOCS = "\n".join(p.read_text() for p in PAGES if p.name != "CHANGELOG.md")
# README.md is also the page on PyPI, where only a full address works. These name files here.
HERE = (
    "https://github.com/jtouley/covenant/blob/main/",
    "https://raw.githubusercontent.com/jtouley/covenant/main/",
)


def settings(model: type[BaseModel], seen: set[type] | None = None) -> set[str]:
    """The names a file of this kind may use, at any depth."""
    seen = set() if seen is None else seen
    if model in seen:
        return set()
    seen.add(model)
    found = {field.alias or name for name, field in model.model_fields.items()}
    left = [field.annotation for field in model.model_fields.values()]
    while left:
        kind = left.pop()
        left += getattr(kind, "__args__", ())
        if isinstance(kind, type) and issubclass(kind, BaseModel):
            found |= settings(kind, seen)
    return found


@pytest.mark.parametrize("model", [Config, Source])
def test_every_setting_is_in_the_docs(model) -> None:
    lacking = {name for name in settings(model) if not re.search(rf"\b{name}\b", DOCS)}
    assert lacking == set()


def test_every_property_is_at_the_top_of_contracts() -> None:
    known = contracts.TABLE_PROPERTIES | contracts.COLUMN_PROPERTIES
    assert {name for name in known if not re.search(rf"\b{name}\b", contracts.__doc__)} == set()


def test_every_command_is_in_the_list() -> None:
    (commands,) = [a.choices for a in cli.parser()._actions if isinstance(a.choices, dict)]
    page = (ROOT / "docs/commands.md").read_text()
    assert {name for name in commands if f"`{name}" not in page.replace("covenant ", "")} == set()
    assert {name for name in commands if not re.search(rf"\b{name}\b", cli.__doc__)} == set()


def anchors(page: Path) -> set[str]:
    heads = re.findall(r"^#+ (.+)$", re.sub(r"```.*?```", "", page.read_text(), flags=re.S), re.M)
    return {re.sub(r"[^\w\- ]", "", head.lower()).replace(" ", "-") for head in heads}


def links(page: Path) -> list[str]:
    """Where a page points, in Markdown and in the HTML of its pictures."""
    found = re.findall(r'\]\(([^)\s]+)\)|\b(?:src|srcset|href)="([^"]+)"', page.read_text())
    return [markdown or html for markdown, html in found]


@pytest.mark.parametrize("page", PAGES, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_link_of_a_page_leads_somewhere(page) -> None:
    dead = []
    for link in links(page):
        name, _, anchor = link.partition("#")
        here = next((start for start in HERE if name.startswith(start)), None)
        if here:
            there = ROOT / name.removeprefix(here)
        elif "://" in link or link.startswith("mailto:"):
            continue
        else:
            there = (page.parent / name).resolve() if name else page
        if not there.exists() or (anchor and anchor not in anchors(there)):
            dead.append(link)
    assert dead == []


def test_every_link_of_the_readme_works_on_pypi() -> None:
    assert [
        link for link in links(ROOT / "README.md") if not link.startswith(("https://", "#"))
    ] == []
