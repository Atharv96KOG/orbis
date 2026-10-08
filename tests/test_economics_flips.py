import math
from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np

from orbis.economics import flips
from orbis.economics.assumptions import Assumptions
from orbis.economics.tco import CostSamples, draws
from orbis.economics.workload import Workload
from orbis.platform.provenance import Method, Tier, Value
from orbis.traffic.types import SizeStats

WHEN = datetime(2026, 1, 1, tzinfo=UTC)
A = Assumptions()
D = draws(A, 50)
N = 50


def val(x):
    return Value(x, "u", "test", WHEN, Method.MEASURED, Tier.T1_PROFILED)


def workload(rps=2.0):
    size = SizeStats(100, 1000.0, 1000.0, 3000.0, 5000.0, "lognormal", (0.7, 0.0, 1000.0), "measured")
    return Workload("w", (), val(rps * 2_592_000), val(1e9), val(1e8), None, None, rps, rps * 3, 1.0, (1 / 24,) * 24, size,
                    size, True)


def samples(total, infra, ops):
    def full(x):
        return np.full(N, float(x))
    return CostSamples(full(total), full(infra), full(ops), full(0), full(0), full(np.nan))


def option(kind, model, total, infra, ops, parity=True):
    c = SimpleNamespace(kind=kind, model=model, provider="p", acquisition="x", samples=samples(total, infra, ops),
                        pools=[], quality_profile={"parity": parity})
    c.p50 = float(total)
    return c


def analyze(*others, w=None):
    stay = option("frontier_api", "big", 10_000, 10_000, 0, parity=None)
    return flips.analyze(w or workload(), stay, list(others), A, D)


def test_traffic_flip_is_where_a_fixed_ops_cost_stops_paying_for_itself():
    # endpoint: 1,000 ops + 1,000 tokens; API: 10,000. Endpoint wins while 1,000 + 1,000k < 10,000k, so k* = 1000/9000.
    out = analyze(option("managed_endpoint", "cheap", 2_000, 1_000, 1_000))
    down = next(t for t in out["traffic"] if t["direction"] == "down")
    assert out["pick"]["model"] == "cheap" and down["to"]["kind"] == "frontier_api"
    assert math.isclose(down["factor"], 1000 / 9000, rel_tol=1e-3)
    assert math.isclose(down["requests_per_second"], 2.0 * down["factor"], rel_tol=1e-9)
    assert not any(t["direction"] == "up" for t in out["traffic"])             # per-token cost keeps winning as it grows


def test_price_flips_are_exact_because_cost_is_linear_in_price():
    out = analyze(option("managed_endpoint", "cheap", 2_000, 1_000, 1_000), option("managed_endpoint", "next", 3_000, 2_500, 500))
    falls = next(p for p in out["prices"] if p["what"] == "api_falls")
    rises = next(p for p in out["prices"] if p["what"] == "pick_rises")
    assert falls["change_pct"] == -80.0                                          # the API must fall to 2,000
    assert rises["to"]["model"] == "next" and math.isclose(rises["change_pct"], 100.0)  # (3000 - 1000) / 1000 - 1


def test_only_options_that_keep_quality_can_be_the_pick():
    out = analyze(option("managed_endpoint", "weaker", 500, 400, 100, parity=False),
                  option("managed_endpoint", "ok", 2_000, 1_000, 1_000))
    assert out["pick"]["model"] == "ok"


def test_staying_is_the_pick_when_nothing_beats_it_and_nothing_to_compare_gives_none():
    out = analyze(option("managed_endpoint", "dear", 20_000, 10_000, 10_000))
    assert out["pick"]["kind"] == "frontier_api" and not any(p["what"] == "api_falls" for p in out["prices"])
    assert analyze(option("managed_endpoint", "weaker", 500, 400, 100, parity=False)) is None
