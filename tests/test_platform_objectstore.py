"""Tests for orbis.platform.objectstore -- write-once artifact storage."""
import hashlib
import uuid

import pytest
from platform_fixtures import store  # noqa: F401 -- fixture

from orbis.platform.objectstore import ObjectStoreError, object_store, run_key


def test_put_get_and_exists(store):  # noqa: F811
    stored = store.put("projects/p/stage_runs/r/trace.csv", b"t,tokens\n0,512\n")
    assert stored.size == 15 and stored.sha256 == hashlib.sha256(b"t,tokens\n0,512\n").hexdigest()
    assert store.get("projects/p/stage_runs/r/trace.csv") == b"t,tokens\n0,512\n"
    assert store.exists("projects/p/stage_runs/r/trace.csv") and not store.exists("projects/p/other.csv")
    with pytest.raises(FileNotFoundError):
        store.get("projects/p/missing.csv")
    assert not list(store.root.rglob(".tmp-*"))  # no temporary files left behind


def test_an_object_is_never_overwritten(store):  # noqa: F811
    store.put("a/b.json", b"first")
    with pytest.raises(FileExistsError):
        store.put("a/b.json", b"second")
    assert store.get("a/b.json") == b"first"


@pytest.mark.parametrize("key", ["", "/etc/passwd", "../outside", "a/../../outside", "a//b", "a/./b", "a\\b", "a/"])
def test_keys_cannot_escape_the_store(store, key):  # noqa: F811
    with pytest.raises(ObjectStoreError, match="invalid object key"):
        store.put(key, b"x")


def test_the_backend_comes_from_the_location(tmp_path):
    assert object_store(str(tmp_path)).root == tmp_path.resolve()
    with pytest.raises(ObjectStoreError, match="aren't available yet"):
        object_store("s3://orbis-artifacts/prod")


def test_run_keys():
    project, run = uuid.uuid4(), uuid.uuid4()
    assert run_key(project, run, "twin.json") == f"projects/{project}/stage_runs/{run}/twin.json"
