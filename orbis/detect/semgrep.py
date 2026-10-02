"""
Runs the versioned Orbis ruleset (rules/) with the Semgrep CLI and returns
its matches.

Semgrep is an external tool (`brew install semgrep` or `pipx install semgrep`),
not a Python dependency: its pinned packages conflict with the platform's. It
runs with metrics and version checks off, on the local ruleset only, with a
minimal environment, so no Orbis or cloud credentials reach it, and with a
throwaway HOME.

Semgrep scans a throwaway copy of exactly the source files the other layers
read (vendored directories, symlinks and large files already left out), with
an empty .semgrepignore. Its default ignores (tests/, for one) don't apply,
and a repository's own ignore files can't hide code from it.

The ruleset's version is rules/VERSION plus a fingerprint of the rule files,
so a rule edited without a version bump still reads as a different ruleset.
Semgrep's JSON doesn't include metavariable bindings without a login, so
rules write the receiver ($C) into their message between markers.
"""
from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from orbis.detect.args import LANGUAGES
from orbis.detect.files import MAX_BYTES, RepoFiles
from orbis.detect.model import Provider

RULES = Path(__file__).resolve().parent / "rules"
_RECEIVER = re.compile(r"⟦C⟧(.*?)⟦/C⟧", re.DOTALL)


class SemgrepError(RuntimeError):
    pass


@dataclass(frozen=True)
class Match:
    rule: str
    kind: str  # client | call | http
    provider: Provider
    imports: tuple[str, ...]
    file: str
    line: int
    start: int  # byte offsets of the matched code
    end: int
    receiver: str | None


@functools.cache
def ruleset_version() -> str:
    digest = hashlib.sha256()
    for path in sorted(RULES.glob("*.yaml")):
        digest.update(path.name.encode() + b"\0" + path.read_bytes())
    return f"orbis-rules@{(RULES / 'VERSION').read_text().strip()}+{digest.hexdigest()[:12]}"


def child_env(home: str) -> dict[str, str]:
    """The only environment a scanning subprocess gets: no credentials, no user config."""
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": home, "TMPDIR": home,
            "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "SEMGREP_SEND_METRICS": "off", "SEMGREP_ENABLE_VERSION_CHECK": "0"}


def semgrep_version(binary: str = "semgrep") -> str:
    with tempfile.TemporaryDirectory(prefix="orbis-semgrep-") as home:
        try:
            out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=60,
                                 env=child_env(home), check=False)
        except FileNotFoundError:
            raise SemgrepError(f"Semgrep isn't installed ({binary!r} not found): brew install semgrep, "
                               "or pipx install semgrep, or set ORBIS_SEMGREP") from None
    return out.stdout.strip().splitlines()[-1] if out.stdout.strip() else "unknown"


def run(files: RepoFiles, binary: str = "semgrep", timeout: float = 900) -> tuple[list[Match], list[str]]:
    """The ruleset's matches in `files`, and Semgrep's warnings (files it couldn't parse, say)."""
    sources = [p for p in files.paths if p.endswith(tuple(LANGUAGES))]
    if not sources:
        return [], []
    with tempfile.TemporaryDirectory(prefix="orbis-semgrep-") as scratch:
        home, target = Path(scratch) / "home", Path(scratch) / "target"
        home.mkdir()
        for rel in sources:
            (target / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(files.root / rel, target / rel, follow_symlinks=False)
        (target / ".semgrepignore").write_text("# Orbis chose these files already\n")
        cmd = [binary, "scan", "--config", str(RULES), "--json", "--metrics=off", "--disable-version-check",
               "--quiet", "--no-git-ignore", "--project-root", str(target), "--timeout", "30",
               "--max-target-bytes", str(MAX_BYTES), str(target)]
        try:
            done = subprocess.run(cmd, cwd=target, env=child_env(str(home)), capture_output=True, text=True,
                                  timeout=timeout, check=False)
        except FileNotFoundError:
            raise SemgrepError(f"Semgrep isn't installed ({binary!r} not found): brew install semgrep, "
                               "or pipx install semgrep, or set ORBIS_SEMGREP") from None
        except subprocess.TimeoutExpired:
            raise SemgrepError(f"Semgrep took longer than {timeout:.0f}s") from None
    if done.returncode not in (0, 1) or not done.stdout.strip():
        raise SemgrepError(f"Semgrep failed (exit {done.returncode}): {done.stderr.strip()[-500:]}")
    data = json.loads(done.stdout)
    warnings = [f"semgrep: {e.get('path', '')}: {e.get('message', e.get('type', 'error'))}".strip()
                for e in data.get("errors", [])]
    matches = []
    for r in data.get("results", []):
        meta = r["extra"].get("metadata", {})
        receiver = _RECEIVER.search(r["extra"].get("message", ""))
        matches.append(Match(
            rule=r["check_id"].rsplit(".", 1)[-1], kind=meta.get("kind", "call"),
            provider=Provider(meta.get("provider", "unknown")), imports=tuple(meta.get("imports", ())),
            file=_relative(r["path"]), line=r["start"]["line"],
            start=r["start"]["offset"], end=r["end"]["offset"],
            receiver=(receiver.group(1).strip() or None) if receiver else None,
        ))
    return sorted(matches, key=lambda m: (m.file, m.start, m.rule)), warnings


def _relative(path: str) -> str:
    """Semgrep reports paths under the throwaway target; Orbis wants them relative to the repository."""
    marker = "/target/"
    return path.split(marker, 1)[1] if marker in path else path.removeprefix("./")
