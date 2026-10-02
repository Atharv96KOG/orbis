"""Tests for orbis.platform.jobs -- the DB-backed queue, its workers, and stage runs executed through it."""
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from platform_fixtures import (  # noqa: F401 -- fixtures
    generic_stages,
    new_project,
    register,
    sessions,
    store,
)
from sqlalchemy import select, update

from orbis.connect import secrets as secret_registry
from orbis.platform import jobs, stages
from orbis.platform.db import utcnow
from orbis.platform.models import (
    Job,
    JobEvent,
    JobStatus,
    Org,
    Project,
    RunStatus,
    Stage,
    StageRun,
)
from orbis.platform.objectstore import run_key
from orbis.platform.provenance import Value

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))



pytestmark = pytest.mark.usefixtures("generic_stages")  # M0's stage machine, without discovery

def enqueue(sessions, kind, payload=None, **kwargs):  # noqa: F811
    with sessions() as s:
        job = jobs.enqueue(s, kind, payload, **kwargs)
        s.commit()
        return job.id


def job(sessions, job_id):  # noqa: F811
    with sessions() as s:
        found = s.get(Job, job_id)
        events = [e.kind for e in s.scalars(select(JobEvent).where(JobEvent.job_id == job_id).order_by(JobEvent.id))]
        return found, events


def worker(sessions, store=None, **kwargs):  # noqa: F811
    return jobs.Worker(sessions, store=store, worker_id=kwargs.pop("worker_id", "test-worker"),
                       backoff=kwargs.pop("backoff", timedelta(0)), **kwargs)


# --- running a job ----------------------------------------------------------------

def test_a_job_runs_and_records_its_events(sessions, register):  # noqa: F811
    def echo(ctx, payload):
        ctx.event("halfway", step=1)
        return {"echo": payload, "attempt": ctx.attempt}

    register("test.echo", echo)
    job_id = enqueue(sessions, "test.echo", {"x": 1})
    assert worker(sessions).run_one() is True
    found, events = job(sessions, job_id)
    assert (found.status, found.result, found.attempts) == (JobStatus.SUCCEEDED, {"echo": {"x": 1}, "attempt": 1}, 1)
    assert found.finished_at and found.locked_until is None
    assert events == ["queued", "started", "progress", "succeeded"]
    assert worker(sessions).run_one() is False  # nothing left


def test_a_handlers_writes_commit_with_its_success(sessions, register):  # noqa: F811
    register("test.write", lambda ctx, payload: ctx.session.add(Org(id=uuid.uuid4(), name="written")))
    enqueue(sessions, "test.write")
    worker(sessions).run_one()
    with sessions() as s:
        assert s.scalars(select(Org.name)).all() == ["written"]


def test_a_failing_job_retries_then_fails_and_its_writes_roll_back(sessions, register):  # noqa: F811
    failures = []

    def flaky(ctx, payload):
        ctx.session.add(Org(id=uuid.uuid4(), name="half-done"))
        ctx.event("about to fail")
        raise RuntimeError("provider API returned 503")

    register("test.flaky", flaky, on_failure=lambda s, j, error: failures.append((j.id, error)))
    job_id = enqueue(sessions, "test.flaky", max_attempts=2)

    worker(sessions).run_one()
    found, events = job(sessions, job_id)
    assert (found.status, found.attempts, found.locked_by) == (JobStatus.QUEUED, 1, None)
    assert found.error == "RuntimeError: provider API returned 503"
    assert events[-2:] == ["progress", "retrying"] and failures == []

    worker(sessions).run_one()
    found, events = job(sessions, job_id)
    assert (found.status, found.attempts) == (JobStatus.FAILED, 2)
    assert events[-1] == "failed" and events.count("progress") == 2
    assert failures == [(job_id, "RuntimeError: provider API returned 503")]
    with sessions() as s:
        assert s.scalars(select(Org)).all() == []  # neither attempt's writes survived


def test_a_retry_waits_for_its_backoff(sessions, register):  # noqa: F811
    register("test.fail", lambda ctx, payload: 1 / 0)
    job_id = enqueue(sessions, "test.fail", max_attempts=3)
    w = worker(sessions, backoff=timedelta(hours=1))
    assert w.run_one() is True and w.run_one() is False  # not due again for an hour
    found, _ = job(sessions, job_id)
    assert found.run_after > utcnow() + timedelta(minutes=59)


def test_a_job_with_no_handler_fails(sessions):  # noqa: F811
    job_id = enqueue(sessions, "test.nobody-handles-this", max_attempts=1)
    worker(sessions).run_one()
    found, _ = job(sessions, job_id)
    assert found.status == JobStatus.FAILED
    assert found.error == "no handler is registered for job kind 'test.nobody-handles-this'"


def test_errors_are_scrubbed_of_registered_secrets(sessions, register):  # noqa: F811
    secret = "sk-admin-" + uuid.uuid4().hex
    secret_registry.register(secret)

    def leaky(ctx, payload):
        ctx.event(f"calling with {secret}")
        raise PermissionError(f"key {secret} was rejected")

    register("test.leaky", leaky)
    job_id = enqueue(sessions, "test.leaky", max_attempts=1)
    worker(sessions).run_one()
    found, _ = job(sessions, job_id)
    assert found.error == "PermissionError: key [redacted] was rejected"
    with sessions() as s:
        messages = s.scalars(select(JobEvent.message).where(JobEvent.job_id == job_id)).all()
    assert not any(secret in m for m in messages) and "calling with [redacted]" in messages


# --- claiming and leases -----------------------------------------------------------

def test_two_workers_cannot_claim_the_same_job(sessions, register):  # noqa: F811
    register("test.noop", lambda ctx, payload: None)
    job_id = enqueue(sessions, "test.noop")
    assert worker(sessions, worker_id="a").claim() == job_id
    assert worker(sessions, worker_id="b").claim() is None


def expire_lease(sessions, job_id):  # noqa: F811
    with sessions() as s:
        s.execute(update(Job).where(Job.id == job_id).values(locked_until=utcnow() - timedelta(seconds=1)))
        s.commit()


def test_a_job_whose_worker_died_is_taken_over_and_the_old_result_discarded(sessions, register):  # noqa: F811
    runs = []

    def work(ctx, payload):
        runs.append(ctx.worker_id)
        ctx.session.add(Org(id=uuid.uuid4(), name=ctx.worker_id))
        return {"by": ctx.worker_id}

    register("test.work", work)
    job_id = enqueue(sessions, "test.work")
    first = worker(sessions, worker_id="first")
    assert first.claim() == job_id
    expire_lease(sessions, job_id)  # "first" stopped renewing

    assert worker(sessions, worker_id="second").run_one()
    first._run(job_id)  # "first" comes back and finishes late
    found, _ = job(sessions, job_id)
    assert (found.status, found.result, found.attempts) == (JobStatus.SUCCEEDED, {"by": "second"}, 2)
    assert runs == ["second", "first"]
    with sessions() as s:
        assert s.scalars(select(Org.name)).all() == ["second"]  # the late result's writes rolled back


def test_a_lease_that_runs_out_with_no_attempts_left_fails_the_job(sessions, register):  # noqa: F811
    called = []
    register("test.once", lambda ctx, payload: called.append(1), on_failure=lambda s, j, e: called.append(e))
    job_id = enqueue(sessions, "test.once", max_attempts=1)
    worker(sessions, worker_id="dies").claim()
    expire_lease(sessions, job_id)
    worker(sessions).run_one()
    found, _ = job(sessions, job_id)
    assert found.status == JobStatus.FAILED and "lease ran out" in found.error
    assert called == [found.error]  # the handler didn't run again; on_failure did


def test_the_lease_is_renewed_while_a_handler_runs(sessions, register):  # noqa: F811
    seen = {}

    def slow(ctx, payload):
        with ctx.session.bind.connect() as c:
            seen["start"] = c.execute(select(Job.locked_until).where(Job.id == ctx.job_id)).scalar()
        time.sleep(0.5)
        with ctx.session.bind.connect() as c:
            seen["later"] = c.execute(select(Job.locked_until).where(Job.id == ctx.job_id)).scalar()

    register("test.slow", slow)
    enqueue(sessions, "test.slow")
    worker(sessions, lease=timedelta(seconds=0.3)).run_one()
    assert seen["later"] > seen["start"]


# --- workers ----------------------------------------------------------------------

def test_the_thread_worker_runs_jobs_in_the_background(sessions, register):  # noqa: F811
    register("test.bg", lambda ctx, payload: {"ok": True})
    background = jobs.start_thread_worker(sessions, poll_interval=0.05)
    try:
        job_id = enqueue(sessions, "test.bg")
        deadline = time.monotonic() + 10
        while job(sessions, job_id)[0].status != JobStatus.SUCCEEDED:
            assert time.monotonic() < deadline, "the thread worker didn't run the job"
            time.sleep(0.05)
    finally:
        background.stop()
    assert not background._thread.is_alive()


def test_python_m_orbis_worker_runs_due_jobs_and_exits(tmp_path, sessions):  # noqa: F811
    with sessions() as s:
        project = new_project(s)
        run = stages.start_run(s, project, Stage.DISCOVERED)
        s.commit()
        run_id = run.id
    env = os.environ | {"ORBIS_DATABASE_URL": f"sqlite:///{tmp_path / 'orbis.db'}",
                        "ORBIS_OBJECT_STORE": str(tmp_path / "objects")}
    done = subprocess.run([sys.executable, "-m", "orbis.worker", "--once"], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr
    assert "ran 1 job(s)" in done.stderr
    with sessions() as s:
        run = s.get(StageRun, run_id)
        assert run.status == RunStatus.FAILED  # the worker runs discovery's executor; this project has no source
        assert "repository source was removed" in run.error


# --- stage runs through the queue ---------------------------------------------------

def found_call_sites(retrieved_at):
    return Value(14, "call sites", "semgrep:orbis-rules@1", retrieved_at, "measured", "T1_profiled")


def test_a_stage_run_executes_through_the_queue(sessions, store, monkeypatch):  # noqa: F811
    observed = {}

    def discover(ctx: stages.StageContext) -> stages.StageResult:
        observed["status"] = ctx.run.status
        key = run_key(ctx.project.id, ctx.run.id, "system_map.json")
        ctx.store.put(key, json.dumps({"services": 3}).encode())
        return stages.StageResult(artifacts=[key], headline={"call_sites": found_call_sites(ctx.run.started_at)})

    monkeypatch.setitem(stages.EXECUTORS, Stage.DISCOVERED, discover)
    with sessions() as s:
        project = new_project(s)
        run = stages.start_run(s, project, Stage.DISCOVERED)
        s.commit()
        project_id, run_id = project.id, run.id

    worker(sessions, store).run_one()
    with sessions() as s:
        run = s.get(StageRun, run_id)
        assert run.status == RunStatus.SUCCEEDED and run.started_at <= run.finished_at
        assert observed["status"] == RunStatus.RUNNING  # marked when its job was claimed
        assert json.loads(store.get(run.artifacts[0])) == {"services": 3}
        assert run.headline == {"call_sites": found_call_sites(run.started_at)}
        assert s.get(Project, project_id).stage is Stage.DISCOVERED
        [job_row] = s.scalars(select(Job).where(Job.stage_run_id == run_id)).all()
        assert job_row.result == {"stage_run_id": str(run_id), "stale": False}


def test_a_stage_whose_executor_fails_records_the_failure_on_the_run(sessions, store, monkeypatch):  # noqa: F811
    def broken(ctx):
        raise ConnectionError("GitHub is unreachable")

    monkeypatch.setitem(stages.EXECUTORS, Stage.DISCOVERED, broken)
    with sessions() as s:
        project = new_project(s)
        run_id = stages.start_run(s, project, Stage.DISCOVERED).id
        s.commit()
    worker(sessions, store).run_one()
    with sessions() as s:
        run = s.get(StageRun, run_id)
        assert (run.status, run.error) == (RunStatus.FAILED, "ConnectionError: GitHub is unreachable")
        assert stages.rail(s, s.get(Project, run.project_id))[0].status == "failed"


def test_an_artifact_the_executor_didnt_store_fails_the_run(sessions, store, monkeypatch):  # noqa: F811
    monkeypatch.setitem(stages.EXECUTORS, Stage.DISCOVERED, lambda ctx: stages.StageResult(artifacts=["nope/x.json"]))
    with sessions() as s:
        run_id = stages.start_run(s, new_project(s), Stage.DISCOVERED).id
        s.commit()
    worker(sessions, store).run_one()
    with sessions() as s:
        assert "artifacts not in the object store: nope/x.json" in s.get(StageRun, run_id).error


def test_timestamps_are_utc_end_to_end(sessions, register):  # noqa: F811
    register("test.t", lambda ctx, payload: None)
    job_id = enqueue(sessions, "test.t")
    worker(sessions).run_one()
    found, _ = job(sessions, job_id)
    assert found.finished_at.tzinfo is UTC and found.finished_at <= datetime.now(UTC)
