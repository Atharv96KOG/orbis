"""
Stage 3: the ROI-assessed stage, the breakeven gate (milestone M3).

Given the traffic fingerprint, is self-hosting worth considering at all? The
answer is an interval, labeled pre-registration, per frontier route and for
the project (orbis.economics.breakeven). It costs nothing to produce and it
gates everything after it: Shortlisted won't start while the verdict is "stay
on the API" (or there's no evidence to decide), unless a person overrides the
gate with a reason, which the Shortlisted run records.

Inputs, pinned when the run is created so it can be regenerated:
  - the current Profiled run's fingerprints (an upstream run)
  - the assumptions and contracted-rate evidence files
  - the latest snapshot of every price source (frontier list prices, GPU
    offers, managed endpoints), as price:<id> snapshot IDs

Current spend is measured where the fingerprint has it (a cost export); else
monthly tokens are priced at the customer's contracted rate, else at the
reconciled list price. A list price whose sources disagree goes to the review
list in roi.json and is sampled across its sources, never averaged.

  GET /api/projects/{id}/roi            the current run's roi.json
  GET /api/projects/{id}/assumptions    the effective TCO assumptions
  PUT /api/projects/{id}/assumptions    set them (stored as assumptions evidence)
"""
# No `from __future__ import annotations` here: FastAPI resolves the app's dependency aliases (DB, CurrentUser) in
# register_routes from live annotations.
import json
import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Body, FastAPI, HTTPException
from sqlalchemy.orm import Session

from orbis.catalog.contracted import parse_contracted
from orbis.catalog.distribution import price_distribution
from orbis.catalog.reconcile import price_for, reconcile
from orbis.catalog.types import (
    Acquisition,
    EndpointOffer,
    GpuOffer,
    ReconciledPrice,
    SnapshotKind,
)
from orbis.detect.model import FRONTIER, Provider
from orbis.economics import breakeven
from orbis.economics.assumptions import Assumptions, AssumptionsError, load_assumptions
from orbis.economics.workload import from_routes
from orbis.platform import evidence, pricing, stages
from orbis.platform.models import EvidenceKind, Project, Stage, StageRun
from orbis.platform.objectstore import ObjectStore, object_store, run_key
from orbis.platform.provenance import Method, Tier, Value, derive
from orbis.platform.settings import Settings
from orbis.traffic.types import RouteFingerprint

ROI = "roi.json"
PRICE_KINDS = (SnapshotKind.FRONTIER_PRICES, SnapshotKind.GPU_OFFERS, SnapshotKind.MANAGED_ENDPOINTS)
EVIDENCE_KINDS = (EvidenceKind.ASSUMPTIONS, EvidenceKind.CONTRACTED_RATES)
CLOSED = ("stay_on_api", "insufficient_evidence", "not_assessed")
OVERRIDE = "override_reason"
MAX_SIGMA = 0.35  # the widest rent-price volatility a measured spread may set

_config: dict[str, Any] = {"store": None}


def configure(settings: Settings) -> None:
    _config["store"] = object_store(settings.object_store)


def _store(fallback: ObjectStore | None = None) -> ObjectStore:
    store = fallback or _config["store"]
    if store is None:
        raise RuntimeError("roi isn't configured: call orbis.platform.roi.configure(settings)")
    return store


# --- inputs shared with Shortlisted ---------------------------------------------------

@dataclass
class EconomicInputs:
    routes: list[RouteFingerprint]
    assumptions: Assumptions
    reconciled: list[ReconciledPrice]
    offers: list[GpuOffer]
    endpoints: list[EndpointOffer]
    sigmas: dict[tuple[str, Acquisition], float]
    snapshots: list[dict[str, Any]]
    contracted: int
    notes: list[str]


def artifact(store: ObjectStore, run: StageRun | None, name: str) -> dict[str, Any] | None:
    if run is None:
        return None
    key = next((k for k in run.artifacts if k.endswith("/" + name)), None)
    return json.loads(store.get(key)) if key else None


def pin_inputs(session: Session, project: Project) -> list[str]:
    return evidence.pin(session, project.id, EVIDENCE_KINDS) + pricing.pin(session, _store(), PRICE_KINDS)


def latest_assumptions(session: Session, store: ObjectStore, rows: list) -> Assumptions:
    """The newest assumptions file among `rows` (evidence, bytes), or the defaults."""
    files = [(row, data) for row, data in rows if row.kind is EvidenceKind.ASSUMPTIONS]
    if not files:
        return Assumptions()
    row, data = max(files, key=lambda f: f[0].created_at)
    return load_assumptions(data, source=f"assumptions evidence {row.name} ({row.id})",
                            loaded_at=row.created_at.replace(tzinfo=row.created_at.tzinfo or UTC))


def load_inputs(session: Session, store: ObjectStore, run: StageRun, profiled: StageRun | None,
                now: datetime) -> EconomicInputs:
    notes: list[str] = []
    fingerprints = artifact(store, profiled, "fingerprints.json") or {"routes": []}
    routes = [RouteFingerprint.from_dict(r) for r in fingerprints.get("routes", [])]
    rows = evidence.pinned(session, store, run, EVIDENCE_KINDS)
    assumptions = latest_assumptions(session, store, rows)
    contracted = []
    for row, data in rows:
        if row.kind is EvidenceKind.CONTRACTED_RATES:
            contracted += parse_contracted(data, evidence_id=f"{evidence.PREFIX}{row.id}",
                                           retrieved_at=row.created_at.replace(tzinfo=row.created_at.tzinfo or UTC))
    catalog = pricing.load_all(session, store, run.snapshot_ids)  # each pinned snapshot parsed once
    frontier = catalog[SnapshotKind.FRONTIER_PRICES]
    offers = catalog[SnapshotKind.GPU_OFFERS]
    endpoints = catalog[SnapshotKind.MANAGED_ENDPOINTS]
    # How far a rent price may move over the horizon, from the neocloud market's spread for the device. The spread
    # across providers overstates one provider's drift (and hyperscaler list prices barely move), so it's capped.
    sigmas: dict[tuple[str, Acquisition], float] = {}
    for gpu, acquisition in {(o.gpu, o.acquisition) for o in offers if o.vendor_kind.value == "neocloud"}:
        market = [o for o in offers if o.vendor_kind.value == "neocloud"]
        dist = price_distribution(market, gpu, acquisition)
        if dist and dist.n >= 3 and dist.p50 > 0 and dist.p90 > dist.p50:
            sigmas[(gpu, acquisition)] = min(math.log(dist.p90 / dist.p50) / 1.2816, MAX_SIGMA)
    snapshots = []
    for sid in run.snapshot_ids:
        if sid.startswith(pricing.PREFIX):
            from orbis.platform.models import PriceSnapshot
            row = session.get(PriceSnapshot, uuid.UUID(sid[len(pricing.PREFIX):]))
            if row is not None:
                snapshots.append(pricing.snapshot_json(row, now))
    stale = [s["source"] for s in snapshots if s.get("stale")]
    if stale:
        notes.append(f"prices older than {pricing.MAX_AGE_DAYS} days, flagged stale: {', '.join(sorted(stale))}")
    if not offers:
        notes.append("no GPU offers in the pinned price snapshots: refresh prices (POST /api/prices/refresh)")
    return EconomicInputs(routes, assumptions, reconcile([*frontier, *contracted]), offers, endpoints, sigmas,
                          snapshots, len(contracted), notes)


def frontier_routes(routes: list[RouteFingerprint]) -> list[RouteFingerprint]:
    return [r for r in routes if r.provider in {p.value for p in FRONTIER}]


def route_name(r: RouteFingerprint) -> str:
    return f"{r.service or 'all services'}: {Provider(r.provider).value}/{r.model}"


# --- the stage --------------------------------------------------------------------------

@stages.preparer(Stage.ROI_ASSESSED)
def _prepare(session: Session, project: Project, commit_sha: str | None, params: dict) -> tuple[str | None, list[str]]:
    return commit_sha, pin_inputs(session, project)


@stages.executor(Stage.ROI_ASSESSED)
def _assess(ctx: stages.StageContext) -> stages.StageResult:
    store = _store(ctx.store)
    now = datetime.now(UTC)
    inputs = load_inputs(ctx.session, store, ctx.run, ctx.upstream.get(Stage.PROFILED), now)
    result = assess_project(inputs, now)
    key = run_key(ctx.project.id, ctx.run.id, ROI)
    store.put(key, dump(result))
    ctx.job.event(f"verdict: {result['verdict']}", routes=len(result["routes"]))
    return stages.StageResult(artifacts=[key], headline=headline(result, inputs, now))


def clean(o: Any) -> Any:
    """`o` with every non-finite float as null: JSON has no NaN, and a browser refuses a file with one."""
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    return o


def dump(o: Any) -> bytes:
    return json.dumps(clean(o), indent=2, allow_nan=False).encode()


def assess_project(inputs: EconomicInputs, now: datetime) -> dict[str, Any]:
    routes = frontier_routes(inputs.routes)
    assessments = []
    used = {(r.provider, r.model) for r in routes}  # only the conflicts that touch a model this project runs
    reviews = [r.to_dict() for r in inputs.reconciled if r.status.value == "conflict" and (r.provider, r.model) in used]
    for r in routes:
        price, price_note = price_for(inputs.reconciled, r.provider, r.model)
        a = breakeven.assess(from_routes(route_name(r), [r]), r.model, price, inputs.offers, inputs.endpoints,
                             inputs.assumptions, sigmas=inputs.sigmas)
        out = a.to_dict() | {"route": {"provider": r.provider, "model": r.model, "service": r.service,
                                       "tier": r.tier.value, "detection_ids": list(r.detection_ids)},
                             "price": price.to_dict() if price else None, "price_note": price_note}
        assessments.append(out)
    verdict, reason = project_verdict(assessments, bool(routes))
    return {
        "generated_at": now.isoformat(), "pre_registration": True, "verdict": verdict, "reason": reason,
        "gate": {"open": verdict not in CLOSED, "override": OVERRIDE},
        "totals": totals(assessments), "routes": assessments,
        "self_hosted_routes": [route_name(r) for r in inputs.routes if r not in routes],
        "price_review": reviews, "contracted_rates": inputs.contracted,
        "assumptions": inputs.assumptions.to_dict(), "price_snapshots": inputs.snapshots, "notes": inputs.notes,
    }


def project_verdict(assessments: list[dict[str, Any]], any_frontier: bool) -> tuple[str, str]:
    if not any_frontier:
        return "not_assessed", "the traffic fingerprint has no frontier API routes to assess"
    verdicts = [a["verdict"] for a in assessments]
    worth = [a for a in assessments if a["verdict"] == "evaluate_alternatives"]
    if worth:
        names = ", ".join(a["name"] for a in worth[:3])
        return "evaluate_alternatives", f"{len(worth)} of {len(verdicts)} routes would save money materially ({names})"
    if "inconclusive" in verdicts:
        return "inconclusive", "the evidence doesn't decide it yet: see each route's cheapest experiment"
    if all(v in ("insufficient_evidence", "not_assessed") for v in verdicts):
        return "insufficient_evidence", "no route has the measured volume and price a breakeven needs"
    return "stay_on_api", "for every assessed route, staying on the API is the cheaper answer"


def totals(assessments: list[dict[str, Any]]) -> dict[str, Any]:
    """Project-level sums of the per-route p50s (sums of medians, not the median of a sum: indicative)."""
    api = [a["api_cost_usd_per_month"]["p50"] for a in assessments if a.get("api_cost_usd_per_month")]
    saving = [a["savings_usd_per_month"]["p50"] for a in assessments
              if a.get("savings_usd_per_month") and a["verdict"] == "evaluate_alternatives"]
    return {"api_usd_per_month_p50": round(sum(api), 2) if api else None,
            "saving_usd_per_month_p50": round(sum(saving), 2) if saving else 0.0,
            "routes_assessed": len(api), "routes": len(assessments)}


def headline(result: dict[str, Any], inputs: EconomicInputs, now: datetime) -> dict[str, Value]:
    """The run's headline numbers, each with provenance: current spend derived from the routes' volumes and
    prices; the saving (T0: priced on a roofline, before any registration run)."""
    out: dict[str, Value] = {}
    vols = [r.requests_per_month for r in frontier_routes(inputs.routes) if r.requests_per_month]
    t = result["totals"]
    if t["api_usd_per_month_p50"] is not None and vols:
        out["api_spend_usd_per_month"] = derive(t["api_usd_per_month_p50"], vols, source="orbis.economics.breakeven:"
                                                "api_cost (measured spend, else tokens x reconciled price)",
                                                unit="USD/month")
        out["saving_usd_per_month_p50"] = Value(t["saving_usd_per_month_p50"], "USD/month",
                                                "orbis.economics.breakeven: p50 of paired Monte Carlo savings, "
                                                "pre-registration", now, Method.ESTIMATED, Tier.T0_PRIOR)
    biggest = max((a for a in result["routes"] if a.get("tokens_per_day")), key=lambda a: a["tokens_per_day"],
                  default=None)
    if biggest and biggest["breakeven_tokens_per_day"].get("p50"):
        out["breakeven_tokens_per_day_p50"] = Value(biggest["breakeven_tokens_per_day"]["p50"], "tokens/day",
                                                    f"orbis.economics.breakeven ({biggest['name']})", now,
                                                    Method.ESTIMATED, Tier.T0_PRIOR)
        out["current_tokens_per_day"] = derive(biggest["tokens_per_day"], vols, source="orbis.traffic fingerprint",
                                               unit="tokens/day")
    return out


@stages.gate(Stage.SHORTLISTED, override=OVERRIDE)
def _gate(session: Session, project_id: uuid.UUID) -> str | None:
    run = stages.current_run(session, project_id, Stage.ROI_ASSESSED)
    result = artifact(_store(), run, ROI) if run else None
    if result is None or result.get("verdict") not in CLOSED:
        return None
    label = {"stay_on_api": "says stay on the API", "insufficient_evidence": "doesn't have the evidence to decide",
             "not_assessed": "found nothing to assess"}[result["verdict"]]
    return f"ROI-assessed {label}: {result.get('reason', '')}"


def save_assumptions(session: Session, store: ObjectStore, project: Project, user, body: dict[str, Any]):
    """Validate `body` as the project's assumptions overrides and store it as the newest assumptions evidence,
    retiring the others from new runs (runs that read them keep them). Returns (evidence row, Assumptions)."""
    from orbis.platform.audit import user_actor
    data = json.dumps(body, sort_keys=True).encode()
    assumptions = load_assumptions(data)
    row = evidence.store_evidence(session, store, project, EvidenceKind.ASSUMPTIONS, "assumptions.json", data,
                                  actor=user_actor(user.id), created_by=user.id)
    session.flush()
    # What was just saved is the assumptions now: retire the others from new runs. Without this, saving an earlier
    # set again would return its old row and the newest would still win.
    for other in evidence.live(session, project.id, [EvidenceKind.ASSUMPTIONS]):
        if other.id != row.id:
            evidence.remove_evidence(session, project, other.id, actor=user_actor(user.id))
    return row, assumptions


# --- the API ------------------------------------------------------------------------------

def register_routes(app: FastAPI, *, DB, CurrentUser, own_project, store: ObjectStore, **_: Any) -> None:

    @app.get("/api/projects/{project_id}/roi")
    def get_roi(project_id: uuid.UUID, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        run = stages.shown_run(session, project.id, Stage.ROI_ASSESSED)
        return {"run_id": str(run.id) if run else None, "roi": artifact(store, run, ROI) if run else None,
                "freshness": stages.stale_note(run)}

    @app.get("/api/projects/{project_id}/assumptions")
    def get_assumptions(project_id: uuid.UUID, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        rows = [(row, store.get(row.key)) for row in evidence.live(session, project.id, [EvidenceKind.ASSUMPTIONS])]
        try:
            assumptions = latest_assumptions(session, store, rows)
        except AssumptionsError as e:
            raise HTTPException(422, f"the stored assumptions don't load: {e}") from None
        return {"assumptions": assumptions.to_dict(), "defaults": Assumptions().to_dict()}

    @app.put("/api/projects/{project_id}/assumptions")
    def put_assumptions(project_id: uuid.UUID, user: CurrentUser, session: DB,
                        body: Annotated[dict[str, Any], Body()]):
        project = own_project(session, user, project_id)
        try:
            row, assumptions = save_assumptions(session, store, project, user, body)
        except AssumptionsError as e:
            raise HTTPException(422, str(e)) from None
        session.commit()
        return {"evidence": evidence.evidence_json(row), "assumptions": assumptions.to_dict()}
