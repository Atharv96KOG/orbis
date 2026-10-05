"""
Stage 1 (Scan), the runtime layer: OTel service graphs, DNS and egress logs,
reconciled with the code scan.

The Discovered stage does the work (orbis.platform.discovery reads the pinned
runtime evidence and runs orbis.runtime.analyze); this module serves it:

  GET /api/projects/{id}/runtime   the current Discovered run's runtime.json, with the run it
                                   belongs to; an empty document (no evidence, no edges) before any

and hands the explorer the runtime-observed edges (runtime_document), which
orbis.platform.inference draws as "observed" CALLS edges.
"""
# No `from __future__ import annotations`: FastAPI resolves the route's dependency aliases (DB, CurrentUser) from
# live annotations.
import json
import uuid
from typing import Any

from fastapi import FastAPI
from sqlalchemy.orm import Session

from orbis import runtime
from orbis.platform import stages
from orbis.platform.models import Project, Stage
from orbis.platform.objectstore import ObjectStore
from orbis.platform.settings import Settings

RUNTIME = "runtime.json"


def configure(settings: Settings) -> None:
    """Nothing to configure: the runtime layer reads only what the run pinned."""


def runtime_document(session: Session, store: ObjectStore | None, project: Project) -> dict[str, Any] | None:
    """The current Discovered run's runtime.json, or None (no run, or a run from before the runtime layer)."""
    run = stages.current_run(session, project.id, Stage.DISCOVERED)
    key = next((k for k in (run.artifacts if run else []) if k.endswith("/" + RUNTIME)), None)
    if store is None or key is None or not store.exists(key):
        return None
    return json.loads(store.get(key))


def runtime_view(session: Session, store: ObjectStore, project: Project) -> dict[str, Any]:
    run = stages.current_run(session, project.id, Stage.DISCOVERED)
    found = runtime_document(session, store, project) or runtime.empty()
    return {"run": {"id": str(run.id), "commit_sha": run.commit_sha, "stale": run.stale_at is not None,
                    "finished_at": run.finished_at.isoformat() if run.finished_at else None} if run else None,
            **found}


def register_routes(app: FastAPI, *, DB, CurrentUser, own_project, store: ObjectStore, **_: Any) -> None:
    @app.get("/api/projects/{project_id}/runtime")
    def get_runtime(project_id: uuid.UUID, user: CurrentUser, session: DB):
        return runtime_view(session, store, own_project(session, user, project_id))
