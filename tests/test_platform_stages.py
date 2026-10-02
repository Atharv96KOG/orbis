"""Tests for orbis.platform.stages -- the project stage state machine and stale-marking."""
import uuid
from datetime import UTC, datetime

import pytest
from platform_fixtures import (  # noqa: F401 -- fixtures
    OTHER_SHA,
    SHA,
    generic_stages,
    new_project,
    sessions,
)
from sqlalchemy.exc import IntegrityError

from orbis.platform import stages
from orbis.platform.models import Job, Project, RunStatus, Stage, StageRun
from orbis.platform.provenance import ProvenanceError, Value
from orbis.platform.version import code_version

ORDER = stages.ORDER



pytestmark = pytest.mark.usefixtures("generic_stages")  # M0's stage machine, without discovery

def finish(session, project, stage, **inputs) -> StageRun:
    """Start a run of `stage` and see it through to success."""
    run = stages.start_run(session, project, stage, **inputs)
    stages.mark_running(run)
    stages.complete_run(session, run)
    session.flush()
    return run


def statuses(session, project):
    return {v.stage: v.status for v in stages.rail(session, project)}


@pytest.fixture
def s(sessions):  # noqa: F811
    with sessions() as session:
        yield session


@pytest.fixture
def project(s):
    return new_project(s)


# --- gating -------------------------------------------------------------------------

def test_a_new_project_can_start_only_its_first_stage(s, project):
    rail = stages.rail(s, project)
    assert [v.label for v in rail] == ["Discovered", "Profiled", "ROI-assessed", "Shortlisted", "Locked",
                                       "Registered", "Simulated", "Canaried", "Monitored"]
    assert [(v.status, v.can_start) for v in rail] == [("ready", True)] + [("blocked", False)] * 8
    assert rail[1].reason == "Needs a current Discovered run"
    with pytest.raises(stages.StageNotReady, match="Profiled needs a current Discovered run first"):
        stages.start_run(s, project, Stage.PROFILED)
    assert project.stage is None


def test_each_stage_gates_the_next_all_the_way_to_monitored(s, project):
    for i, stage in enumerate(ORDER):
        finish(s, project, stage)
        assert project.stage is stage
        rail = stages.rail(s, project)
        assert [v.status for v in rail[:i + 1]] == ["complete"] * (i + 1)
        if i + 1 < len(ORDER):
            assert (rail[i + 1].status, rail[i + 1].can_start) == ("ready", True)
            assert {v.status for v in rail[i + 2:]} <= {"blocked"}


def test_a_stage_cannot_run_twice_at_once(s, project):
    run = stages.start_run(s, project, Stage.DISCOVERED)
    assert statuses(s, project)[Stage.DISCOVERED] == "queued"
    with pytest.raises(stages.StageNotReady, match="Discovered is already queued or running"):
        stages.start_run(s, project, Stage.DISCOVERED)
    stages.mark_running(run)
    assert statuses(s, project)[Stage.DISCOVERED] == "running"
    assert stages.rail(s, project)[0].can_start is False


def test_the_database_refuses_a_second_active_run_too(s, project):
    for _ in range(2):
        s.add(StageRun(id=uuid.uuid4(), project_id=project.id, stage=Stage.DISCOVERED, status=RunStatus.QUEUED,
                       code_version="test"))
    with pytest.raises(IntegrityError):
        s.flush()


def test_starting_a_run_enqueues_its_job(s, project):
    run = stages.start_run(s, project, Stage.DISCOVERED)
    [job] = s.query(Job).filter_by(stage_run_id=run.id).all()
    assert (job.kind, job.payload, job.max_attempts) == (stages.STAGE_JOB, {"stage_run_id": str(run.id)}, 1)


# --- stale-marking ----------------------------------------------------------------

def test_rerunning_a_stage_marks_everything_downstream_stale(s, project):
    finish(s, project, Stage.DISCOVERED)
    profiled = finish(s, project, Stage.PROFILED)
    assessed = finish(s, project, Stage.ROI_ASSESSED)
    assert project.stage is Stage.ROI_ASSESSED

    rerun = finish(s, project, Stage.DISCOVERED)
    for run in (profiled, assessed):
        assert run.stale_at is not None and run.stale_reason == f"Discovered re-ran (run {rerun.id})"
    assert project.stage is Stage.DISCOVERED
    rail = {v.stage: v for v in stages.rail(s, project)}
    assert rail[Stage.PROFILED].status == "stale" and rail[Stage.PROFILED].can_start
    assert rail[Stage.ROI_ASSESSED].status == "stale" and not rail[Stage.ROI_ASSESSED].can_start
    assert rail[Stage.ROI_ASSESSED].reason == "Needs a current Profiled run"


def test_a_stale_stage_can_be_brought_back(s, project):
    finish(s, project, Stage.DISCOVERED)
    finish(s, project, Stage.PROFILED)
    finish(s, project, Stage.DISCOVERED)
    fresh = finish(s, project, Stage.PROFILED)
    assert stages.current_run(s, project.id, Stage.PROFILED) == fresh
    assert project.stage is Stage.PROFILED


def test_a_failed_rerun_changes_nothing_downstream(s, project):
    finish(s, project, Stage.DISCOVERED)
    profiled = finish(s, project, Stage.PROFILED)
    retry = stages.start_run(s, project, Stage.DISCOVERED)
    stages.fail_run(s, retry, "repository unreachable")
    assert profiled.stale_at is None
    assert project.stage is Stage.PROFILED
    assert statuses(s, project)[Stage.DISCOVERED] == "complete"  # its earlier run is still current


def test_a_run_that_finishes_after_its_upstream_reran_is_stale_from_the_start(s, project):
    first = finish(s, project, Stage.DISCOVERED)
    profiling = stages.start_run(s, project, Stage.PROFILED)
    assert profiling.upstream_run_ids == {"discovered": str(first.id)}
    finish(s, project, Stage.DISCOVERED)  # re-run while profiling is still going

    stages.mark_running(profiling)
    stages.complete_run(s, profiling)
    assert profiling.stale_at is not None
    assert profiling.stale_reason == "Discovered re-ran while this run was in progress"
    assert project.stage is Stage.DISCOVERED


def test_a_rerun_supersedes_the_stages_own_earlier_run_without_staling_it(s, project):
    first = finish(s, project, Stage.DISCOVERED)
    second = finish(s, project, Stage.DISCOVERED)
    assert first.stale_at is None
    assert stages.current_run(s, project.id, Stage.DISCOVERED) == second


def test_a_run_completes_once(s, project):
    run = finish(s, project, Stage.DISCOVERED)
    with pytest.raises(ValueError, match="already succeeded"):
        stages.complete_run(s, run)


# --- recorded inputs ---------------------------------------------------------------

def test_a_run_records_its_inputs(s, project):
    discovered = finish(s, project, Stage.DISCOVERED, commit_sha=SHA.upper(),
                        snapshot_ids=["prices-2026-09-30", "catalog-7", "prices-2026-09-30"])
    assert discovered.commit_sha == SHA
    assert discovered.snapshot_ids == ["catalog-7", "prices-2026-09-30"]
    assert discovered.upstream_run_ids == {}
    assert discovered.code_version == code_version() and discovered.code_version

    profiled = finish(s, project, Stage.PROFILED)
    assert profiled.commit_sha == SHA  # inherited from its predecessor
    assessed = stages.start_run(s, project, Stage.ROI_ASSESSED, commit_sha=SHA)
    assert assessed.upstream_run_ids == {"discovered": str(discovered.id), "profiled": str(profiled.id)}


def test_a_run_must_use_its_predecessors_commit(s, project):
    finish(s, project, Stage.DISCOVERED, commit_sha=SHA)
    with pytest.raises(stages.StageNotReady, match="re-run Discovered on it first"):
        stages.start_run(s, project, Stage.PROFILED, commit_sha=OTHER_SHA)


@pytest.mark.parametrize("bad, message", [("abc123", "isn't a commit SHA"), ("g" * 40, "isn't a commit SHA")])
def test_bad_inputs_are_refused(s, project, bad, message):
    with pytest.raises(stages.StageNotReady, match=message):
        stages.start_run(s, project, Stage.DISCOVERED, commit_sha=bad)
    with pytest.raises(stages.StageNotReady, match="snapshot ID can't be empty"):
        stages.start_run(s, project, Stage.DISCOVERED, snapshot_ids=[" "])


def test_inputs_and_state_persist(sessions):  # noqa: F811
    with sessions() as s:
        project = new_project(s)
        run = finish(s, project, Stage.DISCOVERED, commit_sha=SHA, snapshot_ids=["prices-1"])
        s.commit()
        project_id, run_id = project.id, run.id
    with sessions() as s:
        assert s.get(Project, project_id).stage is Stage.DISCOVERED
        run = s.get(StageRun, run_id)
        assert (run.status, run.commit_sha, run.snapshot_ids) == (RunStatus.SUCCEEDED, SHA, ["prices-1"])
        assert run.finished_at.tzinfo is UTC


# --- outputs carry provenance -----------------------------------------------------

def test_headline_numbers_must_be_values(s, project):
    run = stages.start_run(s, project, Stage.DISCOVERED)
    with pytest.raises(ProvenanceError, match="'call_sites' is a bare int"):
        stages.complete_run(s, run, headline={"call_sites": 14})
    found = Value(14, "call sites", "semgrep:orbis-rules@1", datetime(2026, 9, 30, tzinfo=UTC), "measured", "T1_profiled")
    stages.complete_run(s, run, headline={"call_sites": found}, artifacts=["projects/x/stage_runs/y/detections.json"])
    assert run.headline == {"call_sites": found}
