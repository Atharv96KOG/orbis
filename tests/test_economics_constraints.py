"""The constraints a customer puts on a configuration: what each row says, and that nothing which breaks a limit is
ever recommended."""
import json

import pytest

from orbis.catalog.types import Acquisition, GpuOffer, VendorKind
from orbis.economics import constraints as limits
from orbis.economics.assumptions import AssumptionsError, load_assumptions


def rows(checks):
    return {r["constraint"]: r for r in checks}


def candidate(usd, ttft=100.0, tpot=20.0, capacity=10.0, latency=None, **kw):
    c = limits.Constraints(**kw.pop("c", {"slo_ttft_ms": 200.0, "slo_tpot_ms": 30.0, "max_budget_usd_per_month": 5000.0,
                                        "min_throughput_rps": 5.0}))
    checks = limits.check(c, usd_per_month=usd, ttft_ms=ttft, tpot_ms=tpot, capacity_rps=capacity, gpu="A100-80GB")
    return {"checks": checks, "usd_per_month": usd, "latency_ms": latency if latency is not None else ttft}


def test_only_the_constraints_the_customer_set_produce_rows():
    assert limits.check(limits.Constraints(), usd_per_month=1.0, ttft_ms=1.0) == []
    got = rows(limits.check(limits.Constraints(max_budget_usd_per_month=100.0), usd_per_month=120.0))
    assert list(got) == ["budget"] and got["budget"]["status"] == "fail"


def test_each_limit_passes_at_the_boundary_and_fails_just_past_it():
    c = limits.Constraints(slo_ttft_ms=200.0, slo_tpot_ms=30.0, max_budget_usd_per_month=5000.0, min_throughput_rps=5.0)
    ok = rows(limits.check(c, usd_per_month=5000.0, ttft_ms=200.0, tpot_ms=30.0, capacity_rps=5.0))
    assert {r["status"] for r in ok.values()} == {"pass"}
    bad = rows(limits.check(c, usd_per_month=5000.01, ttft_ms=200.1, tpot_ms=30.1, capacity_rps=4.99))
    assert {r["status"] for r in bad.values()} == {"fail"}


def test_a_value_that_isnt_known_is_unknown_never_a_pass():
    c = limits.Constraints(max_budget_usd_per_month=100.0, slo_ttft_ms=200.0)
    checks = limits.check(c, usd_per_month=None, ttft_ms=50.0)
    assert rows(checks)["budget"]["status"] == "unknown" and limits.verdict(checks) == "unverified"
    assert limits.verdict(limits.check(c, usd_per_month=50.0, ttft_ms=50.0)) == "meets"
    assert limits.verdict(limits.check(c, usd_per_month=500.0, ttft_ms=None)) == "violates"


def test_gpu_and_provider_limits():
    c = limits.Constraints(allowed_gpus=("A100-80GB",), excluded_providers=("shadeform",))
    assert rows(limits.check(c, gpu="H100-SXM-80GB", provider="aws"))["allowed_gpus"]["status"] == "fail"
    assert rows(limits.check(c, gpu="A100-80GB", provider="shadeform"))["providers"]["status"] == "fail"
    assert limits.verdict(limits.check(c, gpu="A100-80GB", provider="aws")) == "meets"


def test_offers_are_filtered_to_the_gpus_and_providers_allowed():
    def offer(gpu, provider):
        return GpuOffer(provider, VendorKind.HYPERSCALER, Acquisition.ON_DEMAND, gpu, 1, "x", None, 1.0, None, True,
                        "t", None, "s")
    offers = [offer("A100-80GB", "aws"), offer("H100-SXM-80GB", "aws"), offer("A100-80GB", "gcp")]
    c = limits.Constraints(allowed_gpus=("A100-80GB",), excluded_providers=("gcp",))
    assert [(o.gpu, o.provider) for o in c.offers(offers)] == [("A100-80GB", "aws")]
    assert len(limits.Constraints().offers(offers)) == 3


def test_cost_objective_picks_the_cheapest_candidate_that_holds_every_limit():
    cands = [candidate(4000.0, ttft=150.0), candidate(3000.0, ttft=190.0), candidate(2000.0, ttft=900.0)]  # 3rd: too slow
    pick = limits.choose(cands, "cost")
    assert pick["status"] == "recommended" and pick["recommended_index"] == 1


def test_latency_objective_picks_the_fastest_among_those_that_hold():
    cands = [candidate(4000.0, ttft=150.0), candidate(3000.0, ttft=190.0), candidate(6000.0, ttft=50.0)]  # 3rd: over budget
    assert limits.choose(cands, "latency")["recommended_index"] == 0


def test_a_cheaper_candidate_that_breaks_a_limit_is_never_recommended():
    cands = [candidate(1000.0, capacity=1.0), candidate(4000.0)]  # the cheap one can't carry the throughput floor
    assert limits.choose(cands)["recommended_index"] == 1


def test_when_every_candidate_breaks_a_limit_nothing_is_recommended_and_the_nearest_miss_is_named():
    cands = [candidate(9000.0), candidate(5200.0), candidate(7000.0, ttft=900.0)]
    pick = limits.choose(cands)
    assert pick["status"] == "refused" and pick["recommended_index"] is None
    assert pick["nearest"]["index"] == 1 and pick["nearest"]["breaks"] == ["Monthly budget"]
    assert "5,200" in pick["nearest"]["would_pass_if"][0]


def test_an_unverified_survivor_is_recommended_but_says_what_couldnt_be_checked():
    cands = [candidate(4000.0, capacity=None)]
    pick = limits.choose(cands)
    assert pick["recommended_index"] == 0 and pick["status"] == "unverified"
    assert pick["unverified"] == ["Minimum throughput"]


def test_no_candidates_is_a_refusal_not_a_crash():
    assert limits.choose([])["status"] == "refused"


# --- the assumption fields behind them -------------------------------------------------------

def load(**kw):
    return load_assumptions(json.dumps(kw).encode())


def test_the_new_constraint_fields_load():
    a = load(min_throughput_rps=3, allowed_gpus=["A100-80GB"], objective="latency", max_budget_usd_per_month=9000)
    assert (a.min_throughput_rps, a.allowed_gpus, a.objective, a.max_budget_usd_per_month) == (
        3.0, ("A100-80GB",), "latency", 9000.0)
    assert {"min_throughput_rps", "allowed_gpus", "objective"} <= a.overridden


@pytest.mark.parametrize("bad", [{"objective": "cheapest"}, {"allowed_gpus": ["Z9000"]}, {"allowed_gpus": "A100-80GB"},
                                 {"max_budget_usd_per_month": 0}, {"max_budget_usd_per_month": -5},
                                 {"min_throughput_rps": -1}, {"slo_ttft_ms": 0}, {"slo_tpot_ms": -3}])
def test_nonsense_constraints_are_refused(bad):
    with pytest.raises(AssumptionsError):
        load(**bad)


def test_null_clears_a_nullable_constraint():
    assert load(max_budget_usd_per_month=None).max_budget_usd_per_month is None
