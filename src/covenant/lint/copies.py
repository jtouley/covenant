"""Copy-paste, found by jscpd with the repository's .jscpd.json.

A clone that .jscpd-baseline.json does not list fails, and so does one it lists that is gone: the
baseline only shrinks, and a fixed copy cannot come back unnoticed.

jscpd is an npm package. It is installed with `npm ci` from the lock file beside this module, which
pins every package by sha512, into the user's cache; no install script runs. It needs Node.
"""

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

from covenant.lint.base import json_object, note_accepted

LOCKED = Path(__file__).parent / "jscpd"
CONFIG = ".jscpd.json"
BASELINE = ".jscpd-baseline.json"


def _installed() -> Path:
    """The pinned jscpd, installed once per lock file."""
    digest = hashlib.sha256((LOCKED / "package-lock.json").read_bytes()).hexdigest()[:16]
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "covenant"
    home = cache / f"jscpd-{digest}"
    program = home / "node_modules" / ".bin" / "jscpd"
    if program.exists():
        return program
    npm = shutil.which("npm")
    if npm is None:
        raise ValueError("the copy-paste check needs Node 18 or later, and there is no npm here")
    cache.mkdir(parents=True, exist_ok=True)
    fresh = Path(tempfile.mkdtemp(prefix="jscpd-", dir=cache))
    for name in ("package.json", "package-lock.json"):
        shutil.copy(LOCKED / name, fresh)
    env = {**os.environ, "npm_config_ignore_scripts": "true"}
    command = [npm, "ci", "--no-audit", "--no-fund", "--loglevel=error"]
    done = subprocess.run(command, cwd=fresh, env=env, capture_output=True, text=True, check=False)
    if done.returncode:
        shutil.rmtree(fresh)
        raise ValueError(f"npm ci for jscpd failed: {done.stdout}{done.stderr}")
    try:
        fresh.rename(home)
    except OSError:  # another run got there first
        shutil.rmtree(fresh)
    return program


def _jscpd(root: Path, baseline: Path, *more: str) -> subprocess.CompletedProcess[str]:
    command = [str(_installed()), "--config", CONFIG, "--baseline", str(baseline), *more]
    return subprocess.run(command, cwd=root, capture_output=True, text=True, check=False)


def _fingerprints(text: str) -> Counter[str]:
    found = json_object(text, BASELINE).get("fingerprints", {})
    return Counter({str(k): int(v) for k, v in dict(found).items()})


def fingerprints(path: Path) -> Counter[str]:
    return _fingerprints(path.read_text(encoding="utf-8"))


def _fixed(root: Path) -> list[str]:
    """Clones the baseline lists that the tree no longer has."""
    known = root / BASELINE
    with tempfile.TemporaryDirectory() as folder:
        fresh = Path(folder) / "baseline.json"
        shutil.copy(known, fresh)
        done = _jscpd(root, fresh, "--update-baseline", "--silent")
        if done.returncode:
            raise ValueError(f"jscpd failed: {done.stdout}{done.stderr}")
        return sorted(fingerprints(known) - fingerprints(fresh))


def _new(root: Path) -> str:
    """What jscpd says of the clones the baseline does not list; empty when there are none."""
    done = _jscpd(root, root / BASELINE, "--fail-on-new-clones", "--new-only")
    return done.stdout + done.stderr if done.returncode else ""


def _check_config(root: Path) -> None:
    if not (root / CONFIG).is_file():
        raise ValueError(
            f"no {CONFIG}, which says where copies are looked for. Write one, such as "
            '{"path": ["src", "tests"], "format": ["python"], "minTokens": 40, "minLines": 5}'
        )


def run(root: Path) -> int:
    _check_config(root)
    if not (root / BASELINE).is_file():
        print(f"no {BASELINE}: `covenant lint --accept-new copies` writes it")
        return 1
    if new := _new(root):
        print(new)
        return 1
    if fixed := _fixed(root):
        print(f"{len(fixed)} fixed clone(s) still in {BASELINE}; run covenant lint --fix")
        print("\n".join(f"  - {name}" for name in fixed))
        return 1
    print(f"{len(fingerprints(root / BASELINE))} clones baselined, none new and none fixed")
    note_accepted(root, root / BASELINE, _fingerprints)
    return 0


def update(root: Path, accept_new: bool) -> None:
    if accept_new:
        _check_config(root)
    baseline = root / BASELINE
    if not accept_new and (not baseline.is_file() or _new(root)):
        return  # jscpd would add the new clones too; the gate reports them
    if not baseline.is_file():
        baseline.write_text('{"version": 2, "fingerprints": {}}\n', encoding="utf-8")
    done = _jscpd(root, baseline, "--update-baseline")
    if done.returncode:
        raise ValueError(f"jscpd failed: {done.stdout}{done.stderr}")
    if accept_new:
        print(done.stdout, file=sys.stderr)
