"""
Stage 1 of the repo-to-twin pipeline: file inventory + hashing.

Walks a repository, skips vendored/generated paths, hashes every file so
re-analysis only touches changed content (the Cursor Merkle-tree pattern),
and classifies files by language / kind so downstream stages know what to
parse with what.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", ".next", "target", "vendor", ".mypy_cache",
    ".pytest_cache", "coverage", ".terraform",
}

LANGUAGE_BY_EXT = {
    ".py": "python",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript",
    ".go": "go",
    ".java": "java",
}

IAC_FILES = {
    "Dockerfile": "dockerfile",
    "docker-compose.yml": "compose",
    "docker-compose.yaml": "compose",
}


@dataclass
class ScannedFile:
    path: Path
    rel_path: str
    kind: str  # 'code' | 'iac' | 'k8s' | 'terraform' | 'other'
    language: str | None
    sha256: str
    size_bytes: int


@dataclass
class RepoInventory:
    root: Path
    files: list[ScannedFile] = field(default_factory=list)

    def by_kind(self, kind: str) -> list[ScannedFile]:
        return [f for f in self.files if f.kind == kind]

    def by_language(self, language: str) -> list[ScannedFile]:
        return [f for f in self.files if f.language == language]


def _hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _classify(path: Path) -> tuple[str, str | None]:
    name = path.name
    suffix = path.suffix.lower()

    if name in IAC_FILES:
        return "iac", IAC_FILES[name]
    if name.startswith("Dockerfile"):
        return "iac", "dockerfile"
    if suffix in (".tf",):
        return "terraform", "hcl"
    if suffix in (".yml", ".yaml") and _looks_like_k8s(path):
        return "k8s", "yaml"
    if suffix in LANGUAGE_BY_EXT:
        return "code", LANGUAGE_BY_EXT[suffix]
    return "other", None


def _looks_like_k8s(path: Path) -> bool:
    """Cheap heuristic: does the YAML declare a K8s apiVersion/kind pair?
    Full parse happens in iac_parse.py; this just routes the file there.
    """
    try:
        head = path.read_text(errors="ignore")[:2000]
    except Exception:
        return False
    return "apiVersion:" in head and "kind:" in head


def scan_repo(root: str | Path) -> RepoInventory:
    root = Path(root).resolve()
    inv = RepoInventory(root=root)

    for p in root.rglob("*"):
        if not p.is_file():
            continue
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        kind, lang = _classify(p)
        if kind == "other":
            continue
        try:
            digest = _hash_file(p)
            size = p.stat().st_size
        except OSError:
            continue
        inv.files.append(
            ScannedFile(
                path=p,
                rel_path=str(p.relative_to(root)),
                kind=kind,
                language=lang,
                sha256=digest,
                size_bytes=size,
            )
        )
    return inv


if __name__ == "__main__":
    import sys
    inv = scan_repo(sys.argv[1] if len(sys.argv) > 1 else ".")
    print(f"Scanned {inv.root}")
    for kind in ("code", "iac", "k8s", "terraform"):
        files = inv.by_kind(kind)
        print(f"  {kind}: {len(files)} files")
        for f in files[:5]:
            print(f"    {f.rel_path}  [{f.language}]  {f.sha256[:10]}")
