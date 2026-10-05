"""
Discovery: the Discovered stage (milestone M1). Repository access, detection,
and the review loop that turns corrections into detector test cases.

Access. A project's code comes from the read-only Orbis GitHub App
(PUT /source/github) or, as a fallback, an uploaded zip (PUT /source/zip,
checked and stored as-is). Starting Discovered pins its input: the default
branch's head commit, or the upload's SHA-256.

The run. The worker:
  1. makes a fresh private workspace
  2. fetches exactly that commit, shallow, with a just-minted read-only token
     (or unpacks the zip)
  3. stores a snapshot of the scanned files as the run's source.zip
  4. runs orbis.detect over it
  5. records every finding as a Detection, and the full result as
     detections.json
  6. reads the runtime evidence the run pinned (OTel traces, service-graph
     metrics, DNS and egress logs, Terraform plan/state JSON, service aliases,
     a cost allocation: see orbis.platform.evidence), adds Terraform JSON
     findings as Detections, and reconciles code with traffic into
     runtime.json (orbis.runtime): in code but no traffic, traffic but no
     code, and frontier-calling services the cost allocation misses
  7. removes the workspace
Nothing from the repository is executed.

Review.
  - Confirm keeps a finding as it is.
  - Correct changes its provider, model or service, or rejects it.
  - Add records one the detectors missed.
Every correction and addition is saved as a DetectorTestCase: the snapshot,
file and line, what the detector said and what the person said.
`python -m orbis.detect.eval --corrections` replays them.

Local discovery (orbis-serve). discover_local() runs the same scan on a
checkout on this machine, before the server starts. The run records the
checkout's HEAD commit and its snapshot's SHA-256. If neither has changed
since the current run (and Orbis hasn't either), that run is kept, so
restarting the server doesn't mark later phases stale.

Every installation token mint is audit-logged, in its own committed
transaction, so the record survives whatever the job does next.
"""
import hashlib
import json
import os
import re
import subprocess
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

from fastapi import Body, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from orbis import runtime
from orbis.detect import tfjson
from orbis.detect.eval import CorrectionCase
from orbis.detect.files import RepoFiles
from orbis.detect.model import Finding, Layer, Provider
from orbis.detect.scan import scan
from orbis.detect.services import Services
from orbis.detect.usage import describe as describe_usage
from orbis.platform import audit, evidence, stages
from orbis.platform.db import make_engine, session_factory, utcnow
from orbis.platform.github_app import (
    REPOSITORY,
    GitHubApp,
    GitHubAppError,
    InstallationToken,
)
from orbis.platform.models import (
    CorrectionAction,
    Detection,
    DetectionStatus,
    DetectorTestCase,
    EvidenceKind,
    Project,
    RepoSource,
    SourceKind,
    Stage,
    StageRun,
    User,
)
from orbis.platform.objectstore import ObjectStore, object_store, run_key
from orbis.platform.provenance import Method, Tier, Value
from orbis.platform.settings import Settings
from orbis.platform.version import code_version
from orbis.platform.workspace import (
    MAX_UPLOAD_BYTES,
    SourceError,
    _redact,
    check_zip,
    extract_zip,
    git_fetch,
    snapshot,
    snapshot_files,
    snapshot_text,
    workspace,
)

SNAPSHOT = "source.zip"
DETECTIONS = "detections.json"
RUNTIME = "runtime.json"
# the evidence Discovered reads beside the code (orbis.runtime)
RUNTIME_KINDS = (EvidenceKind.OTEL_TRACES, EvidenceKind.SERVICE_GRAPH, EvidenceKind.DNS_LOGS, EvidenceKind.EGRESS_LOGS,
                 EvidenceKind.TERRAFORM_JSON, EvidenceKind.SERVICE_ALIASES, EvidenceKind.COST_ALLOCATION)

_config: dict[str, Any] = {"github_app": None, "semgrep": "semgrep", "scan_dir": None, "allow_file_urls": False}


def configure(settings: Settings, *, github_app: GitHubApp | None = None, allow_file_urls: bool = False) -> None:
    """Set what discovery runs with: the GitHub App (if configured), Semgrep, where workspaces go."""
    _config.update(github_app=github_app or GitHubApp.from_settings(settings), semgrep=settings.semgrep,
                   scan_dir=settings.scan_dir, allow_file_urls=allow_file_urls)


def _app() -> GitHubApp:
    if _config["github_app"] is None:
        raise GitHubAppError("the Orbis GitHub App isn't configured: set ORBIS_GITHUB_APP_ID and "
                             "ORBIS_GITHUB_APP_PRIVATE_KEY_FILE")
    return _config["github_app"]


def _mint(session: Session, project: Project, installation_id: int, repository: str, *, actor: str,
          purpose: str) -> InstallationToken:
    """An installation token, audit-logged in a transaction of its own (committed whatever happens next)."""
    token = _app().installation_token(installation_id, repository)
    with Session(session.get_bind()) as log:
        audit.record(log, actor=actor, action="github_app.installation_token", org_id=project.org_id,
                     target_type="project", target_id=project.id,
                     detail={"installation_id": installation_id, "repository": repository, "purpose": purpose,
                             "permissions": token.permissions})
        log.commit()
    return token


# --- sources ------------------------------------------------------------------------

def source_of(session: Session, project_id: uuid.UUID) -> RepoSource | None:
    return session.scalars(select(RepoSource).where(RepoSource.project_id == project_id)).first()


def _upsert_source(session: Session, project: Project, created_by: uuid.UUID | None, **fields) -> RepoSource:
    source = source_of(session, project.id) or RepoSource(id=uuid.uuid4(), project_id=project.id)
    empty = {"github_installation_id": None, "github_repository": None, "default_branch": None,
             "upload_key": None, "upload_sha256": None, "upload_size": None}
    for key, value in (empty | fields).items():
        setattr(source, key, value)
    source.created_by, source.updated_at = created_by, utcnow()
    session.add(source)
    return source


def connect_github(session: Session, project: Project, installation_id: int, repository: str, *,
                   actor: str, created_by: uuid.UUID | None = None) -> RepoSource:
    app = _app()
    app.check_installation(installation_id)
    token = _mint(session, project, installation_id, repository, actor=actor, purpose="connect the repository")
    repo = app.repository(token, repository)
    source = _upsert_source(session, project, created_by, kind=SourceKind.GITHUB, github_installation_id=installation_id,
                            github_repository=repo.full_name, default_branch=repo.default_branch)
    audit.record(session, actor=actor, action="repo_source.connect", org_id=project.org_id, target_type="project",
                 target_id=project.id, detail={"kind": "github", "repository": repo.full_name})
    return source


def upload_zip(session: Session, store: ObjectStore, project: Project, data: bytes, *, actor: str,
               created_by: uuid.UUID | None = None) -> RepoSource:
    files = check_zip(data)
    digest = hashlib.sha256(data).hexdigest()
    key = f"projects/{project.id}/uploads/{digest}.zip"
    if not store.exists(key):
        store.put(key, data)
    source = _upsert_source(session, project, created_by, kind=SourceKind.ZIP, upload_key=key, upload_sha256=digest,
                            upload_size=len(data))
    audit.record(session, actor=actor, action="repo_source.connect", org_id=project.org_id, target_type="project",
                 target_id=project.id, detail={"kind": "zip", "sha256": digest, "size": len(data), "files": files})
    return source


def source_json(source: RepoSource) -> dict[str, Any]:
    out: dict[str, Any] = {"kind": source.kind.value, "updated_at": source.updated_at.isoformat()}
    if source.kind is SourceKind.GITHUB:
        out |= {"repository": source.github_repository, "installation_id": source.github_installation_id,
                "default_branch": source.default_branch}
    else:
        out |= {"sha256": source.upload_sha256, "size": source.upload_size}
    return out


# --- the Discovered stage -----------------------------------------------------------

@stages.preparer(Stage.DISCOVERED)
def _prepare(session: Session, project: Project, commit_sha: str | None, params: dict) -> tuple[str | None, list[str]]:
    source = source_of(session, project.id)
    if source is None:
        raise stages.StageNotReady("Connect a GitHub repository or upload a zip before running Discovered")
    pinned = evidence.pin(session, project.id, RUNTIME_KINDS)
    if source.kind is SourceKind.ZIP:
        if commit_sha:
            raise stages.StageNotReady("an uploaded zip has no commits; start Discovered without one")
        return None, [f"upload:{source.upload_sha256}", *pinned]
    if commit_sha is None:
        try:
            token = _mint(session, project, source.github_installation_id, source.github_repository,
                          actor="system", purpose="resolve the commit to scan")
            commit_sha = _app().head_commit(token, source.github_repository, source.default_branch)
        except GitHubAppError as e:
            raise stages.StageNotReady(f"GitHub: {e}") from None
    return commit_sha, pinned


@stages.executor(Stage.DISCOVERED)
def _discover(ctx: stages.StageContext) -> stages.StageResult:
    run, project = ctx.run, ctx.project
    source = source_of(ctx.session, project.id)
    if source is None:
        raise SourceError("the project's repository source was removed")
    if ctx.store is None:
        raise SourceError("discovery needs an object store")
    with workspace(_config["scan_dir"]) as root:
        src = root / "src"
        if source.kind is SourceKind.GITHUB:
            token = _mint(ctx.session, project, source.github_installation_id, source.github_repository,
                          actor=f"worker:{ctx.job.worker_id}", purpose=f"clone for run {run.id}")
            repo = _app().repository(token, source.github_repository)
            commit = git_fetch(src, repo.clone_url, run.commit_sha, token=token.token,
                               allow_file=_config["allow_file_urls"])
            if commit != run.commit_sha:
                raise SourceError(f"fetched {commit}, not the run's commit {run.commit_sha}")
            repo_name = repo.full_name.rsplit("/", 1)[-1]
        else:
            data = ctx.store.get(source.upload_key)
            if f"upload:{hashlib.sha256(data).hexdigest()}" not in run.snapshot_ids:
                raise SourceError("the upload changed after this run started")
            extract_zip(data, src)
            repo_name = project.name
        artifacts, headline = _scan_and_record(ctx.session, ctx.store, project, run, src, repo_name, ctx.job.event)
    return stages.StageResult(artifacts=artifacts, headline=headline)


def _scan_and_record(session: Session, store: ObjectStore, project: Project, run: StageRun, src: Path,
                     repo_name: str, note: Callable[..., None]) -> tuple[list[str], dict[str, Value]]:
    """Snapshot `src`, scan it, read the run's runtime evidence, and record what was found: (artifacts, headline)."""
    archive, digest = snapshot(src)
    snapshot_key = run_key(project.id, run.id, SNAPSHOT)
    store.put(snapshot_key, archive)
    note(f"snapshot of {len(snapshot_files(archive))} files", sha256=digest)

    result = scan(src, repo_name=repo_name, semgrep_binary=_config["semgrep"])
    detections_key = run_key(project.id, run.id, DETECTIONS)
    store.put(detections_key, json.dumps(
        result.to_dict() | {"commit_sha": run.commit_sha, "snapshot_sha256": digest}, indent=2).encode())
    files: dict[EvidenceKind, list[tuple[str, bytes]]] = {kind: [] for kind in RUNTIME_KINDS}
    for row, data in evidence.pinned(session, store, run, RUNTIME_KINDS):  # one pass over the pinned files
        files[row.kind].append((row.name, data))
    terraform, unreadable = _terraform_evidence(files[EvidenceKind.TERRAFORM_JSON])
    for problem in unreadable:
        note(problem)
    findings = list(result.findings) + terraform
    rows = []
    for f in findings:
        rows.append(Detection(
            id=uuid.uuid4(), project_id=project.id, stage_run_id=run.id, layer=f.layer, file=f.file, line=f.line,
            provider=f.provider.value, model=f.model, service=f.service, evidence=list(f.evidence),
            confidence=f.confidence, usage=[u.to_dict() for u in f.usage], detector_version=result.ruleset_version,
            status=DetectionStatus.PROPOSED))
    session.add_all(rows)
    frontier = sum(1 for f in result.findings if f.layer is Layer.CALL_SITE and f.frontier)
    note(f"{len(findings)} findings, {frontier} frontier call sites, in {len(result.by_service())} services",
         ruleset=result.ruleset_version)

    code = [runtime.CodeFinding(str(d.id), d.layer.value, d.provider, d.model, d.service, d.file, d.line) for d in rows]
    found = runtime.analyze(code, otel=files[EvidenceKind.OTEL_TRACES], service_graph=files[EvidenceKind.SERVICE_GRAPH],
                            dns=files[EvidenceKind.DNS_LOGS], egress=files[EvidenceKind.EGRESS_LOGS],
                            aliases=files[EvidenceKind.SERVICE_ALIASES],
                            cost_allocation=files[EvidenceKind.COST_ALLOCATION])
    found["notes"] = list(found.get("notes", [])) + unreadable
    runtime_key = run_key(project.id, run.id, RUNTIME)
    store.put(runtime_key, json.dumps(found, indent=2).encode())
    summary = found["summary"]
    if found["runtime_evidence"]:
        note(f"runtime evidence: {summary['matched']} matched, {summary['traffic_no_code']} traffic without code, "
             f"{summary['in_code_no_traffic']} in code without traffic")
    return [snapshot_key, detections_key, runtime_key], _runtime_headline(summary)


def _terraform_evidence(files: list[tuple[str, bytes]]) -> tuple[list[Finding], list[str]]:
    """(config findings, what couldn't be read) from uploaded Terraform plan/state JSON (file: evidence/<name>). A
    resource that deploys a workload belongs to that workload's service; account-level ones (an Azure OpenAI
    account, an IAM grant) to "infrastructure", not to the repository's root service. A file that isn't readable
    is reported and skipped, never fails the run: a bad upload mustn't block every later stage."""
    out: list[Finding] = []
    problems: list[str] = []
    for name, data in files:
        text = data.decode("utf-8", errors="replace")
        try:
            doc = json.loads(text)
            out += tfjson.findings_from_document(doc, f"evidence/{name}", "infrastructure", text=text)[0]
        except (ValueError, TypeError, AttributeError, KeyError) as e:
            problems.append(f"the Terraform JSON evidence {name} couldn't be read, so it was skipped: {e}")
    return out, problems


def _runtime_headline(summary: dict[str, Any]) -> dict[str, Value]:
    def count(amount: int) -> Value:
        return Value(amount, "services", "orbis.runtime", utcnow(), Method.MEASURED, Tier.T1_PROFILED)

    headline = {"frontier_services": count(summary["frontier_services"])}
    if summary["runtime_evidence"]:
        headline["traffic_without_code"] = count(summary["traffic_no_code"])
        headline["in_code_without_traffic"] = count(summary["in_code_no_traffic"])
    if summary["unallocated_frontier_services"] is not None:
        headline["unallocated_frontier_services"] = count(summary["unallocated_frontier_services"])
    return headline


# --- local discovery (orbis-serve) ------------------------------------------------------

def _git_head(root: Path) -> str | None:
    """The checkout's HEAD commit, if it's a git checkout (read with git, nothing of the repo's run)."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0", "LANG": "C"}
    try:
        done = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(root), "rev-parse", "HEAD"],
                              capture_output=True, text=True, timeout=10, env=env, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    sha = done.stdout.strip()
    return sha if done.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha) else None


def discover_local(session: Session, store: ObjectStore, project: Project, root: Path, *, user: User,
                   repo_name: str, note: Callable[..., None] = lambda *a, **k: None) -> tuple[StageRun, bool]:
    """Run Discovered on a local checkout, now. (the run, True if the current run was kept as it is)

    The checkout is snapshotted and the snapshot scanned in a fresh workspace, exactly as for a clone. A failure
    is recorded on the run (status failed) rather than raised. Commits as it goes, so the run's progress is
    visible to the server.
    """
    root = Path(root).resolve()
    archive, digest = snapshot(root)
    snapshot_id, commit = f"local:{digest}", _git_head(root)
    pinned = evidence.pin(session, project.id, RUNTIME_KINDS)
    current = stages.current_run(session, project.id, Stage.DISCOVERED)
    if current and snapshot_id in current.snapshot_ids and current.commit_sha == commit \
            and current.code_version == code_version() \
            and {s for s in current.snapshot_ids if s.startswith(evidence.PREFIX)} == set(pinned):
        return current, True
    leftover = stages.active_run(session, project.id, Stage.DISCOVERED)
    if leftover:  # an inline run whose server stopped mid-scan
        stages.fail_run(session, leftover, "interrupted: the server stopped before this discovery finished")
        session.commit()
    run = stages.start_run(session, project, Stage.DISCOVERED, commit_sha=commit,
                           snapshot_ids=[snapshot_id, *pinned], created_by=user.id, inline=True)
    stages.mark_running(run)
    session.commit()
    try:
        with workspace(_config["scan_dir"]) as scratch:
            src = scratch / "src"
            extract_zip(archive, src)
            artifacts, headline = _scan_and_record(session, store, project, run, src, repo_name, note)
        stages.complete_run(session, run, artifacts=artifacts, headline=headline)
    except Exception as e:  # noqa: BLE001 -- any failure is the run's outcome, reported on the phases page
        session.rollback()
        run = session.get(StageRun, run.id)
        stages.fail_run(session, run, _redact(f"{type(e).__name__}: {e}"))
    session.commit()
    return run, False


# --- review -------------------------------------------------------------------------

class ReviewError(ValueError):
    pass


def _snapshot(store: ObjectStore, run: StageRun) -> tuple[str, bytes]:
    key = next((k for k in run.artifacts if k.endswith("/" + SNAPSHOT)), None)
    if key is None:
        raise ReviewError("this run kept no source snapshot")
    return key, store.get(key)


def _test_case(session: Session, store: ObjectStore, run: StageRun, *, action: CorrectionAction, layer: Layer,
               file: str, line: int, expected: dict | None, detected: dict | None, detection_id: uuid.UUID | None,
               detector_version: str | None, note: str | None, user: User) -> DetectorTestCase:
    key, data = _snapshot(store, run)
    case = DetectorTestCase(
        id=uuid.uuid4(), project_id=run.project_id, detection_id=detection_id, action=action, layer=layer,
        file=file, line=line, expected=expected, detected=detected, snapshot_key=key,
        snapshot_sha256=hashlib.sha256(data).hexdigest(), commit_sha=run.commit_sha,
        detector_version=detector_version, note=note, created_by=user.id)
    session.add(case)
    return case


def _reviewed(detection: Detection, user: User, status: DetectionStatus, note: str | None) -> None:
    detection.status, detection.reviewed_by, detection.reviewed_at = status, user.id, utcnow()
    if note is not None:
        detection.note = note


def confirm(session: Session, detection: Detection, user: User, note: str | None = None) -> Detection:
    detection.correction = None
    _reviewed(detection, user, DetectionStatus.CONFIRMED, note)
    return detection


def correct(session: Session, store: ObjectStore, detection: Detection, user: User, *, reject: bool = False,
            changes: dict[str, Any] | None = None, note: str | None = None) -> DetectorTestCase:
    """Reject a detection, or change its provider, model or service. Either way, a test case is saved."""
    detected = {"provider": detection.provider, "model": detection.model, "service": detection.service}
    if reject:
        expected, status, action = None, DetectionStatus.REJECTED, CorrectionAction.REJECTED
        detection.correction = None
    else:
        changes = {k: v for k, v in (changes or {}).items() if k in ("provider", "model", "service")}
        if "provider" in changes:
            changes["provider"] = Provider(changes["provider"]).value
        expected = detected | changes
        if expected == detected:
            raise ReviewError("nothing changed: confirm the detection instead")
        status, action = DetectionStatus.CORRECTED, CorrectionAction.CORRECTED
        detection.correction = {k: v for k, v in expected.items() if detected[k] != v}
    _reviewed(detection, user, status, note)
    run = session.get(StageRun, detection.stage_run_id)
    return _test_case(session, store, run, action=action, layer=detection.layer, file=detection.file,
                      line=detection.line, expected=expected, detected=detected, detection_id=detection.id,
                      detector_version=detection.detector_version, note=note, user=user)


def add(session: Session, store: ObjectStore, project: Project, user: User, *, file: str, line: int,
        provider: str, model: str | None = None, service: str | None = None, layer: Layer = Layer.CALL_SITE,
        note: str | None = None) -> tuple[Detection, DetectorTestCase]:
    """Record a finding the detectors missed, at a line of the current Discovered run's snapshot."""
    run = stages.current_run(session, project.id, Stage.DISCOVERED)
    if run is None:
        raise ReviewError("run Discovered first: an added detection points at a line of its snapshot")
    _key, data = _snapshot(store, run)
    text = snapshot_text(data, file)
    if text is None:
        raise ReviewError(f"{file} isn't in the scanned snapshot")
    if not 1 <= line <= max(1, len(text.splitlines())):
        raise ReviewError(f"{file} has {len(text.splitlines())} lines")
    provider = Provider(provider).value
    if service is None:
        names = snapshot_files(data)
        source = source_of(session, project.id)
        repo_name = (source.github_repository or "").rsplit("/", 1)[-1] if source and source.github_repository \
            else project.name
        service = Services(RepoFiles(Path("."), names), repo_name).of(file)
    detection = Detection(
        id=uuid.uuid4(), project_id=project.id, stage_run_id=run.id, layer=layer, file=file, line=line,
        provider=provider, model=model, service=service, evidence=["added by a person"], confidence=1.0,
        detector_version=None, status=DetectionStatus.ADDED, note=note, reviewed_by=user.id, reviewed_at=utcnow())
    session.add(detection)
    session.flush()
    case = _test_case(session, store, run, action=CorrectionAction.ADDED, layer=layer, file=file, line=line,
                      expected={"provider": provider, "model": model, "service": service}, detected=None,
                      detection_id=detection.id, detector_version=None, note=note, user=user)
    return detection, case


def detection_json(d: Detection) -> dict[str, Any]:
    return {"id": str(d.id), "layer": d.layer.value, "file": d.file, "line": d.line, "provider": d.provider,
            "model": d.model, "service": d.service, "evidence": d.evidence, "confidence": d.confidence,
            "usage": d.usage or [], "use": describe_usage(d.usage or []),
            "detector_version": d.detector_version, "status": d.status.value, "correction": d.correction,
            "effective": d.effective, "note": d.note, "stage_run_id": str(d.stage_run_id),
            "reviewed_at": d.reviewed_at.isoformat() if d.reviewed_at else None}


def test_case_json(c: DetectorTestCase) -> dict[str, Any]:
    return {"id": str(c.id), "action": c.action.value, "layer": c.layer.value, "file": c.file, "line": c.line,
            "expected": c.expected, "detected": c.detected, "snapshot_sha256": c.snapshot_sha256,
            "commit_sha": c.commit_sha, "detector_version": c.detector_version, "note": c.note,
            "detection_id": str(c.detection_id) if c.detection_id else None, "created_at": c.created_at.isoformat()}


def detections_by_service(session: Session, project: Project, run_id: uuid.UUID | None = None) -> dict[str, Any]:
    """The detections of one Discovered run (the current one by default), grouped by service."""
    run = session.get(StageRun, run_id) if run_id else stages.current_run(session, project.id, Stage.DISCOVERED)
    if run is None or run.project_id != project.id or run.stage is not Stage.DISCOVERED:
        return {"run": None, "services": []}
    rows = session.scalars(select(Detection).where(Detection.stage_run_id == run.id)
                           .order_by(Detection.file, Detection.line)).all()
    grouped: dict[str, list[Detection]] = {}
    for d in rows:
        grouped.setdefault(d.effective["service"], []).append(d)
    return {"run": {"id": str(run.id), "commit_sha": run.commit_sha, "stale": run.stale_at is not None,
                    "finished_at": run.finished_at.isoformat() if run.finished_at else None},
            "detector_versions": sorted({d.detector_version for d in rows if d.detector_version}),
            "services": [{"service": name, "detections": [detection_json(d) for d in ds]}
                         for name, ds in sorted(grouped.items())]}


# --- correction test cases, for the eval -----------------------------------------------

def correction_cases(workdir: Path, settings: Settings | None = None) -> list[CorrectionCase]:
    """Every saved DetectorTestCase, with its snapshot unpacked under `workdir` (one directory per snapshot)."""
    settings = settings or Settings.from_env()
    engine = make_engine(settings.database_url)
    store = object_store(settings.object_store)
    cases = []
    try:
        with session_factory(engine)() as session:
            for c in session.scalars(select(DetectorTestCase).order_by(DetectorTestCase.created_at)):
                root = workdir / c.snapshot_sha256
                if not root.exists():
                    extract_zip(store.get(c.snapshot_key), root)
                cases.append(CorrectionCase(str(c.id), root, c.file, c.line, c.layer.value, c.expected, c.detected))
    finally:
        engine.dispose()
    return cases


# --- the API --------------------------------------------------------------------------

class GitHubSourceIn(BaseModel):
    installation_id: int = Field(gt=0)
    repository: str = Field(pattern=REPOSITORY.pattern)


class CorrectionIn(BaseModel):
    reject: bool = False
    provider: Provider | None = None
    model: str | None = Field(default=None, max_length=200)
    service: str | None = Field(default=None, min_length=1, max_length=300)
    note: str | None = Field(default=None, max_length=2000)


class AddedDetectionIn(BaseModel):
    file: str = Field(min_length=1, max_length=1000)
    line: int = Field(gt=0)
    provider: Provider
    model: str | None = Field(default=None, max_length=200)
    service: str | None = Field(default=None, min_length=1, max_length=300)
    layer: Layer = Layer.CALL_SITE
    note: str | None = Field(default=None, max_length=2000)


class NoteIn(BaseModel):
    note: str | None = Field(default=None, max_length=2000)


def register_routes(app: FastAPI, *, DB, CurrentUser, own_project, store: ObjectStore) -> None:
    """Add the discovery API to the platform app; DB, CurrentUser and own_project are its dependencies."""
    from orbis.platform.audit import user_actor

    def own_detection(session: Session, project: Project, detection_id: uuid.UUID) -> Detection:
        detection = session.get(Detection, detection_id)
        if detection is None or detection.project_id != project.id:
            raise HTTPException(404, "No such detection")
        return detection

    @app.put("/api/projects/{project_id}/source/github")
    def put_github_source(project_id: uuid.UUID, body: GitHubSourceIn, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        try:
            source = connect_github(session, project, body.installation_id, body.repository,
                                    actor=user_actor(user.id), created_by=user.id)
        except GitHubAppError as e:
            raise HTTPException(503 if "isn't configured" in str(e) else 422, str(e)) from None
        session.commit()
        return source_json(source)

    @app.put("/api/projects/{project_id}/source/zip")
    async def put_zip_source(project_id: uuid.UUID, request: Request, user: CurrentUser, session: DB):
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, f"Uploads are limited to {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_UPLOAD_BYTES:
                raise HTTPException(413, f"Uploads are limited to {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
            chunks.append(chunk)

        def save():
            project = own_project(session, user, project_id)
            try:
                source = upload_zip(session, store, project, b"".join(chunks), actor=user_actor(user.id),
                                    created_by=user.id)
            except SourceError as e:
                raise HTTPException(422, str(e)) from None
            session.commit()
            return source_json(source)

        return await run_in_threadpool(save)

    @app.get("/api/projects/{project_id}/source")
    def get_source(project_id: uuid.UUID, user: CurrentUser, session: DB):
        source = source_of(session, own_project(session, user, project_id).id)
        if source is None:
            raise HTTPException(404, "No repository connected yet")
        return source_json(source)

    @app.get("/api/projects/{project_id}/detections")
    def list_detections(project_id: uuid.UUID, user: CurrentUser, session: DB, run_id: uuid.UUID | None = None):
        return detections_by_service(session, own_project(session, user, project_id), run_id)

    @app.post("/api/projects/{project_id}/detections", status_code=201)
    def add_detection(project_id: uuid.UUID, body: AddedDetectionIn, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        try:
            detection, case = add(session, store, project, user, file=body.file, line=body.line,
                                  provider=body.provider, model=body.model, service=body.service, layer=body.layer,
                                  note=body.note)
        except ReviewError as e:
            raise HTTPException(422, str(e)) from None
        session.commit()
        return {"detection": detection_json(detection), "test_case": test_case_json(case)}

    @app.post("/api/projects/{project_id}/detections/{detection_id}/confirm")
    def confirm_detection(project_id: uuid.UUID, detection_id: uuid.UUID, user: CurrentUser, session: DB,
                          body: Annotated[NoteIn | None, Body()] = None):
        detection = own_detection(session, own_project(session, user, project_id), detection_id)
        confirm(session, detection, user, body.note if body else None)
        session.commit()
        return {"detection": detection_json(detection)}

    @app.post("/api/projects/{project_id}/detections/{detection_id}/correct")
    def correct_detection(project_id: uuid.UUID, detection_id: uuid.UUID, body: CorrectionIn, user: CurrentUser,
                          session: DB):
        detection = own_detection(session, own_project(session, user, project_id), detection_id)
        changes = body.model_dump(exclude_unset=True, exclude={"reject", "note"})
        try:
            case = correct(session, store, detection, user, reject=body.reject, changes=changes, note=body.note)
        except ReviewError as e:
            raise HTTPException(422, str(e)) from None
        session.commit()
        return {"detection": detection_json(detection), "test_case": test_case_json(case)}

    @app.get("/api/projects/{project_id}/detector-test-cases")
    def list_test_cases(project_id: uuid.UUID, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        rows = session.scalars(select(DetectorTestCase).where(DetectorTestCase.project_id == project.id)
                               .order_by(DetectorTestCase.created_at)).all()
        return {"test_cases": [test_case_json(c) for c in rows]}
