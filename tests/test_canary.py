"""Stage 7's pure logic: reading the customer's measurements, windowing, grading against predictions, the one place the
calibrated tier is earned, the savings statement and the manifest."""
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from orbis.canary import bill, calibrate, manifest, measure, savings
from orbis.platform.provenance import Tier

T0 = datetime(2026, 10, 1, tzinfo=UTC)


def row(i, arm="canary", ttft=200.0, e2e=2000.0, tin=1000, tout=200, **kw):
    return {"ts": (T0 + timedelta(seconds=i)).isoformat(), "arm": arm, "ttft_ms": ttft, "e2e_ms": e2e,
            "input_tokens": tin, "output_tokens": tout} | kw


def jsonl(rows):
    return "\n".join(json.dumps(r) for r in rows).encode()


def parse(rows):
    return measure.parse_requests(jsonl(rows), source="evidence:x", name="c.jsonl")


# --- reading what the customer measured ------------------------------------------------------

def test_a_row_is_read_with_aliases_and_a_derived_tpot():
    reqs, report = parse([row(0, arm="self_hosted", ttft=200, e2e=2190, tout=200, status=200),
                          row(1, arm="control", status="error")])
    assert [r.arm for r in reqs] == ["canary", "holdout"] and report.rejected == 0
    assert reqs[0].tpot_ms == pytest.approx((2190 - 200) / 199) and reqs[0].ok is True
    assert reqs[1].ok is False


def test_bad_rows_are_counted_by_reason_and_the_rest_still_read():
    reqs, report = parse([row(0), row(1, arm="mystery"), row(2, e2e=None), row(3, ttft=5000, e2e=2000),
                          {"arm": "canary", "e2e_ms": 5, "input_tokens": 1, "output_tokens": 1},
                          row(5, weight_pct=250), row(6)])
    assert len(reqs) == 2 and report.rejected == 5
    assert {"unknown arm", "missing end-to-end latency", "first token after the last", "missing timestamp",
            "weight outside 0-100"} <= set(report.reasons)


def test_windows_keep_only_the_canary_arms_served_requests_and_drop_sparse_ones():
    rows = [row(i, ttft=100 + i % 50) for i in range(0, 900, 4)]            # 225 requests in the first 15 minutes
    rows += [row(i, arm="holdout") for i in range(0, 900, 3)]               # the control: never in a window
    rows += [row(i, fallback=True) for i in range(0, 900, 5)]               # fell back to the API: not served by the canary
    rows += [row(900 + i) for i in range(30)]                            # a sparse window
    reqs, _ = parse(rows)
    ws, dropped = measure.windows(reqs)
    assert len(ws) == 1 and dropped["too_few_requests"] == 1
    assert ws[0].requests == 225 and ws[0].load_rps == pytest.approx(225 / 900)
    assert 100 <= ws[0].metrics["ttft_p50"] <= 150 and ws[0].metrics["ttft_p99"] >= ws[0].metrics["ttft_p90"]


def test_errors_count_in_the_error_rate_not_in_the_latency_percentiles():
    rows = [row(i) for i in range(100)] + [row(100 + i, e2e=99999.0, ttft=99999.0, status="error") for i in range(20)]
    ws, _ = measure.windows(parse(rows)[0])
    assert ws[0].errors == 20 and ws[0].error_rate == pytest.approx(20 / 120) and ws[0].metrics["e2e_p99"] < 5000


def test_load_buckets_follow_the_observed_load_and_never_split_one_level():
    assert set(measure.bucket_windows([1.0] * 12)) == {0}
    buckets = measure.bucket_windows(list(np.linspace(1, 10, 40)))
    assert sorted(set(buckets)) == [0, 1, 2, 3] and buckets == sorted(buckets)


def test_a_few_distinct_load_levels_are_each_their_own_bucket():
    loads = [0.1] * 5 + [0.2] * 5 + [0.4] * 5
    assert measure.bucket_windows(loads) == [0] * 5 + [1] * 5 + [2] * 5
    assert measure.bucket_windows([0.1, 0.101, 0.2, 0.2005]) == [0, 0, 1, 1]   # a hair apart is the same level


def test_ordinary_noise_on_a_few_rates_never_splits_one_rate_into_two_levels():
    """Poisson noise on ~300 requests per window is several percent: it must not turn four rates into more than four levels."""
    rng = np.random.default_rng(0)
    for seed in range(20):
        rng = np.random.default_rng(seed)
        counts = [int(rng.poisson(rate * 300)) for rate in (1, 2, 3, 4) for _ in range(11)]
        buckets = measure.bucket_windows([c / 300 for c in counts], counts=counts)
        assert sorted(set(buckets)) == [0, 1, 2, 3] and [buckets.count(i) for i in range(4)] == [11] * 4


def test_a_rollout_step_is_held_when_the_canary_fails_more_than_the_holdout():
    rows = ([row(i, weight_pct=5, status="error") for i in range(60)] + [row(i, weight_pct=5) for i in range(60, 400)]
            + [row(i, arm="holdout") for i in range(400)]
            + [row(500 + i, weight_pct=25) for i in range(300)] + [row(500 + i, arm="holdout") for i in range(300)])
    steps = measure.rollout_steps(parse(rows)[0], slo_ttft_ms=2000, slo_tpot_ms=100)
    by = {s["weight_pct"]: s for s in steps}
    assert by[5]["call"] == "hold" and "errors" in by[5]["reasons"][0]
    assert by[25]["call"] == "go" and by[25]["reasons"] == []


def test_a_rollout_step_is_held_when_its_latency_breaks_the_limit():
    rows = [row(i, weight_pct=1, ttft=900) for i in range(200)]
    step = measure.rollout_steps(parse(rows)[0], slo_ttft_ms=500)[0]
    assert step["call"] == "hold" and "TTFT p90" in step["reasons"][0]


# --- the bill and the saving ------------------------------------------------------------------

def test_a_bill_in_either_shape_is_read_and_focus_rows_are_summed_per_period():
    plain = {"periods": [{"start": "2026-10-01", "end": "2026-10-02", "infra_usd": 100, "api_usd": 20}]}
    periods, rep = bill.parse_bill(json.dumps(plain).encode(), source="e", name="b")
    assert periods[0].infra_usd == 100 and periods[0].api_usd == 20 and periods[0].days == 1 and rep.rejected == 0
    focus = [{"ChargePeriodStart": "2026-10-01", "ChargePeriodEnd": "2026-10-02", "EffectiveCost": 60},
             {"ChargePeriodStart": "2026-10-01", "ChargePeriodEnd": "2026-10-02", "EffectiveCost": 40}]
    periods, _ = bill.parse_bill(json.dumps(focus).encode(), source="e", name="b")
    assert len(periods) == 1 and periods[0].infra_usd == 100


def test_bad_bill_rows_are_rejected_not_guessed():
    rows = [{"start": "2026-10-02", "end": "2026-10-01", "infra_usd": 5}, {"start": "2026-10-01", "end": "2026-10-02"},
            {"start": "2026-10-01", "end": "2026-10-02", "infra_usd": -5}]
    periods, rep = bill.parse_bill(json.dumps(rows).encode(), source="e", name="b")
    assert periods == [] and rep.rejected == 3


RATES = savings.Rates(input_usd_per_mtok=2.0, output_usd_per_mtok=8.0, model="gpt-4.1", snapshot_ids=("price:1",))


def daily(n_days, infra=100.0, per_day=400, jitter=0.0, api=None):
    reqs, periods = [], []
    rng = np.random.default_rng(3)
    for d in range(n_days):
        start = T0 + timedelta(days=d)
        for i in range(per_day):
            reqs.append(measure.CanaryRequest(start + timedelta(seconds=i * 60), "canary", 1000, 200, 2000.0, 200.0,
                                              9.0, True, 5.0, False))
        periods.append(bill.BillPeriod(start, start + timedelta(days=1), infra * (1 + jitter * rng.standard_normal()), api))
    return reqs, periods


def test_the_saving_is_the_counterfactual_minus_the_bill_line_by_line():
    reqs, periods = daily(1, infra=100.0)
    out = savings.verify(reqs, periods, RATES)
    baseline = 400 * (1000 * 2.0 + 200 * 8.0) / 1e6   # 400 requests at the pinned frontier rates
    line = out["periods"][0]
    assert line["baseline_usd"] == pytest.approx(baseline, abs=0.01) and line["infra_usd"] == 100.0
    assert out["total_saving_usd"] == pytest.approx(baseline - 100.0, abs=0.01)
    assert out["total_saving_usd"] < 0   # honest at a small canary share: a GPU always on isn't paid for by 400 requests


def test_a_fallback_request_costs_the_api_and_ops_is_added():
    reqs, periods = daily(1, infra=10.0)
    reqs = [measure.CanaryRequest(r.ts, r.arm, r.input_tokens, r.output_tokens, r.e2e_ms, r.ttft_ms, r.tpot_ms, r.ok,
                                  r.weight_pct, i < 100) for i, r in enumerate(reqs)]
    out = savings.verify(reqs, periods, RATES, ops_usd_per_month=3043.75)
    line = out["periods"][0]
    assert line["residual_api_usd"] == pytest.approx(100 * (1000 * 2.0 + 200 * 8.0) / 1e6, abs=0.01)
    assert line["ops_usd"] == pytest.approx(100.0, abs=0.01)


def test_no_floor_below_the_minimum_number_of_periods_and_a_real_one_above_it():
    reqs, periods = daily(3, infra=1.0)
    short = savings.verify(reqs, periods, RATES)
    assert short["floor_usd_per_month"] is None and "at least 7" in short["floor_reason"]
    reqs, periods = daily(10, infra=1.0, jitter=0.2)
    full = savings.verify(reqs, periods, RATES)
    assert full["floor_usd_per_month"] is not None and full["floor_usd_per_month"] < full["mean_saving_usd_per_month"]
    assert "lower bound" in full["floor_basis"]


def test_a_period_with_no_canary_traffic_is_skipped_not_counted_as_a_saving():
    reqs, periods = daily(2)
    periods.append(bill.BillPeriod(T0 + timedelta(days=9), T0 + timedelta(days=10), 500.0, None))
    out = savings.verify(reqs, periods, RATES)
    assert out["counted_periods"] == 2 and out["periods"][-1]["skipped"]


def test_the_pinned_rates_are_checked_against_the_providers_own_bill():
    reqs, periods = daily(1, api=None)
    reqs += [measure.CanaryRequest(T0 + timedelta(seconds=i), "holdout", 1000, 200, 2000.0, 200.0, 9.0, True, None, False)
             for i in range(100)]
    priced = 100 * (1000 * 2.0 + 200 * 8.0) / 1e6
    periods = [bill.BillPeriod(periods[0].start, periods[0].end, 50.0, priced * 1.1)]
    line = savings.verify(reqs, periods, RATES)["periods"][0]
    assert line["pinned_rates_vs_bill"] == pytest.approx(1.1, abs=0.001)


def test_rates_come_from_a_candidates_priced_list():
    prices = [{"what": "gpt-4.1 input", "amount": 2.0, "unit": "USD/Mtok", "snapshot_id": "price:1"},
              {"what": "gpt-4.1 output", "amount": 8.0, "unit": "USD/Mtok", "snapshot_id": "price:1"}]
    assert savings.rates_from_prices(prices, "gpt-4.1") == RATES
    assert savings.rates_from_prices(prices[:1], "gpt-4.1") is None


# --- grading, and the one place T2 is earned --------------------------------------------------

def pairs(per_bucket=12, buckets=4, bias=0.0, noise=0.04, seed=1):
    rng = np.random.default_rng(seed)
    out = []
    for b in range(buckets):
        for i in range(per_bucket):
            base = {"ttft_p50": 90.0 + 30 * b, "ttft_p90": 150.0 + 60 * b, "tpot_p50": 8.0 + b, "tpot_p90": 12.0 + 2 * b,
                    "e2e_p50": 1500.0 + 100 * b, "e2e_p90": 2500.0 + 150 * b}
            meas = {k: v * (1 + bias + noise * rng.standard_normal()) for k, v in base.items()}
            out.append(calibrate.Pair(b, 1.0 + b, f"w{b}-{i}", base, meas))
    return out


CONSTRAINED = ("ttft_p90", "tpot_p90")


def test_whole_buckets_are_held_out_never_random_windows():
    cal, held = calibrate.split(pairs())
    assert {p.bucket for p in cal} == {0, 2} and {p.bucket for p in held} == {1, 3}
    assert not {p.start for p in cal} & {p.start for p in held}


def test_the_conformal_quantile_is_the_finite_sample_corrected_one():
    assert calibrate.conformal_quantile(list(range(1, 4))) is None            # too few for a 90% interval
    r = [i / 100 for i in range(1, 21)]                                         # n=20: ceil(21 * .9)/20 = 0.95 quantile
    assert calibrate.conformal_quantile(r) == pytest.approx(float(np.quantile(r, 0.95)))


def test_enough_held_out_pairs_with_good_coverage_and_low_error_earn_t2():
    graded = calibrate.grade(pairs(per_bucket=24, noise=0.04, seed=0))
    tier, why = calibrate.earn_tier(graded, CONSTRAINED)
    assert tier is Tier.T2_CALIBRATED and why == []
    g = graded["metrics"]["ttft_p90"]
    assert g["heldout_pairs"] == 48 and g["coverage"] >= 0.8 and g["mape"] < 0.15


def test_the_gate_is_conservative_about_well_calibrated_data_but_not_wildly_so():
    """Two metrics at a 5% level reject genuinely calibrated data now and then (measured ~13% over 200 seeds): the
    safe direction, since the remedy is more canary traffic. It must not reject most of it."""
    earned = sum(calibrate.earn_tier(calibrate.grade(pairs(per_bucket=24, noise=0.04, seed=s)), CONSTRAINED)[0]
                 is Tier.T2_CALIBRATED for s in range(60))
    assert earned >= 45


def test_too_few_held_out_pairs_is_t1_and_says_how_many():
    tier, why = calibrate.earn_tier(calibrate.grade(pairs(per_bucket=8)), CONSTRAINED)
    assert tier is Tier.T1_PROFILED and any("16 held-out pair(s), needs 20" in w for w in why)


def test_a_biased_prediction_does_not_earn_t2_even_with_plenty_of_pairs():
    tier, why = calibrate.earn_tier(calibrate.grade(pairs(per_bucket=24, bias=0.30)), CONSTRAINED)
    assert tier is Tier.T1_PROFILED and any("exceeds 15%" in w for w in why)


def test_coverage_significantly_below_nominal_blocks_t2_even_when_the_average_error_is_small():
    p = pairs(per_bucket=24, noise=0.02)
    # the held-out regime misbehaves: calibration buckets were tight, the held-out ones are 12% off but under the MAPE cap
    p = [calibrate.Pair(x.bucket, x.load_rps, x.start, x.predicted,
                        {k: v * (1.12 if x.bucket % 2 else 1.0) for k, v in x.measured.items()}) for x in p]
    tier, why = calibrate.earn_tier(calibrate.grade(p), CONSTRAINED)
    assert tier is Tier.T1_PROFILED and any("below the nominal" in w for w in why)


def test_one_load_level_cannot_be_validated_on_a_different_one():
    tier, why = calibrate.earn_tier(calibrate.grade(pairs(buckets=1, per_bucket=60)), CONSTRAINED)
    assert tier is Tier.T1_PROFILED and any("only one load level" in w for w in why)


def test_no_pairs_is_the_prior_tier_with_a_reason():
    tier, why = calibrate.earn_tier(calibrate.grade([]), CONSTRAINED)
    assert tier is Tier.T0_PRIOR and "nothing was predicted" in why[0]


def test_error_is_reported_per_load_bucket_never_pooled():
    graded = calibrate.grade(pairs(), capacity_rps=10.0)
    rows = graded["by_bucket"]
    assert [r["bucket"] for r in rows] == [0, 1, 2, 3] and rows[1]["role"] == "held out"
    assert rows[2]["load_fraction_of_capacity"] == pytest.approx(0.3) and "ttft_p90_mape" in rows[0]


def test_decision_agreement_compares_the_predicted_and_measured_slo_verdicts():
    graded = calibrate.grade(pairs(per_bucket=24), slo={"slo_ttft_ms": 200.0, "slo_tpot_ms": None})
    assert 0.0 <= graded["metrics"]["ttft_p90"]["decision_agreement"] <= 1.0
    assert "decision_agreement" not in graded["metrics"]["tpot_p90"]


def test_only_the_canary_calibration_code_may_assign_the_calibrated_tier():
    """Reading the tier is fine anywhere (`tier is Tier.T2_CALIBRATED`, `earned == Tier.T2_CALIBRATED.value`); giving it to a
    number is not. Outside orbis/canary/calibrate.py, any other mention is a way to make a T2."""
    allowed_files = {"orbis/platform/provenance.py", "orbis/canary/calibrate.py", "orbis/decision/confidence.py",
                     "orbis/fingerprint/fit.py"}  # the last two are the retired prototype (NEXT_STEPS: to be deleted)
    comparison = re.compile(r"(?:\bis|==|!=)\s+Tier\.T2_CALIBRATED(?:\.value)?")
    root = Path(__file__).resolve().parent.parent
    offenders = []
    for p in (root / "orbis").rglob("*.py"):
        rel = str(p.relative_to(root))
        if rel in allowed_files:
            continue
        for n, line in enumerate(p.read_text().splitlines(), 1):
            rest = comparison.sub("", line)
            if re.search(r"Tier\.T2_CALIBRATED|[\"']T2_calibrated[\"']", rest):
                offenders.append(f"{rel}:{n}: {line.strip()}")
    assert offenders == []


# --- the manifest -----------------------------------------------------------------------------

PLAN = {"path": "hardware", "selected": {"model": "llama-3-8b", "hf_id": "meta-llama/Meta-Llama-3-8B", "provider": "aws",
                                         "context_tokens": 8192},
        "hardware": [{"gpu": "A100-80GB", "vendor": "nvidia", "gpus_per_replica": 2, "precision": "fp8", "peak_replicas": 3,
                      "serving": {"batch_size": 32}}]}


def test_the_manifest_is_the_registered_configuration_and_nothing_else():
    m = manifest.build(PLAN, frontier_model="gpt-4.1")
    assert m["kind"] == "hardware" and m["helm_values"]["replicaCount"] == 3
    args = m["vllm_args"]
    assert args[:3] == ["vllm", "serve", "meta-llama/Meta-Llama-3-8B"]
    assert args[args.index("--tensor-parallel-size") + 1] == "2" and args[args.index("--max-num-seqs") + 1] == "32"
    assert args[args.index("--quantization") + 1] == "fp8"
    assert any("16-bit" in n for n in m["notes"])


def test_every_rollout_step_keeps_a_holdout_on_the_frontier_model():
    steps = manifest.build(PLAN, frontier_model="gpt-4.1")["litellm_steps"]
    assert [s["weight_pct"] for s in steps] == [1, 5, 25]
    for s in steps:
        weights = {d["model_info"]["arm"]: d["litellm_params"]["weight"] for d in s["config"]["model_list"]}
        assert weights["canary"] + weights["holdout"] == 100 and weights["holdout"] >= 75
        assert {d["litellm_params"]["model"] for d in s["config"]["model_list"]} >= {"gpt-4.1"}


def test_a_managed_endpoint_manifest_is_routing_only():
    plan = {"path": "managed_endpoint", "selected": {"model": "gpt-oss-20b", "provider": "darkbloom"}, "hardware": []}
    m = manifest.build(plan, frontier_model="gpt-4.1")
    assert m["kind"] == "managed_endpoint" and m["vllm_args"] == [] and m["helm_values"] is None and len(m["litellm_steps"]) == 3
