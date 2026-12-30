"""The mark on an error that covenant itself worded, where no value of a row may be told.

There dbt runs under covenant's hands (wordless.py), and what it leaves in its log and its record
is read afterwards by the gate. A text alone says nothing of who wrote it: a row may hold any words,
and code of the project may raise them. So the build makes a key, hands it to that one dbt and to
nobody else, and the gate takes for covenant's what was marked with it. Any other text is cut to the
kind of error.
"""

import hashlib
import hmac
import re
import secrets

_MARKED = re.compile(r"^\s*(\S.*) \[covenant ([0-9a-f]{32})\]\s*$", re.MULTILINE)


def new_key() -> str:
    return secrets.token_hex(32)


def _of(said: str, key: str) -> str:
    return hmac.new(key.encode(), said.encode(), hashlib.sha256).hexdigest()[:32]


def marked(said: str, key: str) -> str:
    """A message of one line with its mark. Without a key there is none."""
    return f"{said} [covenant {_of(said, key)}]" if key and "\n" not in said else said


def own(message: str, key: str) -> str | None:
    """What covenant said in a message of dbt's, if this key's mark stands on it."""
    for said, mark in _MARKED.findall(message) if key else ():
        if hmac.compare_digest(_of(said, key), mark):
            return str(said)
    return None
