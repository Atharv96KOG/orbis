"""
The Orbis web app, one server and one page:

  /           the identity graph explorer, rendered from the orbis-connect output
              in ORBIS_GRAPH_DIR. Inference leads it: the model calls Discovery
              found are overlaid on the graph (orbis/platform/inference.py). Its
              Phases view (/#view=phases) is where the phases after discovery run.
  /api        the JSON API (every route needs a user, and sees only their org)
  /auth       sign-in (the stub), unless ORBIS_AUTH=local

orbis-serve (orbis/serve.py) runs discovery locally, then this app on
127.0.0.1:8008 with ORBIS_AUTH=local. Run on its own:

  alembic upgrade head
  uvicorn --factory orbis.platform.app:create_app

With ORBIS_WORKER=thread (the default) jobs run in a thread of this process;
with ORBIS_WORKER=off, run `python -m orbis.worker` beside it.

With ORBIS_AUTH=local there is no sign-in, so the app protects itself the way
a local tool must. It answers only to a loopback Host header, which defeats DNS
rebinding, and it refuses a write whose Origin is another site.
"""
# No `from __future__ import annotations` here: FastAPI resolves the dependency
# aliases defined inside create_app() (DB, CurrentUser) from live annotations.
import json
import logging
import os
import uuid
from collections.abc import Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import (
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
)
from pydantic import BaseModel, Field, SecretStr, field_validator
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from orbis.connect import explorer
from orbis.detect.model import Layer
from orbis.platform import (
    auth,
    canary,
    constraints,
    credentials,
    discovery,
    evidence,
    inference,
    monitoring,
    pricing,
    profiling,
    quality,
    registration,
    roi,
    runtime,
    shortlist,
    simulation,
    stages,
)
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

# The page's own policy is in its <meta>; frame-ancestors only works as a header.
PAGE_HEADERS = {"Content-Security-Policy": "frame-ancestors 'none'", "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "same-origin", "Cache-Control": "no-store"}
LOOPBACK = {"127.0.0.1", "localhost", "[::1]"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _hostname(host_header: str) -> str:
    """The host of a Host header: "127.0.0.1:8008" -> "127.0.0.1", "[::1]:8008" -> "[::1]"."""
    if host_header.startswith("["):
        return host_header.split("]", 1)[0] + "]"
    return host_header.rsplit(":", 1)[0]


def read_graph(graph_dir: str | None) -> tuple[dict, list, list] | None:
    """(summary, entities, relationships) from an orbis-connect output directory, if it holds a graph."""
    if not graph_dir:
        return None
    out = Path(graph_dir)
    try:
        return (json.loads((out / "reports" / "summary.json").read_text()),
                json.loads((out / "graph" / "entities.json").read_text()),
                json.loads((out / "graph" / "relationships.json").read_text()))
    except FileNotFoundError:
        return None


# The stages after the code scan, each a module with configure(settings) and register_routes(app, ...); importing
# one registers its stage's preparer, gate and executor.
PHASE_MODULES = (runtime, profiling, pricing, roi, shortlist, quality, registration, simulation, canary, monitoring)

EMPTY_GRAPH = {"generated_at": None, "status": None, "failed_connectors": [], "connectors": [], "entities": [],
               "relationships": [], "candidates": [], "unresolved": []}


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
    params: dict[str, Any] = Field(default_factory=dict)  # what a person chose: the candidate to lock, an override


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


def run_json(r: StageRun, job_id: uuid.UUID | None = None) -> dict[str, Any]:
    return {
        "id": str(r.id), "stage": r.stage.value, "status": r.status.value,
        "stale": r.stale_at is not None, "stale_reason": r.stale_reason, "job_id": str(job_id) if job_id else None,
        "inputs": {"commit_sha": r.commit_sha, "upstream_run_ids": r.upstream_run_ids,
                   "snapshot_ids": r.snapshot_ids, "params": r.params or {}, "code_version": r.code_version},
        "artifacts": r.artifacts, "headline": {k: v.to_dict() for k, v in r.headline.items()}, "error": r.error,
        "created_at": _iso(r.created_at), "started_at": _iso(r.started_at), "finished_at": _iso(r.finished_at),
    }


def stage_json(v: stages.StageView, session: Session | None = None) -> dict[str, Any]:
    job_id = (session.scalars(select(Job.id).where(Job.stage_run_id == v.latest_run.id)).first()
             if v.latest_run and session else None)
    return {"stage": v.stage.value, "label": v.label, "status": v.status, "can_start": v.can_start,
            "reason": v.reason, "available": v.stage in stages.EXECUTORS,  # False until its milestone lands
            "override": v.override,  # gated: the param that overrides the gate
            "current_run_id": str(v.current_run.id) if v.current_run else None,
            "latest_run": run_json(v.latest_run, job_id) if v.latest_run else None}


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
    for phase in PHASE_MODULES:
        phase.configure(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if not inspect(engine).has_table("project"):
            raise RuntimeError(f"the database at {engine.url!r} has no Orbis tables: run `alembic upgrade head` first")
        if settings.auth == "stub":
            log.warning("ORBIS_AUTH=stub: anyone who can reach this server can sign in")
        if settings.auth == "local":
            log.info("ORBIS_AUTH=local: no sign-in; answering 127.0.0.1 and localhost only")
        worker = start_thread_worker(sessions, store=store) if settings.worker == "thread" else None
        try:
            yield
        finally:
            if worker:
                worker.stop()
            engine.dispose()

    app = FastAPI(title="Orbis", lifespan=lifespan)
    app.state.settings, app.state.engine, app.state.sessions, app.state.store = settings, engine, sessions, store

    if settings.auth == "local":
        @app.middleware("http")
        async def local_only(request: Request, call_next):
            host = request.headers.get("host", "")
            if _hostname(host) not in LOOPBACK:
                return PlainTextResponse("Orbis's local server answers only on 127.0.0.1 and localhost", 403)
            origin = request.headers.get("origin")
            if request.method not in SAFE_METHODS and origin and origin not in (f"http://{host}", f"https://{host}"):
                return PlainTextResponse("Requests from another site can't change anything here", 403)
            return await call_next(request)

    def db() -> Iterator[Session]:
        with sessions() as session:
            yield session

    DB = Annotated[Session, Depends(db)]

    def current_user(request: Request, session: DB) -> User:
        if settings.auth == "local":
            user = auth.local_user(session)
            session.commit()
            return user
        user_id = auth.read_session(settings.session_secret, request.cookies.get(auth.COOKIE))
        user = session.get(User, user_id) if user_id else None
        if user is None:
            raise HTTPException(401, "Sign in first")
        return user

    CurrentUser = Annotated[User, Depends(current_user)]

    def page_project(session: Session, user: User) -> Project | None:
        """The project the page is about: the one this server is for (orbis-serve), else the user's newest."""
        query = select(Project).where(Project.org_id == user.org_id).order_by(Project.updated_at.desc())
        if settings.project:
            named = session.scalars(query.where(Project.name == settings.project)).first()
            if named:
                return named
        return session.scalars(query).first()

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
        return {"project": project_json(project), "rail": [stage_json(v, session) for v in stages.rail(session, project)]}

    @app.get("/api/projects/{project_id}/runs")
    def list_runs(project_id: uuid.UUID, user: CurrentUser, session: DB, stage: Stage | None = None):
        project = own_project(session, user, project_id)
        query = select(StageRun).where(StageRun.project_id == project.id)
        if stage:
            query = query.where(StageRun.stage == stage)
        runs = list(session.scalars(query.order_by(StageRun.created_at.desc())))
        jobs = dict(session.execute(select(Job.stage_run_id, Job.id).where(
            Job.stage_run_id.in_([r.id for r in runs]))).all())
        return {"runs": [run_json(r, jobs.get(r.id)) for r in runs]}

    @app.post("/api/projects/{project_id}/stages/{stage}/runs", status_code=202)
    def start_stage(project_id: uuid.UUID, stage: Stage, body: StageRunIn, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        try:
            run = stages.start_run(session, project, stage, commit_sha=body.commit_sha,
                                   snapshot_ids=body.snapshot_ids, params=body.params, created_by=user.id)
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
    for phase in (evidence, constraints, *PHASE_MODULES):
        phase.register_routes(app, DB=DB, CurrentUser=CurrentUser, own_project=own_project, store=store,
                              settings=settings)

    # --- the web shell ----------------------------------------------------------

    @app.get("/", include_in_schema=False)
    def page(request: Request, session: DB):
        try:
            user = current_user(request, session)
        except HTTPException:
            if settings.auth == "stub":
                return RedirectResponse(f"/auth/login/{next(iter(auth.PROVIDERS))}", status_code=303)
            return PlainTextResponse("Sign-in is turned off (ORBIS_AUTH=off)", 401)
        project = page_project(session, user)
        graph = read_graph(settings.graph_dir)
        payload = dict(EMPTY_GRAPH)
        if graph:
            summary, entities, relationships = graph
            payload = explorer.explorer_payload(summary, entities, relationships)
            if project:
                detections, seen_at = inference.call_sites(session, project)
                configured, _ = inference.call_sites(session, project, Layer.CONFIG)
                extra = inference.overlay(entities, relationships, detections, seen_at,
                                          runtime=runtime.runtime_document(session, store, project),
                                          configured=configured)
                payload["entities"] = [*entities, *extra["entities"]]
                payload["relationships"] = [*relationships, *extra["relationships"]]
                payload["inference"] = extra["inference"]
        payload["app"] = {"phases": True, "project": project_json(project) if project else None}
        if os.environ.get("ORBIS_GRAPH_VIEW") in ("inference", "infrastructure", "toggle"):
            # how the graph lays out infrastructure mapped from Terraform: the inference path first, the whole
            # infrastructure by module, or both with a switch. Unset: the graph as it has always been drawn
            payload["app"]["graph_view"] = os.environ["ORBIS_GRAPH_VIEW"]
            # Terraform roots whose own node the graph leaves out, e.g. terraform:nebula/gcp/integrations/gmail
            payload["app"]["graph_hide_roots"] = [r.strip() for r in os.environ.get("ORBIS_GRAPH_HIDE_ROOTS", "").split(",")
                                                  if r.strip()]
        return HTMLResponse(explorer.render_explorer(payload, served=True), headers=PAGE_HEADERS)

    @app.get("/phases", include_in_schema=False)
    @app.get("/phases/{project_id}", include_in_schema=False)
    def phases(project_id: str | None = None):  # the phases are a view of the one page now
        return RedirectResponse("/#view=phases", status_code=302)

    return app
