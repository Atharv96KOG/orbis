"""
Evidence: the files a customer hands Orbis, read by the stages after
Discovered's code scan.

  Scan (Discovered)    OTel traces, service-graph metrics, DNS and egress logs,
                       Terraform plan/state JSON, service aliases, cost allocation
  Profiled             gateway logs, provider usage/cost exports, OTel traces
  ROI-assessed and     the TCO assumptions, contracted rates
  Shortlisted

An upload is stored as-is under a content-addressed key and recorded as an
Evidence row; nothing is parsed at upload time beyond a size check. The stage
that reads a kind parses it, and reports what it couldn't read.

A run pins its evidence when it's created: every live (not removed) file of
the kinds its stage reads becomes an `evidence:<id>` snapshot ID. The executor
reads exactly those, checking each file's SHA-256, so a run can be
regenerated even after a file is removed (removal only hides it from new runs).
"""
# No `from __future__ import annotations` here: FastAPI resolves the app's dependency aliases (DB, CurrentUser) in
# register_routes from live annotations.
import hashlib
import re
import uuid
from collections.abc import Iterable
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from orbis.platform import audit
from orbis.platform.db import utcnow
from orbis.platform.models import Evidence, EvidenceKind, Project, StageRun
from orbis.platform.objectstore import ObjectStore

MAX_EVIDENCE_BYTES = 500 * 1024 * 1024
PREFIX = "evidence:"
NAME = re.compile(r"^[^/\\\x00-\x1f]{1,300}$")


class EvidenceError(ValueError):
    pass


def store_evidence(session: Session, store: ObjectStore, project: Project, kind: EvidenceKind | str, name: str,
                   data: bytes, *, actor: str, created_by: uuid.UUID | None = None) -> Evidence:
    """Record an uploaded file. The same bytes uploaded again under the same kind return the live row."""
    kind = EvidenceKind(kind)
    name = name.strip()
    if not NAME.fullmatch(name):
        raise EvidenceError("give the file a name (no slashes or control characters, at most 300 characters)")
    if not data:
        raise EvidenceError("the file is empty")
    if len(data) > MAX_EVIDENCE_BYTES:
        raise EvidenceError(f"evidence files are limited to {MAX_EVIDENCE_BYTES // (1024 * 1024)} MB")
    digest = hashlib.sha256(data).hexdigest()
    existing = session.scalars(select(Evidence).where(
        Evidence.project_id == project.id, Evidence.kind == kind, Evidence.sha256 == digest,
        Evidence.removed_at.is_(None))).first()
    if existing:
        return existing
    key = f"projects/{project.id}/evidence/{digest}"
    if not store.exists(key):
        store.put(key, data)
    row = Evidence(id=uuid.uuid4(), project_id=project.id, kind=kind, name=name, key=key, sha256=digest,
                   size=len(data), created_by=created_by)
    session.add(row)
    audit.record(session, actor=actor, action="evidence.upload", org_id=project.org_id, target_type="project",
                 target_id=project.id, detail={"kind": kind.value, "name": name, "sha256": digest, "size": len(data)})
    return row


def remove_evidence(session: Session, project: Project, evidence_id: uuid.UUID, *, actor: str) -> Evidence:
    row = session.get(Evidence, evidence_id)
    if row is None or row.project_id != project.id:
        raise EvidenceError("no such evidence file")
    if row.removed_at is None:
        row.removed_at = utcnow()
        audit.record(session, actor=actor, action="evidence.remove", org_id=project.org_id, target_type="project",
                     target_id=project.id, detail={"kind": row.kind.value, "name": row.name, "sha256": row.sha256})
    return row


def live(session: Session, project_id: uuid.UUID, kinds: Iterable[EvidenceKind] | None = None) -> list[Evidence]:
    query = select(Evidence).where(Evidence.project_id == project_id, Evidence.removed_at.is_(None))
    if kinds is not None:
        query = query.where(Evidence.kind.in_(list(kinds)))
    return list(session.scalars(query.order_by(Evidence.created_at, Evidence.id)))


def pin(session: Session, project_id: uuid.UUID, kinds: Iterable[EvidenceKind]) -> list[str]:
    """The snapshot IDs that pin every live file of `kinds` to a new run."""
    return [f"{PREFIX}{row.id}" for row in live(session, project_id, kinds)]


def pinned(session: Session, store: ObjectStore, run: StageRun,
           kinds: Iterable[EvidenceKind] | None = None) -> list[tuple[Evidence, bytes]]:
    """The evidence files `run` pinned (of `kinds`, if given), with their bytes, each checked against its SHA-256."""
    wanted = set(kinds) if kinds is not None else None
    out = []
    for snapshot_id in run.snapshot_ids:
        if not snapshot_id.startswith(PREFIX):
            continue
        row = session.get(Evidence, uuid.UUID(snapshot_id[len(PREFIX):]))
        if row is None or row.project_id != run.project_id:
            raise EvidenceError(f"{snapshot_id} isn't this project's evidence")
        if wanted is not None and row.kind not in wanted:
            continue
        data = store.get(row.key)
        if hashlib.sha256(data).hexdigest() != row.sha256:
            raise EvidenceError(f"evidence {row.name} ({row.id}) changed in the object store")
        out.append((row, data))
    return out


def evidence_json(row: Evidence) -> dict[str, Any]:
    return {"id": str(row.id), "kind": row.kind.value, "name": row.name, "sha256": row.sha256, "size": row.size,
            "created_at": row.created_at.isoformat(), "removed": row.removed_at is not None}


def register_routes(app: FastAPI, *, DB, CurrentUser, own_project, store: ObjectStore, **_: Any) -> None:
    from orbis.platform.audit import user_actor

    @app.put("/api/projects/{project_id}/evidence/{kind}", status_code=201)
    async def put_evidence(project_id: uuid.UUID, kind: EvidenceKind, request: Request, user: CurrentUser,
                           session: DB, name: str):
        declared = request.headers.get("content-length")
        too_big = f"Evidence files are limited to {MAX_EVIDENCE_BYTES // (1024 * 1024)} MB"
        if declared and declared.isdigit() and int(declared) > MAX_EVIDENCE_BYTES:
            raise HTTPException(413, too_big)
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_EVIDENCE_BYTES:
                raise HTTPException(413, too_big)
            chunks.append(chunk)

        def save():
            project = own_project(session, user, project_id)
            try:
                row = store_evidence(session, store, project, kind, name, b"".join(chunks),
                                     actor=user_actor(user.id), created_by=user.id)
            except EvidenceError as e:
                raise HTTPException(422, str(e)) from None
            session.commit()
            return evidence_json(row)

        return await run_in_threadpool(save)

    @app.get("/api/projects/{project_id}/evidence")
    def list_evidence(project_id: uuid.UUID, user: CurrentUser, session: DB, include_removed: bool = False):
        project = own_project(session, user, project_id)
        query = select(Evidence).where(Evidence.project_id == project.id)
        if not include_removed:
            query = query.where(Evidence.removed_at.is_(None))
        return {"evidence": [evidence_json(r) for r in session.scalars(query.order_by(Evidence.created_at))],
                "kinds": [k.value for k in EvidenceKind]}

    @app.delete("/api/projects/{project_id}/evidence/{evidence_id}", status_code=204)
    def delete_evidence(project_id: uuid.UUID, evidence_id: uuid.UUID, user: CurrentUser, session: DB):
        from fastapi import Response
        project = own_project(session, user, project_id)
        try:
            remove_evidence(session, project, evidence_id, actor=user_actor(user.id))
        except EvidenceError:
            raise HTTPException(404, "No such evidence file") from None
        session.commit()
        return Response(status_code=204)
