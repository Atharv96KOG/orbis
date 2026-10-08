from datetime import UTC, datetime

import pytest

from orbis.catalog.types import Acquisition, GpuOffer, VendorKind
from orbis.platform import registration

NOW = datetime(2026, 10, 6, tzinfo=UTC)
LOCK = {"locked_at": "2026-10-06T00:00:00+00:00", "shortlist_run_id": "r", "price_snapshot_ids": ["price:1"],
       "requirements": {"peak_rps": 8.0, "growth": 1.0, "ttft_ms": 2000.0, "tpot_ms": 60.0, "min_replicas": 2}}
ASSUMPTIONS = {"slo_ttft_ms": 2000.0, "slo_tpot_ms": 60.0, "headroom": {"mode": 1.25}}
HOURLY = [2.0] * 12 + [4.0] * 11 + [8.0]
GROUP = {"workload": "w", "frontier_model": "gpt-4.1",
         "traffic": {"requests_per_month": 1e6, "mean_rps": 3.0, "peak_rps": 8.0, "arrival_cv": 1.0,
                     "hourly_peak_rps": HOURLY, "input_tokens": {"p50": 1000, "p95": 4000, "method": "measured"},
                     "output_tokens": {"p50": 200, "p95": 600, "method": "measured"}}}
COST = {"total": {"p10": 900, "p50": 1000, "p90": 1200}, "infra": {"p50": 800}, "ops": {"p50": 200},
        "replicas": {"p10": 0, "p50": 0, "p90": 0}}


def hardware_decision(replicas_p90=0):
    serving = {"batch": 16, "max_batch": 64, "tpot_ms": 30.0, "ttft_ms": 150.0, "requests_per_s": 2.0,
               "output_tokens_per_s": 400.0, "kv_gb_per_sequence": 0.1, "weights_gb": 20.0, "fits": True, "reason": ""}
    return {"id": "abc", "kind": "self_host", "model": "gpt-oss-20b", "provider": "aws", "acquisition": "on_demand",
            "hardware": [{"gpu": "L40S-48GB", "tp": 1, "precision": "fp8", "provider": "aws", "instance_type": "g6e.xlarge",
                          "gpus_per_instance": 1, "region": "us-east-1", "acquisition": "on_demand", "autoscale": False,
                          "load_share": 1.0, "serving": serving}],
            "prices": [{"what": "L40S-48GB on_demand", "amount": 2.0, "unit": "USD/GPU-hour"}],
            "cost_usd_per_month": COST | {"replicas": {"p90": replicas_p90}},
            "latency_ms": {"ttft_p95_ms": 150.0, "tpot_ms": 30.0}, "basis": ["x"]}


def test_hardware_plan_carries_the_locked_gpu_batch_latency_and_cost():
    plan = registration.build_plan(hardware_decision(), GROUP, ASSUMPTIONS, LOCK, NOW)
    pool = plan["hardware"][0]
    assert plan["path"] == "hardware" and plan["measured"] is False and plan["status"] == "planned"
    assert (pool["gpu"], pool["precision"], pool["gpus_per_replica"], pool["instance_type"]) == ("L40S-48GB", "fp8", 1, "g6e.xlarge")
    assert pool["serving"]["batch_size"] == 16 and pool["serving"]["max_batch_size"] == 64
    assert pool["usd_per_gpu_hour"] == 2.0 and pool["vram_gb"] == 48
    assert plan["latency"]["e2e_p50_ms"] == 150 + 200 * 30 and plan["latency"]["meets_slo"] is True
    assert plan["cost"]["usd_per_month"]["p50"] == 1000
    assert plan["selected"]["hf_id"] == "openai/gpt-oss-20b" and plan["selected"]["mixture_of_experts"] is True


def test_replicas_come_from_the_peak_rate_and_headroom_unless_the_shortlist_sized_them():
    derived = registration.build_plan(hardware_decision(), GROUP, ASSUMPTIONS, LOCK, NOW)
    assert derived["hardware"][0]["peak_replicas"] == 5 and derived["max_gpus"] == 5   # ceil(8 x 1.25 / 2.0)
    sized = registration.build_plan(hardware_decision(replicas_p90=3), GROUP, ASSUMPTIONS, LOCK, NOW)
    assert sized["hardware"][0]["peak_replicas"] == 3 and "shortlist" in sized["hardware"][0]["replicas_basis"]


def test_the_benchmark_is_planned_from_the_locked_requirements():
    plan = registration.build_plan(hardware_decision(), GROUP, ASSUMPTIONS, LOCK, NOW)
    pool = plan["benchmark"]["pools"][0]
    # 25/50/75/100/125% of the required peak (8.0 rps, growth 1x) -- not quartiles of the hourly curve
    assert [p["rps"] for p in pool["load_points"]] == [2.0, 4.0, 6.0, 8.0, 10.0]
    peak = pool["load_points"][3]
    assert peak["per_replica_rps"] == 8.0 / 5 and peak["requests"] == 200
    assert abs(peak["duration_min"] - 200 / (8.0 / 5) / 60) < 0.01
    hours = sum(p["duration_min"] for p in pool["load_points"]) / 60
    assert abs(pool["usd"] - round(hours * 2.0, 2)) < 0.01 and plan["benchmark"]["quote_usd"] == pool["usd"]


def test_load_points_fall_back_to_the_load_curve_when_a_lock_predates_requirements():
    old_lock = {k: v for k, v in LOCK.items() if k != "requirements"}
    plan = registration.build_plan(hardware_decision(), GROUP, ASSUMPTIONS, old_lock, NOW)
    pool = plan["benchmark"]["pools"][0]
    assert [p["rps"] for p in pool["load_points"]] == [2.0, 4.0, 8.0]  # quartiles of the hourly curve, deduplicated


def test_a_managed_endpoint_has_no_hardware_and_becomes_a_probe():
    decision = {"id": "m", "kind": "managed_endpoint", "model": "gpt-oss-20b", "provider": "darkbloom",
                "acquisition": "per_token", "hardware": [], "cost_usd_per_month": COST,
                "prices": [{"what": "gpt-oss-20b input", "amount": 0.1, "unit": "USD/Mtok"},
                           {"what": "gpt-oss-20b output", "amount": 0.4, "unit": "USD/Mtok"}]}
    plan = registration.build_plan(decision, GROUP, ASSUMPTIONS, LOCK, NOW)
    assert plan["path"] == "managed_endpoint" and plan["max_gpus"] == 0 and plan["hardware"] == []
    assert plan["benchmark"]["kind"] == "probe" and plan["latency"]["ttft_ms"] is None
    per_request = (1000 * 0.1 + 200 * 0.4) / 1e6
    assert abs(plan["benchmark"]["quote_usd"] - round(per_request * 200 * 5, 2)) < 0.01  # 5 load points now


def test_without_a_measured_peak_the_replicas_say_what_is_missing():
    group = GROUP | {"traffic": {}}
    pool = registration.build_plan(hardware_decision(), group, ASSUMPTIONS, LOCK, NOW)["hardware"][0]
    assert pool["peak_replicas"] is None and "peak rate" in pool["replicas_basis"]


# --- the person's own GPU configuration ---------------------------------------------------

TRAFFIC_MEANS = {"input_tokens": {"mean": 1200, "p50": 1000, "p95": 4000, "method": "measured"},
                 "output_tokens": {"mean": 220, "p50": 200, "p95": 600, "method": "measured"}}


def offer(gpu, rate, acquisition=Acquisition.ON_DEMAND):
    return GpuOffer("aws", VendorKind.HYPERSCALER, acquisition, gpu, 1, "x", None, rate, None, True, "t", NOW, "s")


def test_config_is_checked():
    assert registration.clean_config(None) == {}
    ok = registration.clean_config({"gpu": "L40S-48GB", "precision": "fp8", "batch_size": "32", "max_gpus": 4})
    assert ok["batch_size"] == 32 and ok["gpus_per_replica"] == 1
    for bad in ({"gpu": "nope", "precision": "fp8"}, {"gpu": "L40S-48GB", "precision": "fp3"},
                {"gpu": "L40S-48GB", "precision": "fp8", "batch_size": 0},
                {"gpu": "L40S-48GB", "precision": "fp8", "usd_per_gpu_hour": -1}):
        with pytest.raises(ValueError):
            registration.clean_config(bad)


def test_own_configuration_is_estimated_sized_to_the_peak_and_priced():
    group = GROUP | {"traffic": GROUP["traffic"] | TRAFFIC_MEANS}
    cfg = registration.clean_config({"gpu": "L40S-48GB", "precision": "fp8", "batch_size": 8})
    plan = registration.build_plan(hardware_decision(), group, ASSUMPTIONS, LOCK, NOW, cfg, [offer("L40S-48GB", 1.5), offer("L40S-48GB", 1.2)])
    pool = plan["hardware"][0]
    assert plan["configured_by"] == "you" and pool["serving"]["batch_size"] <= 8
    assert pool["usd_per_gpu_hour"] == 1.2 and "cheapest on-demand" in pool["rate_source"]  # the cheaper offer wins
    assert pool["max_gpus"] == pool["peak_replicas"] and pool["carries_peak"] is True
    assert pool["usd_per_month_always_on"] == pytest.approx(pool["max_gpus"] * 1.2 * 730 + 200, abs=0.01)
    assert plan["locked_hardware"][0]["gpu"] == "L40S-48GB"                         # what was locked stays visible


def test_a_gpu_cap_fixes_the_replicas_and_says_whether_they_carry_the_peak():
    group = GROUP | {"traffic": GROUP["traffic"] | TRAFFIC_MEANS}
    cfg = registration.clean_config({"gpu": "L40S-48GB", "precision": "fp8", "batch_size": 1, "max_gpus": 1, "usd_per_gpu_hour": 2.0})
    pool = registration.build_plan(hardware_decision(), group, ASSUMPTIONS, LOCK, NOW, cfg, [])["hardware"][0]
    assert pool["max_gpus"] == 1 and pool["needed_replicas_for_peak"] > 1 and pool["carries_peak"] is False
    assert pool["rate_source"] == "entered by you" and pool["usd_per_gpu_hour"] == 2.0


def test_a_configuration_that_cannot_run_the_model_says_why():
    group = GROUP | {"traffic": GROUP["traffic"] | TRAFFIC_MEANS}
    cfg = registration.clean_config({"gpu": "L4-24GB", "precision": "bf16", "usd_per_gpu_hour": 1.0})  # 21 GB of weights x2
    pool = registration.build_plan(hardware_decision(), group, ASSUMPTIONS, LOCK, NOW, cfg, [])["hardware"][0]
    assert pool["serving"]["fits"] is False and pool["serving"]["reason"]


# --- recommended configuration ----------------------------------------------------------

def test_recommend_config_picks_the_cheapest_that_fits_and_meets_the_slo():
    group = GROUP | {"traffic": GROUP["traffic"] | TRAFFIC_MEANS}
    # L4-24GB is cheapest but only fits gpt-oss-20b (20GB bf16 weights) at int4 (0.5 bytes/weight): a real, legitimate
    # option, correctly preferred over the pricier GPUs that only need bf16/fp8 to fit
    offers = [offer("L4-24GB", 0.5), offer("L40S-48GB", 1.0), offer("A100-80GB", 1.35)]
    out = registration.recommend_config("gpt-oss-20b", group["traffic"], ASSUMPTIONS, offers)
    assert out is not None and out["gpu"] == "L4-24GB" and out["precision"] == "int4"
    assert out["meets_slo"] is True and "fits the model" in out["why"]
    # with only bf16-range options on the table, the next-cheapest real fit wins instead
    out2 = registration.recommend_config("gpt-oss-20b", group["traffic"], ASSUMPTIONS, offers[1:])
    assert out2["gpu"] == "L40S-48GB"


def test_recommend_config_prefers_vidur_ready_on_a_tie(monkeypatch):
    from dataclasses import replace

    from orbis.catalog.open_models import MODELS
    monkeypatch.setitem(MODELS, "gpt-oss-20b",
                        replace(MODELS["gpt-oss-20b"], vidur_profile={"id": "x", "devices": ("a100",)}))
    group = GROUP | {"traffic": GROUP["traffic"] | TRAFFIC_MEANS}
    # same price for A100 and an equivalent non-Vidur GPU: Vidur-ready one should win the tie
    offers = [offer("A100-80GB", 1.0), offer("H100-SXM-80GB", 1.0)]
    out = registration.recommend_config("gpt-oss-20b", group["traffic"], ASSUMPTIONS, offers)
    assert out["gpu"] == "A100-80GB" and out["vidur_ready"] is True


def test_recommend_config_is_none_without_an_offer_or_sizes():
    assert registration.recommend_config("gpt-oss-20b", GROUP["traffic"] | TRAFFIC_MEANS, ASSUMPTIONS, []) is None
    assert registration.recommend_config("gpt-oss-20b", {}, ASSUMPTIONS, [offer("A100-80GB", 1.0)]) is None


def test_plan_for_hardware_carries_the_suggestion(monkeypatch):
    import orbis.platform.registration as reg

    def fake_locked(session, store, project):
        return hardware_decision(), GROUP | {"traffic": GROUP["traffic"] | TRAFFIC_MEANS}, ASSUMPTIONS, LOCK, NOW
    monkeypatch.setattr(reg, "_locked", fake_locked)
    monkeypatch.setattr(reg.pricing, "load", lambda *a, **k: [offer("L40S-48GB", 1.0)])
    monkeypatch.setattr(reg.panel, "effective", lambda s, st, p, a: reg.panel._overlay(a, None))
    plan = reg.plan_for(None, None, None)
    assert plan["suggested_config"] is not None and plan["suggested_config"]["gpu"] == "L40S-48GB"


def test_replay_fixture_outside_the_fixtures_dir_is_refused():
    with pytest.raises(ValueError, match="no replay fixture"):
        registration._load_replay_fixture("../../../etc/passwd")
    with pytest.raises(ValueError, match="no replay fixture"):
        registration._load_replay_fixture("not-a-real-fixture.json")


def test_replay_fixture_loads_and_measures_the_plan():
    fixture = registration._load_replay_fixture("gpt-oss-20b_l40s_fp8.json")
    assert fixture["engine"] == "vllm" and len(fixture["load_points"]) == 5
    plan = registration.build_plan(hardware_decision(), GROUP, ASSUMPTIONS, LOCK, NOW)
    measured = registration._apply_measurement(plan, fixture, LOCK["requirements"], mode="replay",
                                               source="replay fixture: test")
    assert measured["measured"] is True and measured["tier"] == "T1_profiled" and measured["mode"] == "replay"
    assert measured["engine"] == "vllm"
    points = measured["benchmark"]["pools"][0]["load_points"]
    peak = points[3]  # "required peak"
    assert peak["predicted"]["ttft_ms"] == 150.0  # the roofline's own T0 prediction, kept alongside
    assert peak["measured"]["ttft_ms"]["p95"] == 341
    assert peak["meets_requirements"] is True  # 341ms TTFT / 51.3ms TPOT both clear the 2000/60ms requirement
    overload = points[4]  # "25% above required peak: where it breaks"
    assert overload["measured"]["tpot_ms"]["p95"] == 78.4 > LOCK["requirements"]["tpot_ms"]
    assert overload["meets_requirements"] is False  # TPOT alone breaks the SLO at this load
