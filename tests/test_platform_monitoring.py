"""Stage 8 through the API and the worker: a watch is set up and baselined, a resample of the same traffic stays silent, a
shift that changes the decision raises one alert (not one per check), T2 is taken back, prices are watched too, and the
job keeps rescheduling itself."""
import csv
import io
import json
import uuid
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from test_platform_canary import PLAN, build_chain, run_jobs
from test_platform_registration import offer
from test_platform_roi_shortlist import platform  # noqa: F401 -- fixture

from orbis.platform import jobs, monitoring, registration
from orbis.platform.db import utcnow
from orbis.platform.models import Alert, DriftCheck, Job, JobStatus, Monitor, Stage

BASE_START = datetime(2026, 9, 1, tzinfo=UTC)
NEW_START = BASE_START + timedelta(days=14)
DECISION = {"id": "abc", "kind": "self_host", "model": "llama-3-8b", "provider": "aws",
            "cost_usd_per_month": {"ops": {"p50": 0.0}}}
GROUP = {"workload": "w", "frontier_model": "gpt-4.1", "routes": [{"provider": "openai", "model": "gpt-4.1", "service": None}],
         "candidates": []}
ASSUMPTIONS = {"slo_ttft_ms": 2000.0, "slo_tpot_ms": 60.0, "headroom": {"mode": 1.25}}
T2 = {"status": "measured", "calibration": {"tier": "T2_calibrated", "reasons": []}}
PER_DAY = 800

# the registered plan's traffic matches the baseline evidence below, so "no change" really is no change
TRAFFIC = {"mean_rps": PER_DAY / 86400, "peak_rps": 0.03, "requests_per_month": PER_DAY * 30.4375,
           "input_tokens": {"mean": 1900.0, "p50": 1500.0, "p95": 5600.0, "family": "lognormal", "params": [0.8, 0, 1500.0]},
           "output_tokens": {"mean": 290.0, "p50": 250.0, "p95": 670.0, "family": "lognormal", "params": [0.6, 0, 250.0]}}


def gateway(start, days=14, per_day=PER_DAY, in_med=1500.0, model="gpt-4.1", seed=0, rho=0.0):
    rng = np.random.default_rng(seed)
    rows = []
    for d in range(days):
        n = rng.poisson(per_day)
        t = (start + timedelta(days=d)).timestamp() + rng.uniform(0, 86400, n)
        z1 = rng.standard_normal(n)
        z2 = rho * z1 + np.sqrt(1 - rho ** 2) * rng.standard_normal(n)
        for i in range(n):
            rows.append({"timestamp": datetime.fromtimestamp(t[i], tz=UTC).isoformat(), "model": model, "provider": "openai",
                         "input_tokens": int(in_med * np.exp(0.8 * z1[i])) + 1, "output_tokens": int(250 * np.exp(0.6 * z2[i])) + 1,
                         "latency_ms": 2000})
    return "\n".join(json.dumps(r) for r in rows).encode()


def usage(start, days, per_day, model="gpt-4.1-2025-04-14", seed=0):
    rng = np.random.default_rng(seed)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["date", "model", "n_requests", "n_context_tokens_total", "n_generated_tokens_total"])
    for d in range(days):
        n = int(per_day * (1 + 0.04 * rng.standard_normal()))
        w.writerow([(start + timedelta(days=d)).date().isoformat(), model, n, n * 1500, n * 250])
    return buf.getvalue().encode()


def upload(client, pid, kind, data, name):
    r = client.put(f"/api/projects/{pid}/evidence/{kind}", params={"name": name}, content=data)
    assert r.status_code == 201, r.text


@pytest.fixture
def world(platform, monkeypatch):  # noqa: F811
    """The prices a check sees: `then` (what the lock priced with) and `now` (the newest snapshots)."""
    w = {"then": [offer("A100-80GB", 2.0)], "now": [offer("A100-80GB", 2.0)], "webhook": []}
    monkeypatch.setattr(registration, "_locked", lambda *a, **k: (DECISION, GROUP, ASSUMPTIONS,
                                                                    {"price_snapshot_ids": []}, datetime.now(UTC)))
    monkeypatch.setattr(monitoring.pricing, "load", lambda session, store, ids, kind: w["then"] if not ids else w["now"])
    monkeypatch.setattr(monitoring.pricing, "pin", lambda *a, **k: ["price:now"])
    monkeypatch.setitem(monitoring._config, "webhook", None)
    monkeypatch.setattr(monitoring, "_post", lambda url, payload: w["webhook"].append((url, payload)))
    monkeypatch.setitem(PLAN, "traffic", TRAFFIC)
    return w


def watch(client, *, baseline=None, canary=T2, constraints=None):
    pid = client.post("/api/projects", json={"name": f"m-{uuid.uuid4().hex[:6]}"}).json()["id"]
    upload(client, pid, "gateway_logs", baseline or gateway(BASE_START, seed=1), "baseline.jsonl")
    if constraints:
        assert client.put(f"/api/projects/{pid}/constraints", json=constraints).status_code == 200
    build_chain(client, pid, Stage.DISCOVERED, canary_artifact=canary)
    return pid


def start(client, pid, params=None, expect=202):
    r = client.post(f"/api/projects/{pid}/stages/monitored/runs", json={"params": params or {}})
    assert r.status_code == expect, r.text
    if expect == 202:
        run_jobs(client)
        return client.get(f"/api/projects/{pid}/runs", params={"stage": "monitored"}).json()["runs"][0]
    return r


def view(client, pid):
    return client.get(f"/api/projects/{pid}/monitoring").json()


def check_now(client, pid):
    assert client.post(f"/api/projects/{pid}/monitoring/check").status_code == 202
    run_jobs(client)
    return view(client, pid)


def rows(client, model, pid):
    with client.app_state.sessions() as s:
        return list(s.query(model).filter_by(project_id=uuid.UUID(pid)))


def queued(client, pid):
    with client.app_state.sessions() as s:
        return [j for j in s.query(Job).filter_by(kind=monitoring.JOB, status=JobStatus.QUEUED) if str(j.project_id) == pid]


def tight_ttft(factor=1.3):
    """A TTFT limit the baseline traffic meets, with `factor` of room: 2.5x longer prompts won't."""
    pool = registration.custom_pool(DECISION, TRAFFIC, ASSUMPTIONS, {"gpu": "A100-80GB", "precision": "bf16",
                                                                      "gpus_per_replica": 1}, [offer("A100-80GB", 2.0)])
    return pool["serving"]["ttft_ms"] * factor


# --- setting the watch up ----------------------------------------------------------------------

def test_the_watch_is_baselined_and_the_first_check_runs(platform, world):  # noqa: F811
    pid = watch(platform)
    run = start(platform, pid)
    assert run["status"] == "succeeded", run["error"]
    v = view(platform, pid)
    assert v["monitor"]["enabled"] and v["monitor"]["interval_hours"] == 24.0 and v["monitor"]["cost_alert_pct"] == 10.0
    assert v["latest"]["status"] == "no_new_data" and v["alerts"] == [] and len(v["checks"]) == 1
    assert v["latest"]["summary"]["baseline"]["records"] > 10_000   # the stored baseline evidence, re-read


def test_exactly_one_next_check_is_queued_for_the_interval(platform, world):  # noqa: F811
    pid = watch(platform)
    start(platform, pid, {"interval_hours": 6})
    jobs = queued(platform, pid)
    assert len(jobs) == 1
    due = jobs[0].run_after.replace(tzinfo=UTC)
    assert abs((due - (utcnow() + timedelta(hours=6))).total_seconds()) < 120
    assert view(platform, pid)["monitor"]["next_check_at"] is not None


def test_monitored_waits_for_canaried_and_validates_its_settings(platform, world):  # noqa: F811
    early = platform.post("/api/projects", json={"name": "early"}).json()["id"]
    assert start(platform, early, expect=409).status_code == 409
    pid = watch(platform)
    assert "interval_hours" in start(platform, pid, {"interval_hours": 0}, expect=409).text
    assert "cost_alert_pct" in start(platform, pid, {"cost_alert_pct": 500}, expect=409).text


# --- silent on noise, loud on a shift that matters ---------------------------------------------

def test_a_resample_of_the_same_traffic_raises_nothing_and_leaves_t2_alone(platform, world):  # noqa: F811
    pid = watch(platform)
    start(platform, pid)
    upload(platform, pid, "gateway_logs", gateway(NEW_START, days=7, seed=99), "week3.jsonl")
    v = check_now(platform, pid)
    assert v["latest"]["status"] == "checked" and v["latest"]["material"] is False and v["alerts"] == []
    assert v["monitor"]["calibration_valid"] is True and v["tier"]["now"] == "T2_calibrated"
    assert {s["name"] for s in v["latest"]["report"]["signals"] if s["assessable"]} >= {"joint_sizes", "rate"}


def test_prompts_that_got_longer_raise_one_alert_naming_the_risk_and_the_way_back(platform, world):  # noqa: F811
    pid = watch(platform, constraints={"slo_ttft_ms": tight_ttft(1.1)})
    start(platform, pid)
    upload(platform, pid, "gateway_logs", gateway(NEW_START, days=7, in_med=1900.0, seed=5), "longer.jsonl")
    v = check_now(platform, pid)
    assert v["latest"]["material"] and v["latest"]["decision_changes"]
    risk = next(a for a in v["alerts"] if a["kind"] == "slo_at_risk")
    assert risk["severity"] == "critical" and risk["redecide_stage"] == "profiled" and "joint_sizes" in risk["detail"]["moved"]
    assert "limit on time to first token" in risk["message"]


def test_prompts_that_no_longer_fit_the_model_are_a_risk_with_that_reason(platform, world):  # noqa: F811
    pid = watch(platform)
    start(platform, pid)
    upload(platform, pid, "gateway_logs", gateway(NEW_START, days=7, in_med=4500.0, seed=5), "much-longer.jsonl")
    risk = next(a for a in check_now(platform, pid)["alerts"] if a["kind"] == "slo_at_risk")
    assert "can't serve the new request sizes" in risk["message"]


def test_the_same_finding_isnt_raised_again_while_it_persists(platform, world):  # noqa: F811
    pid = watch(platform, constraints={"slo_ttft_ms": tight_ttft()})
    start(platform, pid)
    upload(platform, pid, "gateway_logs", gateway(NEW_START, days=7, in_med=4500.0, seed=5), "longer.jsonl")
    first = check_now(platform, pid)
    second = check_now(platform, pid)
    assert len(second["alerts"]) == len(first["alerts"]) and len(second["checks"]) == len(first["checks"]) + 1
    assert second["checks"][0]["summary"]["alerts"] == []


def test_an_acknowledged_alert_stays_acknowledged_and_isnt_raised_again(platform, world):  # noqa: F811
    pid = watch(platform, constraints={"slo_ttft_ms": tight_ttft()})
    start(platform, pid)
    upload(platform, pid, "gateway_logs", gateway(NEW_START, days=7, in_med=4500.0, seed=5), "longer.jsonl")
    v = check_now(platform, pid)
    alert = v["alerts"][0]
    r = platform.post(f"/api/projects/{pid}/monitoring/alerts/{alert['id']}/ack")
    assert r.status_code == 200 and r.json()["acknowledged_at"]
    after = check_now(platform, pid)
    assert len(after["alerts"]) == len(v["alerts"])
    assert platform.post(f"/api/projects/{pid}/monitoring/alerts/{uuid.uuid4()}/ack").status_code == 404


def test_material_drift_takes_t2_back_and_says_why_and_a_canary_gives_it_back(platform, world):  # noqa: F811
    pid = watch(platform, constraints={"slo_ttft_ms": tight_ttft()})
    start(platform, pid)
    upload(platform, pid, "gateway_logs", gateway(NEW_START, days=7, in_med=4500.0, seed=5), "longer.jsonl")
    v = check_now(platform, pid)
    assert v["monitor"]["calibration_valid"] is False and "assumed the traffic it was calibrated on" in v["monitor"]["invalidated_reason"]
    assert v["tier"]["earned"] == "T2_calibrated" and v["tier"]["now"] == "T1_profiled"
    t2 = next(a for a in v["alerts"] if a["kind"] == "t2_invalidated")
    assert t2["redecide_stage"] == "canaried"
    canary_view = platform.get(f"/api/projects/{pid}/canary").json()
    assert canary_view["tier"]["now"] == "T1_profiled" and canary_view["tier"]["invalidated"]["reason"]


def test_a_shift_that_doesnt_change_the_decision_costs_t2_but_raises_no_traffic_alert(platform, world):  # noqa: F811
    """Only the correlation of input and output length moves: material (T2's exchangeability is gone), but the cheap simulator
    sees the same sizes and the same rate, so there's nothing to re-decide and nobody is paged."""
    pid = watch(platform)
    start(platform, pid)
    upload(platform, pid, "gateway_logs", gateway(NEW_START, days=7, rho=0.9, seed=6), "corr.jsonl")
    v = check_now(platform, pid)
    assert v["latest"]["material"] is True and v["latest"]["decision_changes"] is False
    assert {a["kind"] for a in v["alerts"]} == {"t2_invalidated"}


def test_traffic_for_models_the_lock_doesnt_cover_is_ignored(platform, world):  # noqa: F811
    pid = watch(platform)
    start(platform, pid)
    other = gateway(NEW_START, days=7, in_med=9000.0, model="gpt-4o-mini", seed=7)
    upload(platform, pid, "gateway_logs", other, "other.jsonl")
    v = check_now(platform, pid)
    assert v["latest"]["status"] == "no_new_data" and v["alerts"] == []


def test_a_usage_export_baseline_is_watched_on_the_request_rate_alone(platform, world):  # noqa: F811
    pid = platform.post("/api/projects", json={"name": "rollup"}).json()["id"]
    upload(platform, pid, "usage_export", usage(BASE_START, 21, 1000, seed=1), "base.csv")
    build_chain(platform, pid, Stage.DISCOVERED, canary_artifact=T2)
    start(platform, pid)
    upload(platform, pid, "usage_export", usage(BASE_START + timedelta(days=21), 7, 1900, seed=2), "next.csv")
    v = check_now(platform, pid)
    sig = {s["name"]: s for s in v["latest"]["report"]["signals"]}
    assert v["latest"]["summary"]["basis"] == "usage export"
    assert sig["rate"]["material"] and sig["joint_sizes"]["assessable"] is False
    assert "carried over" in v["latest"]["decision"]["traffic_basis"]


# --- what changed outside the traffic ----------------------------------------------------------

def test_a_gpu_price_drop_raises_an_alert_once(platform, world):  # noqa: F811
    pid = watch(platform)
    start(platform, pid)
    world["now"] = [offer("A100-80GB", 1.0)]
    v = check_now(platform, pid)
    drop = next(a for a in v["alerts"] if a["kind"] == "price_drop")
    assert drop["severity"] == "info" and drop["redecide_stage"] == "shortlisted" and "-50%" in drop["message"]
    assert len(check_now(platform, pid)["alerts"]) == len(v["alerts"])


def test_a_cheaper_new_option_is_raised(platform, world):  # noqa: F811
    pid = watch(platform)
    start(platform, pid)
    world["then"] = [offer("A100-80GB", 40.0)]
    world["now"] = [offer("A100-80GB", 40.0), offer("L40S-48GB", 1.0)]
    v = check_now(platform, pid)
    assert "cheaper_option" in {a["kind"] for a in v["alerts"]}


# --- delivery ----------------------------------------------------------------------------------

def test_new_alerts_are_posted_to_the_webhook_as_slack_compatible_json(platform, world, monkeypatch):  # noqa: F811
    monkeypatch.setitem(monitoring._config, "webhook", "https://hooks.example/orbis")
    pid = watch(platform)
    start(platform, pid)
    world["now"] = [offer("A100-80GB", 1.0)]
    v = check_now(platform, pid)
    (url, payload), *_ = world["webhook"]
    assert url == "https://hooks.example/orbis" and payload["text"].startswith("[Orbis · info] GPU prices fell")
    assert payload["alert"]["kind"] == "price_drop" and v["alerts"][0]["delivered_at"]


def test_a_webhook_that_is_down_never_fails_the_check(platform, world, monkeypatch):  # noqa: F811
    monkeypatch.setitem(monitoring._config, "webhook", "https://hooks.example/orbis")
    monkeypatch.setattr(monitoring, "_post", lambda *a: (_ for _ in ()).throw(OSError("connection refused")))
    pid = watch(platform)
    start(platform, pid)
    world["now"] = [offer("A100-80GB", 1.0)]
    v = check_now(platform, pid)
    assert v["alerts"][0]["delivery_error"] == "connection refused" and v["alerts"][0]["delivered_at"] is None
    assert v["latest"]["status"] == "no_new_data"


# --- the schedule ------------------------------------------------------------------------------

def test_a_check_reschedules_itself_and_only_one_is_ever_waiting(platform, world):  # noqa: F811
    pid = watch(platform)
    start(platform, pid)
    for _ in range(3):
        check_now(platform, pid)
        assert len(queued(platform, pid)) == 1
    assert len(view(platform, pid)["checks"]) == 4


def test_a_check_now_made_while_a_check_runs_isnt_pushed_back_a_whole_interval(platform, world):  # noqa: F811
    """The running check finishes and finds a check already waiting (the person's "Check now"): it leaves that one alone."""
    pid = watch(platform)
    start(platform, pid)
    with platform.app_state.sessions() as s:
        mon = s.query(Monitor).filter_by(project_id=uuid.UUID(pid)).one()
        waiting = monitoring._queued_check(s, mon)
        soon = utcnow() + timedelta(minutes=1)
        waiting.run_after = soon
        s.commit()
        ctx = jobs.JobContext(session=s, job_id=uuid.uuid4(), kind=monitoring.JOB, attempt=1, project_id=mon.project_id,
                              stage_run_id=None, store=platform.app_state.store, worker_id="t")
        out = monitoring._drift_check(ctx, {"monitor_id": str(mon.id)})
        s.commit()
        assert out["status"] == "no_new_data"
        again = monitoring._queued_check(s, mon)
        assert again.id == waiting.id and again.run_after.replace(tzinfo=UTC) == soon.replace(tzinfo=UTC)


def test_a_check_that_fails_is_recorded_and_the_watch_carries_on(platform, world, monkeypatch):  # noqa: F811
    pid = watch(platform)
    start(platform, pid)
    monkeypatch.setattr(monitoring, "run_check", lambda *a, **k: (_ for _ in ()).throw(ValueError("the evidence is unreadable")))
    v = check_now(platform, pid)
    assert v["checks"][0]["status"] == "failed" and "unreadable" in v["checks"][0]["summary"]["error"]
    assert len(queued(platform, pid)) == 1 and v["monitor"]["enabled"]


def test_switching_the_watch_off_cancels_the_next_check_and_back_on_queues_one(platform, world):  # noqa: F811
    pid = watch(platform)
    start(platform, pid)
    assert platform.put(f"/api/projects/{pid}/monitoring", json={"enabled": False}).status_code == 200
    assert queued(platform, pid) == [] and view(platform, pid)["monitor"]["next_check_at"] is None
    assert platform.post(f"/api/projects/{pid}/monitoring/check").status_code == 409
    assert platform.put(f"/api/projects/{pid}/monitoring", json={"enabled": True, "interval_hours": 12}).status_code == 200
    assert len(queued(platform, pid)) == 1 and view(platform, pid)["monitor"]["interval_hours"] == 12


def test_settings_are_validated(platform, world):  # noqa: F811
    pid = watch(platform)
    assert platform.put(f"/api/projects/{pid}/monitoring", json={"interval_hours": 1}).status_code == 409   # no watch yet
    start(platform, pid)
    for body, fragment in (({"interval_hours": -1}, "interval_hours"), ({"cost_alert_pct": 0}, "cost_alert_pct"),
                           ({"enabled": "yes"}, "enabled"), ({"colour": 1}, "not settings")):
        r = platform.put(f"/api/projects/{pid}/monitoring", json=body)
        assert r.status_code == 422 and fragment in r.text


def test_the_view_before_any_watch_says_what_the_defaults_are(platform, world):  # noqa: F811
    pid = platform.post("/api/projects", json={"name": "none"}).json()["id"]
    v = view(platform, pid)
    assert v["monitor"] is None and v["defaults"] == {"interval_hours": 24.0, "cost_alert_pct": 10.0}
    assert v["limits"]


def test_running_monitored_again_rebaselines_without_giving_t2_back(platform, world):  # noqa: F811
    pid = watch(platform, constraints={"slo_ttft_ms": tight_ttft()})
    start(platform, pid)
    upload(platform, pid, "gateway_logs", gateway(NEW_START, days=7, in_med=4500.0, seed=5), "longer.jsonl")
    check_now(platform, pid)
    assert view(platform, pid)["monitor"]["calibration_valid"] is False
    start(platform, pid)   # re-baselines; whether T2 stands is a canary's to say
    with platform.app_state.sessions() as s:
        assert s.query(Monitor).filter_by(project_id=uuid.UUID(pid)).count() == 1
    assert view(platform, pid)["monitor"]["calibration_valid"] is False


def test_every_check_and_alert_is_persisted(platform, world):  # noqa: F811
    pid = watch(platform)
    start(platform, pid)
    world["now"] = [offer("A100-80GB", 1.0)]
    check_now(platform, pid)
    assert len(rows(platform, DriftCheck, pid)) == 2 and len(rows(platform, Alert, pid)) >= 1
