"""
Stage 8: the Monitored stage, the drift watch. Decision monitoring, not observability: it speaks only when the decision
would change.

Running the stage sets the watch up -- one Monitor per project, baselined on the traffic the decision was made on -- and
does the first check. After that a `drift_check` job runs every `interval_hours` and re-queues itself.

A check:
  1. reads the baseline: the *stored* evidence files the Profiled run pinned, parsed again (never samples re-synthesised
     from fitted parameters), narrowed to the routes the lock covers
  2. reads the new traffic: evidence uploaded since, after the baseline's last request, the most recent
     CURRENT_WINDOW_DAYS days of it
  3. compares them (orbis.drift.stats): effect sizes against noise floors measured from the baseline itself
  4. re-runs the cheap simulator on the new traffic and asks whether the decision would change (drift_decision)
  5. looks outward: the registered configuration re-priced on the newest price snapshots, the suggestion re-run on the
     newest GPU offers
  6. alerts, only when the traffic moved materially AND the decision would change, or when prices opened a real saving
  7. if the traffic moved materially and a canary earned T2, takes T2 back: a conformal interval assumes the traffic it
     was calibrated on, and drift breaks that. A new canary re-earns it.

An alert is raised when its finding starts, not every check while it persists; once the finding clears and returns, it
is raised again. Each alert carries its evidence and the stage to run again to re-decide.

Honest limits: the new traffic is evidence the customer uploads (live tailing and admin-API re-pulls aren't wired); model
releases aren't watched (there's no feed); delivery is in-app plus an optional webhook (ORBIS_ALERT_WEBHOOK_URL), not email.

  GET  /api/projects/{id}/monitoring                      the monitor, its latest check, history, alerts, and the tier now
  PUT  /api/projects/{id}/monitoring                      enabled, interval_hours, cost_alert_pct
  POST /api/projects/{id}/monitoring/check                run a check now
  POST /api/projects/{id}/monitoring/alerts/{id}/ack      acknowledge an alert
"""
# No `from __future__ import annotations` here: FastAPI resolves the app's dependency aliases (DB, CurrentUser) in
# register_routes from live annotations.
import hashlib
import json
import urllib.request
import uuid
from datetime import datetime, timedelta
from typing import Any

from fastapi import Body, FastAPI, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from orbis.catalog.types import SnapshotKind
from orbis.drift import samples, stats
from orbis.platform import (
    canary,
    drift_decision,
    evidence,
    jobs,
    pricing,
    profiling,
    registration,
    roi,
    stages,
)
from orbis.platform import constraints as panel
from orbis.platform.db import utcnow
from orbis.platform.models import (
    Alert,
    DriftCheck,
    EvidenceKind,
    Job,
    JobStatus,
    Monitor,
    Project,
    Stage,
    StageRun,
)
from orbis.platform.objectstore import ObjectStore, run_key
from orbis.platform.provenance import Method, Tier, Value
from orbis.traffic.gateway import parse_gateway
from orbis.traffic.otel import parse_otel
from orbis.traffic.usage import parse_usage

JOB = "drift_check"
DEFAULT_INTERVAL_HOURS = 24.0
DEFAULT_COST_ALERT_PCT = 10.0   # the plan's "cost moves > X%": X is the customer's to change (PUT /monitoring)
CURRENT_WINDOW_DAYS = 14        # the most recent days of new traffic a check compares with the baseline
MAX_INTERVAL_HOURS = 24 * 30
HISTORY = 30                    # checks returned to the view

LIMITS = [
    "The new traffic is the evidence you upload after the baseline: live tailing and admin-API re-pulls aren't wired.",
    "Model releases aren't watched (there is no release feed); price and GPU-offer changes are.",
    "Alerts are in-app, plus a webhook if ORBIS_ALERT_WEBHOOK_URL is set; email isn't built.",
    "A usage export has daily totals only, so against one only the request rate is assessed.",
]

_config: dict[str, Any] = {"store": None, "webhook": None}


def configure(settings) -> None:
    from orbis.platform.objectstore import object_store
    _config["store"] = object_store(settings.object_store)
    _config["webhook"] = settings.alert_webhook_url


# --- reading the two samples -------------------------------------------------------------------

def _on_route(item, routes: list[dict]) -> bool:
    for r in routes:
        same = item.provider == r.get("provider") and item.model == r.get("model")
        if same and (not r.get("service") or getattr(item, "service", None) in (None, r["service"])):
            return True
    return False


def _read(rows: list[tuple[Any, bytes]], routes: list[dict]) -> tuple[samples.Sample, samples.Sample, dict]:
    """(per-request sample, rollup sample, what was read) from evidence rows, narrowed to the lock's routes."""
    records, buckets, notes = [], [], {"files": [], "records": 0, "buckets": 0}
    for row, data in rows:
        source = f"evidence:{row.id}"
        if row.kind is EvidenceKind.GATEWAY_LOGS:
            got, rep = parse_gateway(data, source=source, name=row.name)
            records += got
        elif row.kind is EvidenceKind.OTEL_TRACES:
            got, rep = parse_otel(data, source=source, name=row.name)
            records += got
        else:
            got, rep = parse_usage(data, source=source, name=row.name)
            buckets += got
        notes["files"].append({"name": row.name, "kind": row.kind.value, "records": rep.records, "rejected": rep.rejected})
    seen, unique = set(), []
    for r in records:
        k = (r.ts, r.model, r.input_tokens, r.output_tokens)
        if k not in seen and _on_route(r, routes):
            seen.add(k)
            unique.append(r)
    buckets = [b for b in buckets if b.model and _on_route(b, routes)]
    notes["records"], notes["buckets"] = len(unique), len(buckets)
    return samples.from_records(unique), samples.from_buckets(buckets), notes


def _pair(base_req, base_roll, cur_req, cur_roll) -> tuple[samples.Sample | None, samples.Sample | None, str]:
    if base_req.n and cur_req.n:
        return base_req, cur_req, "per-request"
    if base_roll.n and cur_roll.n:
        return base_roll, cur_roll, "usage export"
    return None, None, "none"


# --- alerts ------------------------------------------------------------------------------------

def _post(url: str, payload: dict) -> None:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        resp.read()


def _deliver(alerts: list[Alert]) -> None:
    url = _config["webhook"]
    if not url or not alerts:
        return
    for a in alerts:
        try:
            _post(url, {"text": f"[Orbis · {a.severity}] {a.title}: {a.message}", "alert": alert_json(a)})
            a.delivered_at = utcnow()
        except Exception as e:  # noqa: BLE001 -- a webhook that is down must not fail the check
            a.delivery_error = str(e)[:500]


def alert_json(a: Alert) -> dict[str, Any]:
    return {"id": str(a.id), "kind": a.kind, "severity": a.severity, "title": a.title, "message": a.message,
            "detail": a.detail, "redecide_stage": a.redecide_stage, "created_at": a.created_at.isoformat(),
            "acknowledged_at": a.acknowledged_at.isoformat() if a.acknowledged_at else None,
            "delivered_at": a.delivered_at.isoformat() if a.delivered_at else None, "delivery_error": a.delivery_error,
            "drift_check_id": str(a.drift_check_id) if a.drift_check_id else None}


def _key(kind: str, *parts: Any) -> str:
    return f"{kind}:" + hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:16]


def _findings(*, material_signals: list[str], decision: dict | None, exo: dict | None, traffic_alert: bool) -> list[dict]:
    """What a check found that is worth saying, each with a stable key, severity and the stage that re-decides it."""
    out = []
    if traffic_alert and decision:
        would, why = decision["would_change"], decision["reasons_by_kind"]
        moved = ", ".join(material_signals)
        if would["slo_or_capacity"]:
            out.append({"kind": "slo_at_risk", "severity": "critical", "redecide": "profiled",
                        "title": "The deployed configuration is at risk",
                        "message": "; ".join(why[k] for k in ("capacity", "cannot_serve", "slo") if k in why)})
        if would["recommendation"]:
            out.append({"kind": "recommendation_changed", "severity": "warn", "redecide": "registered",
                        "title": "A different configuration is now recommended", "message": why["recommendation"]})
        if would["cost"]:
            out.append({"kind": "cost_moved", "severity": "warn", "redecide": "profiled",
                        "title": "The cost of the deployed configuration has moved", "message": why["cost"]})
        if would["constraints"]:
            out.append({"kind": "constraint_broken", "severity": "warn", "redecide": "registered",
                        "title": "A constraint you set would now be broken", "message": why["constraints"]})
        for f in out:
            f["detail"] = {"moved": moved, "reasons": decision["reasons"]}
            f["key"] = _key(f["kind"], moved, decision["recommendation"]["now_label"] if decision.get("recommendation") else "")
    if exo and exo.get("available"):
        if exo.get("price_moved") == "drop":
            out.append({"kind": "price_drop", "severity": "info", "redecide": "shortlisted", "title": "GPU prices fell",
                        "message": (f"the registered configuration costs {exo['price_change_pct']:+.0f}% "
                                    f"(${exo['cost_then']:,.0f} to ${exo['cost_now']:,.0f} a month) at today's prices"),
                        "detail": exo, "key": _key("price_drop", round(exo["price_change_pct"]))})
        elif exo.get("price_moved") == "rise":
            out.append({"kind": "price_rise", "severity": "info", "redecide": "shortlisted", "title": "GPU prices rose",
                        "message": (f"the registered configuration costs {exo['price_change_pct']:+.0f}% "
                                    f"(${exo['cost_then']:,.0f} to ${exo['cost_now']:,.0f} a month) at today's prices"),
                        "detail": exo, "key": _key("price_rise", round(exo["price_change_pct"]))})
        if exo.get("cheaper_option"):
            alt = exo["cheaper_option"]
            out.append({"kind": "cheaper_option", "severity": "warn", "redecide": "shortlisted",
                        "title": "A cheaper configuration is available",
                        "message": f"{alt['label']} would cost ${alt['usd_per_month']:,.0f} a month, "
                                   f"{alt['vs_deployed_pct']:+.0f}% against the deployed one, at today's offers",
                        "detail": exo, "key": _key("cheaper_option", alt["label"])})
    return out


# --- a check -----------------------------------------------------------------------------------

def _canary_result(session: Session, store: ObjectStore, project: Project) -> dict | None:
    run = stages.current_run(session, project.id, Stage.CANARIED)
    return roi.artifact(store, run, canary.CANARY) if run else None


def run_check(session: Session, store: ObjectStore, monitor: Monitor, now: datetime, event=lambda msg: None) -> DriftCheck:
    project = session.get(Project, monitor.project_id)
    baseline_run = session.get(StageRun, monitor.baseline_run_id)
    registered = stages.current_run(session, project.id, Stage.REGISTERED)
    plan = roi.artifact(store, registered, registration.REGISTRATION) if registered else None
    if not plan:
        raise ValueError("the Registered run's plan is missing: run Registered again")
    decision, group, locked_assumptions, record, _ = registration._locked(session, store, project)
    c, _by = panel.effective_for_run(session, store, registered, locked_assumptions)
    assumptions = panel.apply_to_assumptions(locked_assumptions, c)
    routes = group.get("routes") or []

    base_rows = evidence.pinned(session, store, baseline_run, profiling.KINDS)
    base_req, base_roll, base_notes = _read(base_rows, routes)
    pinned = set(baseline_run.snapshot_ids)
    new_rows = [(row, store.get(row.key)) for row in evidence.live(session, project.id, profiling.KINDS)
                if f"{evidence.PREFIX}{row.id}" not in pinned]
    cur_req, cur_roll, cur_notes = _read(new_rows, routes)
    # only what happened after the baseline ended, and only the most recent window of it
    cut = base_req.last or base_roll.last
    if cut is not None:
        cur_req, cur_roll = cur_req.after(cut), cur_roll.after(cut)
    cur_req, cur_roll = cur_req.last_days(CURRENT_WINDOW_DAYS), cur_roll.last_days(CURRENT_WINDOW_DAYS)
    base_s, cur_s, basis = _pair(base_req, base_roll, cur_req, cur_roll)

    summary: dict[str, Any] = {"basis": basis, "baseline": base_notes, "new_evidence": cur_notes,
                               "window_days": CURRENT_WINDOW_DAYS}
    report = decision_eval = None
    status = "no_new_data"
    traffic_now = None
    if base_s is not None and cur_s is not None:
        report = stats.compare(base_s, cur_s)
        status = "checked" if report["assessable_signals"] else "insufficient_data"
        event(f"{len(report['assessable_signals'])} signal(s) assessable; material: {report['material_signals'] or 'none'}")
        if status == "checked":
            baseline_traffic, traffic_now, traffic_basis = drift_decision.traffic_pair(base_s, cur_s,
                                                                                        plan.get("traffic") or {})
            offers_then = pricing.load(session, store, record.get("price_snapshot_ids") or [], SnapshotKind.GPU_OFFERS)
            decision_eval = drift_decision.evaluate(plan=plan, decision=decision, baseline=baseline_traffic,
                                                    now_traffic=traffic_now, assumptions=assumptions, c=c,
                                                    offers=offers_then, cost_alert_pct=monitor.cost_alert_pct)
            decision_eval["traffic_basis"] = traffic_basis
    material = bool(report and report["material"])
    changes = bool(decision_eval and decision_eval["decision_changes"])

    # outward: prices and offers, on whatever traffic is freshest
    exo = None
    try:
        offers_then = pricing.load(session, store, record.get("price_snapshot_ids") or [], SnapshotKind.GPU_OFFERS)
        offers_now = pricing.load(session, store, pricing.pin(session, store, [SnapshotKind.GPU_OFFERS]),
                                  SnapshotKind.GPU_OFFERS)
        # priced on the traffic the configuration was registered for: a price moved whether or not the traffic did
        exo = drift_decision.exogenous(plan=plan, decision=decision, traffic=plan.get("traffic") or {},
                                       assumptions=assumptions, c=c, offers_then=offers_then, offers_now=offers_now,
                                       pct=monitor.cost_alert_pct)
    except Exception as e:  # noqa: BLE001 -- prices are secondary: reported, never fatal to the check
        exo = {"available": False, "reason": f"couldn't re-price: {e}"}

    findings = _findings(material_signals=(report or {}).get("material_signals", []), decision=decision_eval, exo=exo,
                         traffic_alert=material and changes)

    # T2: drift breaks the exchangeability a conformal interval rests on
    canary_result = _canary_result(session, store, project)
    earned = ((canary_result or {}).get("calibration") or {}).get("tier")
    invalidated_now = False
    if material and earned == Tier.T2_CALIBRATED.value and monitor.calibration_valid:
        monitor.calibration_valid = False
        monitor.invalidated_at = now
        monitor.invalidated_reason = ("the traffic moved materially since the baseline (" +
                                      ", ".join(report["material_signals"]) +
                                      "): the calibrated interval assumed the traffic it was calibrated on")
        invalidated_now = True
        findings.append({"kind": "t2_invalidated", "severity": "warn", "redecide": "canaried",
                         "title": "The calibrated tier no longer holds", "message": monitor.invalidated_reason +
                         ". Run a new canary to earn it again.", "detail": {"signals": report["material_signals"]},
                         "key": _key("t2_invalidated", monitor.invalidated_at.isoformat())})

    previous = session.scalars(select(DriftCheck).where(DriftCheck.monitor_id == monitor.id)
                               .order_by(DriftCheck.checked_at.desc()).limit(1)).first()
    was_firing = set((previous.summary or {}).get("firing") or []) if previous else set()
    firing = {f["key"] for f in findings}
    check = DriftCheck(id=uuid.uuid4(), project_id=project.id, monitor_id=monitor.id, checked_at=now, status=status,
                       material=material, decision_changes=changes, summary={})
    session.add(check)
    session.flush()
    new_alerts = []
    for f in findings:
        if f["key"] in was_firing and f["kind"] != "t2_invalidated":
            continue  # already raised, and still true: not raised again until it clears
        a = Alert(id=uuid.uuid4(), project_id=project.id, monitor_id=monitor.id, drift_check_id=check.id, kind=f["kind"],
                  severity=f["severity"], title=f["title"], message=f["message"], detail=roi.clean(f.get("detail") or {}),
                  dedupe_key=f["key"], redecide_stage=f["redecide"])
        session.add(a)
        new_alerts.append(a)
    session.flush()
    _deliver(new_alerts)

    full = {"checked_at": now.isoformat(), "status": status, "summary": summary, "report": report, "decision": decision_eval,
            "exogenous": exo, "material": material, "decision_changes": changes, "findings": [
                {k: v for k, v in f.items() if k != "detail"} for f in findings],
            "t2": {"earned": earned, "invalidated_now": invalidated_now, "valid": monitor.calibration_valid},
            "limits": LIMITS}
    key = run_key(project.id, monitor.stage_run_id, f"checks/{check.id}.json")
    store.put(key, roi.dump(full))
    check.result_key = key
    check.summary = roi.clean({
        "basis": basis, "firing": sorted(firing), "alerts": [a.kind for a in new_alerts],
        "material_signals": (report or {}).get("material_signals", []),
        "signals": [{k: s.get(k) for k in ("name", "label", "assessable", "effect", "floor", "ratio", "material", "why")}
                    for s in (report or {}).get("signals", [])],
        "reasons": (decision_eval or {}).get("reasons", []),
        "new_files": len(cur_notes["files"]), "new_records": cur_notes["records"] + cur_notes["buckets"]})
    monitor.last_checked_at = now
    monitor.next_check_at = now + timedelta(hours=monitor.interval_hours) if monitor.enabled else None
    event(f"status {status}; {len(new_alerts)} new alert(s)")
    return check


# --- scheduling --------------------------------------------------------------------------------

def _queued_check(session: Session, monitor: Monitor) -> Job | None:
    for job in session.scalars(select(Job).where(Job.kind == JOB, Job.project_id == monitor.project_id,
                                                 Job.status == JobStatus.QUEUED)):
        if (job.payload or {}).get("monitor_id") == str(monitor.id):
            return job
    return None


def schedule(session: Session, monitor: Monitor, *, when: datetime | None = None) -> Job:
    """Queue the next check (or move the queued one): exactly one is ever waiting."""
    when = when or utcnow() + timedelta(hours=monitor.interval_hours)
    job = _queued_check(session, monitor)
    if job is None:
        job = jobs.enqueue(session, JOB, {"monitor_id": str(monitor.id)}, project_id=monitor.project_id, max_attempts=1)
    job.run_after = when
    monitor.next_check_at = when
    return job


@jobs.handler(JOB)
def _drift_check(ctx: jobs.JobContext, payload: dict) -> dict:
    monitor = ctx.session.get(Monitor, uuid.UUID(payload["monitor_id"]))
    if monitor is None or not monitor.enabled:
        return {"skipped": "the monitor is off or gone"}
    store = ctx.store or _config["store"]
    now = utcnow()
    try:
        check = run_check(ctx.session, store, monitor, now, ctx.event)
        out = {"check_id": str(check.id), "status": check.status, "material": check.material}
    except Exception as e:  # noqa: BLE001 -- recorded, and the schedule goes on: monitoring that stops silently is worse
        ctx.session.add(DriftCheck(id=uuid.uuid4(), project_id=monitor.project_id, monitor_id=monitor.id, checked_at=now,
                                   status="failed", summary={"error": jobs._redact(str(e))}))
        monitor.last_checked_at = now
        out = {"status": "failed", "error": jobs._redact(str(e))}
    if monitor.enabled and _queued_check(ctx.session, monitor) is None:  # one that is already waiting (a "check now") stays
        schedule(ctx.session, monitor)
    return out


# --- the stage ---------------------------------------------------------------------------------

def _settings(params: dict) -> tuple[float, float]:
    interval = params.get("interval_hours", DEFAULT_INTERVAL_HOURS)
    pct = params.get("cost_alert_pct", DEFAULT_COST_ALERT_PCT)
    ok = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    if not ok(interval) or not 0 < interval <= MAX_INTERVAL_HOURS:
        raise ValueError(f"interval_hours must be above 0 and at most {MAX_INTERVAL_HOURS}")
    if not ok(pct) or not 0 < pct <= 100:
        raise ValueError("cost_alert_pct must be above 0 and at most 100")
    return float(interval), float(pct)


@stages.preparer(Stage.MONITORED)
def _prepare(session: Session, project: Project, commit_sha: str | None, params: dict) -> tuple[str | None, list[str]]:
    try:
        _settings(params)
    except ValueError as e:
        raise stages.StageNotReady(str(e)) from None
    run = stages.current_run(session, project.id, Stage.CANARIED)
    if run is None:
        raise stages.StageNotReady("run Canaried first: the watch protects what the canary graded")
    return commit_sha, list(run.snapshot_ids)


@stages.executor(Stage.MONITORED)
def _monitor(ctx: stages.StageContext) -> stages.StageResult:
    store = _config["store"] if ctx.store is None else ctx.store
    now = utcnow()
    interval, pct = _settings(ctx.run.params or {})
    baseline = ctx.upstream.get(Stage.PROFILED)
    if baseline is None:
        raise ValueError("there is no Profiled run to baseline on")
    mon = ctx.session.scalars(select(Monitor).where(Monitor.project_id == ctx.project.id)).first()
    if mon is None:
        mon = Monitor(id=uuid.uuid4(), project_id=ctx.project.id, stage_run_id=ctx.run.id, baseline_run_id=baseline.id,
                      enabled=True, interval_hours=interval, cost_alert_pct=pct, calibration_valid=True)
        ctx.session.add(mon)
    else:  # running Monitored again re-baselines it; whether T2 stands is for a canary to say, not for this
        mon.stage_run_id, mon.baseline_run_id, mon.enabled = ctx.run.id, baseline.id, True
        mon.interval_hours, mon.cost_alert_pct = interval, pct
    ctx.session.flush()
    check = run_check(ctx.session, store, mon, now, ctx.job.event)
    schedule(ctx.session, mon)
    ctx.job.event(f"watching: every {interval:g} h, cost alerts past {pct:g}%")
    headline: dict[str, Value] = {}
    ratios = [s["ratio"] for s in (check.summary or {}).get("signals", []) if s.get("ratio") is not None]
    if ratios:
        headline["strongest_drift_vs_noise"] = Value(max(ratios), "x noise floor", "orbis.drift.stats: the largest effect "
                                                     "over its baseline noise floor", now, Method.MEASURED, Tier.T1_PROFILED)
    return stages.StageResult(artifacts=[check.result_key] if check.result_key else [], headline=headline)


# --- the API -----------------------------------------------------------------------------------

def monitor_json(m: Monitor) -> dict[str, Any]:
    return {"id": str(m.id), "enabled": m.enabled, "interval_hours": m.interval_hours, "cost_alert_pct": m.cost_alert_pct,
            "calibration_valid": m.calibration_valid, "invalidated_reason": m.invalidated_reason,
            "invalidated_at": m.invalidated_at.isoformat() if m.invalidated_at else None,
            "last_checked_at": m.last_checked_at.isoformat() if m.last_checked_at else None,
            "next_check_at": m.next_check_at.isoformat() if m.next_check_at else None,
            "baseline_run_id": str(m.baseline_run_id)}


def check_json(c: DriftCheck) -> dict[str, Any]:
    return {"id": str(c.id), "checked_at": c.checked_at.isoformat(), "status": c.status, "material": c.material,
            "decision_changes": c.decision_changes, "summary": c.summary}


def register_routes(app: FastAPI, *, DB, CurrentUser, own_project, store: ObjectStore, **_: Any) -> None:
    def _monitor_of(session: Session, project: Project) -> Monitor | None:
        return session.scalars(select(Monitor).where(Monitor.project_id == project.id)).first()

    @app.get("/api/projects/{project_id}/monitoring")
    def get_monitoring(project_id: uuid.UUID, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        mon = _monitor_of(session, project)
        run = stages.current_run(session, project.id, Stage.MONITORED)
        if mon is None:
            return {"monitor": None, "checks": [], "alerts": [], "latest": None, "limits": LIMITS,
                    "defaults": {"interval_hours": DEFAULT_INTERVAL_HOURS, "cost_alert_pct": DEFAULT_COST_ALERT_PCT},
                    "tier": canary.tier_now(session, project, _canary_result(session, store, project))}
        checks = list(session.scalars(select(DriftCheck).where(DriftCheck.monitor_id == mon.id)
                                      .order_by(DriftCheck.checked_at.desc()).limit(HISTORY)))
        alerts = list(session.scalars(select(Alert).where(Alert.monitor_id == mon.id).order_by(Alert.created_at.desc())))
        latest = checks[0] if checks else None
        latest_full = json.loads(store.get(latest.result_key)) if latest and latest.result_key else None
        return {"monitor": monitor_json(mon), "run_id": str(run.id) if run else None,
                "freshness": stages.stale_note(run) if run else None, "checks": [check_json(c) for c in checks],
                "latest": latest_full, "alerts": [alert_json(a) for a in alerts], "limits": LIMITS,
                "defaults": {"interval_hours": DEFAULT_INTERVAL_HOURS, "cost_alert_pct": DEFAULT_COST_ALERT_PCT},
                "tier": canary.tier_now(session, project, _canary_result(session, store, project)),
                "webhook": bool(_config["webhook"])}

    @app.put("/api/projects/{project_id}/monitoring")
    def put_monitoring(project_id: uuid.UUID, user: CurrentUser, session: DB, body: dict[str, Any] = Body(...)):  # noqa: B008
        project = own_project(session, user, project_id)
        mon = _monitor_of(session, project)
        if mon is None:
            raise HTTPException(409, "run Monitored first: there is no watch to change")
        unknown = sorted(set(body) - {"enabled", "interval_hours", "cost_alert_pct"})
        if unknown:
            raise HTTPException(422, f"not settings: {', '.join(unknown)}")
        try:
            interval, pct = _settings({"interval_hours": body.get("interval_hours", mon.interval_hours),
                                       "cost_alert_pct": body.get("cost_alert_pct", mon.cost_alert_pct)})
        except ValueError as e:
            raise HTTPException(422, str(e)) from None
        if "enabled" in body and not isinstance(body["enabled"], bool):
            raise HTTPException(422, "enabled must be true or false")
        mon.interval_hours, mon.cost_alert_pct = interval, pct
        mon.enabled = body.get("enabled", mon.enabled)
        if mon.enabled:
            schedule(session, mon, when=(mon.last_checked_at or utcnow()) + timedelta(hours=interval))
        else:
            queued = _queued_check(session, mon)
            if queued:
                queued.status, queued.finished_at = JobStatus.FAILED, utcnow()
                queued.error = "the watch was switched off"
            mon.next_check_at = None
        session.commit()
        return {"monitor": monitor_json(mon)}

    @app.post("/api/projects/{project_id}/monitoring/check", status_code=202)
    def check_now(project_id: uuid.UUID, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        mon = _monitor_of(session, project)
        if mon is None or not mon.enabled:
            raise HTTPException(409, "the watch is off: run Monitored first, or switch it on")
        schedule(session, mon, when=utcnow())
        session.commit()
        return {"queued": True}

    @app.post("/api/projects/{project_id}/monitoring/alerts/{alert_id}/ack")
    def ack(project_id: uuid.UUID, alert_id: uuid.UUID, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        a = session.get(Alert, alert_id)
        if a is None or a.project_id != project.id:
            raise HTTPException(404, "No such alert")
        if a.acknowledged_at is None:
            a.acknowledged_at, a.acknowledged_by = utcnow(), user.id
        session.commit()
        return alert_json(a)
