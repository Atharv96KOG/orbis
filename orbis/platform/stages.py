"""
The project stage state machine.

  Discovered -> Profiled -> ROI-assessed -> Shortlisted -> Locked
             -> Registered -> Simulated -> Canaried -> Monitored

Each stage gates the next. A stage can start only when every stage before it
has a current run (its latest successful run that isn't stale) and it has no
run queued or running already; a unique index enforces the second rule in the
database too.

A run records its inputs when it's created: the customer commit SHA (given,
or inherited from its predecessor's run; a different one is refused), the
current run of every upstream stage, the snapshot IDs it reads, and the code
version. Together with the code they regenerate it.

Stale-marking. When a run succeeds, every succeeded run of a later stage
becomes stale (it was computed from what this run replaces) and the project
falls back to this stage. A run that finishes after an upstream stage re-ran
under it is stale as soon as it finishes. A failed run changes nothing
downstream.

project.stage is the furthest stage with a current run, every stage before it
current too; every transition keeps it up to date.

Starting a run enqueues a "stage_run" job, and the worker runs the stage's
registered executor. Executors arrive with their milestones (M1 brings
Discovered); until a stage has one, its job fails and says so.

A stage can also register a preparer, which runs as a run is created. It can
refuse (StageNotReady: no repository connected, say) or supply inputs, such as
the exact commit to scan or the evidence and price snapshots to read, so
they're fixed with the run. A run's params are what a person chose for it (the
shortlist candidate to lock, the reason for overriding a gate); the preparer
checks them.

A stage can also register a gate: a condition on an upstream stage's result,
beyond its merely being current. Shortlisted's is ROI-assessed's verdict, so
nobody sees hardware options until the traffic says hardware is worth
discussing. A gate names the param that overrides it (with a reason, which
the run records), or none.
"""
from __future__ import annotations

import re
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from orbis.platform import jobs
from orbis.platform.db import utcnow
from orbis.platform.models import Job, Project, RunStatus, Stage, StageRun
from orbis.platform.objectstore import ObjectStore
from orbis.platform.provenance import ProvenanceError, Value
from orbis.platform.version import code_version

LABELS = {
    Stage.DISCOVERED: "Discovered", Stage.PROFILED: "Profiled", Stage.ROI_ASSESSED: "ROI-assessed",
    Stage.SHORTLISTED: "Shortlisted", Stage.LOCKED: "Locked", Stage.REGISTERED: "Registered",
    Stage.SIMULATED: "Simulated", Stage.CANARIED: "Canaried", Stage.MONITORED: "Monitored",
}
ORDER: tuple[Stage, ...] = tuple(Stage)
ACTIVE = (RunStatus.QUEUED, RunStatus.RUNNING)
STAGE_JOB = "stage_run"
COMMIT_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")  # SHA-1 or SHA-256


class StageNotReady(Exception):
    """The stage can't start now; the message says why."""


# (session, project, commit_sha given or None, params) -> (commit_sha to record, extra snapshot ids)
Preparer = Callable[[Session, Project, "str | None", dict], "tuple[str | None, list[str]]"]
PREPARERS: dict[Stage, Preparer] = {}


@dataclass(frozen=True)
class Gate:
    check: Callable[[Session, uuid.UUID], str | None]  # why the stage can't start, or None
    override: str | None = None  # the param whose (non-empty) value overrides it, if it can be overridden


GATES: dict[Stage, Gate] = {}


def preparer(stage: Stage) -> Callable[[Preparer], Preparer]:
    """Register the function that checks and completes a new run's inputs for `stage`."""
    def register(fn: Preparer) -> Preparer:
        PREPARERS[stage] = fn
        return fn
    return register


def gate(stage: Stage, *, override: str | None = None) -> Callable[[Callable], Callable]:
    """Register a condition `stage` needs beyond its upstream stages being current."""
    def register(fn: Callable[[Session, uuid.UUID], str | None]) -> Callable:
        GATES[stage] = Gate(fn, override)
        return fn
    return register


def upstream(stage: Stage) -> tuple[Stage, ...]:
    return ORDER[:ORDER.index(stage)]


def downstream(stage: Stage) -> tuple[Stage, ...]:
    return ORDER[ORDER.index(stage) + 1:]


# --- queries ------------------------------------------------------------------------

def current_run(session: Session, project_id: uuid.UUID, stage: Stage) -> StageRun | None:
    """The stage's latest successful run that isn't stale."""
    return session.scalars(
        select(StageRun).where(StageRun.project_id == project_id, StageRun.stage == stage,
                               StageRun.status == RunStatus.SUCCEEDED, StageRun.stale_at.is_(None))
        .order_by(StageRun.finished_at.desc(), StageRun.created_at.desc()).limit(1)
    ).first()


def shown_run(session: Session, project_id: uuid.UUID, stage: Stage) -> StageRun | None:
    """The run whose results a stage's view shows: the current one, else the latest success even if it's stale
    (shown with a warning, rather than hiding the results until someone re-runs it)."""
    return current_run(session, project_id, stage) or session.scalars(
        select(StageRun).where(StageRun.project_id == project_id, StageRun.stage == stage,
                               StageRun.status == RunStatus.SUCCEEDED)
        .order_by(StageRun.finished_at.desc(), StageRun.created_at.desc()).limit(1)).first()


def stale_note(run: StageRun | None) -> dict | None:
    """{"stale": bool, "reason"} for a view built from `run`."""
    return None if run is None else {"stale": run.stale_at is not None, "reason": run.stale_reason}


def active_run(session: Session, project_id: uuid.UUID, stage: Stage) -> StageRun | None:
    return session.scalars(select(StageRun).where(
        StageRun.project_id == project_id, StageRun.stage == stage, StageRun.status.in_(ACTIVE))).first()


def blocker(session: Session, project_id: uuid.UUID, stage: Stage, params: dict | None = None) -> str | None:
    """Why `stage` can't start now, or None if it can."""
    if active_run(session, project_id, stage):
        return f"{LABELS[stage]} is already queued or running"
    for before in upstream(stage):
        if current_run(session, project_id, before) is None:
            return f"{LABELS[stage]} needs a current {LABELS[before]} run first"
    return gate_blocker(session, project_id, stage, params)


def gate_blocker(session: Session, project_id: uuid.UUID, stage: Stage, params: dict | None = None) -> str | None:
    """Why `stage`'s gate is closed, or None: it's open, or `params` override it."""
    g = GATES.get(stage)
    if g is None:
        return None
    reason = g.check(session, project_id)
    if reason is None:
        return None
    if g.override and str((params or {}).get(g.override) or "").strip():
        return None
    return reason + (f" (to go ahead anyway, start it with a {g.override})" if g.override else "")


# --- transitions --------------------------------------------------------------------

def start_run(session: Session, project: Project, stage: Stage | str, *, commit_sha: str | None = None,
              snapshot_ids: Iterable[str] = (), params: dict | None = None, created_by: uuid.UUID | None = None,
              inline: bool = False) -> StageRun:
    """Record a new run of `stage` with its inputs, and enqueue the job that runs it.

    inline=True: the caller runs it itself, right away (orbis-serve's local discovery). No job is queued and no
    preparer runs; the caller passes the inputs, then calls mark_running and complete_run or fail_run.

    Raises StageNotReady if the stage can't start. On losing a race to start the same stage, the session is
    rolled back.
    """
    stage = Stage(stage)
    params = dict(params or {})
    reason = blocker(session, project.id, stage, params)
    if reason:
        raise StageNotReady(reason)
    snapshot_ids = list(snapshot_ids)
    if stage in PREPARERS and not inline:
        commit_sha, extra = PREPARERS[stage](session, project, commit_sha, params)
        snapshot_ids += extra
    upstream_runs = {before: current_run(session, project.id, before) for before in upstream(stage)}
    predecessor = upstream_runs[upstream(stage)[-1]] if upstream(stage) else None

    if commit_sha is not None:
        commit_sha = commit_sha.strip().lower()
        if not COMMIT_SHA.fullmatch(commit_sha):
            raise StageNotReady(f"{commit_sha!r} isn't a commit SHA (40 or 64 hex characters)")
        if predecessor and predecessor.commit_sha and commit_sha != predecessor.commit_sha:
            raise StageNotReady(f"commit {commit_sha[:12]} isn't the {LABELS[predecessor.stage]} run's "
                                f"({predecessor.commit_sha[:12]}); re-run {LABELS[predecessor.stage]} on it first")
    elif predecessor:
        commit_sha = predecessor.commit_sha
    snapshots = sorted({s.strip() for s in snapshot_ids})
    if "" in snapshots:
        raise StageNotReady("a snapshot ID can't be empty")

    run = StageRun(
        id=uuid.uuid4(), project_id=project.id, stage=stage, status=RunStatus.QUEUED, commit_sha=commit_sha,
        upstream_run_ids={before.value: str(r.id) for before, r in upstream_runs.items()},
        snapshot_ids=snapshots, params=params, code_version=code_version(), created_by=created_by,
    )
    session.add(run)
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        raise StageNotReady(f"{LABELS[stage]} is already queued or running") from None
    if not inline:
        jobs.enqueue(session, STAGE_JOB, {"stage_run_id": str(run.id)}, project_id=project.id, stage_run_id=run.id,
                     max_attempts=1)  # a stage re-runs when someone asks, not on its own
    return run


def mark_running(run: StageRun) -> None:
    run.status = RunStatus.RUNNING
    run.started_at = utcnow()


def complete_run(session: Session, run: StageRun, *, artifacts: Iterable[str] = (),
                 headline: dict[str, Value] | None = None) -> None:
    """The run succeeded: record its outputs and mark what's now out of date stale."""
    if run.status not in ACTIVE:
        raise ValueError(f"run {run.id} is already {run.status}")
    headline = dict(headline or {})
    for name, value in headline.items():
        if not isinstance(value, Value):
            raise ProvenanceError(f"headline {name!r} is a bare {type(value).__name__}, not a Value with provenance")
    now = utcnow()
    run.status, run.finished_at = RunStatus.SUCCEEDED, now
    run.artifacts, run.headline = list(artifacts), headline

    changed = [Stage(s) for s, run_id in run.upstream_run_ids.items()
               if (current := current_run(session, run.project_id, Stage(s))) is None or str(current.id) != run_id]
    if changed:
        run.stale_at = now
        run.stale_reason = f"{LABELS[changed[0]]} re-ran while this run was in progress"
    elif downstream(run.stage):
        for later in session.scalars(select(StageRun).where(
                StageRun.project_id == run.project_id, StageRun.stage.in_(downstream(run.stage)),
                StageRun.status == RunStatus.SUCCEEDED, StageRun.stale_at.is_(None))):
            later.stale_at = now
            later.stale_reason = f"{LABELS[run.stage]} re-ran (run {run.id})"
    refresh_project_stage(session, run.project_id)


def fail_run(session: Session, run: StageRun, error: str) -> None:
    run.status, run.finished_at, run.error = RunStatus.FAILED, utcnow(), error


def refresh_project_stage(session: Session, project_id: uuid.UUID) -> None:
    session.flush()
    furthest = None
    for stage in ORDER:
        if current_run(session, project_id, stage) is None:
            break
        furthest = stage
    project = session.get(Project, project_id)
    project.stage = furthest
    project.updated_at = utcnow()


# --- the rail -----------------------------------------------------------------------

@dataclass(frozen=True)
class StageView:
    stage: Stage
    label: str
    status: str  # complete | queued | running | stale | failed | ready | gated | blocked
    can_start: bool  # a gated stage can start if its gate can be overridden (with that param)
    reason: str | None  # why it can't start (or, gated, why it shouldn't)
    current_run: StageRun | None
    latest_run: StageRun | None
    override: str | None = None  # gated: the param that overrides the gate


def rail(session: Session, project: Project) -> list[StageView]:
    runs = session.scalars(select(StageRun).where(StageRun.project_id == project.id)
                           .order_by(StageRun.created_at.desc())).all()
    by_stage: dict[Stage, list[StageRun]] = defaultdict(list)
    for r in runs:
        by_stage[r.stage].append(r)
    current = {
        stage: max((r for r in by_stage[stage] if r.status == RunStatus.SUCCEEDED and r.stale_at is None),
                   key=lambda r: (r.finished_at, r.created_at), default=None)
        for stage in ORDER
    }
    views = []
    for stage in ORDER:
        stage_runs = by_stage[stage]
        active = next((r for r in stage_runs if r.status in ACTIVE), None)
        latest = stage_runs[0] if stage_runs else None
        missing = next((before for before in upstream(stage) if current[before] is None), None)
        gated = None if active or missing else _gate_reason(session, project.id, stage)
        if active:
            status = active.status.value
        elif current[stage]:
            status = "complete"
        elif latest and latest.stale_at:
            status = "stale"
        elif latest and latest.status == RunStatus.FAILED:
            status = "failed"
        else:
            status = "blocked" if missing else "gated" if gated else "ready"
        reason = (f"{LABELS[stage]} is {active.status.value}" if active else
                  f"Needs a current {LABELS[missing]} run" if missing else gated)
        can_start = not active and not missing and (gated is None or GATES[stage].override is not None)
        views.append(StageView(stage, LABELS[stage], status, can_start, reason, current[stage], latest,
                               GATES[stage].override if gated else None))
    return views


def _gate_reason(session: Session, project_id: uuid.UUID, stage: Stage) -> str | None:
    g = GATES.get(stage)
    return g.check(session, project_id) if g else None


# --- running a stage ------------------------------------------------------------------

@dataclass
class StageResult:
    artifacts: list[str] = field(default_factory=list)  # object-store keys it wrote
    headline: dict[str, Value] = field(default_factory=dict)


@dataclass
class StageContext:
    session: Session
    project: Project
    run: StageRun
    upstream: dict[Stage, StageRun]  # the runs this one's inputs name
    store: ObjectStore | None
    job: jobs.JobContext


Executor = Callable[[StageContext], StageResult]
EXECUTORS: dict[Stage, Executor] = {}


def executor(stage: Stage) -> Callable[[Executor], Executor]:
    """Register the function that runs `stage`."""
    def register(fn: Executor) -> Executor:
        EXECUTORS[stage] = fn
        return fn
    return register


def _on_start(session: Session, job: Job) -> None:
    run = session.get(StageRun, job.stage_run_id)
    if run is not None and run.status == RunStatus.QUEUED:
        mark_running(run)


def _on_failure(session: Session, job: Job, error: str) -> None:
    run = session.get(StageRun, job.stage_run_id)
    if run is not None and run.status in ACTIVE:
        fail_run(session, run, error)


@jobs.handler(STAGE_JOB, on_start=_on_start, on_failure=_on_failure)
def _run_stage(ctx: jobs.JobContext, payload: dict) -> dict:
    s = ctx.session
    run = s.get(StageRun, uuid.UUID(payload["stage_run_id"]))
    execute = EXECUTORS.get(run.stage)
    if execute is None:
        raise NotImplementedError(f"{LABELS[run.stage]} has no executor yet; it arrives with its milestone")
    upstream_runs = {Stage(stage): s.get(StageRun, uuid.UUID(run_id)) for stage, run_id in run.upstream_run_ids.items()}
    result = execute(StageContext(s, s.get(Project, run.project_id), run, upstream_runs, ctx.store, ctx))
    if not isinstance(result, StageResult):
        raise TypeError(f"the {LABELS[run.stage]} executor returned {type(result).__name__}, not a StageResult")
    missing = [key for key in result.artifacts if ctx.store is None or not ctx.store.exists(key)]
    if missing:
        raise FileNotFoundError(f"artifacts not in the object store: {', '.join(missing)}")
    complete_run(s, run, artifacts=result.artifacts, headline=result.headline)
    return {"stage_run_id": str(run.id), "stale": run.stale_at is not None}
