"""Hugging Face datasets as a store for the lake (remote.py).

The key comes from HF_TOKEN or from `hf auth login`; none is ever read from a file of the project.
Needs the extra: `odcs-covenant[huggingface]`.
"""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from covenant.lake.remote import RemoteError, Unsteady

try:
    import httpx2
    from huggingface_hub import CommitOperationAdd, HfApi
    from huggingface_hub.hf_api import RepoFile
except ImportError as exc:
    raise RemoteError("install the extra first: odcs-covenant[huggingface]") from exc

KIND = "dataset"
# What the Hub answers when the same request may go through later, as health-data-registry's
# retries.py has it. 412: somebody committed since the push looked, so it looks again, and refuses
# then if what they sent was a build. A refused key is none of these.
AGAIN = frozenset({408, 412, 429, 500, 502, 503, 504})


@contextmanager
def _said(dataset: str) -> Iterator[None]:
    """A refusal in one line: Hugging Face's own runs over several. An error in what was to be sent
    is told by its kind, as its words hold the header it is in, and with it the key."""
    try:
        yield
    except httpx2.LocalProtocolError as exc:
        raise RemoteError(
            f"Hugging Face, {dataset}: nothing could be sent ({type(exc).__name__}). Look for a "
            "stray space or line end in HF_TOKEN"
        ) from None
    except (httpx2.HTTPError, OSError) as exc:
        said = next(iter(str(exc).splitlines()), "") or type(exc).__name__
        status = getattr(getattr(exc, "response", None), "status_code", None)
        dropped = status is None and isinstance(exc, httpx2.TransportError)
        kind = Unsteady if dropped or status in AGAIN else RemoteError
        raise kind(f"Hugging Face, {dataset}: {said}") from exc


class HuggingFace:
    def __init__(self, api: HfApi | None = None) -> None:
        self.api = api or HfApi()

    def owner(self) -> str:
        with _said("the account of your key"):
            return str(self.api.whoami()["name"])

    def exists(self, dataset: str) -> bool:
        with _said(dataset):
            return self.api.repo_exists(dataset, repo_type=KIND)

    def create_private(self, dataset: str) -> None:
        with _said(dataset):
            self.api.create_repo(dataset, repo_type=KIND, private=True)

    def state(self, dataset: str) -> tuple[bool, str]:
        with _said(dataset):
            info = self.api.repo_info(dataset, repo_type=KIND)
        return info.private is True, str(info.sha)

    def files(self, dataset: str, state: str) -> set[str]:
        with _said(dataset):
            return set(self.api.list_repo_files(dataset, repo_type=KIND, revision=state))

    def ids(self, dataset: str, state: str) -> dict[str, str]:
        with _said(dataset):
            tree = self.api.list_repo_tree(dataset, repo_type=KIND, revision=state, recursive=True)
            return {
                item.path: item.lfs.sha256 if item.lfs else item.blob_id
                for item in tree
                if isinstance(item, RepoFile)
            }

    def commit(self, dataset: str, files: Mapping[str, Path], message: str, after: str) -> str:
        operations = [CommitOperationAdd(name, str(path)) for name, path in files.items()]
        with _said(dataset):
            done = self.api.create_commit(
                dataset, operations, commit_message=message, repo_type=KIND, parent_commit=after
            )
        return str(done.oid)

    def fetch(self, dataset: str, name: str, state: str, folder: Path) -> Path:
        with _said(dataset):
            got = self.api.hf_hub_download(
                dataset, name, repo_type=KIND, revision=state, local_dir=folder
            )
        return Path(got)
