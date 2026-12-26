"""Hugging Face datasets as a store for the lake (remote.py).

The key comes from HF_TOKEN or from `hf auth login`; none is ever read from a file of the project.
Needs the extra: `odcs-covenant[huggingface]`.
"""

import logging
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from covenant.lake.remote import RemoteError, Unsteady

try:
    import httpx2
    from huggingface_hub import CommitOperationAdd, HfApi
    from huggingface_hub.errors import LocalEntryNotFoundError, OfflineModeIsEnabled
    from huggingface_hub.hf_api import RepoFile
except ImportError as exc:
    raise RemoteError("install the extra first: odcs-covenant[huggingface]") from exc

KIND = "dataset"
# What the Hub answers when the same request may go through later, as health-data-registry's
# retries.py has it. 412: somebody committed since the push looked, so it looks again, and refuses
# then if what they sent was a build. A refused key is none of these.
AGAIN = frozenset({408, 412, 429, 500, 502, 503, 504})
DROPPED = (httpx2.TransportError, ConnectionError, TimeoutError)
# An address with what signs it: for as long as that holds, whoever reads it may use it.
SIGNED = re.compile(r"""(https?://[^\s?'"]+)\?[^\s'")]*""")


def _unsigned(text: str) -> str:
    return SIGNED.sub(r"\1", text)


class _Unsigned(logging.Filter):
    """The client logs each request that it tries again, with the whole address."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg, record.args = _unsigned(record.getMessage()), ()
        return True


logging.getLogger("huggingface_hub.utils._http").addFilter(_Unsigned())


def _beneath(exc: Exception) -> Exception:
    """What went wrong, out of the errors that the client puts around it: a download without an
    answer says only that the file is in no cache, and an upload which file it was."""
    cause = exc.__cause__
    wrapped = isinstance(exc, LocalEntryNotFoundError | RuntimeError)
    return cause if wrapped and isinstance(cause, httpx2.HTTPError | OSError) else exc


def _told(dataset: str, exc: Exception) -> RemoteError:
    """A refusal in one line: Hugging Face's own runs over several. An error in what was to be sent
    is told by its kind, as its words hold the header it is in, and with it the key."""
    if isinstance(exc, httpx2.LocalProtocolError):
        return RemoteError(
            f"Hugging Face, {dataset}: nothing could be sent ({type(exc).__name__}). Look for a "
            "stray space or line end in HF_TOKEN"
        )
    said = next(iter(str(exc).splitlines()), "") or type(exc).__name__
    status = getattr(getattr(exc, "response", None), "status_code", None)
    dropped = isinstance(exc, DROPPED) and not isinstance(exc, OfflineModeIsEnabled)
    kind = Unsteady if (dropped and status is None) or status in AGAIN else RemoteError
    return kind(f"Hugging Face, {dataset}: {_unsigned(said)}")


@contextmanager
def _said(dataset: str) -> Iterator[None]:
    # From None: the client's own error, printed below ours, would hold what was taken out.
    try:
        yield
    except (httpx2.HTTPError, OSError, RuntimeError) as exc:
        raise _told(dataset, _beneath(exc)) from None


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
