"""
Object storage for artifacts: source snapshots, System Graphs, raw traces, profiling CSVs, sim outputs.

An object is written once under a key and never overwritten, so a stage run's
artifacts stay exactly what it produced. put() returns the object's size and
SHA-256. Keys are relative, "/"-separated paths: run_key() builds the one for
a stage run's artifact.

LocalObjectStore keeps objects under a directory, written atomically. S3 and
MinIO backends arrive later behind the same interface; object_store() picks
the backend from ORBIS_OBJECT_STORE.
"""
from __future__ import annotations

import hashlib
import os
import tempfile
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path


class ObjectStoreError(ValueError):
    pass


@dataclass(frozen=True)
class StoredObject:
    key: str
    size: int
    sha256: str


class ObjectStore(ABC):
    @abstractmethod
    def put(self, key: str, data: bytes) -> StoredObject:
        """Store `data` under `key`; a key that already exists is refused (FileExistsError)."""

    @abstractmethod
    def get(self, key: str) -> bytes:
        """The object's bytes; FileNotFoundError if there's none."""

    @abstractmethod
    def exists(self, key: str) -> bool: ...


class LocalObjectStore(ObjectStore):
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()

    def _path(self, key: str) -> Path:
        parts = key.split("/")
        if not key or "\\" in key or key.startswith("/") or any(p in ("", ".", "..") for p in parts):
            raise ObjectStoreError(f"invalid object key {key!r}")
        return self.root.joinpath(*parts)

    def put(self, key: str, data: bytes) -> StoredObject:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.link(tmp, path)  # atomic, and fails if the key exists
        finally:
            os.unlink(tmp)
        return StoredObject(key, len(data), hashlib.sha256(data).hexdigest())

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()


def object_store(location: str) -> ObjectStore:
    if location.startswith(("s3://", "minio://")):
        raise ObjectStoreError("S3/MinIO object stores aren't available yet; set ORBIS_OBJECT_STORE to a local directory")
    return LocalObjectStore(location)


def run_key(project_id: uuid.UUID, run_id: uuid.UUID, name: str) -> str:
    return f"projects/{project_id}/stage_runs/{run_id}/{name}"
