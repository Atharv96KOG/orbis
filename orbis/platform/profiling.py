"""
Stage 2: the Profiled stage, the traffic fingerprint (milestone M2).

Real request volume, token counts, latency and arrival shape, read from
telemetry the system already emits. No new instrumentation:

  - provider admin APIs, with a read-only admin key stored as a credential of
    kind openai_admin_key or anthropic_admin_key: 30 days of usage and cost
  - uploaded evidence: usage/cost exports (usage_export), gateway logs
    (gateway_logs), OTel traces (otel_traces)

The run pins its inputs when it's created: every live evidence file of those
kinds (`evidence:<id>`) and every admin key it will use (`credential:<id>`).
The worker parses them (orbis.traffic), pulls the admin APIs (every raw
response kept as a run artifact, every key use audit-logged), fuses it all into
one fingerprint per route, and matches the routes to Discovered's call sites.

A system with no traffic yet still gets a run: its routes say "no traffic
measured", carry prior shapes labeled T0, and have no volume, rather than an
invented one. The stage never refuses for lack of data.

Artifacts: fingerprints.json (see orbis/traffic/types.py), plus admin/*.json,
the raw admin API responses. Headline: monthly requests and tokens summed over
the routes with volume, measured spend if any, and the largest route's
peak/mean and arrival CV.

  GET /api/projects/{id}/fingerprints   the current Profiled run's fingerprints.json, with its run
"""
# No `from __future__ import annotations` here: FastAPI resolves the route dependencies (DB, CurrentUser, defined
# inside create_app) from live annotations.
import hashlib
import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.orm import Session

from orbis.detect.model import Layer
from orbis.platform import credentials, evidence, stages
from orbis.platform.db import utcnow
from orbis.platform.jobs import _redact
from orbis.platform.models import (
    Credential,
    Detection,
    DetectionStatus,
    EvidenceKind,
    Project,
    Stage,
    StageRun,
)
from orbis.platform.objectstore import ObjectStore, run_key
from orbis.platform.provenance import Value, derive
from orbis.platform.settings import Settings
from orbis.traffic import admin, fit
from orbis.traffic.fingerprint import DetectionRef, fuse
from orbis.traffic.gateway import parse_gateway
from orbis.traffic.otel import parse_otel
from orbis.traffic.records import ParseReport
from orbis.traffic.usage import parse_usage

FINGERPRINTS = "fingerprints.json"
KINDS = (EvidenceKind.GATEWAY_LOGS, EvidenceKind.USAGE_EXPORT, EvidenceKind.OTEL_TRACES)
CREDENTIAL = "credential:"

_config: dict[str, Any] = {"keys": credentials.KeyRing(()), "fetch": admin.urllib_fetch}


def configure(settings: Settings) -> None:
    """The credential keys that open admin keys (the HTTP fetch stays urllib unless a test swaps it)."""
    _config["keys"] = credentials.KeyRing(settings.credential_keys)


def admin_credentials(session: Session, project: Project) -> list[Credential]:
    """The live admin keys this project may use: the org's, or the project's own."""
    rows = session.scalars(select(Credential).where(
        Credential.org_id == project.org_id, Credential.kind.in_(list(admin.KINDS)),
        Credential.revoked_at.is_(None)).order_by(Credential.created_at)).all()
    return [c for c in rows if c.project_id in (None, project.id)]


@stages.preparer(Stage.PROFILED)
def _prepare(session: Session, project: Project, commit_sha: str | None, params: dict) -> tuple[str | None, list[str]]:
    pinned = evidence.pin(session, project.id, KINDS)
    return commit_sha, pinned + [f"{CREDENTIAL}{c.id}" for c in admin_credentials(session, project)]


def _detections(session: Session, run: StageRun | None) -> list[DetectionRef]:
    if run is None:
        return []
    rows = session.scalars(select(Detection).where(
        Detection.stage_run_id == run.id, Detection.layer == Layer.CALL_SITE,
        Detection.status != DetectionStatus.REJECTED).order_by(Detection.file, Detection.line)).all()
    return [DetectionRef(str(d.id), d.effective["provider"], d.effective["model"], d.effective["service"],
                         tuple(d.usage or ())) for d in rows]


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


@stages.executor(Stage.PROFILED)
def _profile(ctx: stages.StageContext) -> stages.StageResult:
    session, run, project, store = ctx.session, ctx.run, ctx.project, ctx.store
    if store is None:
        raise RuntimeError("profiling needs an object store")
    now = utcnow()
    requests, buckets, reports = [], [], []
    gateway_sources: set[str] = set()
    retrieved_at: dict[str, datetime] = {}
    artifacts: list[str] = []

    for row, data in evidence.pinned(session, store, run, KINDS):
        source = f"evidence:{row.id}"
        retrieved_at[source] = _aware(row.created_at)
        if row.kind is EvidenceKind.GATEWAY_LOGS:
            records, report = parse_gateway(data, source=source, name=row.name)
            requests += records
            gateway_sources.add(source)
        elif row.kind is EvidenceKind.OTEL_TRACES:
            records, report = parse_otel(data, source=source, name=row.name)
            requests += records
        else:
            rows, report = parse_usage(data, source=source, name=row.name)
            buckets += rows
        reports.append(report.to_dict() | {"kind": row.kind.value})
        ctx.job.event(f"{row.name}: {report.records} records, {report.rejected} rejected", kind=row.kind.value)

    seen_pages: set[str] = set()
    for snapshot_id in run.snapshot_ids:
        if not snapshot_id.startswith(CREDENTIAL):
            continue
        credential = session.get(Credential, uuid.UUID(snapshot_id[len(CREDENTIAL):]))
        provider = admin.KINDS.get(credential.kind) if credential else None
        label = f"{credential.kind} {credential.name}" if credential else snapshot_id
        try:
            if provider is None:
                raise admin.AdminAPIError("the credential is gone or isn't an admin key")
            with Session(session.get_bind()) as audit_session:  # use() commits its audit row on its own
                secret = credentials.use(audit_session, _config["keys"], credential.id, org_id=project.org_id,
                                         actor=f"worker:{ctx.job.worker_id}",
                                         purpose=f"pull {provider} usage and costs for run {run.id}")
            pulled = admin.pull(provider, secret, now=now, fetch=_config["fetch"])
        except (admin.AdminAPIError, credentials.CredentialError) as e:
            report = ParseReport(source=snapshot_id, name=label, format="admin_api")
            report.error = _redact(str(e))
            reports.append(report.to_dict() | {"kind": "admin_api"})
            ctx.job.event(f"{label}: {report.error}", kind="admin_api")
            continue
        for page in pulled:
            digest = hashlib.sha256(page.data).hexdigest()
            if digest in seen_pages:  # two keys onto the same org return the same pages: count them once
                continue
            seen_pages.add(digest)
            key = run_key(project.id, run.id, f"admin/{credential.id}/{page.name}")
            store.put(key, page.data)
            artifacts.append(key)
            source = f"admin:{provider}:{credential.id}:{page.name}"
            retrieved_at[source] = now
            rows, report = parse_usage(page.data, source=source, name=page.name)
            buckets += rows
            reports.append(report.to_dict() | {"kind": "admin_api", "url": page.url, "artifact": key})
        ctx.job.event(f"{label}: {len(pulled)} pages pulled", kind="admin_api")

    result = fuse(requests=requests, gateway_sources=gateway_sources, buckets=buckets,
                  detections=_detections(session, ctx.upstream.get(Stage.DISCOVERED)), retrieved_at=retrieved_at,
                  now=now)
    routes, sample_artifacts = _store_samples(store, project, run, result["routes"], result["route_samples"])
    document = {
        "generated_at": now.isoformat(), "window_s": fit.DEFAULT_WINDOW_S,
        "thresholds": {"min_window_requests": fit.MIN_WINDOW_REQUESTS, "min_fit_windows": fit.MIN_FIT_WINDOWS,
                       "min_size_samples": fit.MIN_SIZE_SAMPLES, "min_rate_requests": fit.MIN_RATE_REQUESTS,
                       "min_rate_days": fit.MIN_RATE_DAYS, "min_volume_days": fit.MIN_VOLUME_DAYS},
        "sources": reports, "routes": [r.to_dict() for r in routes], "unmatched": result["unmatched"],
        "unattributed_spend": result["unattributed_spend"],
        "no_traffic": not any(r.has_volume for r in routes),
    }
    key = run_key(project.id, run.id, FINGERPRINTS)
    store.put(key, json.dumps(document, indent=2).encode())
    ctx.job.event(f"{len(routes)} routes, {sum(r.has_volume for r in routes)} with measured traffic")
    return stages.StageResult(artifacts=[key, *artifacts, *sample_artifacts], headline=headline(routes))


def _store_samples(store: ObjectStore, project: Project, run: StageRun, routes: list,
                   route_samples: list[list]) -> tuple[list, list[str]]:
    """Stores each route's request sample (3.2 of the Stage 5/6 brief) as its own JSONL artifact -- token counts
    and timestamps only, never prompt content -- and returns the routes patched with `sample_key`/`sample_n`,
    alongside the list of artifact keys written."""
    patched, artifacts = [], []
    for route, sample in zip(routes, route_samples, strict=True):
        if sample:
            slug = hashlib.sha256(f"{route.provider}|{route.model}|{route.service}".encode()).hexdigest()[:12]
            key = run_key(project.id, run.id, f"request_sample.{slug}.jsonl")
            lines = "\n".join(json.dumps({"ts": r.ts.isoformat(), "input_tokens": r.input_tokens,
                                         "output_tokens": r.output_tokens,
                                         "cached_input_tokens": r.cached_input_tokens,
                                         "streamed": r.ttft_ms is not None}) for r in sample)
            store.put(key, lines.encode())
            artifacts.append(key)
            route = replace(route, sample_key=key, sample_n=len(sample))
        patched.append(route)
    return patched, artifacts


def headline(routes) -> dict[str, Value]:
    """Monthly volume and spend summed over the routes that have them; the largest route's peak/mean and CV."""
    out: dict[str, Value] = {}
    for name in ("requests_per_month", "input_tokens_per_month", "output_tokens_per_month", "spend_usd_per_month"):
        values = [getattr(r, name) for r in routes if getattr(r, name) is not None]
        if len(values) == 1:
            out[name] = values[0]
        elif values:
            out[name] = derive(sum(v.amount for v in values), values, source=f"orbis.traffic: {name} summed over "
                               f"{len(values)} routes")
    largest = max((r for r in routes if r.has_volume), key=lambda r: r.requests_per_month.amount, default=None)
    if largest is not None:
        for name in ("peak_to_mean", "arrival_cv"):
            if getattr(largest, name) is not None:
                out[name] = getattr(largest, name)
    return out


def fingerprints_view(session: Session, store: ObjectStore, project: Project) -> dict[str, Any]:
    run = stages.shown_run(session, project.id, Stage.PROFILED)
    key = next((k for k in (run.artifacts if run else []) if k.endswith("/" + FINGERPRINTS)), None)
    document = json.loads(store.get(key)) if key and store.exists(key) else \
        {"routes": [], "sources": [], "unmatched": {}, "no_traffic": True}
    return {"run": {"id": str(run.id), "stale": run.stale_at is not None, "stale_reason": run.stale_reason,
                    "finished_at": run.finished_at.isoformat() if run.finished_at else None} if run else None,
            **document}


def register_routes(app: FastAPI, *, DB, CurrentUser, own_project, store: ObjectStore, **_: Any) -> None:
    @app.get("/api/projects/{project_id}/fingerprints")
    def get_fingerprints(project_id: uuid.UUID, user: CurrentUser, session: DB):
        return fingerprints_view(session, store, own_project(session, user, project_id))
