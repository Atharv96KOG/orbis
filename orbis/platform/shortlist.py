"""
Stage 4: the Shortlisted and Locked stages (milestone M4).

Shortlisted narrows every cloud, every accelerator and every way to pay --
rent, reserve, spot, serverless, buy, or a managed per-token endpoint -- to a
handful of candidates per workload (orbis.economics.shortlist), beside "stay
on the API". Still free, still zero GPU-hours. Its gate is ROI-assessed's
verdict: nobody sees hardware options until the traffic says hardware is
worth discussing, unless a person overrides that with a reason (recorded in
the run's params).

Workloads are the frontier routes of the fingerprint, pooled by the capability
class of their model: routes that would move to the same open models share
their replicas. Prices are the latest snapshots, pinned when the run is
created, and every price on a candidate carries its source, snapshot and age.

Locked is the decision. A person picks one candidate (params.candidate_id),
and the run writes a signed record of exactly what was decided: the candidate,
the shortlist run it came from, the fingerprint, the assumptions and the price
snapshots behind it, who locked it and when. It scopes everything after it.
The signature is HMAC-SHA256 over the record's canonical JSON, with a key
derived from the credential key (or, without one, a key generated once and
kept in the object store), so a record that's been edited no longer verifies.

  GET /api/projects/{id}/shortlist   the current Shortlisted run's shortlist.json
  GET /api/projects/{id}/lock        the current lock, and whether its signature verifies
"""
# No `from __future__ import annotations` here: FastAPI resolves the app's dependency aliases (DB, CurrentUser) in
# register_routes from live annotations.
import base64
import hashlib
import hmac
import json
import os
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.orm import Session

from orbis.catalog.open_models import capability_class
from orbis.catalog.reconcile import price_for
from orbis.economics import shortlist as economics
from orbis.economics.workload import from_routes
from orbis.platform import requirements, roi, stages
from orbis.platform.models import DecisionLock, Project, Stage, StageRun
from orbis.platform.objectstore import ObjectStore, object_store, run_key
from orbis.platform.provenance import Method, Tier, Value
from orbis.platform.settings import Settings
from orbis.platform.version import code_version

SHORTLIST = "shortlist.json"
LOCK = "lock.json"
LOCK_KEY = "keys/decision-lock.key"
CANDIDATE = "candidate_id"

_config: dict[str, Any] = {"store": None, "credential_keys": ()}


def configure(settings: Settings) -> None:
    _config.update(store=object_store(settings.object_store), credential_keys=settings.credential_keys)


def _store(fallback: ObjectStore | None = None) -> ObjectStore:
    store = fallback or _config["store"]
    if store is None:
        raise RuntimeError("shortlist isn't configured: call orbis.platform.shortlist.configure(settings)")
    return store


# --- Shortlisted --------------------------------------------------------------------------

@stages.preparer(Stage.SHORTLISTED)
def _prepare_shortlist(session: Session, project: Project, commit_sha: str | None,
                       params: dict) -> tuple[str | None, list[str]]:
    reason = str(params.get(roi.OVERRIDE) or "").strip()
    if params.get(roi.OVERRIDE) is not None and not reason:
        raise stages.StageNotReady("an override needs a reason")
    return commit_sha, roi.pin_inputs(session, project)


def workloads(routes) -> dict[str, list]:
    """Frontier routes with volume, pooled by the capability class of their frontier model."""
    groups: dict[str, list] = defaultdict(list)
    for r in roi.frontier_routes(routes):
        cls, _ = capability_class(r.model)
        if cls in ("embedding", "other") or not r.has_volume:
            continue  # a route with no measured traffic can't size hardware; it would blank its whole class
        groups[cls].append(r)
    return dict(groups)


@stages.executor(Stage.SHORTLISTED)
def _shortlist(ctx: stages.StageContext) -> stages.StageResult:
    store = _store(ctx.store)
    now = datetime.now(UTC)
    inputs = roi.load_inputs(ctx.session, store, ctx.run, ctx.upstream.get(Stage.PROFILED), now)
    result = build_shortlist(inputs, now)
    override = str((ctx.run.params or {}).get(roi.OVERRIDE) or "").strip()
    roi_run = ctx.upstream.get(Stage.ROI_ASSESSED)
    roi_result = roi.artifact(store, roi_run, roi.ROI) if roi_run else None
    result["gate"] = {"roi_verdict": roi_result.get("verdict") if roi_result else None,
                      "roi_run_id": str(roi_run.id) if roi_run else None, "override_reason": override or None}
    key = run_key(ctx.project.id, ctx.run.id, SHORTLIST)
    store.put(key, roi.dump(result))
    ctx.job.event(f"{sum(len(g['candidates']) for g in result['groups'])} candidates in {len(result['groups'])} "
                  "workloads")
    return stages.StageResult(artifacts=[key], headline=shortlist_headline(result, now))


def build_shortlist(inputs: "roi.EconomicInputs", now: datetime) -> dict[str, Any]:
    groups = []
    for cls, routes in sorted(workloads(inputs.routes).items()):
        w = from_routes(f"{cls}-class traffic ({len(routes)} route{'s' if len(routes) > 1 else ''})", routes)
        lead = max(routes, key=lambda r: r.requests_per_month.amount if r.requests_per_month else 0)
        price, note = price_for(inputs.reconciled, lead.provider, lead.model)
        # staying on the API: every route at its own model's price, the same numbers ROI-assessed shows
        route_prices = [price_for(inputs.reconciled, r.provider, r.model)[0] for r in w.routes]
        out = economics.build(w, lead.model, price, inputs.offers, inputs.endpoints, inputs.assumptions, now,
                              sigmas=inputs.sigmas, route_prices=route_prices)
        out["routes"] = [{"provider": r.provider, "model": r.model, "service": r.service, "tier": r.tier.value,
                         "has_volume": r.has_volume, "sample_key": r.sample_key, "sample_n": r.sample_n}
                         for r in routes]
        # Stage 5/6's performance requirements (3.1 of the Stage 5/6 brief): prefilled defaults the customer
        # confirms or edits before Lock accepts a decision for this workload (see _prepare_lock below).
        out["performance_requirements"] = requirements.default_requirements(routes, out["traffic"], out["usage"],
                                                                             inputs.assumptions)
        out["price_note"] = note
        if len(routes) > 1:
            out["notes"].append("staying on the API is each route at its own model's price, as in ROI-assessed; "
                                f"the alternatives are matched to {lead.model}, the busiest")
        groups.append(out)
    unsized = [roi.route_name(r) for r in roi.frontier_routes(inputs.routes) if not r.has_volume]
    notes = list(inputs.notes)
    if unsized:
        notes.append(f"left out for lack of measured traffic (add a usage export to include them): {', '.join(unsized)}")
    return {"generated_at": now.isoformat(), "pre_registration": True, "groups": groups,
            "assumptions": inputs.assumptions.to_dict(), "price_snapshots": inputs.snapshots, "notes": notes}


def candidates(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["id"]: c | {"workload": g["workload"]} for g in result.get("groups", []) for c in g["candidates"]}


def shortlist_headline(result: dict[str, Any], now: datetime) -> dict[str, Value]:
    out: dict[str, Value] = {}
    best = [c for g in result["groups"] for c in g["candidates"][1:] if c.get("saving_vs_api_usd_per_month")]
    out["candidates"] = Value(sum(len(g["candidates"]) for g in result["groups"]), "candidates",
                              "orbis.economics.shortlist", now, Method.ESTIMATED, Tier.T0_PRIOR)
    if best:
        top = max(best, key=lambda c: c["saving_vs_api_usd_per_month"]["p50"])
        out["best_saving_usd_per_month_p50"] = Value(
            top["saving_vs_api_usd_per_month"]["p50"], "USD/month",
            f"orbis.economics.shortlist: {top['model']} on {top['provider']} ({top['acquisition']}), pre-registration",
            now, Method.ESTIMATED, Tier.T0_PRIOR)
    return out


# --- Locked -------------------------------------------------------------------------------

def _shortlist_result(session: Session, store: ObjectStore, project_id: uuid.UUID, *,
                      shown: bool = False) -> tuple[StageRun | None, dict]:
    """The current Shortlisted run and its result (shown=True: the latest success even if stale, for the view)."""
    run = (stages.shown_run if shown else stages.current_run)(session, project_id, Stage.SHORTLISTED)
    return run, (roi.artifact(store, run, SHORTLIST) or {}) if run else {}


@stages.preparer(Stage.LOCKED)
def _prepare_lock(session: Session, project: Project, commit_sha: str | None,
                  params: dict) -> tuple[str | None, list[str]]:
    candidate_id = str(params.get(CANDIDATE) or "").strip()
    if not candidate_id:
        raise stages.StageNotReady("pick the shortlist candidate to lock (params.candidate_id)")
    run, result = _shortlist_result(session, _store(), project.id)
    if candidate_id not in candidates(result):
        raise stages.StageNotReady(f"{candidate_id} isn't a candidate on the current shortlist")
    if "requirements" in params and not isinstance(params["requirements"], dict):
        raise stages.StageNotReady("params.requirements, if given, must be an object of confirmed/edited values")
    return commit_sha, list(run.snapshot_ids)


def _derive(root: bytes) -> tuple[bytes, str]:
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"orbis.decision-lock.v1").derive(root)
    return key, hashlib.sha256(key).hexdigest()[:16]


def _store_root(store: ObjectStore, *, create: bool) -> bytes | None:
    if not store.exists(LOCK_KEY):
        if not create:
            return None
        try:
            store.put(LOCK_KEY, base64.urlsafe_b64encode(os.urandom(32)))
        except FileExistsError:
            pass  # another process made it first
    return base64.urlsafe_b64decode(store.get(LOCK_KEY))


def signing_key(store: ObjectStore) -> tuple[bytes, str]:
    """(key, key id) that signs new locks: derived from the first credential key, else from a key generated once
    and kept in the object store."""
    keys = _config["credential_keys"]
    return _derive(base64.urlsafe_b64decode(keys[0]) if keys else _store_root(store, create=True))


def verification_keys(store: ObjectStore) -> dict[str, bytes]:
    """Every key a lock may have been signed with, by key id: each configured credential key (the first signs,
    the rest are kept through a rotation) and the generated store key, so rotating keys doesn't orphan old locks."""
    roots = [base64.urlsafe_b64decode(k) for k in _config["credential_keys"]]
    if (stored := _store_root(store, create=False)) is not None:
        roots.append(stored)
    return {key_id: key for key, key_id in map(_derive, roots)}


def canonical(record: dict[str, Any]) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sign(record: dict[str, Any], key: bytes) -> str:
    return hmac.new(key, canonical(record), hashlib.sha256).hexdigest()


@stages.executor(Stage.LOCKED)
def _lock(ctx: stages.StageContext) -> stages.StageResult:
    store = _store(ctx.store)
    shortlist_run = ctx.upstream[Stage.SHORTLISTED]
    result = roi.artifact(store, shortlist_run, SHORTLIST) or {}
    candidate_id = ctx.run.params[CANDIDATE]
    candidate = candidates(result).get(candidate_id)
    if candidate is None:
        raise ValueError(f"{candidate_id} isn't on shortlist run {shortlist_run.id}")
    now = datetime.now(UTC)
    group = next((g for g in result.get("groups", []) if g.get("workload") == candidate.get("workload")), {})
    # 3.1 of the Stage 5/6 brief: the confirmed/edited requirements if the person gave them, else the shortlist's
    # own prefilled defaults for this workload -- Stage 5/6 need them recorded on the lock either way.
    given = ctx.run.params.get("requirements")
    req = given if isinstance(given, dict) and given else group.get("performance_requirements", {})
    baseline = next((c for c in group.get("candidates", []) if c.get("kind") == "frontier_api"), None)
    record = roi.clean({
        "version": 1, "project": {"id": str(ctx.project.id), "name": ctx.project.name},
        "decision": candidate, "shortlist_run_id": str(shortlist_run.id),
        "upstream_run_ids": ctx.run.upstream_run_ids, "commit_sha": ctx.run.commit_sha,
        "assumptions": result.get("assumptions"), "price_snapshot_ids": sorted(ctx.run.snapshot_ids),
        "requirements": req, "routes": group.get("routes", []), "baseline": baseline,
        "pre_registration": True, "note": str(ctx.run.params.get("note") or "") or None,
        "locked_by": str(ctx.run.created_by) if ctx.run.created_by else None, "locked_at": now.isoformat(),
        "code_version": code_version(),
    })
    key, key_id = signing_key(store)
    signature = sign(record, key)
    ctx.session.add(DecisionLock(id=uuid.uuid4(), project_id=ctx.project.id, stage_run_id=ctx.run.id,
                                 shortlist_run_id=shortlist_run.id, candidate_id=candidate_id, record=record,
                                 signature=signature, key_id=key_id, locked_by=ctx.run.created_by))
    artifact_key = run_key(ctx.project.id, ctx.run.id, LOCK)
    store.put(artifact_key, roi.dump({"record": record, "signature": signature, "key_id": key_id,
                                      "algorithm": "HMAC-SHA256 over canonical JSON (sorted keys, compact)"}))
    ctx.job.event(f"locked {candidate['model']} on {candidate['provider']} ({candidate['acquisition']})")
    cost = candidate["cost_usd_per_month"]["total"]["p50"]
    headline = {} if cost is None else {"locked_cost_usd_per_month_p50": Value(
        cost, "USD/month", f"orbis.economics.shortlist candidate {candidate_id}, pre-registration", now,
        Method.ESTIMATED, Tier.T0_PRIOR)}
    return stages.StageResult(artifacts=[artifact_key], headline=headline)


def verify(lock: DecisionLock, store: ObjectStore) -> bool:
    key = verification_keys(store).get(lock.key_id)
    return key is not None and hmac.compare_digest(sign(lock.record, key), lock.signature)


def lock_view(session: Session, store: ObjectStore, project: Project) -> dict[str, Any]:
    run = stages.shown_run(session, project.id, Stage.LOCKED)
    lock = session.scalars(select(DecisionLock).where(DecisionLock.stage_run_id == run.id)).first() if run else None
    if lock is None:
        return {"lock": None}
    return {"lock": {"id": str(lock.id), "run_id": str(run.id), "candidate_id": lock.candidate_id,
                     "record": lock.record, "signature": lock.signature, "key_id": lock.key_id,
                     "verified": verify(lock, store), "created_at": lock.created_at.isoformat(),
                     "freshness": stages.stale_note(run)}}


# --- the API ------------------------------------------------------------------------------

def register_routes(app: FastAPI, *, DB, CurrentUser, own_project, store: ObjectStore, **_: Any) -> None:
    @app.get("/api/projects/{project_id}/shortlist")
    def get_shortlist(project_id: uuid.UUID, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        run, result = _shortlist_result(session, store, project.id, shown=True)
        if result:  # a quality check measured on the customer's prompts outranks the public prior: attach it
            from orbis.platform import quality
            measured = quality.latest(session, project.id)["results"]
            for group in result.get("groups", []):
                for c in group.get("candidates", []):
                    m = measured.get(quality.result_key(c.get("model", ""), group.get("frontier_model")))
                    if m and "win_rate" in m:  # only against the frontier model this group would replace
                        c["quality_measured"] = m
        return {"run_id": str(run.id) if run else None, "shortlist": result or None,
                "freshness": stages.stale_note(run)}

    @app.get("/api/projects/{project_id}/lock")
    def get_lock(project_id: uuid.UUID, user: CurrentUser, session: DB):
        return lock_view(session, store, own_project(session, user, project_id))
