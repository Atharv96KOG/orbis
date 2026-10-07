import math
from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np

from orbis.catalog.types import EndpointOffer
from orbis.economics import router
from orbis.economics.assumptions import Assumptions
from orbis.economics.tco import draws
from orbis.economics.workload import Workload
from orbis.platform.provenance import Method, Tier, Value
from orbis.traffic.types import SizeStats

WHEN = datetime(2026, 1, 1, tzinfo=UTC)


def val(x):
    return Value(x, "u", "test", WHEN, Method.MEASURED, Tier.T1_PROFILED)


def workload(method="measured", sigma=0.8, median=1000.0):
    p95 = median * math.exp(1.645 * sigma)
    size = SizeStats(5000, 1500.0, median, p95, p95 * 1.3, "lognormal", (sigma, 0.0, median), method)
    return Workload("w", (), val(100_000_000), val(1e11), val(2e10), None, None, 1.0, 3.0, 1.0, (1 / 24,) * 24, size, size,
                    True)


def cheap(model, matching, counted, inp=0.1, out=0.4):
    endpoint = EndpointOffer("p", model, inp, out, None, None, "openrouter", WHEN, "price:2")
    rows = [{"counted": True, "verdict": "on_par" if i < matching else "weaker"} for i in range(counted)]
    return SimpleNamespace(model=model, provider="p", endpoint=endpoint,
                           quality_profile={"verdict": "on_par", "summary": "s", "rows": rows,
                                            "sources": [{"name": "Epoch AI"}]})


def price(inp=2.0, out=8.0):
    chosen = SimpleNamespace(model="big", input_usd_per_mtok=inp, output_usd_per_mtok=out, source="litellm",
                             snapshot_id="price:1", retrieved_at=WHEN)
    return SimpleNamespace(model="big", chosen=chosen)


A = Assumptions()
D = draws(A, 200)
BASE = (1e11 * 2.0 + 2e10 * 8.0) / 1e6  # 360,000


def plan(*cheaper, w=None, **kw):
    return router.plan(w or workload(), BASE, price(), list(cheaper), A, D, **kw)


def test_the_share_that_can_move_is_what_the_benchmark_evidence_supports():
    many = plan(cheap("a", 70, 100))["options"][0]
    few = plan(cheap("a", 3, 3))["options"][0]
    assert 55 <= many["parity"]["max_share_pct"] < 70                          # 70 of 100: close to 70%, less its margin
    assert few["parity"]["max_share_pct"] < 50                                  # 3 of 3 is thin evidence, not 100%
    assert many["curve"][-1]["pct"] == many["recommended_pct"]                  # savings only grow with the share
    savings = [s["saving_usd"] for s in many["curve"]]
    assert savings == sorted(savings) and len(many["curve"]) == many["parity"]["max_share_pct"]  # every percent


def test_short_requests_carry_fewer_tokens_than_their_share():
    steps = plan(cheap("a", 100, 100))["options"][0]["curve"]
    assert all(s["token_share"] < s["pct"] / 100 for s in steps if s["pct"] < 100)
    cuts = [s["input_tokens_up_to"] for s in steps]
    assert cuts == sorted(cuts)
    median_step = next(s for s in steps if s["pct"] == 50)
    assert abs(median_step["input_tokens_up_to"] - 1000) < 15                   # the 50th percentile is the median


def test_no_benchmark_evidence_means_no_offer_never_a_guess():
    out = plan(cheap("none", 0, 5), cheap("unmeasured", 0, 0))
    assert out["available"] is False and "no cheaper model" in out["reason"]
    assert len(out["skipped"]) == 2


def test_sizes_that_were_not_measured_give_no_plan_and_say_what_to_add():
    out = plan(cheap("a", 100, 100), w=workload(method="prior"))
    assert out["available"] is False and "token counts" in out["reason"]


def test_recommends_the_biggest_saving_and_says_when_a_full_switch_is_cheaper():
    out = plan(cheap("a", 100, 100, 0.1, 0.4), cheap("b", 100, 100, 1.0, 4.0), best_single_usd=100.0)
    assert out["recommended"] == "a" and out["beats_single"] is False


def test_evidence_lists_its_sources():
    out = plan(cheap("a", 100, 100), baseline_basis=["measured spend: usage.csv"])
    rows = {r["what"]: r for r in out["evidence"]}
    assert "usage.csv" in rows["Today's monthly cost"]["source"]
    assert "litellm" in rows["Today's price"]["source"] and "price:1" in rows["Today's price"]["source"]
    assert "measured" in rows["Monthly input tokens"]["source"]
    assert out["options"][0]["price"]["snapshot_id"] == "price:2"


def test_nothing_to_plan_without_a_price_or_baseline():
    assert router.plan(workload(), BASE, SimpleNamespace(model="x", chosen=None), [cheap("a", 100, 100)], A, D) is None
    assert router.plan(workload(), float(np.nan), price(), [cheap("a", 100, 100)], A, D) is None


def test_each_option_carries_its_benchmark_rows():
    row = {"benchmark": "gpqa", "capability": "Reasoning", "name": "GPQA", "source": "epoch", "today": 50.0,
           "candidate": 52.0, "gap": 2.0, "verdict": "on_par", "counted": True, "candidate_link": None}
    c = cheap("a", 1, 1)
    c.quality_profile["rows"] = [row]
    got = plan(c)["options"][0]["benchmarks"]
    assert got == [row]


def test_a_small_bill_says_routing_does_not_pay_and_points_to_a_full_switch():
    out = router.plan(workload(), 3000.0, price(), [cheap("a", 100, 100)], A, D, best_single_usd=1300.0)
    assert out["available"] is False and "doesn't pay at this volume" in out["reason"]
    assert out["best_single_usd_per_month"] == 1300.0 and "$1,700.00" in out["instead"]
