"""
The Orbis web app: the JSON API under /api, sign-in under /auth, and the web
shell (project list, project page with the stage rail) at /.

  alembic upgrade head
  uvicorn --factory orbis.platform.app:create_app

With ORBIS_WORKER=thread (the default) jobs run in a thread of this process;
with ORBIS_WORKER=off, run `python -m orbis.worker` beside it. Every /api route
needs a signed-in user and only sees that user's org.
"""
# No `from __future__ import annotations` here: FastAPI resolves the dependency
# aliases defined inside create_app() (DB, CurrentUser) from live annotations.
import logging
import re
import uuid
from collections.abc import Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field, SecretStr, field_validator
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import orbis.connect
from orbis.platform import auth, credentials, discovery, stages
from orbis.platform.audit import user_actor
from orbis.platform.db import make_engine, session_factory
from orbis.platform.jobs import start_thread_worker
from orbis.platform.models import (
    Credential,
    Job,
    JobEvent,
    Org,
    Project,
    Stage,
    StageRun,
    User,
)
from orbis.platform.objectstore import object_store
from orbis.platform.settings import Settings

log = logging.getLogger("orbis.app")

WEB = Path(__file__).resolve().parent / "web"
CONNECT_UI = Path(orbis.connect.__file__).resolve().parent / "ui"
SHELL_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self' data:; "
             "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
SHELL_HEADERS = {"Content-Security-Policy": SHELL_CSP, "X-Content-Type-Options": "nosniff",
                 "Referrer-Policy": "same-origin", "Cache-Control": "no-store"}


def _shell_html() -> str:
    """index.html with the Orbis logo symbols the graph explorer already carries."""
    explorer = (CONNECT_UI / "explorer.html").read_text()
    match = re.search(r'<svg class="sprite"[^>]*>\s*<defs>(.*?)</defs>', explorer, re.DOTALL)
    return (WEB / "index.html").read_text().replace("<!--__LOGO__-->", match.group(1) if match else "", 1)


# --- request and response shapes ----------------------------------------------------

class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    repo_url: str | None = Field(default=None, max_length=500)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("a project needs a name")
        return v.strip()

    @field_validator("repo_url")
    @classmethod
    def _repo_url(cls, v: str | None) -> str | None:
        v = (v or "").strip() or None
        if v and not v.startswith("https://"):
            raise ValueError("the repository URL must start with https://")
        return v


class StageRunIn(BaseModel):
    commit_sha: str | None = None
    snapshot_ids: list[str] = Field(default_factory=list)


class CredentialIn(BaseModel):
    kind: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    secret: SecretStr
    scopes: list[str] = Field(default_factory=list)
    project_id: uuid.UUID | None = None


def _iso(dt) -> str | None:
    return dt.isoformat() if dt else None


def project_json(p: Project) -> dict[str, Any]:
    return {"id": str(p.id), "name": p.name, "repo_url": p.repo_url,
            "stage": p.stage.value if p.stage else None, "stage_label": stages.LABELS.get(p.stage),
            "created_at": _iso(p.created_at), "updated_at": _iso(p.updated_at)}


def run_json(r: StageRun) -> dict[str, Any]:
    return {
        "id": str(r.id), "stage": r.stage.value, "status": r.status.value,
        "stale": r.stale_at is not None, "stale_reason": r.stale_reason,
        "inputs": {"commit_sha": r.commit_sha, "upstream_run_ids": r.upstream_run_ids,
                   "snapshot_ids": r.snapshot_ids, "code_version": r.code_version},
        "artifacts": r.artifacts, "headline": {k: v.to_dict() for k, v in r.headline.items()}, "error": r.error,
        "created_at": _iso(r.created_at), "started_at": _iso(r.started_at), "finished_at": _iso(r.finished_at),
    }


def stage_json(v: stages.StageView) -> dict[str, Any]:
    return {"stage": v.stage.value, "label": v.label, "status": v.status, "can_start": v.can_start,
            "reason": v.reason, "current_run_id": str(v.current_run.id) if v.current_run else None,
            "latest_run": run_json(v.latest_run) if v.latest_run else None}


def credential_json(c: Credential) -> dict[str, Any]:
    return {"id": str(c.id), "kind": c.kind, "name": c.name, "scopes": c.scopes,
            "project_id": str(c.project_id) if c.project_id else None, "created_at": _iso(c.created_at),
            "last_used_at": _iso(c.last_used_at), "revoked": c.revoked_at is not None}


# --- the app ------------------------------------------------------------------------

def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    engine = make_engine(settings.database_url)
    sessions = session_factory(engine)
    store = object_store(settings.object_store)
    keys = credentials.KeyRing(settings.credential_keys)
    discovery.configure(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if not inspect(engine).has_table("project"):
            raise RuntimeError(f"the database at {engine.url!r} has no Orbis tables: run `alembic upgrade head` first")
        if settings.auth == "stub":
            log.warning("ORBIS_AUTH=stub: anyone who can reach this server can sign in")
        worker = start_thread_worker(sessions, store=store) if settings.worker == "thread" else None
        try:
            yield
        finally:
            if worker:
                worker.stop()
            engine.dispose()

    app = FastAPI(title="Orbis", lifespan=lifespan)
    app.state.settings, app.state.engine, app.state.sessions, app.state.store = settings, engine, sessions, store
    shell = _shell_html()

    def db() -> Iterator[Session]:
        with sessions() as session:
            yield session

    DB = Annotated[Session, Depends(db)]

    def current_user(request: Request, session: DB) -> User:
        user_id = auth.read_session(settings.session_secret, request.cookies.get(auth.COOKIE))
        user = session.get(User, user_id) if user_id else None
        if user is None:
            raise HTTPException(401, "Sign in first")
        return user

    CurrentUser = Annotated[User, Depends(current_user)]

    def own_project(session: Session, user: User, project_id: uuid.UUID) -> Project:
        project = session.get(Project, project_id)
        if project is None or project.org_id != user.org_id:
            raise HTTPException(404, "No such project")
        return project

    # --- sign-in ----------------------------------------------------------------

    @app.get("/auth/login/{provider}")
    def login(provider: str, request: Request, session: DB):
        if provider not in auth.PROVIDERS:
            raise HTTPException(404, f"Unknown sign-in provider {provider!r}")
        if settings.auth != "stub":
            raise HTTPException(503, "Sign-in is turned off (ORBIS_AUTH=off), and real OAuth isn't available yet")
        user = auth.stub_login(session, provider)
        session.commit()
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(auth.COOKIE, auth.sign_session(settings.session_secret, user.id),
                            max_age=int(auth.SESSION_TTL.total_seconds()), httponly=True, samesite="lax",
                            secure=request.url.scheme == "https", path="/")
        return response

    @app.post("/auth/logout", status_code=204)
    def logout():
        response = Response(status_code=204)
        response.delete_cookie(auth.COOKIE, path="/")
        return response

    @app.get("/api/me")
    def me(user: CurrentUser, session: DB):
        org = session.get(Org, user.org_id)
        return {"user": {"id": str(user.id), "name": user.name, "email": user.email, "provider": user.auth_provider},
                "org": {"id": str(org.id), "name": org.name}, "auth": settings.auth}

    # --- projects and stages ----------------------------------------------------

    @app.get("/api/projects")
    def list_projects(user: CurrentUser, session: DB):
        projects = session.scalars(select(Project).where(Project.org_id == user.org_id)
                                   .order_by(Project.updated_at.desc())).all()
        return {"projects": [project_json(p) for p in projects]}

    @app.post("/api/projects", status_code=201)
    def create_project(body: ProjectIn, user: CurrentUser, session: DB):
        project = Project(id=uuid.uuid4(), org_id=user.org_id, name=body.name, repo_url=body.repo_url)
        session.add(project)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            raise HTTPException(409, f"A project named {body.name!r} already exists") from None
        return project_json(project)

    @app.get("/api/projects/{project_id}")
    def get_project(project_id: uuid.UUID, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        return {"project": project_json(project), "rail": [stage_json(v) for v in stages.rail(session, project)]}

    @app.get("/api/projects/{project_id}/runs")
    def list_runs(project_id: uuid.UUID, user: CurrentUser, session: DB, stage: Stage | None = None):
        project = own_project(session, user, project_id)
        query = select(StageRun).where(StageRun.project_id == project.id)
        if stage:
            query = query.where(StageRun.stage == stage)
        return {"runs": [run_json(r) for r in session.scalars(query.order_by(StageRun.created_at.desc()))]}

    @app.post("/api/projects/{project_id}/stages/{stage}/runs", status_code=202)
    def start_stage(project_id: uuid.UUID, stage: Stage, body: StageRunIn, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        try:
            run = stages.start_run(session, project, stage, commit_sha=body.commit_sha,
                                   snapshot_ids=body.snapshot_ids, created_by=user.id)
        except stages.StageNotReady as e:
            raise HTTPException(409, str(e)) from None
        session.commit()
        job_id = session.scalars(select(Job.id).where(Job.stage_run_id == run.id)).one()
        return {"run": run_json(run), "job_id": str(job_id)}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: uuid.UUID, user: CurrentUser, session: DB):
        job = session.get(Job, job_id)
        project = session.get(Project, job.project_id) if job and job.project_id else None
        if project is None or project.org_id != user.org_id:
            raise HTTPException(404, "No such job")
        events = session.scalars(select(JobEvent).where(JobEvent.job_id == job.id).order_by(JobEvent.id)).all()
        return {"id": str(job.id), "kind": job.kind, "status": job.status.value, "attempts": job.attempts,
                "max_attempts": job.max_attempts, "error": job.error, "result": job.result,
                "created_at": _iso(job.created_at), "finished_at": _iso(job.finished_at),
                "events": [{"at": _iso(e.at), "kind": e.kind, "message": e.message, "data": e.data} for e in events]}

    # --- credentials ------------------------------------------------------------

    @app.get("/api/credentials")
    def list_credentials(user: CurrentUser, session: DB):
        rows = session.scalars(select(Credential).where(Credential.org_id == user.org_id)
                               .order_by(Credential.created_at)).all()
        return {"credentials": [credential_json(c) for c in rows]}

    @app.post("/api/credentials", status_code=201)
    def create_credential(body: CredentialIn, user: CurrentUser, session: DB):
        if body.project_id:
            own_project(session, user, body.project_id)
        try:
            credential = credentials.store(
                session, keys, org_id=user.org_id, kind=body.kind, name=body.name,
                secret=body.secret.get_secret_value(), scopes=body.scopes, project_id=body.project_id,
                actor=user_actor(user.id), created_by=user.id)
            session.commit()
        except credentials.CredentialError as e:
            raise HTTPException(503, str(e)) from None
        except IntegrityError:
            session.rollback()
            raise HTTPException(409, f"A credential named {body.name!r} already exists") from None
        return credential_json(credential)

    @app.delete("/api/credentials/{credential_id}", status_code=204)
    def revoke_credential(credential_id: uuid.UUID, user: CurrentUser, session: DB):
        try:
            credentials.revoke(session, credential_id, org_id=user.org_id, actor=user_actor(user.id))
        except credentials.CredentialError:
            raise HTTPException(404, "No such credential") from None
        session.commit()
        return Response(status_code=204)

    discovery.register_routes(app, DB=DB, CurrentUser=CurrentUser, own_project=own_project, store=store)

    # --- the web shell ----------------------------------------------------------

    @app.get("/", include_in_schema=False)
    def index():
        return HTMLResponse(shell, headers=SHELL_HEADERS)

    @app.get("/app.css", include_in_schema=False)
    def app_css():
        return FileResponse(WEB / "app.css", media_type="text/css", headers=SHELL_HEADERS)

    @app.get("/app.js", include_in_schema=False)
    def app_js():
        return FileResponse(WEB / "app.js", media_type="text/javascript", headers=SHELL_HEADERS)

    @app.get("/fonts/instrument-sans.woff2", include_in_schema=False)
    def font():
        return FileResponse(CONNECT_UI / "fonts" / "InstrumentSans-latin.woff2", media_type="font/woff2",
                            headers={"Cache-Control": "max-age=86400"})

    return app
