"""The code version every stage run records: which Orbis build produced it."""
from __future__ import annotations

import functools
import os
import subprocess
from importlib import metadata
from pathlib import Path

_SOURCE = Path(__file__).resolve().parent


@functools.cache
def code_version() -> str:
    """ORBIS_CODE_VERSION if the deployment sets it, else "<package version>+g<commit>[.dirty]".

    `.dirty` means the checkout had uncommitted changes, so the commit alone doesn't reproduce the run.
    """
    if os.environ.get("ORBIS_CODE_VERSION"):
        return os.environ["ORBIS_CODE_VERSION"]
    try:
        version = metadata.version("orbis")
    except metadata.PackageNotFoundError:  # running from a checkout that isn't pip-installed
        version = "dev"
    sha, dirty = _git("rev-parse", "HEAD"), _git("status", "--porcelain", "--untracked-files=no")
    if not sha:
        return version
    return f"{version}+g{sha[:12]}{'.dirty' if dirty else ''}"


def _git(*args: str) -> str:
    try:
        out = subprocess.run(["git", "-C", str(_SOURCE), *args], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""
