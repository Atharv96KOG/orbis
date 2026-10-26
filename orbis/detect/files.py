"""
The files of a checkout, read safely: vendored and generated directories
skipped, symlinks never followed, files over 1 MB left out, text decoded
leniently. Every layer reads through this, so they all see the same repo.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

SKIP_DIRS = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".next", "target", "vendor",
    ".mypy_cache", ".pytest_cache", "coverage", ".terraform", "site-packages", ".tox", ".nox", "env", ".gradle",
    ".idea", ".vscode", "bower_components", ".yarn", "third_party",
})
MAX_BYTES = 1_000_000


@dataclass
class RepoFiles:
    root: Path
    paths: list[str]  # relative, "/"-separated, sorted
    _text: dict[str, str] = field(default_factory=dict, repr=False)

    def text(self, rel: str) -> str:
        if rel not in self._text:
            self._text[rel] = (self.root / rel).read_bytes().decode("utf-8", errors="replace")
        return self._text[rel]

    def named(self, *names: str) -> list[str]:
        return [p for p in self.paths if p.rsplit("/", 1)[-1] in names]

    def suffixed(self, *suffixes: str) -> list[str]:
        return [p for p in self.paths if p.endswith(suffixes)]


def list_files(root: Path) -> RepoFiles:
    root = Path(root).resolve()
    paths = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not os.path.islink(os.path.join(dirpath, d)))
        for name in filenames:
            full = os.path.join(dirpath, name)
            if os.path.islink(full) or not os.path.isfile(full) or os.path.getsize(full) > MAX_BYTES:
                continue
            paths.append(Path(full).relative_to(root).as_posix())
    return RepoFiles(root, sorted(paths))


def line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1
