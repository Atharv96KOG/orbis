"""
Stage 7: the Canaried stage. The recommended configuration meets real traffic, and the prediction is graded.

Orbis never deploys. The stage works in two beats, both the same run:

  1. Run it with no measurements and it emits the manifest (vLLM flags, Helm values, a LiteLLM router config per rollout
     step, the frontier-API holdout) and says it is waiting for what the customer measures.
  2. The customer applies it, runs shadow or weighted traffic, and uploads two evidence files -- `canary_requests`
     (per-request latencies and token counts for both arms) and `canary_bill` (the real infrastructure bill). Run the stage
     again: it grades predicted against measured, decides the tier, and writes the verified-savings statement.

Predicting at the load that was actually seen: the canary arm's requests are cut into windows (orbis.canary.measure),
windows are grouped into load buckets, and Vidur is re-run once per bucket at the deployed replica count on a trace sampled
from that bucket's *measured* request sizes. Each window is then one (predicted, measured) pair. Whole buckets are held out
to validate the conformal interval (orbis.canary.calibrate), which is also the only code that can award T2.

Honest limits, written into every result: Vidur must be set up and must model the registered model and GPU (a managed
endpoint, or a model Vidur has no profile for, gets measurements and savings but nothing to grade, so no T2); quality on
mirrored requests is not judged here; Vidur's request arrivals are Poisson at the bucket's mean rate.

  GET /api/projects/{id}/canary   the current run's result, what evidence is uploaded, and the tier as it stands now
"""
# No `from __future__ import annotations` here: FastAPI resolves the app's dependency aliases (DB, CurrentUser) in
# register_routes from live annotations.
import uuid
from datetime import UTC, datetime
from typing import Any

import numpy as np
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.orm import Session

from orbis.canary import bill as bills
from orbis.canary import calibrate, manifest, measure, savings
from orbis.economics import constraints as limits
from orbis.platform import constraints as panel
from orbis.platform import evidence, registration, roi, simulation, stages
from orbis.platform.models import EvidenceKind, Monitor, Project, Stage
from orbis.platform.objectstore import ObjectStore, run_key
from orbis.platform.provenance import Method, Tier, Value
from orbis.traffic import fit

CANARY = "canary.json"
KINDS = (EvidenceKind.CANARY_REQUESTS, EvidenceKind.CANARY_BILL)
PREDICTION_REQUESTS = 1000   # requests Vidur replays per load bucket: enough that its own p90 isn't the noise being graded

LIMITS = [
    "Quality on mirrored requests isn't judged here: a configuration that is fast and cheap can still answer worse.",
    "The prediction is Vidur's, at each load bucket's mean rate with Poisson arrivals; bursts inside a window aren't modelled.",
    "The saving is measured at the canary's share of traffic and not extrapolated to a full cutover.",
]

_config: dict[str, Any] = {"store": None}


def configure(settings) -> None:
    from orbis.platform.objectstore import object_store
    _config["store"] = object_store(settings.object_store)


def evidence_status(session: Session, project: Project) -> dict[str, Any]:
    rows = evidence.live(session, project.id, KINDS)
    return {k.value: [evidence.evidence_json(r) for r in rows if r.kind is k] for k in KINDS}


@stages.preparer(Stage.CANARIED)
def _prepare(session: Session, project: Project, commit_sha: str | None, params: dict) -> tuple[str | None, list[str]]:
    run = stages.current_run(session, project.id, Stage.SIMULATED)
    if run is None:
        raise stages.StageNotReady("run Simulated first: the canary grades its prediction")
    window = params.get("window_s", measure.DEFAULT_WINDOW_S)
    if not isinstance(window, int) or isinstance(window, bool) or not 60 <= window <= 86400:
        raise stages.StageNotReady("window_s must be a whole number of seconds between 60 and 86400")
    have = set(run.snapshot_ids)
    return commit_sha, list(run.snapshot_ids) + [i for i in evidence.pin(session, project.id, KINDS) if i not in have]


def _predict(ready: dict, plan: dict, buckets: dict[int, list[measure.Window]], ctx_event) -> tuple[dict, dict]:
    """({bucket: predicted metrics}, {bucket: how it was made}) -- Vidur once per bucket, at the bucket's measured load
    and request sizes, on the replica count that was deployed."""
    hw = plan["hardware"][0]
    predicted: dict[int, dict[str, float]] = {}
    made: dict[int, dict] = {}
    for b, wins in sorted(buckets.items()):
        load = float(np.median([w.load_rps for w in wins]))
        tin = [t for w in wins for t in w.input_tokens]
        tout = [t for w in wins for t in w.output_tokens]
        s_in, s_out = fit.size_stats(tin), fit.size_stats(tout)
        if s_in is None or s_out is None:
            continue
        traffic = {"mean_rps": load, "input_tokens": s_in.to_dict(), "output_tokens": s_out.to_dict()}
        ctx_event(f"predicting load bucket {b}: {load:.3f} requests/s, {len(wins)} window(s)")
        run = simulation._run_one(ready["vidur_dir"], ready["vidur_python"], vidur_model=ready["vidur_model"],
                                  vidur_device=ready["vidur_device"], tp=hw.get("gpus_per_replica") or 1,
                                  replicas=hw.get("peak_replicas") or 1, traffic=traffic, slo=None,
                                  seed_key=f"canary-{b}-{load:.4f}", ctx_event=ctx_event,
                                  num_requests=PREDICTION_REQUESTS)
        if not run["ok"]:
            made[b] = {"ok": False, "reason": run["reason"]}
            continue
        r = run["results"]
        p = {}
        for metric, key, scale in (("ttft", "ttft_ms", 1.0), ("tpot", "tpot_ms", 1.0), ("e2e", "e2e_s", 1000.0)):
            q = r.get(key)
            if q:
                p[f"{metric}_p50"], p[f"{metric}_p90"] = q["p50"] * scale, q["p90"] * scale
        predicted[b] = p
        made[b] = {"ok": True, "load_rps": load, "requests": r["requests"], "predicted": p,
                   "windows": len(wins)}
    return predicted, made


def _values(now: datetime, *, measured: dict, predicted_overall: dict | None, tier: Tier, floor, mean_saving,
            source: str) -> dict[str, Value]:
    out: dict[str, Value] = {}
    for name, key, unit in (("measured_ttft_p90_ms", "ttft_p90", "ms"), ("measured_tpot_p90_ms", "tpot_p90", "ms")):
        if measured.get(key) is not None:
            out[name] = Value(measured[key], unit, f"canary: the customer's own measurements ({source})", now,
                              Method.MEASURED, Tier.T1_PROFILED)
    if predicted_overall:
        for name, key in (("predicted_ttft_p90_ms", "ttft_p90"), ("predicted_tpot_p90_ms", "tpot_p90")):
            if predicted_overall.get(key) is not None:
                out[name] = Value(predicted_overall[key], "ms", "orbis.platform.canary: Vidur at the measured load, "
                                  "graded against the canary", now, Method.ESTIMATED, tier)
    if floor is not None:
        out["verified_saving_floor_usd_per_month"] = Value(
            floor, "USD/month", f"orbis.canary.savings: lower bound on measured saving ({source})", now,
            Method.DERIVED, Tier.T1_PROFILED)
    if mean_saving is not None:
        out["measured_saving_usd_per_month"] = Value(
            mean_saving, "USD/month", f"orbis.canary.savings: baseline minus the real bill ({source})", now,
            Method.DERIVED, Tier.T1_PROFILED)
    return out


@stages.executor(Stage.CANARIED)
def _canary(ctx: stages.StageContext) -> stages.StageResult:
    store = _config["store"] if ctx.store is None else ctx.store
    now = datetime.now(UTC)
    registered = ctx.upstream.get(Stage.REGISTERED)
    plan = roi.artifact(store, registered, registration.REGISTRATION) if registered else None
    if not plan:
        raise ValueError("the Registered run's plan is missing: run Registered again")
    decision, group, locked_assumptions, _record, _ = registration._locked(ctx.session, store, ctx.project)
    c, set_by = panel.effective_for_run(ctx.session, store, ctx.run, locked_assumptions)
    man = manifest.build(plan, frontier_model=group.get("frontier_model"))
    window_s = int((ctx.run.params or {}).get("window_s") or measure.DEFAULT_WINDOW_S)

    requests: list[measure.CanaryRequest] = []
    periods: list[bills.BillPeriod] = []
    reports = []
    sources = []
    for row, data in evidence.pinned(ctx.session, store, ctx.run, KINDS):
        source = f"evidence:{row.id}"
        if row.kind is EvidenceKind.CANARY_REQUESTS:
            rows, report = measure.parse_requests(data, source=source, name=row.name)
            requests += rows
        else:
            rows, report = bills.parse_bill(data, source=source, name=row.name)
            periods += rows
        reports.append(report.to_dict() | {"kind": row.kind.value})
        sources.append(source)
        ctx.job.event(f"{row.name}: {report.records} records, {report.rejected} rejected", kind=row.kind.value)

    result: dict[str, Any] = {
        "generated_at": now.isoformat(), "candidate_id": decision.get("id"), "model": decision.get("model"),
        "provider": decision.get("provider"), "manifest": man, "evidence": reports, "limits": LIMITS,
        "constraints": {"applied": c.to_dict(), "set_by": set_by}, "window_s": window_s}
    key = run_key(ctx.project.id, ctx.run.id, CANARY)

    if not requests:
        result |= {"status": "awaiting_measurements",
                   "message": ("Apply the manifest, run shadow or weighted traffic with a frontier-API holdout, then upload "
                               "canary_requests (and canary_bill for the saving) and run this stage again.")}
        store.put(key, roi.dump(result))
        ctx.job.event("manifest written; waiting for the customer's measurements")
        return stages.StageResult(artifacts=[key], headline={})

    arms = measure.arm_summary(requests)
    wins, dropped = measure.windows(requests, window_s=window_s)
    steps = measure.rollout_steps(requests, slo_ttft_ms=c.slo_ttft_ms, slo_tpot_ms=c.slo_tpot_ms)
    bucket_of = measure.bucket_windows([w.load_rps for w in wins], counts=[w.requests for w in wins])
    buckets: dict[int, list[measure.Window]] = {}
    for w, b in zip(wins, bucket_of, strict=True):
        buckets.setdefault(b, []).append(w)
    result |= {"status": "measured", "arms": arms, "windows": {"count": len(wins), "dropped": dropped,
                                                               "buckets": len(buckets)}, "rollout": steps}

    # --- the prediction, at the load that was measured -------------------------------------------
    decision_p, grp = simulation._from_registration(plan)
    ready = simulation.check(decision_p, grp)
    cal: dict[str, Any] = {"engine": None, "pairs": 0}
    predicted_overall = None
    tier = Tier.T0_PRIOR
    if not wins:
        cal |= {"tier": tier.value, "reasons": ["no window had enough requests to grade"]}
    elif not ready["available"]:
        cal |= {"tier": tier.value, "reasons": [f"nothing to grade: {ready['reason']}"]}
    else:
        predicted, made = _predict(ready, plan, buckets, ctx.job.event)
        pairs = [calibrate.Pair(b, w.load_rps, w.start.isoformat(), predicted[b],
                                {k: v for k, v in w.metrics.items() if k in calibrate.GRADED})
                 for b, ws in sorted(buckets.items()) if b in predicted for w in ws]
        constrained = [m for m, slo in (("ttft_p90", c.slo_ttft_ms), ("tpot_p90", c.slo_tpot_ms)) if slo is not None]
        graded = calibrate.grade(pairs, slo={"slo_ttft_ms": c.slo_ttft_ms, "slo_tpot_ms": c.slo_tpot_ms},
                                 capacity_rps=registration.cost_and_capacity(plan)[1])
        tier, why = calibrate.earn_tier(graded, constrained)
        cal |= {"engine": "vidur", "vidur_model": ready["vidur_model"], "vidur_device": ready["vidur_device"],
                "requests_per_prediction": PREDICTION_REQUESTS, "predictions": made, "graded": graded,
                "constrained": constrained, "tier": tier.value, "reasons": why, "pairs": len(pairs),
                "thresholds": {"min_heldout_pairs": calibrate.T2_MIN_HELDOUT, "max_mape": calibrate.T2_MAX_MAPE,
                               "nominal_coverage": calibrate.NOMINAL, "binomial_alpha": calibrate.BINOM_ALPHA},
                "pair_rows": [{"bucket": p.bucket, "load_rps": p.load_rps, "start": p.start, "predicted": p.predicted,
                               "measured": p.measured} for p in pairs]}
        if predicted:
            predicted_overall = {k: float(np.median([p[k] for p in predicted.values() if k in p]))
                                 for k in ("ttft_p90", "tpot_p90") if any(k in p for p in predicted.values())}
    result["calibration"] = cal

    # --- the saving --------------------------------------------------------------------------------
    frontier = next((cand for cand in group.get("candidates", []) if cand.get("kind") == "frontier_api"), None)
    rates = savings.rates_from_prices((frontier or {}).get("prices") or [], group.get("frontier_model") or "")
    sav: dict[str, Any] | None = None
    if not periods:
        sav = {"available": False, "reason": "no canary_bill uploaded: a saving is the real bill against the counterfactual"}
    elif rates is None:
        sav = {"available": False, "reason": "the lock carries no frontier API rates to price the counterfactual with"}
    else:
        ops = ((decision.get("cost_usd_per_month") or {}).get("ops") or {}).get("p50") or 0.0
        sav = {"available": True} | savings.verify(requests, periods, rates, ops_usd_per_month=ops)
    result["savings"] = sav

    # --- the constraints, on what was measured -------------------------------------------------------
    m = (arms[measure.CANARY]["metrics"]) or {}
    monthly = None
    if periods:
        days = sum(p.days for p in periods)
        monthly = sum(p.infra_usd for p in periods) / days * savings.DAYS_PER_MONTH if days else None
    checks = limits.check(c, usd_per_month=monthly, ttft_ms=m.get("ttft_p90"), tpot_ms=m.get("tpot_p90"),
                          latency_basis="measured by the canary: p90 over its successful requests",
                          cost_basis="the real infrastructure bill, scaled to a month (no ops added)")
    result["constraint_checks"] = {"checks": checks, "verdict": limits.verdict(checks)}

    store.put(key, roi.dump(result))
    ctx.job.event(f"tier {tier.value}: {cal.get('pairs', 0)} pair(s); " + ("; ".join(cal.get("reasons") or ["earned"])))
    if tier is Tier.T2_CALIBRATED:  # a re-earned T2 stands again, whatever drift took from it before
        mon = ctx.session.scalars(select(Monitor).where(Monitor.project_id == ctx.project.id)).first()
        if mon is not None and not mon.calibration_valid:
            mon.calibration_valid, mon.invalidated_reason, mon.invalidated_at = True, None, None
    headline = _values(now, measured=m, predicted_overall=predicted_overall, tier=tier,
                       floor=(sav or {}).get("floor_usd_per_month"), mean_saving=(sav or {}).get("mean_saving_usd_per_month"),
                       source=", ".join(sources))
    return stages.StageResult(artifacts=[key], headline=headline)


def tier_now(session: Session, project: Project, result: dict | None) -> dict[str, Any]:
    """The tier as it stands today: what the canary earned, unless drift has since invalidated it."""
    earned = ((result or {}).get("calibration") or {}).get("tier")
    mon = session.scalars(select(Monitor).where(Monitor.project_id == project.id)).first()
    out = {"earned": earned, "now": earned, "invalidated": None}
    if earned == Tier.T2_CALIBRATED.value and mon is not None and not mon.calibration_valid:
        out["now"] = Tier.T1_PROFILED.value
        out["invalidated"] = {"reason": mon.invalidated_reason, "at": mon.invalidated_at.isoformat()
                              if mon.invalidated_at else None}
    return out


def register_routes(app: FastAPI, *, DB, CurrentUser, own_project, store: ObjectStore, **_: Any) -> None:
    @app.get("/api/projects/{project_id}/canary")
    def get_canary(project_id: uuid.UUID, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        run = stages.current_run(session, project.id, Stage.CANARIED)
        saved = roi.artifact(store, run, CANARY) if run else None
        return {"run_id": str(run.id) if run else None, "result": saved,
                "freshness": stages.stale_note(run) if run else None,
                "evidence": evidence_status(session, project), "tier": tier_now(session, project, saved),
                "kinds": {"canary_requests": "JSONL, one row per request: ts, arm (canary | holdout), input_tokens, "
                                             "output_tokens, e2e_ms, ttft_ms, status, weight_pct, fallback",
                          "canary_bill": "JSON: {periods: [{start, end, infra_usd, api_usd?}]}, or FOCUS rows"},
                "thresholds": {"min_heldout_pairs": calibrate.T2_MIN_HELDOUT, "max_mape": calibrate.T2_MAX_MAPE,
                               "min_bill_periods": savings.MIN_PERIODS}}
