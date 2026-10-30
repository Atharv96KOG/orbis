"""Stage 6's sizing engine and the launch settings it writes out (orbis.economics.deploy, orbis.economics.launch)."""
import json
from dataclasses import replace

import pytest
from test_economics import NOW, A, offer, route

from orbis.catalog.open_models import MODELS
from orbis.catalog.types import Acquisition, VendorKind
from orbis.economics import deploy, launch
from orbis.economics.workload import from_routes

L40S = offer("aws", "L40S-48GB", 1.86, kind=VendorKind.HYPERSCALER, gpi=4)
REQ = deploy.Requirements(ttft_ms=2000, tpot_ms=60)
MODEL = MODELS["llama-3.1-8b"]


def workload(requests_per_month=2e7, **kw):
    return from_routes("small", [route(requests_per_month=requests_per_month, model="gpt-4o-mini", **kw)])


def test_every_setting_meets_the_latency_targets_and_fits_the_instance():
    found, _ = deploy.settings(MODEL, L40S, workload(), REQ)
    assert found
    for s in found:
        assert s.estimate.meets_slo and s.estimate.tpot_ms <= REQ.tpot_ms and s.tp <= L40S.gpus_per_instance
    assert len({s.max_num_seqs for s in found}) > 1  # batch limits are part of the search


def test_the_deployment_is_sized_for_the_safe_case_and_carries_n_plus_one():
    w = workload()
    found, _ = deploy.options(MODEL, L40S, w, A, REQ, sigma=0.04, samples=500)
    best = found[0]
    assert best.safe_replicas >= best.replicas["p50"] >= REQ.min_replicas
    assert best.cost["p10"] <= best.cost["p50"] <= best.cost["p90"]
    assert all(o.safe_cost >= best.safe_cost for o in found)


def test_more_traffic_needs_more_replicas_and_a_tighter_target_costs_more():
    w = workload()
    plan = deploy.plan(MODEL, L40S, w, A, replace(REQ, growth=2.0), sigma=0.04, samples=500)
    assert not plan["refused"]
    today, grown = plan["scenarios"][0], plan["scenarios"][1]
    assert grown["safe_replicas"] >= today["safe_replicas"] and grown["growth"] == 2.0
    yours = next(r for r in plan["tradeoff"] if r["is_requirement"])["safe_cost_usd_per_month"]
    tighter = [r["safe_cost_usd_per_month"] for r in plan["tradeoff"] if r["feasible"] and not r["is_requirement"]]
    assert tighter and all(c >= yours for c in tighter)  # a tighter latency target never costs less
    assert {r["metric"] for r in plan["tradeoff"]} == {"first token", "time per output token", "yours"}


def test_measuring_is_worth_a_smaller_safe_deployment():
    plan = deploy.plan(MODEL, L40S, workload(5e7), A, REQ, sigma=0.04, samples=500)
    v = plan["value_of_measuring"]
    assert v["safe_cost_after"] <= v["safe_cost_now"] and v["saving_usd_per_month"] >= 0
    assert v["safe_replicas_after"] <= v["safe_replicas_now"]


def test_a_measurement_calibrates_the_speed_and_narrows_the_range():
    w = workload(5e7)
    found, _ = deploy.settings(MODEL, L40S, w, REQ)
    s = found[0]
    rps = s.estimate.requests_per_s
    points = [{"rate": rps * f, "achieved_rps": rps * f * 0.99, "ttft_p95_ms": 300 * f, "tpot_p95_ms": 30 * f,
               "completed": 300, "failed": 0} for f in (0.5, 0.75, 0.9)]
    points.append({"rate": rps * 1.2, "achieved_rps": rps * 0.95, "ttft_p95_ms": 4000, "tpot_p95_ms": 90,
                   "completed": 300, "failed": 12})
    cal = deploy.calibrate(points, s, REQ)
    assert cal["efficiency"] == pytest.approx(0.9 * 0.99, rel=1e-3) and cal["passing_levels"] == 3
    t0 = deploy.plan(MODEL, L40S, w, A, REQ, sigma=0.04, samples=500)
    t1 = deploy.plan(MODEL, L40S, w, A, REQ, sigma=0.04, samples=500, calibration=cal)
    assert t1["measured"] and t1["value_of_measuring"] is None
    width = lambda c: c["p90"] - c["p10"]
    assert width(t1["best"].replicas) < width(t0["best"].replicas)  # the speed is known: so is the size


def test_no_level_within_the_targets_is_no_calibration():
    s = deploy.settings(MODEL, L40S, workload(), REQ)[0][0]
    cal = deploy.calibrate([{"rate": 1, "achieved_rps": 1, "ttft_p95_ms": 9000, "tpot_p95_ms": 200}], s, REQ)
    assert cal["efficiency"] is None and "no measured load level" in cal["reason"]


def test_an_impossible_target_is_refused_with_the_binding_requirement_and_fixes():
    plan = deploy.plan(MODEL, L40S, workload(), A, replace(REQ, tpot_ms=1.0), sigma=0.04, samples=200)
    assert plan["refused"] and plan["fixes"] and "latency" in plan["binding"]
    over = deploy.plan(MODEL, L40S, workload(), A, replace(REQ, max_budget_usd_per_month=1.0), sigma=0.04, samples=200)
    assert over["refused"] and over["binding"] == "budget" and "raise the budget" in over["fixes"][0]


def test_autoscaling_is_offered_only_where_capacity_can_follow_the_day():
    w = workload(diurnal=[0.01] * 12 + [0.07] * 12)
    on_demand, _ = deploy.options(MODEL, L40S, w, A, REQ, sigma=0.04, samples=300)
    assert any(o.autoscale for o in on_demand)
    auto = next(o for o in on_demand if o.autoscale)
    assert auto.autoscale_min is not None and auto.autoscale_min <= auto.safe_replicas
    reserved = replace(L40S, acquisition=Acquisition.RESERVED_1Y)
    assert not any(o.autoscale for o in deploy.options(MODEL, reserved, w, A, REQ, sigma=0.04, samples=300)[0])


def test_launch_flags_match_the_setting_and_explain_themselves():
    w = workload()
    s = deploy.settings(MODEL, L40S, w, REQ)[0][0]
    flags = launch.vllm_flags(MODEL, tp=s.tp, precision="fp8", max_num_seqs=48, gpu="L40S-48GB", w=w,
                              usage_tags={"agent"})
    by = {f["flag"]: f for f in flags}
    assert by["--max-num-seqs"]["value"] == 48 and by["--quantization"]["value"] == "fp8"
    assert "--enable-prefix-caching" in by and all(f["why"] for f in flags)
    assert by["--max-model-len"]["value"] <= MODEL.context
    cmds = launch.commands(MODEL, flags, gpu="L40S-48GB", tp=1, replicas=5, instance_type="g6e.12xlarge",
                           gpus_per_instance=4, autoscale_min=2)
    assert cmds["vllm"].startswith(f"vllm serve {MODEL.hf_id}") and "--max-num-seqs 48" in cmds["vllm"]
    k8s = cmds["kubernetes"]
    assert "replicas: 5" in k8s and "minReplicaCount: 2" in k8s and "maxReplicaCount: 5" in k8s
    assert "kind: ScaledObject" in k8s and f'model_name="{MODEL.hf_id}"' in k8s
    assert "prometheus.io/scrape" in k8s and "key: nvidia.com/gpu, operator: Exists" in k8s
    assert "NodePool" not in k8s and "node autoscaling" in k8s  # not AWS: say how, don't guess the cloud
    aws = launch.commands(MODEL, flags, gpu="L40S-48GB", tp=1, replicas=5, instance_type="g6e.12xlarge",
                          gpus_per_instance=4, autoscale_min=2, provider="aws")["kubernetes"]
    assert "kind: NodePool" in aws and '"g6e.12xlarge"' in aws and "nvidia.com/gpu: 5" in aws
    fixed = launch.commands(MODEL, flags, gpu="L40S-48GB", tp=1, replicas=5, instance_type="g6e.12xlarge",
                            gpus_per_instance=4)["kubernetes"]
    assert "ScaledObject" not in fixed and "NodePool" not in fixed  # a fixed fleet doesn't scale
    assert cmds["fleet"] == {"instance_type": "g6e.12xlarge", "instances": 2, "replicas_per_instance": 4,
                             "autoscaling_group": {"min": 1, "max": 2}}
    assert "--gpus all" in cmds["docker"] and "vllm/vllm-openai" in cmds["docker"]
    amd = launch.commands(MODEL, flags, gpu="MI300X-192GB", tp=1, replicas=3, instance_type="8-GPU server",
                          gpus_per_instance=8, provider="quote")
    assert "/dev/kfd" in amd["docker"] and "rocm/vllm" in amd["docker"] and "amd.com/gpu" in amd["kubernetes"]
    assert f"vllm serve {MODEL.hf_id}" in amd["docker"] and amd["startup_script_title"] == "startup script for each server"


def test_the_bench_kit_replays_burstiness_and_brackets_capacity():
    w = workload()
    kit = launch.bench_kit(MODEL, [{"key": "tp1-fp8-seqs48", "label": "x", "tp": 1, "capacity_rps": 2.0,
                                    "flags": [{"flag": "--max-num-seqs", "value": 48, "why": ""}]}],
                           w, gpu="L40S-48GB", usd_per_gpu_hour=1.86, sample_basis="test")
    assert kit["burstiness"] == pytest.approx(1 / 1.4 ** 2, rel=1e-2)  # gamma shape 1/CV^2, not Poisson
    rates = [lv["rate_rps"] for lv in kit["levels"]]
    assert min(rates) < 2.0 < max(rates)
    assert kit["quote_usd"] == pytest.approx(kit["gpu_hours"] * 1.86, rel=1e-2)
    assert "--burstiness" in kit["steps"][0]["load_runs"][0] and "orbis_setting=tp1-fp8-seqs48" in kit["steps"][0]["load_runs"][0]


def test_benchmark_results_parse_from_concatenated_vllm_result_files():
    one = {"orbis_setting": "tp1-fp8-seqs48", "orbis_load": "0.5", "request_rate": 1.0, "request_throughput": 0.99,
           "p95_ttft_ms": 420.0, "p95_tpot_ms": 31.0, "median_ttft_ms": 200.0, "completed": 299, "num_prompts": 300,
           "output_throughput": 300.0}
    data = (json.dumps(one) + json.dumps(one | {"orbis_load": "1.0", "request_rate": 2.0}) + "\n{\"x\": 1}").encode()
    points, problems = launch.parse_results(data)
    assert len(points) == 2 and points[0]["failed"] == 1 and points[1]["load_fraction"] == 1.0
    assert len(problems) == 1 and "orbis_setting" in problems[0]
    assert launch.parse_results(b"not json")[0] == []
    assert NOW  # the shared fixtures load


def test_measuring_is_advised_for_latency_risk_or_a_commitment_and_said_optional_otherwise():
    w = workload()
    best = deploy.options(MODEL, L40S, w, A, REQ, sigma=0.04, samples=300)[0][0]
    tight = replace(REQ, tpot_ms=best.setting.estimate.tpot_ms * 1.1)  # the slow end (0.6x) breaks it
    risky = deploy.measure_advice(best, None, 5.0, A, tight, Acquisition.ON_DEMAND)
    assert risky["recommended"] and "latency risk" in risky["reasons"][0]
    value = {"commitment_months": 36, "saving_usd_per_month": 0.0, "gpus_now": 8, "gpus_after": 8}
    bought = deploy.measure_advice(best, value, 5.0, A, replace(REQ, tpot_ms=1e6, ttft_ms=1e6), Acquisition.BUY)
    assert bought["recommended"] and any("commitment" in r for r in bought["reasons"])
    calm = deploy.measure_advice(best, {"saving_usd_per_month": 1.0, "gpus_now": 4, "gpus_after": 4}, 50.0, A,
                                 replace(REQ, tpot_ms=1e6, ttft_ms=1e6), Acquisition.SERVERLESS)
    assert not calm["recommended"] and calm["summary"].startswith("Optional")
