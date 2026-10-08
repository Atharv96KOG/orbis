"""Decision-relative drift: the same cheap simulator, on the old traffic and the new, and whether the answer differs."""
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from test_drift_stats import START, rollup
from test_drift_stats import traffic as sample_traffic
from test_platform_registration import offer

from orbis.drift import samples
from orbis.economics import constraints as limits
from orbis.platform import drift_decision as dd

DECISION = {"id": "abc", "kind": "self_host", "model": "llama-3-8b", "provider": "aws",
            "cost_usd_per_month": {"ops": {"p50": 0}}}
PLAN = {"path": "hardware", "hardware": [{"gpu": "A100-80GB", "precision": "bf16", "gpus_per_replica": 1, "peak_replicas": 2}]}
ASSUMPTIONS = {"slo_ttft_ms": 2000.0, "slo_tpot_ms": 60.0, "headroom": {"mode": 1.25}}
OFFERS = [offer("A100-80GB", 2.0), offer("H100-SXM-80GB", 3.0), offer("L40S-48GB", 1.0)]


def load(rate=1.0, inputs=1.0):
    return {"mean_rps": 2.0 * rate, "peak_rps": 4.0 * rate, "requests_per_month": 2.0 * rate * 30.4375 * 86400,
            "input_tokens": {"mean": 1000 * inputs, "p50": 900 * inputs, "p95": 3000 * inputs, "family": "lognormal",
                             "params": [0.6, 0, 900 * inputs]},
            "output_tokens": {"mean": 200, "p50": 180, "p95": 500, "family": "lognormal", "params": [0.5, 0, 180]}}


def evaluate(now, c=None, pct=10.0, plan=PLAN, decision=DECISION, offers=OFFERS):
    return dd.evaluate(plan=plan, decision=decision, baseline=load(), now_traffic=now, assumptions=ASSUMPTIONS,
                       c=c or limits.Constraints(slo_ttft_ms=2000.0, slo_tpot_ms=60.0), offers=offers, cost_alert_pct=pct)


def test_the_same_traffic_changes_nothing_and_says_nothing():
    r = evaluate(load())
    assert r["decision_changes"] is False and r["reasons"] == [] and not any(r["would_change"].values())
    assert r["recommendation"]["before_label"] == r["recommendation"]["now_label"]


def test_traffic_beyond_what_the_deployed_replicas_carry_is_a_capacity_risk_and_a_cost_move():
    r = evaluate(load(rate=3.0))
    cap = r["capacity"]
    assert r["would_change"]["slo_or_capacity"] and cap["short"] and cap["needed_replicas_at_new_peak"] > cap["deployed_replicas"]
    assert r["would_change"]["cost"] and r["cost"]["change_pct"] > 100
    assert any("replicas" in x for x in r["reasons"])


def test_the_cost_threshold_is_the_customers_to_set():
    assert evaluate(load(rate=3.0), pct=500.0)["would_change"]["cost"] is False
    assert evaluate(load(rate=1.05), pct=1.0)["would_change"]["cost"] in (True, False)   # never raises


def test_a_changed_recommendation_is_reported_with_both_configurations():
    r = evaluate(load(rate=6.0))
    rec = r["recommendation"]
    assert r["would_change"]["recommendation"] and rec["before_label"] != rec["now_label"]
    assert any(x.startswith("the suggested configuration changes") for x in r["reasons"])


def test_longer_prompts_that_break_a_latency_limit_are_a_slo_risk():
    tight = limits.Constraints(slo_ttft_ms=400.0, slo_tpot_ms=60.0)
    assert evaluate(load(), c=tight)["would_change"]["slo_or_capacity"] is False
    r = evaluate(load(inputs=2.5), c=tight)
    assert r["would_change"]["slo_or_capacity"] and r["slo"]["breaks"] == ["Time to first token"]


def test_requests_that_no_longer_fit_the_model_are_caught_not_missed():
    r = evaluate(load(inputs=10.0))   # 30k-token prompts into an 8k-context model
    assert r["would_change"]["slo_or_capacity"] and r["slo"]["cannot_serve"]
    assert any("can't serve the new request sizes" in x for x in r["reasons"])


def test_a_constraint_the_old_traffic_met_and_the_new_breaks_is_named():
    c = limits.Constraints(slo_ttft_ms=2000.0, slo_tpot_ms=60.0, max_budget_usd_per_month=5000.0)
    assert evaluate(load(), c=c)["constraints"]["newly_broken"] == []
    r = evaluate(load(rate=6.0), c=c)
    assert r["constraints"]["newly_broken"] == ["Monthly budget"] and r["would_change"]["constraints"]


def test_a_managed_endpoint_has_only_its_per_token_bill_to_move():
    decision = {"id": "m", "kind": "managed_endpoint", "model": "gpt-oss-20b", "provider": "darkbloom",
                "prices": [{"what": "gpt-oss-20b input", "amount": 0.1, "unit": "USD/Mtok"},
                           {"what": "gpt-oss-20b output", "amount": 0.4, "unit": "USD/Mtok"}]}
    plan = {"path": "managed_endpoint", "hardware": []}
    r = evaluate(load(rate=2.0), plan=plan, decision=decision)
    assert r["path"] == "managed_endpoint" and r["cost"]["change_pct"] == pytest.approx(100.0)
    assert r["decision_changes"] and r["recommendation"] is None and r["capacity"] is None
    assert evaluate(load(), plan=plan, decision=decision)["decision_changes"] is False


def test_a_managed_endpoints_reasons_are_keyed_like_the_hardware_ones():
    decision = {"id": "m", "kind": "managed_endpoint", "model": "gpt-oss-20b", "provider": "darkbloom",
                "prices": [{"what": "gpt-oss-20b input", "amount": 0.1, "unit": "USD/Mtok"},
                           {"what": "gpt-oss-20b output", "amount": 0.4, "unit": "USD/Mtok"}]}
    r = evaluate(load(rate=2.0), plan={"path": "managed_endpoint", "hardware": []}, decision=decision)
    assert list(r["reasons_by_kind"]) == ["cost"] and r["reasons"] == list(r["reasons_by_kind"].values())
    quiet = evaluate(load(), plan={"path": "managed_endpoint", "hardware": []}, decision=decision)
    assert quiet["reasons_by_kind"] == {} and quiet["reasons"] == []


# --- what changed outside the traffic ----------------------------------------------------------

def exo(then, now, pct=10.0):
    return dd.exogenous(plan=PLAN, decision=DECISION, traffic=load(), assumptions=ASSUMPTIONS,
                        c=limits.Constraints(slo_ttft_ms=2000.0, slo_tpot_ms=60.0), offers_then=then, offers_now=now, pct=pct)


def test_unchanged_prices_move_nothing():
    r = exo(OFFERS, OFFERS)
    assert r["available"] and r["price_moved"] is None and r["price_change_pct"] == pytest.approx(0.0)


def test_a_price_drop_on_the_registered_gpu_is_found():
    r = exo(OFFERS, [offer("A100-80GB", 1.0), *OFFERS[1:]])
    assert r["price_moved"] == "drop" and r["price_change_pct"] == pytest.approx(-50.0)


def test_a_price_rise_is_reported_too():
    assert exo(OFFERS, [offer("A100-80GB", 3.0), *OFFERS[1:]])["price_moved"] == "rise"


def test_a_cheaper_option_the_market_opened_since_the_lock_is_news():
    cheap = exo([offer("A100-80GB", 40.0)], [offer("A100-80GB", 40.0), offer("L40S-48GB", 1.0)])
    assert cheap["cheaper_option"] and "L40S-48GB" in cheap["cheaper_option"]["label"]
    assert cheap["cheaper_option"]["vs_deployed_pct"] < -10 and cheap["cheaper_option"]["vs_best_then_pct"] < -10


def test_a_gap_that_was_already_there_when_the_decision_was_made_is_not_news():
    """The deployed A100 costs more than the best option, and did at the lock too: nothing moved, so nothing is said."""
    assert exo(OFFERS, OFFERS)["cheaper_option"] is None


def test_a_managed_endpoint_isnt_repriced_from_gpu_offers():
    r = dd.exogenous(plan={"path": "managed_endpoint", "hardware": []}, decision=DECISION, traffic=load(),
                     assumptions=ASSUMPTIONS, c=limits.Constraints(), offers_then=[], offers_now=[], pct=10.0)
    assert r["available"] is False and "per token" in r["reason"]


# --- turning two samples into the traffic Stage 5 reads ---------------------------------------

def test_both_sides_are_measured_the_same_way_so_the_same_traffic_is_no_change():
    """The bug this guards: a fused fingerprint on one side and a small uploaded sample on the other made unchanged traffic
    read as a 99% drop in rate. The registered plan sets the scale; the samples only say what changed."""
    base = sample_traffic(days=14, per_day=200, seed=1)
    cur = sample_traffic(days=7, per_day=200, seed=2, start=START + timedelta(days=14))
    b, n, basis = dd.traffic_pair(base, cur, load())          # the plan says 2 requests/s; the samples are tiny
    assert basis.startswith("measured") and n["mean_rps"] == pytest.approx(2.0, rel=0.1)
    assert b["mean_rps"] == 2.0
    r = dd.evaluate(plan=PLAN, decision=DECISION, baseline=b, now_traffic=n, assumptions=ASSUMPTIONS,
                    c=limits.Constraints(slo_ttft_ms=2000.0, slo_tpot_ms=60.0), offers=OFFERS, cost_alert_pct=10.0)
    assert r["decision_changes"] is False


def test_a_doubled_request_rate_scales_the_plans_rate_and_leaves_the_sizes_the_samples_measured():
    base = sample_traffic(days=14, per_day=200, seed=1)
    cur = sample_traffic(days=7, per_day=400, seed=2, start=START + timedelta(days=14))
    b, n, _ = dd.traffic_pair(base, cur, load())
    assert n["mean_rps"] == pytest.approx(4.0, rel=0.1) and n["peak_rps"] == pytest.approx(8.0, rel=0.1)
    assert b["input_tokens"]["p50"] == pytest.approx(n["input_tokens"]["p50"], rel=0.2)   # same size distribution


def test_longer_prompts_show_in_the_new_sizes_not_the_baselines():
    base = sample_traffic(days=14, per_day=200, seed=1)
    cur = sample_traffic(days=7, per_day=200, seed=2, in_med=4500.0, start=START + timedelta(days=14))
    b, n, _ = dd.traffic_pair(base, cur, load())
    assert n["input_tokens"]["p50"] > 2.5 * b["input_tokens"]["p50"]


def test_a_usage_export_scales_the_rate_and_carries_the_registered_sizes_over_saying_so():
    base, cur = rollup(21, 172_800, seed=1), rollup(7, 4 * 172_800, start=START + timedelta(days=21), seed=2)
    b, n, basis = dd.traffic_pair(base, cur, load())
    assert "carried over" in basis and n["input_tokens"] == load()["input_tokens"] and b == load()
    assert n["mean_rps"] == pytest.approx(8.0, rel=0.1) and n["peak_rps"] == pytest.approx(16.0, rel=0.1)


def test_too_few_requests_to_measure_sizes_fall_back_to_the_rate_only_path():
    tiny = samples.from_arrays(np.asarray([datetime(2026, 10, 1, tzinfo=UTC).timestamp() + i for i in range(30)]),
                               np.full(30, 100.0), np.full(30, 20.0))
    _, n, basis = dd.traffic_pair(tiny, tiny, load())
    assert "carried over" in basis and n["input_tokens"] == load()["input_tokens"]
