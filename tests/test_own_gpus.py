"""Hosted endpoints against your own GPUs, and the recommendation for a workload (orbis.economics.own_gpus)."""
from dataclasses import replace

from test_economics import ENDPOINTS, NOW, OFFERS, A, list_price, offer, route

from orbis.catalog.types import EndpointOffer, VendorKind
from orbis.economics import shortlist
from orbis.economics.workload import from_routes


def build(requests_per_month, a=A, endpoints=ENDPOINTS, offers=OFFERS, **kw):
    w = from_routes("w", [route(requests_per_month=requests_per_month, **kw)])
    return shortlist.build(w, "gpt-4o", list_price(), offers, endpoints, a, NOW, samples=200)


def test_a_small_peaky_workload_is_recommended_a_hosted_endpoint_and_told_when_owning_would_pay():
    g = build(3e6)
    rec = g["recommendation"]
    assert rec["kind"] == "hosted" and rec["candidate_id"] in {c["id"] for c in g["candidates"]}
    cmp = g["hosted_vs_own"]
    assert cmp["available"] and cmp["verdict"] in ("hosted_cheaper_until", "hosted_always")
    assert cmp["own"]["fixed_usd_per_month"] > 0 and len(cmp["curve"]) >= 5
    hosted = [p["hosted_usd_per_month"] for p in cmp["curve"]]
    assert hosted == sorted(hosted)  # per token: a straight line up
    assert {lv["lever"].split(" ")[0] for lv in cmp["levers"]} >= {"GPUs", "steady"}


def test_answering_that_data_must_stay_in_your_account_rules_hosted_out():
    g = build(3e6, a=replace(A, data_in_own_account=True))
    assert g["hosting_requirements"] and not any(c["kind"] == "managed_endpoint" for c in g["candidates"])
    assert g["recommendation"]["kind"] == "own_gpus" and "own cloud account" in g["recommendation"]["why"]
    assert any("left out because" in n and "third-party GPU clouds" in n for n in g["notes"])
    allowed = [c for c in g["candidates"] if c["kind"] == "self_host"]
    assert all(c["acquisition"] == "buy" or c["cloud"] for c in allowed)  # your hardware, or your cloud account
    assert "what the requirement costs" in g["recommendation"]["why"]


def test_a_large_steady_workload_on_cheap_gpus_is_recommended_its_own_gpus():
    dear = [EndpointOffer("together", "gpt-oss-120b", 0.9, 0.9, "fp8", 131072, "test", NOW, "price:e")]
    cheap_gpus = OFFERS + [offer("neo", "H100-SXM-80GB", 1.2, acquisition=OFFERS[4].acquisition)]
    g = build(3e8, endpoints=dear, offers=cheap_gpus, cv=1.0, peak_to_mean=1.2)
    assert g["recommendation"]["kind"] == "own_gpus", g["recommendation"]["why"]
    assert g["hosted_vs_own"]["verdict"] == "own_cheaper"


def test_nothing_cheaper_than_the_api_says_stay():
    g = build(2e4, endpoints=[], offers=[offer("aws", "H100-SXM-80GB", 9.0, kind=VendorKind.HYPERSCALER)])
    assert g["recommendation"]["kind"] == "stay_on_api"
    assert g["recommendation"]["candidate_id"] == g["candidates"][0]["id"]


def test_stage_3_applies_the_same_rule_no_hosted_endpoints_or_third_party_gpu_clouds():
    from orbis.economics import breakeven
    w = from_routes("w", [route(requests_per_month=5e7, cv=1.0, peak_to_mean=1.2)])
    a = replace(A, data_in_own_account=True)
    res = breakeven.assess(w, "gpt-4o", list_price(), OFFERS, ENDPOINTS, a, samples=200)
    assert res.best is None or res.best.kind == "self_host"
    for alt in res.alternatives:
        assert alt.kind == "self_host"
        assert all(p.provider in ("cloud", "amd-cloud", "vendor") for p in alt.pools)  # hyperscaler or bought
