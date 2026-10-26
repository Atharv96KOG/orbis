"""
What Stages 5 and 6 size and measure: the locked decision, read back into the inputs the sizing engine needs.

  inputs()        the lock (signature verified), its workload's traffic (the Profiled run the lock names), the GPU
                  offer it locked (from the pinned price snapshots), the assumptions it locked, and the requirements:
                  the ones confirmed at the lock, with anything set since in the constraints panel over them
  measurements()  the customer's uploaded benchmark results (registration_results evidence), parsed

Both stages read the same inputs, so Stage 5's measurement plan and Stage 6's deployment are sized the same way.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from typing import Any

from sqlalchemy.orm import Session

from orbis.catalog.open_models import MODELS, OpenModel
from orbis.catalog.types import Acquisition, GpuOffer, SnapshotKind
from orbis.economics import deploy, launch
from orbis.economics.assumptions import Assumptions, load_assumptions
from orbis.economics.options import price_sigma
from orbis.economics.workload import Workload, from_routes
from orbis.platform import constraints as panel
from orbis.platform import evidence, pricing, roi
from orbis.platform.models import EvidenceKind, Project, StageRun
from orbis.platform.objectstore import ObjectStore
from orbis.traffic.types import RouteFingerprint

RESULTS_KIND = EvidenceKind.REGISTRATION_RESULTS


class NotSizable(ValueError):
    """The lock can't be sized: a managed endpoint, no measured traffic, no priced offer for its GPU."""


@dataclass
class Inputs:
    decision: dict[str, Any]
    group: dict[str, Any]
    record: dict[str, Any]
    model: OpenModel
    offer: GpuOffer
    workload: Workload
    assumptions: Assumptions
    requirements: deploy.Requirements
    requirement_sources: dict[str, str]
    sigma: float
    usage_tags: set[str]
    cached_share: float
    notes: list[str] = field(default_factory=list)

    @property
    def shape_measured(self) -> bool:
        return self.workload.shape_measured


def _workload(session: Session, store: ObjectStore, record: dict, group: dict) -> Workload:
    profiled_id = (record.get("upstream_run_ids") or {}).get("profiled")
    run = session.get(StageRun, _uuid(profiled_id)) if profiled_id else None
    doc = roi.artifact(store, run, "fingerprints.json") if run else None
    if not doc:
        raise NotSizable("the Profiled run this lock was made from has no fingerprints")
    wanted = {(r.get("provider"), r.get("model"), r.get("service")) for r in record.get("routes") or group.get("routes") or []}
    routes = [RouteFingerprint.from_dict(r) for r in doc.get("routes", [])]
    mine = [r for r in routes if (r.provider, r.model, r.service) in wanted] or \
        [r for r in routes if (r.provider, r.model) in {(p, m) for p, m, _ in wanted}]
    if not mine:
        raise NotSizable("none of the locked workload's routes are in its Profiled run")
    w = from_routes(group.get("workload") or "locked workload", mine)
    if not w.has_volume:
        raise NotSizable("the locked workload has no measured volume: add a usage export in Phase 2")
    return w


def _uuid(s: str):
    import uuid
    try:
        return uuid.UUID(str(s))
    except ValueError:
        return None


def _offer(session: Session, store: ObjectStore, record: dict, hw: dict) -> GpuOffer:
    """The locked GPU offer, read from the snapshots the lock pinned (its price, instance size and source)."""
    offers = pricing.load(session, store, record.get("price_snapshot_ids") or [], SnapshotKind.GPU_OFFERS)
    acquisition = Acquisition(hw["acquisition"])
    same = [o for o in offers if o.provider == hw["provider"] and o.gpu == hw["gpu"] and o.acquisition is acquisition]
    instance = str(hw.get("instance_type") or "")
    exact = [o for o in same if o.instance_type == instance]
    base = re.sub(r" x\d+$", "", instance)  # an accelerator sold one at a time, attached in counts (Google)
    attached = [o for o in same if o.instance_type == base]
    pick = (exact or attached or sorted(same, key=lambda o: o.usd_per_gpu_hour or o.capex_usd_per_gpu or 0))
    if not pick:
        raise NotSizable(f"no price for {hw['gpu']} on {hw['provider']} ({hw['acquisition']}) in the locked snapshots")
    offer = pick[0]
    gpi = int(hw.get("gpus_per_instance") or offer.gpus_per_instance or 1)
    return replace(offer, gpus_per_instance=gpi, instance_type=instance or offer.instance_type)


def _requirements(record: dict, a: Assumptions, c, set_by: dict) -> tuple[deploy.Requirements, dict[str, str]]:
    req = record.get("requirements") or {}
    sources = {}

    def pick(key_req: str, key_c: str, fallback: float) -> float:
        if set_by.get(key_c) == "you" and getattr(c, key_c) is not None:
            sources[key_req] = "you, in the constraints panel"
            return float(getattr(c, key_c))
        if req.get(key_req) is not None:
            sources[key_req] = req.get(f"{key_req.split('_')[0]}_source") or "confirmed at the lock"
            return float(req[key_req])
        sources[key_req] = "default assumption"
        return fallback

    ttft = pick("ttft_ms", "slo_ttft_ms", a.slo_ttft_ms)
    tpot = pick("tpot_ms", "slo_tpot_ms", a.slo_tpot_ms)
    budget = c.max_budget_usd_per_month if set_by.get("max_budget_usd_per_month") == "you" \
        else req.get("max_budget_usd_per_month", a.max_budget_usd_per_month)
    growth = float(req.get("growth") or 1.0)
    sources["growth"] = req.get("growth_basis") or "confirmed at the lock"
    precisions = tuple(req.get("precisions") or a.precisions)
    return deploy.Requirements(ttft_ms=ttft, tpot_ms=tpot, growth=growth,
                               min_replicas=int(req.get("min_replicas") or a.min_replicas), precisions=precisions,
                               max_budget_usd_per_month=budget), sources


def inputs(session: Session, store: ObjectStore, project: Project, *, run: StageRun | None = None) -> Inputs:
    from orbis.platform import registration
    decision, group, assumptions, record, _now = registration._locked(session, store, project)
    if decision.get("kind") != "self_host":
        raise NotSizable("the locked option is a managed endpoint: there are no GPUs to size or configure")
    hardware = decision.get("hardware") or []
    if not hardware:
        raise NotSizable("the locked option names no hardware")
    model = MODELS.get(decision["model"])
    if model is None:
        raise NotSizable(f"{decision['model']} isn't in the open-model catalog")
    c, set_by = (panel.effective_for_run(session, store, run, assumptions) if run
                 else panel.effective(session, store, project, assumptions))
    a = load_assumptions(json.dumps(assumptions).encode()) if assumptions else Assumptions()
    req, sources = _requirements(record, a, c, set_by)
    w = _workload(session, store, record, group)
    offer = _offer(session, store, record, hardware[0])
    notes = []
    if len(hardware) > 1:
        notes.append(f"the locked option has {len(hardware)} pools; this sizes its main one ({hardware[0]['gpu']})")
    if not w.shape_measured:
        notes.append("request sizes and burstiness are estimates (no per-request logs yet): add gateway logs in "
                     "Phase 2 so the benchmark replays your real requests")
    usage = group.get("usage") or {}
    tags = {u.get("tag") for u in usage.get("usage", []) if u.get("strength") in ("measured", "definite", "strong")}
    tags |= set(usage.get("tags") or [])
    tin = w.input_tokens_per_month.amount if w.input_tokens_per_month else 0.0
    cached = w.cached_input_tokens_per_month.amount if w.cached_input_tokens_per_month else 0.0
    return Inputs(decision, group, record, model, offer, w, a, req, sources, price_sigma(offer), tags,
                  cached / tin if tin else 0.0, notes)


def flags_for(inp: Inputs, o: deploy.Option) -> list[dict[str, Any]]:
    s = o.setting
    return launch.vllm_flags(inp.model, tp=s.tp, precision=s.precision, max_num_seqs=s.max_num_seqs,
                             gpu=inp.offer.gpu, w=inp.workload, usage_tags=inp.usage_tags,
                             cached_share=inp.cached_share)


def measurements(session: Session, store: ObjectStore, project: Project, run: StageRun | None = None
                 ) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    """(measured load levels, problems, the files they came from): the run's pinned results when `run` is given,
    else every live upload."""
    rows = (evidence.pinned(session, store, run, [RESULTS_KIND]) if run
            else [(r, store.get(r.key)) for r in evidence.live(session, project.id, [RESULTS_KIND])])
    points, problems, files = [], [], []
    for row, data in rows:
        got, bad = launch.parse_results(data)
        for p in got:
            p["source"] = f"{evidence.PREFIX}{row.id}"
        points += got
        problems += [f"{row.name}: {b}" for b in bad]
        files.append({"id": f"{evidence.PREFIX}{row.id}", "name": row.name, "levels": len(got)})
    return points, problems, files
