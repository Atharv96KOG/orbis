"""Fusion: volume from exports, shape from logs, priors only for gaps, and the tier computed from all of it."""
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from orbis.platform.provenance import Method, Tier
from orbis.traffic.fingerprint import DetectionRef, fuse, service_key
from orbis.traffic.records import RequestRecord, UsageBucket
from orbis.traffic.types import RouteFingerprint

T0 = datetime(2026, 9, 1, tzinfo=UTC)
NOW = datetime(2026, 10, 4, tzinfo=UTC)
LOG, EXPORT = "evidence:logs", "evidence:export"


def requests(n, *, days, model="gpt-4o-mini", provider="openai", service="checkout", seed=1, source=LOG, cv=1.8):
    rng = np.random.default_rng(seed)
    shape = 1 / cv ** 2
    gaps = rng.gamma(shape, (days * 86400 / n) / shape, n)
    times = np.cumsum(gaps)
    times = times[times < days * 86400]
    tin = rng.lognormal(np.log(900), 0.6, len(times))
    tout = rng.lognormal(np.log(150), 0.6, len(times))
    return [RequestRecord(T0 + timedelta(seconds=float(t)), provider, model, model, service, int(i), int(o), None,
                          1200.0, 300.0, "ok", source) for t, i, o in zip(times, tin, tout, strict=True)]


def daily(days, *, model="gpt-4o-mini", provider="openai", requests_per_day=5000, source=EXPORT, cost=None):
    out = []
    for d in range(days):
        start = T0 + timedelta(days=d)
        out.append(UsageBucket(start, start + timedelta(days=1), provider, model, model, "proj", requests_per_day,
                               requests_per_day * 1000, requests_per_day * 200, requests_per_day * 100, None, False,
                               source))
        if cost is not None:
            out.append(UsageBucket(start, start + timedelta(days=1), provider, model, model, None, None, None, None,
                                   None, cost, None, source))
    return out


def only(doc) -> RouteFingerprint:
    assert len(doc["routes"]) == 1
    return doc["routes"][0]


def test_logs_plus_an_export_over_a_week_earn_t1():
    doc = fuse(requests=requests(40_000, days=8), gateway_sources={LOG}, buckets=daily(8, cost=12.5),
               detections=[DetectionRef("d1", "openai", "gpt-4o-mini-2024-07-18", "services/checkout")], now=NOW,
               retrieved_at={LOG: NOW, EXPORT: NOW - timedelta(days=1)})
    r = only(doc)
    assert r.tier is Tier.T1_PROFILED, r.tier_reasons
    # volume from the export, not the logs: 5000 a day over 8 days, per 30-day month
    assert r.requests_per_month.amount == pytest.approx(5000 * 30)
    assert r.requests_per_month.method is Method.MEASURED and r.requests_per_month.source == EXPORT
    assert r.requests_per_month.retrieved_at == NOW - timedelta(days=1)
    assert r.input_tokens_per_month.amount == pytest.approx(5000 * 1000 * 30)
    assert r.spend_usd_per_month.amount == pytest.approx(12.5 * 30) and r.spend_usd_per_month.unit == "USD/month"
    assert r.mean_rps.amount == pytest.approx(5000 / 86400)
    # shape from the logs
    assert r.arrival_cv.amount > 1.3 and r.arrival_cv.confidence_tier is Tier.T1_PROFILED
    assert max(r.arrival_family_mix, key=r.arrival_family_mix.get) == "gamma"
    assert r.peak_to_mean.method is Method.MEASURED and r.peak_to_mean.amount > 1
    assert r.peak_rps.amount == pytest.approx(r.mean_rps.amount * r.peak_to_mean.amount)
    assert r.input_tokens.method == "measured" and r.input_tokens.p50 == pytest.approx(900, rel=0.1)
    assert len(r.diurnal) == 24 and len(r.weekly) == 7 and sum(r.diurnal) == pytest.approx(1)
    assert r.latency_e2e_ms["p50"] == 1200
    assert r.detection_ids == ("d1",) and r.archetype is None
    assert r.sources["requests_per_month"] == EXPORT and r.sources["input_tokens"] == LOG
    assert doc["unmatched"]["detected_without_traffic"] == [] and doc["unmatched"]["traffic_without_detection"] == []
    assert RouteFingerprint.from_dict(r.to_dict()) == r  # the stored form round-trips


def test_an_export_alone_gives_measured_volume_and_prior_shape():
    r = only(fuse(buckets=daily(10), now=NOW))
    assert r.requests_per_month.method is Method.MEASURED and r.requests_per_month.confidence_tier is Tier.T1_PROFILED
    assert r.tier is Tier.T0_PRIOR and r.archetype == "conversation"
    assert r.arrival_cv.method is Method.PRIOR and r.peak_to_mean.method is Method.PRIOR
    assert r.input_tokens.method == "prior"
    assert r.input_tokens.mean == pytest.approx(1000, rel=0.01)  # the prior's shape, anchored to the export's mean
    assert any("prior" in reason for reason in r.tier_reasons)
    assert len(r.weekly) == 7 and r.diurnal == ()  # daily buckets show the week, not the day


def test_an_export_without_request_counts_derives_requests_from_tokens():
    buckets = [UsageBucket(T0 + timedelta(days=d), T0 + timedelta(days=d + 1), "anthropic", "claude-sonnet-4-5",
                           "claude-sonnet-4-5", None, None, 2_000_000, 300_000, 0, None, False, EXPORT)
               for d in range(7)]
    r = only(fuse(buckets=buckets, now=NOW))
    assert r.input_tokens_per_month.amount == pytest.approx(2_000_000 * 30)
    assert r.requests_per_month.method is Method.DERIVED and r.requests_per_month.confidence_tier is Tier.T0_PRIOR
    assert any("no request count" in reason for reason in r.tier_reasons)


def test_a_route_with_no_traffic_has_no_volume_and_says_so():
    doc = fuse(detections=[DetectionRef("d9", "anthropic", "claude-sonnet-4-5", "svc/support"),
                           DetectionRef("d8", "vllm", "llama-3.1-8b", "svc/local")], now=NOW)
    r = only(doc)
    assert r.requests_per_month is None and r.input_tokens_per_month is None and not r.has_volume
    assert r.tier is Tier.T0_PRIOR and r.tier_reasons[0].startswith("no traffic measured")
    assert r.input_tokens.method == "prior" and r.arrival_cv.method is Method.PRIOR and r.detection_ids == ("d9",)
    assert doc["unmatched"]["detected_without_traffic"][0]["detection_ids"] == ["d9"]
    assert doc["unmatched"]["not_fingerprinted"][0]["provider"] == "vllm"


def test_a_few_hours_of_logs_are_extrapolated_and_labeled_t0():
    r = only(fuse(requests=requests(600, days=0.25), gateway_sources={LOG}, now=NOW))
    assert r.requests_per_month.method is Method.MEASURED and r.requests_per_month.confidence_tier is Tier.T0_PRIOR
    assert r.tier is Tier.T0_PRIOR
    assert any("extrapolated" in reason for reason in r.tier_reasons)


def test_export_volume_is_split_across_services_by_log_shares():
    logs = requests(3000, days=8, service="checkout", seed=1) + requests(1000, days=8, service="search", seed=2)
    doc = fuse(requests=logs, gateway_sources={LOG}, buckets=daily(8), now=NOW)
    by_service = {r.service: r for r in doc["routes"]}
    total = sum(r.requests_per_month.amount for r in doc["routes"])
    assert total == pytest.approx(5000 * 30)
    share = len([x for x in logs if x.service == "checkout"]) / len(logs)
    assert by_service["checkout"].requests_per_month.amount == pytest.approx(5000 * 30 * share)
    assert by_service["checkout"].requests_per_month.method is Method.DERIVED


def test_duplicate_buckets_are_counted_once_and_gateway_beats_traces():
    doc = fuse(buckets=daily(8) + daily(8), now=NOW)
    assert only(doc).requests_per_month.amount == pytest.approx(5000 * 30)
    gateway = requests(500, days=1, source=LOG)
    traces = requests(500, days=1, source="evidence:traces", seed=5)
    r = only(fuse(requests=gateway + traces, gateway_sources={LOG}, now=NOW))
    assert r.requests_per_month.source == LOG


def test_matching_call_sites_to_routes():
    logs = requests(500, days=1, model="gpt-4o", service="search") + \
        requests(500, days=1, model="claude-3-5-haiku", provider="anthropic", service="support", seed=3)
    doc = fuse(requests=logs, gateway_sources={LOG}, now=NOW, detections=[
        DetectionRef("a", "openai", None, "services/search-api"),           # unresolved model, one openai route
        DetectionRef("b", "azure_openai", "gpt-4o", "services/search-api"),  # Azure is billed apart from OpenAI
    ])
    routes = {r.provider: r for r in doc["routes"]}
    assert routes["openai"].detection_ids == ("a",)
    assert routes["anthropic"].detection_ids == ()
    assert [x["provider"] for x in doc["unmatched"]["traffic_without_detection"]] == ["anthropic"]
    assert doc["unmatched"]["detected_without_traffic"][0]["provider"] == "azure_openai"
    assert routes["azure_openai"].requests_per_month is None


def test_unattributed_costs_are_kept_out_of_routes():
    web_search = UsageBucket(T0, T0 + timedelta(days=1), "openai", None, None, None, None, None, None, None, 3.0, None,
                             EXPORT)
    doc = fuse(buckets=daily(7) + [web_search], now=NOW)
    assert only(doc).spend_usd_per_month is None
    assert doc["unattributed_spend"]["spend_usd_per_month"] == pytest.approx(90)


def test_service_names_meet_across_sources():
    assert service_key("services/checkout-api") == service_key("checkout_svc") == service_key("Checkout") == "checkout"


def test_an_export_and_an_admin_pull_of_the_same_usage_count_once():
    upload = daily(10, source="evidence:upload")
    pulled = [UsageBucket(b.start, b.end, b.provider, b.raw_model, b.model, "proj_1", b.requests, b.input_tokens,
                          b.output_tokens, b.cached_input_tokens, None, False, "evidence:admin") for b in upload]
    once = only(fuse(buckets=upload, now=NOW))
    both = only(fuse(buckets=upload + pulled, now=NOW))
    assert both.requests_per_month.amount == pytest.approx(once.requests_per_month.amount)
    assert any("overlapped another usage source" in r for r in both.tier_reasons)
    # two exports of different months add up
    later = daily(10, source="evidence:october")
    later = [UsageBucket(b.start + timedelta(days=10), b.end + timedelta(days=10), *_rest(b)) for b in later]
    assert only(fuse(buckets=upload + later, now=NOW)).observed_days == pytest.approx(20)


def _rest(b):
    return (b.provider, b.raw_model, b.model, b.project, b.requests, b.input_tokens, b.output_tokens,
            b.cached_input_tokens, b.cost_usd, b.batch, b.source)


def test_volume_is_scaled_over_the_whole_export_window_not_the_active_days():
    from dataclasses import replace
    rows = [replace(b, window_start=T0, window_end=T0 + timedelta(days=30)) for b in daily(3)]
    rows = [rows[0], rows[2]]  # active on day 1 and day 3 of a 30-day export
    r = only(fuse(buckets=rows, now=NOW))
    assert r.observed_days == pytest.approx(30)
    assert r.requests_per_month.amount == pytest.approx(10_000)


def test_the_same_log_uploaded_twice_counts_once():
    logs = requests(2000, days=8)
    twice = logs + [RequestRecord(*(getattr(r, f) for f in RequestRecord.__dataclass_fields__ if f != "source"),
                                  "evidence:logs-again") for r in logs]
    one = only(fuse(requests=logs, gateway_sources={LOG}, now=NOW))
    two = only(fuse(requests=twice, gateway_sources={LOG, "evidence:logs-again"}, now=NOW))
    assert two.requests_per_month.amount == pytest.approx(one.requests_per_month.amount)


def test_minutes_of_log_measure_shape_but_no_monthly_volume():
    rows = [RequestRecord(T0 + timedelta(seconds=30 * i), "openai", "gpt-4o", "gpt-4o", "chat", 900, 150, None, 1000.0,
                          None, "ok", LOG) for i in range(60)]
    r = only(fuse(requests=rows, gateway_sources={LOG}, now=NOW))
    assert r.requests_per_month is None and not r.has_volume
    assert any("too little to extrapolate" in x for x in r.tier_reasons)


def test_batch_share_is_measured_on_an_export_without_request_counts():
    rows = [UsageBucket(b.start, b.end, "anthropic", "claude-sonnet-4-5", "claude-sonnet-4-5", None, None,
                        b.input_tokens, b.output_tokens, None, None, True, EXPORT) for b in daily(9)]
    assert "batch" in {u["tag"] for u in only(fuse(buckets=rows, now=NOW)).usage}


def test_request_sample_is_capped_and_deterministic():
    from orbis.traffic.fingerprint import SAMPLE_SIZE
    rows = requests(SAMPLE_SIZE + 5000, days=8)
    doc = fuse(requests=rows, gateway_sources={LOG}, now=NOW)
    sample = doc["route_samples"][0]
    assert len(sample) == SAMPLE_SIZE  # capped, never the full population
    assert all(r in rows for r in sample)  # every sampled record is a real one, nothing invented
    again = fuse(requests=rows, gateway_sources={LOG}, now=NOW)["route_samples"][0]
    assert sample == again  # same traffic, same sample: reproducible


def test_request_sample_is_the_whole_population_when_small():
    rows = requests(500, days=8)
    doc = fuse(requests=rows, gateway_sources={LOG}, now=NOW)
    assert sorted(doc["route_samples"][0], key=lambda r: r.ts) == sorted(rows, key=lambda r: r.ts)


def test_route_samples_stay_aligned_with_routes_after_match_appends_prior_routes():
    # _match() appends a prior (no-traffic) route for a detected model with no traffic; route_samples must still
    # line up by index with the final routes list, with an empty sample for that appended entry.
    rows = requests(200, days=8, model="gpt-4o-mini")
    doc = fuse(requests=rows, gateway_sources={LOG},
              detections=[DetectionRef("d1", "openai", "gpt-4.1", "services/other")], now=NOW)
    assert len(doc["routes"]) == len(doc["route_samples"]) == 2
    prior = next(i for i, r in enumerate(doc["routes"]) if r.model == "gpt-4.1")
    assert doc["route_samples"][prior] == []


def test_profiled_run_stores_a_sample_artifact_and_patches_the_route(tmp_path):
    import uuid as uuid_mod

    from orbis.platform.objectstore import object_store
    from orbis.platform.profiling import _store_samples
    store = object_store(str(tmp_path / "objects"))
    rows = requests(50, days=8)
    doc = fuse(requests=rows, gateway_sources={LOG}, now=NOW)

    class FakeProject:
        id = uuid_mod.uuid4()

    class FakeRun:
        id = uuid_mod.uuid4()
    patched, artifacts = _store_samples(store, FakeProject(), FakeRun(), doc["routes"], doc["route_samples"])
    assert len(artifacts) == 1
    route = patched[0]
    assert route.sample_key == artifacts[0] and route.sample_n == len(doc["route_samples"][0])
    lines = store.get(artifacts[0]).decode().splitlines()
    assert len(lines) == route.sample_n
    import json
    first = json.loads(lines[0])
    assert set(first) == {"ts", "input_tokens", "output_tokens", "cached_input_tokens", "streamed"}
