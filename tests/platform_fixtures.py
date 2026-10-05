"""Shared fixtures for the orbis.platform tests: a fresh SQLite database per test, an object store, a project."""
import base64
import uuid

import pytest

from orbis.platform import jobs, stages
from orbis.platform.db import Base, make_engine, session_factory
from orbis.platform.models import Org, Project, Stage
from orbis.platform.objectstore import LocalObjectStore

KEY = base64.urlsafe_b64encode(bytes(range(32))).decode()
OTHER_KEY = base64.urlsafe_b64encode(bytes(range(32, 64))).decode()
SHA = "0f2b2c0" + "a" * 33
OTHER_SHA = "1" * 40


@pytest.fixture
def sessions(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'orbis.db'}")
    Base.metadata.create_all(engine)
    yield session_factory(engine)
    engine.dispose()


@pytest.fixture
def store(tmp_path):
    return LocalObjectStore(tmp_path / "objects")


@pytest.fixture
def register(monkeypatch):
    """jobs.handler, undone after the test."""
    def _register(kind, fn, **hooks):
        monkeypatch.setitem(jobs.HANDLERS, kind, jobs._Registration(fn, hooks.get("on_start"), hooks.get("on_failure")))
        return fn
    return _register


@pytest.fixture
def generic_stages(monkeypatch):
    """The stage machine as M0 defines it: no stage-specific preparer, executor or gate (the milestones add theirs)."""
    for registry in (stages.PREPARERS, stages.EXECUTORS, stages.GATES):
        for stage in Stage:
            monkeypatch.delitem(registry, stage, raising=False)


def new_project(session, name="checkout-service", org_name="Acme") -> Project:
    org = Org(id=uuid.uuid4(), name=org_name)
    project = Project(id=uuid.uuid4(), org_id=org.id, name=name)
    session.add_all([org, project])
    session.flush()
    return project
