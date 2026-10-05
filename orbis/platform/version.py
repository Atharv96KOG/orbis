"""The code version every stage run records: which Orbis build produced it."""
from __future__ import annotations

import functools
import hashlib
import os
import subprocess
from importlib import metadata
from pathlib import Path

_SOURCE = Path(__file__).resolve().parent


@functools.cache
def code_version() -> str:
    """ORBIS_CODE_VERSION if the deployment sets it, else "<package version>+g<commit>[.dirty]".

    `.dirty.<hash>` means the checkout had uncommitted or untracked changes, so the commit alone doesn't reproduce
    the run: the hash of the package source does.
    """
    if os.environ.get("ORBIS_CODE_VERSION"):
        return os.environ["ORBIS_CODE_VERSION"]
    try:
        version = metadata.version("orbis")
    except metadata.PackageNotFoundError:  # running from a checkout that isn't pip-installed
        version = "dev"
    package = _SOURCE.parent
    sha, dirty = _git("rev-parse", "HEAD"), _git("status", "--porcelain", "--", str(package))
    if not sha:
        return version
    # Uncommitted or untracked changes: the source's own hash, so a run names the exact code that produced it and a
    # change to that code is a new version (local discovery re-runs instead of keeping a run from older code).
    return f"{version}+g{sha[:12]}" + (f".dirty.{_source_hash(package)}" if dirty else "")


def _source_hash(package: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(package.rglob("*")):
        if path.is_file() and path.suffix in {".py", ".json", ".yaml", ".js", ".css", ".html"} \
                and "__pycache__" not in path.parts:
            digest.update(str(path.relative_to(package)).encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


def _git(*args: str) -> str:
    try:
        out = subprocess.run(["git", "-C", str(_SOURCE), *args], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""
