"""Files of a dataset as they were at one moment, for a build to read.

A project that keeps its lake at a store and builds on a machine that starts empty needs its files
here first. They are fetched at one state of the dataset, so a file that is written meanwhile is in
none of them or in all, and each is checked against the ID that the store lists for it. What was
fetched before is kept under its ID and not fetched again.

    lake = fixed.fetch(HuggingFace(), "owner/shop-lake", ["orders/**"], cache)
    build(project, staged=Staged({"orders": {**lake.under("orders"), **not_sent_yet}}))

From health-data-registry's dbt_raw.py, which hashes each file as it copies it, and
coffee-data-tracker's lake, which is read at the store.
"""

import os
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from covenant.lake.remote import Store, is_the_file, listed, private_state, steadily

AT_ONCE = 16


@dataclass(frozen=True)
class Fixed:
    """The files that were fetched, by their name in the dataset, and the state they are of."""

    state: str
    files: dict[str, Path]

    def under(self, folder: str) -> dict[str, Path]:
        """Those in one folder, by the rest of their name."""
        prefix = f"{folder.strip('/')}/"
        return {
            name.removeprefix(prefix): path
            for name, path in self.files.items()
            if name.startswith(prefix)
        }


def fetch(store: Store, dataset: str, patterns: Iterable[str], cache: Path) -> Fixed:
    """The dataset's files that fit one of `patterns`, which are read as those under `remote:` are:
    a * crosses folders, and **/ may stand for none. One that no file fits is refused."""
    wanted = list(patterns)
    state = steadily(lambda: private_state(store, dataset))
    ids = steadily(lambda: store.ids(dataset, state))
    if not_there := [one for one in wanted if not any(listed(name, [one]) for name in ids)]:
        raise ValueError(
            f"{dataset} holds no file that fits {', '.join(not_there)}, so nothing was fetched. "
            "Correct the pattern, or push those files first"
        )
    names = sorted(name for name in ids if listed(name, wanted))
    cache.mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory(dir=cache, prefix=".fetch-") as staging:

        def bring(name: str) -> Path:
            target = cache / ids[name][:2] / ids[name]
            if is_the_file(target, ids[name]):
                return target
            got = steadily(lambda: store.fetch(dataset, name, state, Path(staging)))
            if not is_the_file(got, ids[name]):
                raise ValueError(f"{dataset}: {name} came with other bytes than the store lists")
            target.parent.mkdir(exist_ok=True)
            os.replace(got, target)
            return target

        # One ID may stand under two names: each is fetched once.
        once = {ids[name]: name for name in names}
        with ThreadPoolExecutor(AT_ONCE) as pool:
            paths = dict(zip(once, pool.map(bring, once.values()), strict=True))
    return Fixed(state, {name: paths[ids[name]] for name in names})
