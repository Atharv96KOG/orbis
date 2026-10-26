"""
Repository sources became several per project, fetched over HTTPS only (migration 0009).
M7-M8 add monitor, drift_check and alert (migration 0007), and the canary evidence kinds (0006).

The M0 tables: org, user, project, stage_run, job, job_event, credential, audit_log.
M1 adds repo_source, detection and detector_test_case (migration 0002).
M2-M4 add evidence, price_snapshot and decision_lock, and stage_run.params (migration 0003).

Later milestones add their own tables (price_observation, lock, ...) with their
own migrations. Every column type here works on SQLite and Postgres;
enums are stored as strings with a CHECK constraint.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    event,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from orbis.detect.model import Layer
from orbis.platform.db import Base, UTCDateTime, utcnow
from orbis.platform.provenance import ProvenanceError, Value


class Stage(StrEnum):
    """A project's stages, in order; each gates the next (see orbis.platform.stages)."""
    DISCOVERED = "discovered"
    PROFILED = "profiled"
    ROI_ASSESSED = "roi_assessed"
    SHORTLISTED = "shortlisted"
    LOCKED = "locked"
    REGISTERED = "registered"
    SIMULATED = "simulated"
    CANARIED = "canaried"
    MONITORED = "monitored"


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


def _enum(cls: type[StrEnum], name: str) -> Enum:
    return Enum(cls, name=name, native_enum=False, create_constraint=True, length=32,
                values_callable=lambda e: [m.value for m in e])


# SQLite autoincrements only an INTEGER primary key.
_SERIAL = BigInteger().with_variant(Integer, "sqlite")


class HeadlineValues(TypeDecorator):
    """A JSON map of name -> provenance Value. A bare number (or anything else) is refused."""

    impl = JSON
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return {}
        out = {}
        for name, v in value.items():
            if not isinstance(v, Value):
                raise ProvenanceError(f"headline {name!r} is a bare {type(v).__name__}, not a Value with provenance")
            out[name] = v.to_dict()
        return out

    def process_result_value(self, value, dialect):
        return {name: Value.from_dict(v) for name, v in (value or {}).items()}


class Org(Base):
    __tablename__ = "org"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class User(Base):
    __tablename__ = "user"
    __table_args__ = (UniqueConstraint("auth_provider", "auth_subject"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id"), index=True)
    email: Mapped[str] = mapped_column(String(320))
    name: Mapped[str] = mapped_column(String(200))
    auth_provider: Mapped[str] = mapped_column(String(32))  # github | google
    auth_subject: Mapped[str] = mapped_column(String(200))  # the provider's user id
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class Project(Base):
    __tablename__ = "project"
    __table_args__ = (UniqueConstraint("org_id", "name"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    repo_url: Mapped[str | None] = mapped_column(String(500))
    # The furthest stage with a current run, every stage before it current too; None before Discovered.
    stage: Mapped[Stage | None] = mapped_column(_enum(Stage, "project_stage"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class StageRun(Base):
    """One run of one stage. Its inputs are fixed when it's created, so the run can be regenerated."""

    __tablename__ = "stage_run"
    __table_args__ = (
        Index("ix_stage_run_project_stage", "project_id", "stage", "created_at"),
        # at most one queued or running run per stage of a project
        Index("uq_stage_run_active", "project_id", "stage", unique=True,
              sqlite_where=text("status IN ('queued', 'running')"),
              postgresql_where=text("status IN ('queued', 'running')")),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"))
    stage: Mapped[Stage] = mapped_column(_enum(Stage, "stage_run_stage"))
    status: Mapped[RunStatus] = mapped_column(_enum(RunStatus, "stage_run_status"), default=RunStatus.QUEUED)

    # inputs
    commit_sha: Mapped[str | None] = mapped_column(String(64))  # the customer repo's commit
    upstream_run_ids: Mapped[dict[str, str]] = mapped_column(JSON, default=dict)  # stage -> its current run then
    snapshot_ids: Mapped[list[str]] = mapped_column(JSON, default=list)  # evidence and price snapshots read
    params: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # what a person chose (a candidate to lock)
    code_version: Mapped[str] = mapped_column(String(100))  # the Orbis build that ran it

    # outputs
    artifacts: Mapped[list[str]] = mapped_column(JSON, default=list)  # object-store keys
    headline: Mapped[dict[str, Value]] = mapped_column(HeadlineValues, default=dict)
    error: Mapped[str | None] = mapped_column(Text)

    # set when an upstream stage re-ran after this one: its inputs are no longer current
    stale_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    stale_reason: Mapped[str | None] = mapped_column(Text)

    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("user.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class Job(Base):
    __tablename__ = "job"
    __table_args__ = (Index("ix_job_status_run_after", "status", "run_after"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(String(100))  # the registered handler (orbis.platform.jobs)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[JobStatus] = mapped_column(_enum(JobStatus, "job_status"), default=JobStatus.QUEUED)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    run_after: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    locked_by: Mapped[str | None] = mapped_column(String(200))  # the worker holding it
    locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime)  # its lease; renewed while it runs
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    project_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("project.id"), index=True)
    stage_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("stage_run.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class JobEvent(Base):
    __tablename__ = "job_event"

    id: Mapped[int] = mapped_column(_SERIAL, primary_key=True, autoincrement=True)
    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("job.id"), index=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    kind: Mapped[str] = mapped_column(String(32))  # queued | started | progress | retrying | succeeded | failed
    message: Mapped[str] = mapped_column(Text, default="")
    data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class Credential(Base):
    """A customer credential. Only ciphertext is stored (see orbis.platform.credentials)."""

    __tablename__ = "credential"
    __table_args__ = (UniqueConstraint("org_id", "name"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id"), index=True)
    project_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("project.id"))
    kind: Mapped[str] = mapped_column(String(64))  # e.g. openai_admin_key, aws_role
    name: Mapped[str] = mapped_column(String(200))
    scopes: Mapped[list[str]] = mapped_column(JSON, default=list)  # the read-only scopes it was granted
    key_id: Mapped[str] = mapped_column(String(16))  # fingerprint of the key that sealed it
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)  # AES-GCM nonce + sealed secret
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("user.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class AuditLog(Base):
    """Append-only: the ORM refuses to update or delete a row."""

    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_log_org_at", "org_id", "at"),)

    id: Mapped[int] = mapped_column(_SERIAL, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    org_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("org.id"))
    actor: Mapped[str] = mapped_column(String(200))  # user:<id>, worker:<id>, system
    action: Mapped[str] = mapped_column(String(64))  # credential.use, credential.create, auth.login, ...
    target_type: Mapped[str | None] = mapped_column(String(32))
    target_id: Mapped[str | None] = mapped_column(String(64))
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # never a secret


@event.listens_for(AuditLog, "before_update")
@event.listens_for(AuditLog, "before_delete")
def _audit_log_is_append_only(_mapper, _connection, target):
    raise PermissionError("audit_log is append-only")


# --- M1: repository access and detection ------------------------------------------------

class SourceKind(StrEnum):
    GITHUB = "github"  # through the read-only Orbis GitHub App
    GIT = "git"        # any HTTPS git host, with an access token the customer made for Orbis


class DetectionStatus(StrEnum):
    PROPOSED = "proposed"    # what the detectors found, not yet reviewed
    CONFIRMED = "confirmed"
    CORRECTED = "corrected"  # right place, wrong provider, model or service
    REJECTED = "rejected"    # not a real finding
    ADDED = "added"          # a person added what the detectors missed


class CorrectionAction(StrEnum):
    CORRECTED = "corrected"
    REJECTED = "rejected"
    ADDED = "added"


class RepoSource(Base):
    """A repository a project's code comes from (see orbis.platform.sources). A project has one or more; `name`
    is the repository's directory in a Discovery workspace, so every path Discovery reports starts with it."""

    __tablename__ = "repo_source"
    __table_args__ = (UniqueConstraint("project_id", "name"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    kind: Mapped[SourceKind] = mapped_column(_enum(SourceKind, "repo_source_kind"))
    url: Mapped[str] = mapped_column(String(500))  # https, never with credentials in it
    default_branch: Mapped[str | None] = mapped_column(String(200))
    github_installation_id: Mapped[int | None] = mapped_column(BigInteger)
    github_repository: Mapped[str | None] = mapped_column(String(200))  # owner/name
    credential_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("credential.id"))  # kind git: the token
    username: Mapped[str | None] = mapped_column(String(100))  # kind git: who the host takes the token from
    read_only: Mapped[str] = mapped_column(String(32))  # "enforced" (the App), "verified", "unverified" or "public"
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("user.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class Detection(Base):
    """One finding of a Discovered run, and its review. The detector's fields never change; a correction is
    recorded beside them, and `effective` is what a person settled on."""

    __tablename__ = "detection"
    __table_args__ = (Index("ix_detection_project_run", "project_id", "stage_run_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"))
    stage_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("stage_run.id"))
    layer: Mapped[Layer] = mapped_column(_enum(Layer, "detection_layer"))
    file: Mapped[str] = mapped_column(String(1000))
    line: Mapped[int] = mapped_column(Integer)
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(200))  # None: unresolved
    service: Mapped[str] = mapped_column(String(300))
    evidence: Mapped[list[str]] = mapped_column(JSON, default=list)
    confidence: Mapped[float] = mapped_column(Float)
    usage: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)  # how it's used (orbis.detect.usage)
    detector_version: Mapped[str | None] = mapped_column(String(100))  # the ruleset that found it; None if added
    status: Mapped[DetectionStatus] = mapped_column(_enum(DetectionStatus, "detection_status"),
                                                    default=DetectionStatus.PROPOSED)
    correction: Mapped[dict[str, Any] | None] = mapped_column(JSON)  # {provider, model, service} a person set
    note: Mapped[str | None] = mapped_column(Text)
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("user.id"))
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    @property
    def effective(self) -> dict[str, Any]:
        found = {"provider": self.provider, "model": self.model, "service": self.service}
        return found | (self.correction or {})


class DetectorTestCase(Base):
    """A correction, kept as a regression case for the detectors: at file:line of the source snapshot, the
    detector said `detected` and a person said `expected` (None: nothing should be detected there)."""

    __tablename__ = "detector_test_case"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"), index=True)
    detection_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("detection.id"))
    action: Mapped[CorrectionAction] = mapped_column(_enum(CorrectionAction, "detector_test_case_action"))
    layer: Mapped[Layer] = mapped_column(_enum(Layer, "detector_test_case_layer"))
    file: Mapped[str] = mapped_column(String(1000))
    line: Mapped[int] = mapped_column(Integer)
    expected: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    detected: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    snapshot_key: Mapped[str] = mapped_column(String(500))  # the scanned source, in the object store
    snapshot_sha256: Mapped[str] = mapped_column(String(64))
    commit_sha: Mapped[str | None] = mapped_column(String(64))
    detector_version: Mapped[str | None] = mapped_column(String(100))
    note: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("user.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


# --- M2-M4: evidence, price snapshots, locks ------------------------------------------

class EvidenceKind(StrEnum):
    """A file a customer hands Orbis, and the stage that reads it."""
    # Scan (Discovered): runtime evidence of who calls which provider, and infrastructure state
    OTEL_TRACES = "otel_traces"                    # OTLP JSON / JSONL spans (also read by Profiled, for GenAI spans)
    SERVICE_GRAPH = "service_graph"                # OTel service-graph metrics, Prometheus text
    DNS_LOGS = "dns_logs"                          # Route 53 Resolver query logs, CoreDNS logs
    EGRESS_LOGS = "egress_logs"                    # proxy / Envoy / Squid access logs
    TERRAFORM_JSON = "terraform_json"              # `terraform show -json` plan or state
    SERVICE_ALIASES = "service_aliases"            # JSON: IP, pod or host -> service name
    COST_ALLOCATION = "cost_allocation"            # JSON: the services the customer's cost allocation covers
    # Traffic fingerprint (Profiled)
    GATEWAY_LOGS = "gateway_logs"                  # per-request JSONL: LiteLLM, Helicone, Portkey, Langfuse, generic
    USAGE_EXPORT = "usage_export"                  # daily rollups: OpenAI / Anthropic usage and cost exports
    # Breakeven and shortlist (ROI-assessed, Shortlisted)
    ASSUMPTIONS = "assumptions"                    # JSON: the editable TCO assumptions
    CONTRACTED_RATES = "contracted_rates"          # JSON: negotiated per-token rates
    # Quality check (Shortlisted): sample prompts the customer chose to share for an eval on their own traffic
    EVAL_SAMPLES = "eval_samples"                  # JSONL: {"prompt" | "messages", "reference"?}
    # Canary (Canaried): what the customer measured while running the recommended configuration
    CANARY_REQUESTS = "canary_requests"            # JSONL: one row per request, arm = canary | holdout
    CANARY_BILL = "canary_bill"                    # JSON: the real infrastructure bill (FOCUS EffectiveCost) per period
    # Registration (Registered): the customer's benchmark of the locked model on the locked GPU
    REGISTRATION_RESULTS = "registration_results"  # `vllm bench serve` result files, from the Phase 5 kit


class Evidence(Base):
    """An uploaded evidence file. Content-addressed and never changed; removing one only hides it from new runs,
    so a run that read it can still be regenerated."""

    __tablename__ = "evidence"
    __table_args__ = (Index("ix_evidence_project_kind", "project_id", "kind"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"))
    kind: Mapped[EvidenceKind] = mapped_column(_enum(EvidenceKind, "evidence_kind"))
    name: Mapped[str] = mapped_column(String(300))  # the file name it was uploaded as
    key: Mapped[str] = mapped_column(String(500))  # object-store key
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(BigInteger)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("user.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    removed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class PriceSnapshot(Base):
    """One collection of one price source: the raw response as fetched (hashed, in the object store) and when.
    Parsing is deterministic, so a run that pinned a snapshot re-reads exactly the prices it priced with."""

    __tablename__ = "price_snapshot"
    __table_args__ = (Index("ix_price_snapshot_source_at", "source", "retrieved_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    source: Mapped[str] = mapped_column(String(64))  # litellm | openrouter | shadeform | aws | azure | seed:... (catalog)
    kind: Mapped[str] = mapped_column(String(32))  # frontier_prices | gpu_offers | managed_endpoints
    retrieved_at: Mapped[datetime] = mapped_column(UTCDateTime)  # when the source was read (a seed's own date)
    key: Mapped[str | None] = mapped_column(String(500))  # the raw bytes; None if the collection failed
    sha256: Mapped[str | None] = mapped_column(String(64))
    records: Mapped[int] = mapped_column(Integer, default=0)
    parser_version: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16))  # ok | failed
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class DecisionLock(Base):
    """The signed record of the shortlist candidate a person locked. It scopes everything after it."""

    __tablename__ = "decision_lock"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"), index=True)
    stage_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("stage_run.id"), unique=True)  # the Locked run
    shortlist_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("stage_run.id"))
    candidate_id: Mapped[str] = mapped_column(String(200))
    record: Mapped[dict[str, Any]] = mapped_column(JSON)  # what was decided, exactly as signed
    signature: Mapped[str] = mapped_column(String(128))  # HMAC-SHA256 of the canonical record, hex
    key_id: Mapped[str] = mapped_column(String(16))
    locked_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("user.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Monitor(Base):
    """A project's drift watch (Stage 8): what it compares against, how often, and whether T2 still stands. One per
    project; running Monitored again re-baselines it."""

    __tablename__ = "monitor"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"), unique=True)
    stage_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("stage_run.id"))  # the Monitored run that set it up
    baseline_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("stage_run.id"))  # the Profiled run it compares to
    enabled: Mapped[bool] = mapped_column(default=True)
    interval_hours: Mapped[float] = mapped_column(Float)
    cost_alert_pct: Mapped[float] = mapped_column(Float)  # cost moving more than this share raises an alert
    calibration_valid: Mapped[bool] = mapped_column(default=True)  # False: drift broke T2's exchangeability
    invalidated_reason: Mapped[str | None] = mapped_column(Text)
    invalidated_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    next_check_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class DriftCheck(Base):
    """One run of the watch: the signals against their noise floors, and whether the decision would change."""

    __tablename__ = "drift_check"
    __table_args__ = (Index("ix_drift_check_monitor_at", "monitor_id", "checked_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"), index=True)
    monitor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("monitor.id"))
    checked_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    status: Mapped[str] = mapped_column(String(24))  # checked | no_new_data | insufficient_data | failed
    material: Mapped[bool] = mapped_column(default=False)  # a statistically material shift
    decision_changes: Mapped[bool] = mapped_column(default=False)  # the recommendation, SLO or cost would change
    summary: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    result_key: Mapped[str | None] = mapped_column(String(500))  # the full check, in the object store


class Alert(Base):
    """Something the customer should look at, with a way back into the decision."""

    __tablename__ = "alert"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"), index=True)
    monitor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("monitor.id"))
    drift_check_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("drift_check.id"))
    kind: Mapped[str] = mapped_column(String(32))
    severity: Mapped[str] = mapped_column(String(16))  # info | warn | critical
    title: Mapped[str] = mapped_column(String(300))
    message: Mapped[str] = mapped_column(Text)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # the evidence behind it
    dedupe_key: Mapped[str] = mapped_column(String(200))  # the same finding isn't raised twice while it's open
    redecide_stage: Mapped[str | None] = mapped_column(String(32))  # the stage to run again to re-decide
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    acknowledged_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    acknowledged_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("user.id"))
    delivered_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # when the webhook took it
    delivery_error: Mapped[str | None] = mapped_column(Text)
