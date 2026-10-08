"""Stage 7 through the API and the worker: the manifest without measurements, then grading the prediction against what
was measured, the tier, the savings statement, and drift taking T2 back."""
import json
import uuid
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from test_platform_roi_shortlist import platform, run_jobs  # noqa: F401 -- fixtures

from orbis.platform import (
    canary,
    evidence,
    profiling,
    registration,
    roi,
    simulation,
    stages,
)
from orbis.platform import constraints as panel
from orbis.platform.db import utcnow
from orbis.platform.models import Monitor, Project, Stage
from orbis.platform.objectstore import run_key

T0 = datetime(2026, 10, 1, tzinfo=UTC)
LOCKED_ASSUMPTIONS = {"slo_ttft_ms": 2000.0, "slo_tpot_ms": 60.0}
PRICES = [{"what": "gpt-4.1 input", "amount": 2.0, "unit": "USD/Mtok", "snapshot_id": "price:p1"},
          {"what": "gpt-4.1 output", "amount": 8.0, "unit": "USD/Mtok", "snapshot_id": "price:p1"}]
GROUP = {"workload": "w", "frontier_model": "gpt-4.1", "candidates": [{"kind": "frontier_api", "prices": PRICES}]}
PLAN = {"status": "planned", "path": "hardware", "measured": False,
        "selected": {"candidate_id": "abc", "kind": "self_host", "model": "llama-3-8b", "hf_id": "meta-llama/Meta-Llama-3-8B",
                     "provider": "aws", "acquisition": "on_demand", "workload": "w", "context_tokens": 8192},
        "hardware": [{"gpu": "A100-80GB", "vendor": "nvidia", "gpus_per_replica": 1, "precision": "bf16",
                      "peak_replicas": 2, "provider": "aws",
                      "serving": {"batch_size": 32, "requests_per_s_per_replica": 3.0}}],
        "traffic": {"mean_rps": 0.4, "peak_rps": 1.0, "input_tokens": {"p50": 1000, "p95": 3000},
                    "output_tokens": {"p50": 200, "p95": 500}},
        "slo": {"ttft_ms": 2000.0, "tpot_ms": 60.0}, "cost": {"usd_per_month": {"p50": 3000.0}}, "caveats": []}

# the world the measurements come from: TTFT and TPOT grow with load, with log-normal spread
SIGMA = 0.3
P90 = float(np.exp(1.2816 * SIGMA))
LOADS = (0.1, 0.2, 0.4, 0.8)


def ttft_base(load):
    return 100.0 * (1 + load)


def tpot_base(load):
    return 10.0 * (1 + 0.5 * load)


def vidur_says(load, bias=1.0):
    """What the stub Vidur predicts at a load: the generating distribution's own quantiles, times `bias`."""
    t, o = ttft_base(load) * bias, tpot_base(load) * bias
    q = lambda base, z: base * float(np.exp(z * SIGMA))
    return {"requests": 1000, "ttft_ms": {"p10": q(t, -1.2816), "p50": t, "p90": q(t, 1.2816)},
            "tpot_ms": {"p10": q(o, -1.2816), "p50": o, "p90": q(o, 1.2816)},
            "e2e_s": {"p10": 1.0, "p50": (t + 199 * o) / 1000, "p90": (t + 199 * o) * P90 / 1000}}


def canary_rows(windows_per_load=12, seed=0, error_rate=0.0, days=8):
    rng = np.random.default_rng(seed)
    rows, k = [], 0
    for load in LOADS:
        for _ in range(windows_per_load):
            day, slot = divmod(k, 6)
            k += 1
            start = T0 + timedelta(days=day % days, hours=slot * 2)
            n = int(load * 900)
            for i in range(n):
                ttft = ttft_base(load) * float(np.exp(SIGMA * rng.standard_normal()))
                tpot = tpot_base(load) * float(np.exp(SIGMA * rng.standard_normal()))
                rows.append({"ts": (start + timedelta(seconds=i / load)).isoformat(), "arm": "canary", "input_tokens": 1000,
                             "output_tokens": 200, "ttft_ms": ttft, "tpot_ms": tpot, "e2e_ms": ttft + 199 * tpot,
                             "status": "error" if rng.random() < error_rate else "ok", "weight_pct": 5})
    return rows


def jsonl(rows):
    return "\n".join(json.dumps(r) for r in rows).encode()


def bill(days=8, infra=20.0):
    return json.dumps({"periods": [{"start": (T0 + timedelta(days=d)).isoformat(), "end": (T0 + timedelta(days=d + 1)).isoformat(),
                                    "infra_usd": infra * (1 + 0.1 * (d % 3))} for d in range(days)]}).encode()


def build_chain(client, project_id, first, canary_artifact=None):
    """Stages `first` .. Simulated done inline, the way the worker would (and Canaried too, with `canary_artifact` as its
    result). Profiled pins the project's traffic evidence, which is what a drift watch baselines on; Registered pins the
    assumptions evidence (its preparer does that for a real run), which is how the constraints reach the stages after it."""
    with client.app_state.sessions() as s:
        project = s.get(Project, uuid.UUID(project_id))
        order = [Stage.DISCOVERED, Stage.PROFILED, Stage.ROI_ASSESSED, Stage.SHORTLISTED, Stage.LOCKED, Stage.REGISTERED,
                 Stage.SIMULATED] + ([Stage.CANARIED] if canary_artifact is not None else [])
        for stage in order[order.index(first):]:
            if stage is Stage.PROFILED:
                snapshots = evidence.pin(s, project.id, profiling.KINDS)
            elif stage is Stage.REGISTERED:
                snapshots = panel.pin(s, project, [])
            elif stage in (Stage.SIMULATED, Stage.CANARIED):
                snapshots = list(stages.current_run(s, project.id, Stage.REGISTERED).snapshot_ids)
            else:
                snapshots = []
            run = stages.start_run(s, project, stage, inline=True, snapshot_ids=snapshots)
            stages.mark_running(run)
            artifacts = []
            if stage is Stage.REGISTERED:
                key = run_key(project.id, run.id, registration.REGISTRATION)
                client.app_state.store.put(key, roi.dump(PLAN))
                artifacts = [key]
            if stage is Stage.CANARIED:
                key = run_key(project.id, run.id, canary.CANARY)
                client.app_state.store.put(key, roi.dump(canary_artifact))
                artifacts = [key]
            stages.complete_run(s, run, artifacts=artifacts)
        s.commit()


@pytest.fixture
def ready(platform, monkeypatch):  # noqa: F811
    """A project whose stages up to Simulated are done, with the registered plan stored, and Vidur replaced by a stub that
    answers from the world above."""
    monkeypatch.setattr(registration, "_locked", lambda *a, **k: (
        {"id": "abc", "kind": "self_host", "model": "llama-3-8b", "provider": "aws", "cost_usd_per_month":
         {"ops": {"p50": 0.0}}}, GROUP, LOCKED_ASSUMPTIONS, {"price_snapshot_ids": []}, datetime.now(UTC)))
    monkeypatch.setattr(simulation, "check", lambda decision, group: {
        "available": True, "vidur_dir": "/fake", "vidur_python": "/fake/python", "vidur_model": "meta-llama/Meta-Llama-3-8B",
        "vidur_device": "a100", "hardware": decision["hardware"][0], "traffic": group["traffic"]})
    bias = {"v": 1.0}
    monkeypatch.setattr(simulation, "_run_one", lambda *a, **k: {"ok": True, "results": vidur_says(k["traffic"]["mean_rps"], bias["v"])})
    project_id = platform.post("/api/projects", json={"name": f"c-{uuid.uuid4().hex[:6]}"}).json()["id"]
    build_chain(platform, project_id, Stage.DISCOVERED)
    platform.bias = bias
    return project_id


def run_canary(client, project_id, params=None):
    r = client.post(f"/api/projects/{project_id}/stages/canaried/runs", json={"params": params or {}})
    assert r.status_code == 202, r.text
    run_jobs(client)
    return client.get(f"/api/projects/{project_id}/runs", params={"stage": "canaried"}).json()["runs"][0]


def upload(client, project_id, kind, data, name):
    r = client.put(f"/api/projects/{project_id}/evidence/{kind}", params={"name": name}, content=data)
    assert r.status_code == 201, r.text


def get(client, project_id):
    return client.get(f"/api/projects/{project_id}/canary").json()


def test_with_no_measurements_it_emits_the_manifest_and_waits(platform, ready):  # noqa: F811
    run = run_canary(platform, ready)
    assert run["status"] == "succeeded", run["error"]
    d = get(platform, ready)
    r = d["result"]
    assert r["status"] == "awaiting_measurements" and "canary_requests" in r["message"]
    assert r["manifest"]["kind"] == "hardware" and r["manifest"]["vllm_args"][:3] == ["vllm", "serve", "meta-llama/Meta-Llama-3-8B"]
    assert [s["weight_pct"] for s in r["manifest"]["litellm_steps"]] == [1, 5, 25]
    assert run["headline"] == {} and d["tier"]["earned"] is None


def test_good_measurements_earn_t2_and_the_headline_says_so(platform, ready):  # noqa: F811
    upload(platform, ready, "canary_requests", jsonl(canary_rows()), "c.jsonl")
    upload(platform, ready, "canary_bill", bill(), "bill.json")
    run = run_canary(platform, ready)
    assert run["status"] == "succeeded", run["error"]
    r = get(platform, ready)["result"]
    cal = r["calibration"]
    assert r["status"] == "measured" and cal["engine"] == "vidur" and cal["tier"] == "T2_calibrated", cal["reasons"]
    assert cal["graded"]["buckets"] == 4 and cal["graded"]["metrics"]["ttft_p90"]["heldout_pairs"] >= 20
    assert run["headline"]["predicted_ttft_p90_ms"]["confidence_tier"] == "T2_calibrated"
    assert run["headline"]["measured_ttft_p90_ms"]["method"] == "measured"
    assert run["headline"]["measured_ttft_p90_ms"]["confidence_tier"] == "T1_profiled"   # a measurement isn't a calibrated prediction
    assert r["savings"]["available"] and r["savings"]["floor_usd_per_month"] is not None
    assert r["savings"]["floor_usd_per_month"] <= r["savings"]["mean_saving_usd_per_month"]
    assert [s["call"] for s in r["rollout"]] == ["go"]
    assert get(platform, ready)["tier"] == {"earned": "T2_calibrated", "now": "T2_calibrated", "invalidated": None}


def test_a_prediction_that_is_wrong_does_not_earn_t2(platform, ready):  # noqa: F811
    platform.bias["v"] = 1.4   # Vidur over-predicts by 40%
    upload(platform, ready, "canary_requests", jsonl(canary_rows()), "c.jsonl")
    run = run_canary(platform, ready)
    cal = get(platform, ready)["result"]["calibration"]
    assert cal["tier"] == "T1_profiled" and any("exceeds 15%" in w or "below the nominal" in w for w in cal["reasons"])
    assert run["headline"]["predicted_ttft_p90_ms"]["confidence_tier"] == "T1_profiled"


def test_a_short_canary_is_t1_and_says_how_many_pairs_it_needs(platform, ready):  # noqa: F811
    upload(platform, ready, "canary_requests", jsonl(canary_rows(windows_per_load=4)), "c.jsonl")
    run_canary(platform, ready)
    cal = get(platform, ready)["result"]["calibration"]
    assert cal["tier"] == "T1_profiled" and any("needs 20" in w for w in cal["reasons"])


def test_without_a_bill_there_is_no_saving_and_it_says_so(platform, ready):  # noqa: F811
    upload(platform, ready, "canary_requests", jsonl(canary_rows(windows_per_load=4)), "c.jsonl")
    run_canary(platform, ready)
    sav = get(platform, ready)["result"]["savings"]
    assert sav["available"] is False and "canary_bill" in sav["reason"]


def test_without_vidur_the_measurements_are_reported_but_nothing_is_graded(platform, ready, monkeypatch):  # noqa: F811
    monkeypatch.setattr(simulation, "check", lambda *a, **k: {"available": False, "reason": "Vidur isn't set up"})
    upload(platform, ready, "canary_requests", jsonl(canary_rows(windows_per_load=4)), "c.jsonl")
    run = run_canary(platform, ready)
    r = get(platform, ready)["result"]
    assert r["calibration"]["tier"] == "T0_prior" and "Vidur isn't set up" in r["calibration"]["reasons"][0]
    assert "predicted_ttft_p90_ms" not in run["headline"] and "measured_ttft_p90_ms" in run["headline"]


def test_the_measured_latency_is_judged_against_the_customers_constraints(platform, ready):  # noqa: F811
    platform.put(f"/api/projects/{ready}/constraints", json={"slo_ttft_ms": 50})
    build_chain(platform, ready, Stage.REGISTERED)   # the limit takes effect by running Registered again
    upload(platform, ready, "canary_requests", jsonl(canary_rows(windows_per_load=4)), "c.jsonl")
    run_canary(platform, ready)
    checks = get(platform, ready)["result"]["constraint_checks"]
    assert checks["verdict"] == "violates" and {c["constraint"] for c in checks["checks"]} >= {"ttft"}


def test_drift_taking_t2_back_shows_in_the_tier_until_a_canary_earns_it_again(platform, ready):  # noqa: F811
    upload(platform, ready, "canary_requests", jsonl(canary_rows()), "c.jsonl")
    run_canary(platform, ready)
    with platform.app_state.sessions() as s:
        run = stages.current_run(s, uuid.UUID(ready), Stage.CANARIED)
        s.add(Monitor(id=uuid.uuid4(), project_id=uuid.UUID(ready), stage_run_id=run.id, baseline_run_id=run.id, enabled=True,
                      interval_hours=24.0, cost_alert_pct=10.0, calibration_valid=False,
                      invalidated_reason="the request sizes moved", invalidated_at=utcnow()))
        s.commit()
    tier = get(platform, ready)["tier"]
    assert tier["earned"] == "T2_calibrated" and tier["now"] == "T1_profiled"
    assert tier["invalidated"]["reason"] == "the request sizes moved"
    run_canary(platform, ready)   # a fresh canary that earns T2 again
    assert get(platform, ready)["tier"]["now"] == "T2_calibrated"


def test_a_bad_window_is_refused_before_it_runs(platform, ready):  # noqa: F811
    r = platform.post(f"/api/projects/{ready}/stages/canaried/runs", json={"params": {"window_s": 5}})
    assert r.status_code == 409 and "window_s" in r.text


def test_canaried_cannot_start_before_simulated(platform):  # noqa: F811
    pid = platform.post("/api/projects", json={"name": "early"}).json()["id"]
    r = platform.post(f"/api/projects/{pid}/stages/canaried/runs", json={})
    assert r.status_code == 409
