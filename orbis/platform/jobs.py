"""
The DB-backed job queue: scans, simulations, drift checks.

A job is a row: kind (a registered handler), payload, status, attempts and a
lease. enqueue() adds it in the caller's transaction, so a job exists exactly
when the change that asked for it commits.

A Worker claims the oldest due job with a conditional UPDATE (`WHERE id = ?
AND <still claimable>`), which only one worker can win on any database, and
holds a lease (locked_until) that a heartbeat renews while the handler runs.
A job whose worker died becomes claimable again when its lease runs out.

The handler's writes and the job's success commit in one transaction, and
only while this worker still holds the lease, so a job that was taken over
can't record two results. If the handler raises, its writes roll back and the
job is retried after a backoff until max_attempts; then it fails and the
handler's on_failure hook runs. Progress events (ctx.event) are written with
the outcome either way, and error text is scrubbed of registered secrets.

Run a worker in a thread of the API process (start_thread_worker, local dev)
or as its own process: `python -m orbis.worker`. On SQLite, use one worker.
"""
from __future__ import annotations

import logging
import os
import socket
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, func, literal, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from orbis.connect import secrets as secret_registry
from orbis.platform.db import UTCDateTime, utcnow
from orbis.platform.models import Job, JobEvent, JobStatus
from orbis.platform.objectstore import ObjectStore

log = logging.getLogger("orbis.jobs")

MAX_ERROR_LENGTH = 4000


@dataclass
class JobContext:
    """What a handler gets besides its payload. Write through `session`; don't commit it."""
    session: Session
    job_id: uuid.UUID
    kind: str
    attempt: int
    project_id: uuid.UUID | None
    stage_run_id: uuid.UUID | None
    store: ObjectStore | None
    worker_id: str
    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def event(self, message: str, **data: Any) -> None:
        """A progress note, written to job_event when the job finishes (succeeds or fails)."""
        self.events.append((message, data))


Handler = Callable[[JobContext, dict[str, Any]], "dict[str, Any] | None"]
StartHook = Callable[[Session, Job], None]
FailureHook = Callable[[Session, Job, str], None]


@dataclass(frozen=True)
class _Registration:
    run: Handler
    on_start: StartHook | None
    on_failure: FailureHook | None


HANDLERS: dict[str, _Registration] = {}


def handler(kind: str, *, on_start: StartHook | None = None,
            on_failure: FailureHook | None = None) -> Callable[[Handler], Handler]:
    """Register `fn(ctx, payload) -> result dict | None` for jobs of `kind`.

    on_start(session, job) runs in the transaction that claims the job, so what it writes ("running") is visible
    while the handler works; on_failure(session, job, error) runs in the one that marks it failed, once no attempts
    are left.
    """
    def register(fn: Handler) -> Handler:
        HANDLERS[kind] = _Registration(fn, on_start, on_failure)
        return fn
    return register


def enqueue(session: Session, kind: str, payload: dict[str, Any] | None = None, *,
            project_id: uuid.UUID | None = None, stage_run_id: uuid.UUID | None = None,
            max_attempts: int = 3) -> Job:
    job = Job(id=uuid.uuid4(), kind=kind, payload=payload or {}, status=JobStatus.QUEUED, attempts=0,
              max_attempts=max_attempts, run_after=utcnow(), project_id=project_id, stage_run_id=stage_run_id)
    session.add(job)
    session.flush()
    session.add(JobEvent(job_id=job.id, kind="queued", message=f"{kind} queued"))
    return job


def _redact(text: str) -> str:
    for value in secret_registry.known():
        text = text.replace(value, "[redacted]")
    return text[:MAX_ERROR_LENGTH]


def _claimable(now):
    return or_(and_(Job.status == JobStatus.QUEUED, Job.run_after <= now),
               and_(Job.status == JobStatus.RUNNING, Job.locked_until < now))


class Worker:
    def __init__(self, sessions: sessionmaker, *, store: ObjectStore | None = None, worker_id: str | None = None,
                 lease: timedelta = timedelta(minutes=5), backoff: timedelta = timedelta(seconds=30),
                 poll_interval: float = 1.0):
        self.sessions = sessions
        self.store = store
        self.id = worker_id or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self.lease = lease
        self.backoff = backoff
        self.poll_interval = poll_interval

    # --- the loop -------------------------------------------------------------------

    def run_forever(self, stop: threading.Event) -> None:
        log.info("worker %s started", self.id)
        while not stop.is_set():
            try:
                ran = self.run_one()
            except Exception:
                log.exception("worker %s: claiming or running a job failed", self.id)
                ran = False
            if not ran:
                stop.wait(self.poll_interval)
        log.info("worker %s stopped", self.id)

    def run_one(self) -> bool:
        """Claim and run one due job. False if there was none."""
        job_id = self.claim()
        if job_id is None:
            return False
        self._run(job_id)
        return True

    # --- claiming -------------------------------------------------------------------

    def claim(self) -> uuid.UUID | None:
        with self.sessions() as s:
            now = utcnow()
            candidates = list(s.scalars(select(Job.id).where(_claimable(now))
                                        .order_by(Job.run_after, Job.created_at).limit(5)))
            for job_id in candidates:
                won = s.execute(
                    update(Job).where(Job.id == job_id, _claimable(now)).values(
                        status=JobStatus.RUNNING, locked_by=self.id, locked_until=now + self.lease,
                        attempts=Job.attempts + 1,
                        started_at=func.coalesce(Job.started_at, literal(now, UTCDateTime())),
                    ).execution_options(synchronize_session=False)
                ).rowcount == 1
                if won:
                    job = s.get(Job, job_id)
                    s.add(JobEvent(job_id=job_id, kind="started",
                                   message=f"attempt {job.attempts} of {job.max_attempts} on {self.id}"))
                    registration = HANDLERS.get(job.kind)
                    if registration and registration.on_start and job.attempts <= job.max_attempts:
                        registration.on_start(s, job)
                    s.commit()
                    return job_id
        return None

    # --- running --------------------------------------------------------------------

    def _run(self, job_id: uuid.UUID) -> None:
        with self.sessions() as s:
            job = s.get(Job, job_id)
            registration = HANDLERS.get(job.kind)
            ctx = JobContext(session=s, job_id=job.id, kind=job.kind, attempt=job.attempts,
                             project_id=job.project_id, stage_run_id=job.stage_run_id,
                             store=self.store, worker_id=self.id)
            if job.attempts > job.max_attempts:
                error = "its worker stopped responding (the lease ran out) and no attempts are left"
            elif registration is None:
                error = f"no handler is registered for job kind {job.kind!r}"
            else:
                try:
                    with _Heartbeat(self, job_id):
                        result = registration.run(ctx, dict(job.payload))
                    self._succeed(s, job_id, result, ctx.events)
                    return
                except Exception as e:  # noqa: BLE001 -- any handler error fails (or retries) the job
                    s.rollback()
                    error = _redact(f"{type(e).__name__}: {e}")
                    log.warning("job %s (%s) attempt %d failed: %s", job_id, job.kind, ctx.attempt, error)
        self._fail(job_id, error, ctx.events)

    def _succeed(self, s: Session, job_id: uuid.UUID, result: dict[str, Any] | None,
                 events: list[tuple[str, dict]]) -> None:
        if result is not None and not isinstance(result, dict):
            raise TypeError(f"a job handler returns a dict or None, not {type(result).__name__}")
        won = s.execute(
            update(Job).where(Job.id == job_id, Job.locked_by == self.id, Job.status == JobStatus.RUNNING).values(
                status=JobStatus.SUCCEEDED, result=result, error=None, finished_at=utcnow(), locked_until=None,
            ).execution_options(synchronize_session=False)
        ).rowcount == 1
        if not won:
            s.rollback()
            log.warning("job %s: lost the lease before it finished; this run's result was discarded", job_id)
            return
        s.add_all(_progress(job_id, events) + [JobEvent(job_id=job_id, kind="succeeded", message="done")])
        s.commit()

    def _fail(self, job_id: uuid.UUID, error: str, events: list[tuple[str, dict]]) -> None:
        # If the on_failure hook itself fails, still fail the job, without the hook.
        for with_hook in (True, False):
            try:
                with self.sessions() as s:
                    self._record_failure(s, job_id, error, events, with_hook)
                    s.commit()
                return
            except Exception:
                log.exception("job %s: recording its failure%s failed", job_id, "" if with_hook else " (without on_failure)")

    def _record_failure(self, s: Session, job_id: uuid.UUID, error: str, events: list[tuple[str, dict]],
                        with_hook: bool) -> None:
        job = s.get(Job, job_id)
        now = utcnow()
        owned = (Job.id == job_id, Job.locked_by == self.id, Job.status == JobStatus.RUNNING)
        retry = job.attempts < job.max_attempts
        values = ({"status": JobStatus.QUEUED, "run_after": now + self.backoff * 2 ** (job.attempts - 1),
                   "locked_by": None, "locked_until": None, "error": error} if retry else
                  {"status": JobStatus.FAILED, "finished_at": now, "locked_until": None, "error": error})
        if s.execute(update(Job).where(*owned).values(**values).execution_options(synchronize_session=False)).rowcount != 1:
            log.warning("job %s: lost the lease before it failed; leaving it to its new worker", job_id)
            return
        s.add_all(_progress(job_id, events))
        if retry:
            s.add(JobEvent(job_id=job_id, kind="retrying", message=f"attempt {job.attempts} failed: {error}",
                           data={"retry_at": values["run_after"].isoformat()}))
            return
        s.add(JobEvent(job_id=job_id, kind="failed", message=error))
        registration = HANDLERS.get(job.kind)
        if with_hook and registration and registration.on_failure:
            s.refresh(job)
            registration.on_failure(s, job, error)


def _progress(job_id: uuid.UUID, events: list[tuple[str, dict]]) -> list[JobEvent]:
    return [JobEvent(job_id=job_id, kind="progress", message=_redact(message), data=data) for message, data in events]


class _Heartbeat:
    """Renews the lease while a handler runs."""

    def __init__(self, worker: Worker, job_id: uuid.UUID):
        self.worker, self.job_id = worker, job_id
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._beat, daemon=True, name=f"orbis-lease-{job_id}")

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        # Not joined: a renewal still in flight only extends a lease the outcome is about to clear.
        self._stop.set()
        return False

    def _beat(self) -> None:
        while not self._stop.wait(self.worker.lease.total_seconds() / 3):
            try:
                with self.worker.sessions() as s:
                    s.execute(update(Job).where(
                        Job.id == self.job_id, Job.locked_by == self.worker.id, Job.status == JobStatus.RUNNING,
                    ).values(locked_until=utcnow() + self.worker.lease).execution_options(synchronize_session=False))
                    s.commit()
            except Exception:
                log.warning("job %s: couldn't renew its lease", self.job_id, exc_info=True)


class ThreadWorker:
    """A Worker on a daemon thread of this process: the local-dev setup."""

    def __init__(self, worker: Worker):
        self.worker = worker
        self._stop = threading.Event()
        self._thread = threading.Thread(target=worker.run_forever, args=(self._stop,), daemon=True, name="orbis-worker")

    def start(self) -> ThreadWorker:
        self._thread.start()
        return self

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        self._thread.join(timeout)


def start_thread_worker(sessions: sessionmaker, **kwargs: Any) -> ThreadWorker:
    return ThreadWorker(Worker(sessions, **kwargs)).start()
