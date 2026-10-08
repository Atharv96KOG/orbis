"""Tests for orbis.economics: the throughput roofline, capacity and cost models, the breakeven gate (Stage 3) and
the ILP shortlist (Stage 4). Real assertions on the behavior the stages promise, including the honest "stay on the
API" answer."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from orbis.catalog.open_models import MODELS
from orbis.catalog.types import (
    Acquisition,
    EndpointOffer,
    GpuOffer,
    ModelPrice,
    PriceStatus,
    ReconciledPrice,
    VendorKind,
)
from orbis.economics import breakeven, shortlist
from orbis.economics.allocation import allocate
from orbis.economics.assumptions import (
    Assumptions,
    AssumptionsError,
    Ranged,
    load_assumptions,
)
from orbis.economics.options import cheapest_offers, configs, single_pool
from orbis.economics.tco import (
    api_cost,
    burst_factor,
    draws,
    fixed_draws,
    self_host_cost,
)
from orbis.economics.throughput import estimate, replica_shapes
from orbis.economics.workload import from_routes, scaled
from orbis.platform.provenance import Method, Tier, Value
from orbis.traffic.types import RouteFingerprint, SizeStats

NOW = datetime(2026, 10, 4, tzinfo=UTC)
A = Assumptions()


def v(x, unit, tier=Tier.T1_PROFILED, method=Method.MEASURED):
    return Value(x, unit, "test fixture", NOW, method, tier)


def route(requests_per_month=3e6, inp=1500, out=300, model="gpt-4o", provider="openai", cv=1.4, peak_to_mean=3.0,
          diurnal=None, spend=None, volume=True):
    mean = requests_per_month / (30 * 86400)
    return RouteFingerprint(
        provider=provider, model=model, service="support-api", models_seen=(model,), detection_ids=(),
        requests_per_month=v(requests_per_month, "requests/month") if volume else None,
        input_tokens_per_month=v(requests_per_month * inp, "tokens/month") if volume else None,
        output_tokens_per_month=v(requests_per_month * out, "tokens/month") if volume else None,
        cached_input_tokens_per_month=v(0.0, "tokens/month") if volume else None,
        spend_usd_per_month=v(spend, "USD/month") if spend is not None else None, observed_days=30,
        mean_rps=v(mean, "requests/s") if volume else None, peak_rps=v(mean * peak_to_mean, "requests/s") if volume else None,
        peak_to_mean=v(peak_to_mean, "ratio") if volume else None, arrival_cv=v(cv, "ratio") if volume else None,
        arrival_family_mix={"gamma": 1.0}, arrival_windows=(), diurnal=tuple(diurnal or [1 / 24] * 24), weekly=(),
        input_tokens=SizeStats(5000, inp, inp * 0.8, inp * 2.5, inp * 4, "lognormal", (0.7, 0.0, inp * 0.8), "measured"),
        output_tokens=SizeStats(5000, out, out * 0.8, out * 2.5, out * 4, "lognormal", (0.7, 0.0, out * 0.8), "measured"),
        latency_e2e_ms=None, latency_ttft_ms=None, tier=Tier.T1_PROFILED if volume else Tier.T0_PRIOR, tier_reasons=())


def offer(provider, gpu, price=None, *, acquisition=Acquisition.ON_DEMAND, kind=VendorKind.NEOCLOUD, gpi=8,
          capex=None, retrieved=NOW, available=True):
    return GpuOffer(provider, kind, acquisition, gpu, gpi, f"{gpi}x-{gpu}", "us-east", price, capex, available,
                    "test", retrieved, "price:test")


OFFERS = [
    offer("neo", "H100-SXM-80GB", 2.50), offer("neo1", "H100-SXM-80GB", 3.00, gpi=1),
    offer("cloud", "L40S-48GB", 1.80, kind=VendorKind.HYPERSCALER, gpi=1),
    offer("amd-cloud", "MI300X-192GB", 3.20, kind=VendorKind.HYPERSCALER),
    offer("neo", "H100-SXM-80GB", 1.90, acquisition=Acquisition.RESERVED_1Y),
    offer("vendor", "H100-SXM-80GB", None, acquisition=Acquisition.BUY, kind=VendorKind.BUY, capex=28_000),
    offer("modal", "H100-SXM-80GB", 3.95, acquisition=Acquisition.SERVERLESS, kind=VendorKind.SERVERLESS, gpi=1),
]
ENDPOINTS = [EndpointOffer("together", "llama-3.3-70b", 0.88, 0.88, "fp8", 131072, "test", NOW, "price:e"),
             EndpointOffer("deepinfra", "llama-3.1-8b", 0.03, 0.05, "bf16", 131072, "test", NOW, "price:e"),
             EndpointOffer("deepinfra", "gpt-oss-20b", 0.03, 0.14, "bf16", 131072, "test", NOW, "price:e"),
             EndpointOffer("amazon bedrock", "qwen3-235b-a22b-2507", 0.22, 0.88, None, 262144, "test", NOW, "price:e")]


def list_price(model="gpt-4o", inp=2.5, out=10.0, cached=1.25):
    return ReconciledPrice("openai", model, PriceStatus.VERIFIED,
                           ModelPrice("openai", model, inp, out, cached, None, None, "litellm", NOW, "price:p"), ())


# --- the roofline -------------------------------------------------------------------------

def test_fp8_halves_the_weights_and_buys_batch_room():
    m = MODELS["llama-3.3-70b"]
    bf16 = estimate(m, "H100-SXM-80GB", 4, "bf16", input_tokens=1000, output_tokens=200, slo_tpot_ms=60,
                    slo_ttft_ms=2000)
    fp8 = estimate(m, "H100-SXM-80GB", 4, "fp8", input_tokens=1000, output_tokens=200, slo_tpot_ms=60,
                   slo_ttft_ms=2000)
    assert fp8.weights_gb == pytest.approx(bf16.weights_gb / 2 * 1.05, rel=0.01)
    assert fp8.max_batch > bf16.max_batch
    assert fp8.requests_per_s > bf16.requests_per_s


def test_a_model_that_does_not_fit_says_why():
    e = estimate(MODELS["llama-3.1-405b"], "L4-24GB", 1, "bf16", input_tokens=1000, output_tokens=200,
                 slo_tpot_ms=60, slo_ttft_ms=2000)
    assert not e.fits and "don't fit" in e.reason
    assert not estimate(MODELS["llama-3.3-70b"], "A100-80GB", 4, "fp8", input_tokens=1000, output_tokens=200,
                        slo_tpot_ms=60, slo_ttft_ms=2000).fits  # A100 has no native FP8


def test_a_tight_slo_is_refused_rather_than_met_on_paper():
    e = estimate(MODELS["llama-3.1-8b"], "L4-24GB", 1, "bf16", input_tokens=1000, output_tokens=200,
                 slo_tpot_ms=20, slo_ttft_ms=2000)
    assert not e.meets_slo and "over the 20 ms SLO" in e.reason


def test_moe_memory_is_total_parameters_but_a_lone_token_reads_only_the_active_ones():
    moe = estimate(MODELS["gpt-oss-120b"], "H100-SXM-80GB", 2, "fp8", input_tokens=1000, output_tokens=200,
                   slo_tpot_ms=60, slo_ttft_ms=2000)
    assert moe.weights_gb > 100  # 117B total parameters at FP8
    dense = estimate(MODELS["llama-3.3-70b"], "H100-SXM-80GB", 2, "fp8", input_tokens=1000, output_tokens=200,
                     slo_tpot_ms=60, slo_ttft_ms=2000)
    assert moe.requests_per_s > dense.requests_per_s  # 5B active beats 70B dense per token


def test_replica_shapes_start_where_the_weights_fit():
    shapes = replica_shapes(MODELS["llama-3.3-70b"], "H100-SXM-80GB", ("bf16", "fp8"))
    assert (4, "bf16") in shapes and (2, "fp8") in shapes and (1, "bf16") not in shapes


def test_vendor_agnostic_devices_are_estimated_by_the_same_rules():
    for gpu in ("MI300X-192GB", "TPU-v6e-32GB", "Trainium2-96GB", "Gaudi3-128GB"):
        shapes = replica_shapes(MODELS["llama-3.3-70b"], gpu, ("bf16", "fp8"))
        assert shapes, gpu
        tp, precision = shapes[0]
        assert estimate(MODELS["llama-3.3-70b"], gpu, tp, precision, input_tokens=1000, output_tokens=200,
                        slo_tpot_ms=80, slo_ttft_ms=3000).fits, gpu


# --- workloads, capacity and cost ---------------------------------------------------------

def test_pooled_volume_is_unknown_if_any_route_is_rather_than_a_partial_sum():
    w = from_routes("pool", [route(), route(model="gpt-4.1", volume=False)])
    assert w.requests_per_month is None and not w.has_volume
    assert any("no measured volume" in n for n in w.notes)


def test_size_buckets_cover_every_request():
    buckets = from_routes("r", [route()]).buckets()
    assert len(buckets) == 9
    assert sum(b.share for b in buckets) == pytest.approx(1.0)
    assert min(b.input_tokens for b in buckets) < 1500 < max(b.input_tokens for b in buckets)


def test_bursty_arrivals_lower_the_utilization_ceiling():
    assert burst_factor(1.0) == 1.0 and burst_factor(0.5) == 1.0
    assert burst_factor(2.0) < burst_factor(1.4) < 1.0


def test_n_plus_one_and_whole_instances_are_paid_for():
    w = from_routes("r", [route(requests_per_month=1e4)])  # a trickle: one replica would do
    c = configs(MODELS["llama-3.1-8b"], {"H100-SXM-80GB"}, w, A)[0]
    eight = single_pool(c, offer("neo", "H100-SXM-80GB", 2.5, gpi=8), w, A)
    one = single_pool(c, offer("neo", "H100-SXM-80GB", 2.5, gpi=1), w, A)
    d = fixed_draws(A)
    small, boxed = self_host_cost(w, [one], A, d), self_host_cost(w, [eight], A, d)
    assert small.replicas[0] == A.min_replicas  # N+1, never below two
    assert small.infra[0] == pytest.approx(2 * c.tp * 2.5 * 730)
    assert boxed.infra[0] == pytest.approx(8 * 2.5 * 730)  # two replicas still rent the whole 8-GPU box


def test_autoscaling_follows_the_diurnal_curve():
    curve = [0.01] * 12 + [0.07] * 12
    w = from_routes("r", [route(requests_per_month=3e8, inp=500, out=200, diurnal=[x / sum(curve) for x in curve],
                                peak_to_mean=1.5)])
    c = next(c for c in configs(MODELS["llama-3.1-8b"], {"H100-SXM-80GB"}, w, A) if c.tp == 1)
    o = offer("neo1", "H100-SXM-80GB", 3.0, gpi=1)
    d = fixed_draws(A)
    always = self_host_cost(w, [single_pool(c, o, w, A)], A, d)
    auto = self_host_cost(w, [single_pool(c, o, w, A, autoscale=True)], A, d)
    assert auto.infra[0] < always.infra[0]


def test_serverless_pays_for_busy_time_and_buy_amortizes_capex():
    w = from_routes("r", [route(requests_per_month=1e5)])
    c = next(c for c in configs(MODELS["llama-3.1-8b"], {"H100-SXM-80GB"}, w, A) if c.tp == 1)
    d = fixed_draws(A)
    serverless = self_host_cost(w, [single_pool(c, OFFERS[-1], w, A)], A, d)
    rented = self_host_cost(w, [single_pool(c, OFFERS[1], w, A)], A, d)
    assert serverless.infra[0] < rented.infra[0] / 5  # thin traffic: idle dedicated GPUs dominate
    bought = single_pool(c, OFFERS[5], w, A)
    per_gpu = bought.gpu_month_usd(d, A)[0]
    expected = 28_000 * 0.85 / 36 + 0.70 * 1.4 * 730 * 0.12 + 0.70 * 150
    assert per_gpu == pytest.approx(expected)


def test_measured_spend_beats_list_prices_and_a_conflict_is_sampled_not_averaged():
    d = draws(A, 500)
    measured = api_cost(from_routes("r", [route(spend=12_345.0)]), list_price(), d)
    assert np.all(measured.total == 12_345.0) and "measured spend" in measured.basis[0]
    w = from_routes("r", [route()])
    lo = ModelPrice("openai", "gpt-4o", 2.5, 10.0, None, None, None, "litellm", NOW, "price:a")
    hi = ModelPrice("openai", "gpt-4o", 5.0, 15.0, None, None, None, "openrouter", NOW, "price:b")
    conflict = api_cost(w, ReconciledPrice("openai", "gpt-4o", PriceStatus.CONFLICT, None, (lo, hi), 0.5), d)
    tokens_in, tokens_out = 3e6 * 1500, 3e6 * 300
    low, high = (tokens_in * 2.5 + tokens_out * 10) / 1e6, (tokens_in * 5 + tokens_out * 15) / 1e6
    assert conflict.total.min() >= low - 1e-6 and conflict.total.max() <= high + 1e-6
    assert conflict.total.std() > 0 and "conflict" in conflict.basis[0]


# --- Stage 3: the breakeven gate ----------------------------------------------------------

def test_a_small_workload_is_told_to_stay_on_the_api():
    a = breakeven.assess(from_routes("r", [route(requests_per_month=5e4)]), "gpt-4o", list_price(), OFFERS,
                         ENDPOINTS, A, samples=400)
    assert a.verdict == "stay_on_api"
    assert a.savings["p90"] <= 0 or a.savings["p50"] < breakeven.MATERIAL_SHARE * float(np.median(a.api.total))
    assert a.breakeven_tokens_per_day["p50"] > a.tokens_per_day


def test_a_large_steady_workload_is_worth_evaluating():
    a = breakeven.assess(from_routes("r", [route(requests_per_month=5e7, cv=1.0, peak_to_mean=1.5)]), "gpt-4o",
                         list_price(), OFFERS, [], A, samples=400)
    assert a.verdict == "evaluate_alternatives"
    assert a.savings["p10"] > 0 and a.best.kind == "self_host"
    assert a.savings_probability > 0.9


def test_no_volume_is_insufficient_evidence_never_an_invented_number():
    a = breakeven.assess(from_routes("r", [route(volume=False)]), "gpt-4o", list_price(), OFFERS, ENDPOINTS, A)
    assert a.verdict == "insufficient_evidence" and a.api is None
    assert "usage export" in a.experiment


def test_breakeven_rises_with_engineering_cost_and_the_calculator_spread_shows_why():
    w = from_routes("r", [route(requests_per_month=1e6)])
    cheap = breakeven.assess(w, "gpt-4o", list_price(), OFFERS, [], replace(A, ops_fte=Ranged(0.1, 0.1, 0.1, "")),
                             samples=200)
    dear = breakeven.assess(w, "gpt-4o", list_price(), OFFERS, [], replace(A, ops_fte=Ranged(1.0, 1.0, 1.0, "")),
                            samples=200)
    assert dear.breakeven_tokens_per_day["p50"] > cheap.breakeven_tokens_per_day["p50"]
    spread = [row["breakeven_tokens_per_day"] for row in dear.calculator]
    assert len(spread) == 4 and spread == sorted(spread)
    assert spread[-1] > 2 * spread[0]  # the costs calculators leave out move the answer a lot


def test_every_answer_carries_the_quality_caveat_and_is_labeled_pre_registration():
    a = breakeven.assess(from_routes("r", [route()]), "gpt-4o-mini", list_price("gpt-4o-mini", 0.15, 0.6, 0.075),
                         OFFERS, ENDPOINTS, A, samples=200)
    d = a.to_dict()
    assert d["pre_registration"] is True
    assert any("quality floor" in c for c in d["caveats"])
    assert d["capability_class"] == "small" and "gpt-oss-20b" in d["candidate_models"]
    assert "llama-3.1-8b" not in d["candidate_models"]  # people preferred it ~35% of the time: below parity


def test_sensitivity_names_the_assumption_that_flips_an_inconclusive_answer():
    w = from_routes("r", [route(requests_per_month=1e6)])
    best = cheapest_offers(OFFERS, A)
    cfg = configs(MODELS["gpt-oss-120b"], {g for _, g, _ in best}, w, A)[0]
    pool = single_pool(cfg, offer("neo", cfg.gpu, 2.5), w, A)
    alt = breakeven.Alternative("self_host", "gpt-oss-120b", "test", self_host_cost(w, [pool], A, draws(A, 100)),
                                pools=[pool])
    api = self_host_cost(w, [pool], A, fixed_draws(A))  # an API bill that exactly equals the self-hosted cost
    rows = breakeven.sensitivity(w, alt, api, A)
    assert rows and rows == sorted(rows, key=lambda r: -r["swing_usd_per_month"])
    assert any(r["flips"] for r in rows)


# --- Stage 4: the shortlist ---------------------------------------------------------------

def test_the_ilp_carries_every_bucket_within_capacity():
    w = from_routes("r", [route(requests_per_month=2e7)])
    cfgs = configs(MODELS["llama-3.3-70b"], {"H100-SXM-80GB", "L40S-48GB"}, w, A)
    offers = {"H100-SXM-80GB": offer("neo", "H100-SXM-80GB", 2.5), "L40S-48GB": offer("neo", "L40S-48GB", 1.0)}
    alloc = allocate(w, cfgs, offers, A)
    assert alloc is not None and alloc.status == "optimal"
    shares = np.array(list(alloc.shares.values()))
    assert np.allclose(shares.sum(axis=0), 1.0, atol=1e-6)
    assert sum(alloc.replicas.values()) >= A.min_replicas
    single = min(allocate(w, [c], offers, A).objective_usd_per_month for c in cfgs if allocate(w, [c], offers, A))
    assert alloc.objective_usd_per_month <= single + 1e-6  # a mix is never worse than the best single config


def test_the_shortlist_keeps_the_baseline_a_managed_endpoint_and_a_competitive_non_nvidia_option():
    w = from_routes("r", [route(requests_per_month=2e7, model="gpt-4o")])
    out = shortlist.build(w, "gpt-4o", list_price(), OFFERS, ENDPOINTS, A, NOW, samples=300)
    cands = out["candidates"]
    assert cands[0]["kind"] == "frontier_api" and 3 <= len(cands) <= shortlist.MAX_CANDIDATES
    kinds = {c["kind"] for c in cands}
    assert "managed_endpoint" in kinds and "self_host" in kinds
    assert len({c["id"] for c in cands}) == len(cands)
    dedicated = [c for c in cands if c["kind"] == "self_host" and c["acquisition"] != "serverless"]
    best = min(c["cost_usd_per_month"]["total"]["p50"] for c in dedicated)
    amd = [c for c in dedicated if c["vendor"] == "amd"]
    # a non-NVIDIA box is listed exactly when it's within reach of the best dedicated NVIDIA option
    priced_amd = shortlist.build(w, "gpt-4o", list_price(), [o for o in OFFERS if o.gpu == "MI300X-192GB"], [], A, NOW,
                                 samples=300)["candidates"][1:]
    amd_best = min(c["cost_usd_per_month"]["total"]["p50"] for c in priced_amd)
    assert bool(amd) == (amd_best <= best * shortlist.NON_NVIDIA_WITHIN)
    for c in cands[1:]:
        assert "saving_vs_api_usd_per_month" in c and c["quality"].startswith("unverified")


def test_old_prices_are_flagged_stale_and_budget_caps_the_list():
    old = [replace(o, retrieved_at=NOW - timedelta(days=30)) for o in OFFERS]
    w = from_routes("r", [route(requests_per_month=2e7)])
    out = shortlist.build(w, "gpt-4o", list_price(), old, [], A, NOW, samples=200)
    assert all(c["stale_prices"] for c in out["candidates"] if c["kind"] == "self_host")
    capped = shortlist.build(w, "gpt-4o", list_price(), OFFERS, [], replace(A, max_budget_usd_per_month=1.0), NOW,
                             samples=200)
    assert [c["kind"] for c in capped["candidates"]] == ["frontier_api"]
    assert any("budget" in n for n in capped["notes"])


def test_shortlist_ids_are_stable_across_runs():
    w = from_routes("r", [route(requests_per_month=2e7)])
    a = shortlist.build(w, "gpt-4o", list_price(), OFFERS, ENDPOINTS, A, NOW, samples=100)
    b = shortlist.build(w, "gpt-4o", list_price(), OFFERS, ENDPOINTS, A, NOW, samples=100)
    assert [c["id"] for c in a["candidates"]] == [c["id"] for c in b["candidates"]]


def test_scaling_a_workload_scales_its_volume_not_its_shape():
    w = from_routes("r", [route()])
    big = scaled(w, 10)
    assert big.requests_per_month.amount == pytest.approx(10 * w.requests_per_month.amount)
    assert big.input_tokens == w.input_tokens and big.arrival_cv == w.arrival_cv


# --- assumptions --------------------------------------------------------------------------

def test_assumptions_override_defaults_and_refuse_typos():
    a = load_assumptions(b'{"ops_fte": 0.75, "headroom": {"mode": 1.2, "low": 1.1, "high": 1.5}, '
                         b'"allowed_providers": ["aws"], "max_budget_usd_per_month": 50000}')
    assert a.ops_fte == Ranged(0.75, 0.75, 0.75, A.ops_fte.why)
    assert a.headroom.mode == 1.2 and a.allowed_providers == ("aws",) and a.max_budget_usd_per_month == 50000
    assert a.overridden == {"ops_fte", "headroom", "allowed_providers", "max_budget_usd_per_month"}
    assert a.value("ops_fte", "FTE").method is Method.ESTIMATED
    assert A.value("ops_fte", "FTE").method is Method.PRIOR
    with pytest.raises(AssumptionsError, match="unknown assumptions: opsfte"):
        load_assumptions(b'{"opsfte": 1}')
    with pytest.raises(AssumptionsError, match="low <= mode <= high"):
        load_assumptions(b'{"headroom": {"mode": 2, "low": 3, "high": 4}}')


def test_gpu_price_sensitivity_reads_the_cheap_end_as_the_bigger_saving():
    w = from_routes("r", [route(requests_per_month=1e6)])
    cfg = configs(MODELS["gpt-oss-120b"], {"H100-SXM-80GB"}, w, A)[0]
    pool = single_pool(cfg, offer("neo", cfg.gpu, 2.5), w, A, sigma=0.2)
    alt = breakeven.Alternative("self_host", "gpt-oss-120b", "test", self_host_cost(w, [pool], A, draws(A, 50)),
                                pools=[pool])
    api = self_host_cost(w, [pool], A, fixed_draws(A))
    row = next(r for r in breakeven.sensitivity(w, alt, api, A) if r["assumption"] == "gpu_price")
    assert row["low"] < 1 < row["high"]  # price multiples of today's
    assert row["saving_p50_at_low"] > row["saving_p50_at_high"]  # cheaper GPUs, bigger saving


def test_every_bill_adds_up_to_its_typical_month():
    from orbis.economics.tco import api_bill, endpoint_bill, self_host_bill
    w = from_routes("r", [route(requests_per_month=2e7)])
    for o in (OFFERS[0], OFFERS[4], OFFERS[5], OFFERS[6]):
        c = next(c for c in configs(MODELS["llama-3.3-70b"], {o.gpu}, w, A) if c.tp <= o.gpus_per_instance or
                 o.acquisition is Acquisition.SERVERLESS)
        pool = single_pool(c, o, w, A)
        if pool is None:
            continue
        bill = self_host_bill(w, [pool], A)
        assert bill["typical_usd_per_month"] == pytest.approx(float(self_host_cost(w, [pool], A, fixed_draws(A)).total[0]),
                                                             abs=0.1)
        assert all(line["usd"] >= 0 and line["why"] for line in bill["lines"])
    labels = [line["label"] for line in self_host_bill(w, [single_pool(configs(MODELS["llama-3.3-70b"], {"H100-SXM-80GB"}, w, A)[0],
                                                                       OFFERS[0], w, A)], A)["lines"]]
    for needed in ("Spare capacity for peaks", "Backup replica (N+1)", "Egress", "Engineering time", "On-call"):
        assert needed in labels
    e = endpoint_bill(w, ENDPOINTS[0], A)
    assert e["typical_usd_per_month"] == pytest.approx(sum(line["usd"] for line in e["lines"]))
    api = api_bill(w, list_price())
    assert api["typical_usd_per_month"] == pytest.approx(2e7 * 1500 / 1e6 * 2.5 + 2e7 * 300 / 1e6 * 10)


def test_stage3_reports_categories_a_switch_point_and_how_ranges_are_made():
    d = breakeven.assess(from_routes("r", [route(requests_per_month=3e6)]), "gpt-4o", list_price(), OFFERS, ENDPOINTS, A,
                         samples=300).to_dict()
    assert set(d["categories"]) <= {"managed_endpoint", "dedicated", "serverless"} and d["categories"]
    for c in d["categories"].values():
        assert c["bill"]["lines"] and "quality_estimate" in c
    assert d["switch_point"]["tokens_per_day_today"] == d["tokens_per_day"] and d["switch_point"]["api_usd_per_mtok"]
    assert d["range_basis"]["samples"] == 300 and d["api_bill"]["lines"]


def test_the_shortlist_carries_bills_quality_and_data_terms_and_filters_on_them():
    w = from_routes("r", [route(requests_per_month=2e7)])
    out = shortlist.build(w, "gpt-4o", list_price(), OFFERS, ENDPOINTS, A, NOW, samples=200)
    for c in out["candidates"]:
        assert c["bill"] and c["data_policy"]["status"]
        if c["kind"] != "frontier_api":
            assert c["quality_estimate"] is not None
    assert out["range_basis"]["samples"] == 200 and out["requirements"]["require_no_training"] is True
    floor = shortlist.build(w, "gpt-4o", list_price(), OFFERS, ENDPOINTS, replace(A, min_quality_win_rate=0.99), NOW,
                            samples=100)
    assert [c["kind"] for c in floor["candidates"]] == ["frontier_api"]
    assert any("preferred them under 99%" in n for n in floor["notes"])


def test_a_hosted_endpoint_answer_still_says_what_would_change_it():
    a = breakeven.assess(from_routes("r", [route(requests_per_month=3e6)]), "gpt-4o", list_price(), [], ENDPOINTS, A,
                         samples=100)
    assert a.best.kind == "managed_endpoint"
    assert [r["assumption"] for r in a.sensitivity] == ["fte_cost_usd_per_year"]


def test_the_naive_calculator_step_has_no_backup_replica():
    w = from_routes("r", [route(requests_per_month=1e6)])
    cfg = next(c for c in configs(MODELS["llama-3.1-8b"], {"H100-SXM-80GB"}, w, A) if c.tp == 1)
    pool = single_pool(cfg, offer("neo1", "H100-SXM-80GB", 3.0, gpi=1), w, A)
    spread = breakeven.calculator_spread(w, pool, rate=2.5e-6, a=A)
    assert spread[0]["breakeven_tokens_per_day"] < spread[1]["breakeven_tokens_per_day"]  # N+1 adds a replica


def test_stage3_skips_endpoints_whose_data_terms_fail_and_models_under_the_quality_floor():
    w = from_routes("r", [route(requests_per_month=3e6, model="gpt-4o-mini")])
    groq = EndpointOffer("groq", "llama-3.1-8b", 0.01, 0.01, None, 131072, "test", NOW, "price:e")
    strict = replace(A, max_retention_days=0)  # groq keeps prompts up to 30 days
    picked = breakeven.assess(w, "gpt-4o-mini", list_price("gpt-4o-mini", 0.15, 0.6, 0.075), [], [groq], strict,
                              samples=50)
    assert all(alt.endpoint is None or alt.endpoint.provider != "groq" for alt in picked.alternatives)
    floor = breakeven.assess(w, "gpt-4o-mini", list_price("gpt-4o-mini", 0.15, 0.6, 0.075), OFFERS, ENDPOINTS,
                             replace(A, min_quality_win_rate=0.45), samples=50)
    assert "llama-3.1-8b" not in floor.candidate_models  # people preferred it ~35% of the time


def test_a_list_setting_given_as_text_is_refused():
    with pytest.raises(AssumptionsError, match="must be a list"):
        load_assumptions(b'{"required_certifications": "SOC 2 Type II"}')


def test_the_best_option_in_each_hyperscaler_is_listed_even_when_it_isnt_cheapest():
    pricey_aws = offer("aws", "H100-SXM-80GB", 6.88, kind=VendorKind.HYPERSCALER, gpi=8)
    w = from_routes("r", [route(requests_per_month=2e7)])
    out = shortlist.build(w, "gpt-4o", list_price(), [*OFFERS, pricey_aws], ENDPOINTS, A, NOW, samples=100)
    clouds = {c["cloud"] for c in out["candidates"] if c.get("cloud")}
    assert "AWS" in clouds  # the Bedrock endpoint or the p5 box, whichever is cheaper on AWS


def test_the_same_option_for_two_workloads_has_two_ids():
    big = shortlist.build(from_routes("frontier", [route(requests_per_month=2e7)]), "gpt-4o", list_price(), OFFERS,
                          ENDPOINTS, A, NOW, samples=100)
    small = shortlist.build(from_routes("small", [route(requests_per_month=2e7)]), "gpt-4o", list_price(), OFFERS,
                            ENDPOINTS, A, NOW, samples=100)
    assert not {c["id"] for c in big["candidates"]} & {c["id"] for c in small["candidates"]}


def test_a_tensor_parallel_config_finds_the_multi_gpu_instance_beside_a_cheaper_single_gpu_one():
    from orbis.economics.options import offer_for
    one = offer("cloud", "H100-SXM-80GB", 2.0, kind=VendorKind.HYPERSCALER, gpi=1)
    eight = offer("cloud", "H100-SXM-80GB", 2.6, kind=VendorKind.HYPERSCALER, gpi=8)
    best = cheapest_offers([one, eight], A)
    choices = best[("cloud", "H100-SXM-80GB", Acquisition.ON_DEMAND)]
    assert offer_for(choices, 1) is one and offer_for(choices, 4) is eight and offer_for([one], 2) is None
    w = from_routes("r", [route(requests_per_month=2e7)])
    tp_cfgs = [c for c in configs(MODELS["llama-3.3-70b"], {"H100-SXM-80GB"}, w, A) if c.tp > 1]
    assert tp_cfgs and allocate(w, tp_cfgs, {"H100-SXM-80GB": choices}, A) is not None
    # Google sells accelerators one at a time, attached in 1/2/4/8: one SKU covers every size
    gcp = offer("gcp", "H100-SXM-80GB", 3.0, kind=VendorKind.HYPERSCALER, gpi=1)
    sizes = [o.gpus_per_instance for o in cheapest_offers([gcp], A)[("gcp", "H100-SXM-80GB", Acquisition.ON_DEMAND)]]
    assert sizes == [1, 2, 4, 8]


def test_an_unpriceable_comparison_is_insufficient_evidence_not_an_open_gate():
    r = replace(route(spend=50_000.0), input_tokens_per_month=None, output_tokens_per_month=None)
    a = breakeven.assess(from_routes("r", [r]), "gpt-4o", list_price(), [], ENDPOINTS, A, samples=200)
    assert a.verdict == "insufficient_evidence"


def test_a_saving_that_is_negligible_even_at_best_is_stay_on_the_api():
    w = from_routes("r", [route(requests_per_month=2e7)])
    # the API price is uncertain (two sources disagree by +-4%), the endpoint costs what the API does: the saving
    # straddles zero, and even its favorable end is a few percent of the bill
    lo = ModelPrice("openai", "gpt-4o", 2.4, 9.6, None, None, None, "litellm", NOW, "price:a")
    hi = ModelPrice("openai", "gpt-4o", 2.6, 10.4, None, None, None, "openrouter", NOW, "price:b")
    price = ReconciledPrice("openai", "gpt-4o", PriceStatus.CONFLICT, None, (lo, hi), 0.08)
    near = [EndpointOffer("deepinfra", "gpt-oss-120b", 2.5, 10.0, None, None, "test", NOW, "price:test")]
    a = breakeven.assess(w, "gpt-4o", price, [], near, A, samples=400)
    api_p50 = float(np.median(a.api.total))
    assert a.savings["p10"] < 0 < a.savings["p90"] < breakeven.MATERIAL_SHARE * api_p50
    assert a.verdict == "stay_on_api" and "favorable end" in a.reason


def test_neocloud_price_volatility_is_not_applied_to_hyperscaler_list_prices():
    from orbis.economics.options import measured_sigma, price_sigma
    measured = {("H100-SXM-80GB", Acquisition.ON_DEMAND): 0.35}
    aws = offer("aws", "H100-SXM-80GB", 4.0, kind=VendorKind.HYPERSCALER)
    neo = offer("neo", "H100-SXM-80GB", 2.5)
    assert measured_sigma(aws, measured) is None and price_sigma(aws, measured) < 0.35
    assert measured_sigma(neo, measured) == 0.35


def test_pooled_routes_on_different_models_stay_on_the_api_at_each_models_own_price():
    r41, r4o = route(requests_per_month=3e6, model="gpt-4.1"), route(requests_per_month=1e6, model="gpt-4o")
    p41, p4o = list_price("gpt-4.1", 2.0, 8.0, 0.5), list_price("gpt-4o", 2.5, 10.0, 1.25)
    w = from_routes("frontier", [r41, r4o])
    out = shortlist.build(w, "gpt-4.1", p41, OFFERS, ENDPOINTS, A, NOW, samples=100, route_prices=[p41, p4o])
    stay = out["candidates"][0]
    each = sum(float(np.median(api_cost(from_routes("x", [r]), p, draws(A, 100)).total))
               for r, p in ((r41, p41), (r4o, p4o)))
    assert stay["cost_usd_per_month"]["total"]["p50"] == pytest.approx(each)
    assert stay["bill"]["typical_usd_per_month"] == pytest.approx(each, rel=1e-3)
    assert stay["model"] == "gpt-4.1 + gpt-4o" and any(x["label"].startswith("gpt-4o:") for x in stay["bill"]["lines"])


def test_traffic_for_registration_carries_the_fitted_distribution_not_just_its_summary():
    """orbis.platform.simulation.write_trace needs family/params to sample real variance, not a flat mean; this is
    the exact data shortlist._traffic hands to Stage 5/6."""
    from orbis.economics.shortlist import _traffic
    w = from_routes("r", [route(requests_per_month=2e7)])
    traffic = _traffic(w)
    for key in ("input_tokens", "output_tokens"):
        assert traffic[key]["family"] == "lognormal" and len(traffic[key]["params"]) == 3
