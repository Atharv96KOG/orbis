"""
Decision flip points: what would have to change for the pick to change.

A shortlist says "pick X". A customer's next question is "and if my traffic doubles, or the API gets cheaper?"
Rather than leave that to a person's guess, this solves for the exact thresholds, with the same cost models the
shortlist itself uses.

The pick is the cheapest option that keeps today's quality (the benchmark profile's own parity verdict), or staying on
the API when that is cheaper. The flip points:

  Traffic   Re-price every option at a multiple k of the workload's volume (the same scaling the breakeven gate uses:
            pools' load scales with k and replicas are re-counted), find the nearest k below and above 1 at which a
            different option is cheapest, and refine it by bisection. Options priced per token scale with volume;
            hardware options are re-sized, so their steps and breakevens appear where they really fall.
  Price     Closed form at today's traffic, because prices scale cost linearly: how far the API's price would have to
            fall for staying to win, and how far the pick's own price could rise before the runner-up wins.

The search covers 0.001x to 10,000x of today's volume, the same horizon as the breakeven gate; a flip outside it is
reported as none within that range. Nothing else is a preset: every threshold comes out of the cost models and the
customer's traffic.
"""
from __future__ import annotations

import math
from dataclasses import replace
from typing import Any

import numpy as np

from orbis.economics.assumptions import Assumptions
from orbis.economics.tco import Draws, self_host_cost
from orbis.economics.workload import Workload, scaled

HORIZON = (1e-3, 1e4)  # volume multiples searched; the breakeven gate's range
GRID_POINTS = 57       # log-spaced points scanned before refining a flip by bisection
BISECT_STEPS = 40


def _median(x: np.ndarray) -> float:
    x = x[np.isfinite(x)]
    return float(np.median(x)) if len(x) else math.nan


def _describe(c) -> dict[str, Any]:
    return {"kind": c.kind, "model": c.model, "provider": c.provider, "acquisition": c.acquisition}


def _cost_at(c, w: Workload, k: float, a: Assumptions, d: Draws) -> float:
    """Median monthly cost of an option at k times today's volume."""
    if c.kind == "frontier_api":
        return _median(c.samples.total) * k                       # spend is volume x price
    if c.kind == "managed_endpoint":
        return _median(c.samples.infra) * k + _median(c.samples.ops)  # tokens scale; the ops cost is fixed
    pools = [replace(p, load_units=p.load_units * k, mean_load_units=p.mean_load_units * k) for p in c.pools]
    return _median(self_host_cost(scaled(w, k), pools, a, d).total)


def _cheapest(options: list, w: Workload, k: float, a: Assumptions, d: Draws):
    costs = [(_cost_at(c, w, k, a, d), i) for i, c in enumerate(options)]
    costs = [(x, i) for x, i in costs if math.isfinite(x)]
    return options[min(costs)[1]] if costs else None


def _refine(options: list, w: Workload, lo: float, hi: float, a: Assumptions, d: Draws):
    """The volume multiple between lo and hi (whose cheapest options differ) where the cheapest option changes."""
    at_lo = _cheapest(options, w, lo, a, d)
    for _ in range(BISECT_STEPS):
        mid = math.sqrt(lo * hi)
        if _cheapest(options, w, mid, a, d) is at_lo:
            lo = mid
        else:
            hi = mid
    return hi


def analyze(w: Workload, stay, candidates: list, a: Assumptions, d: Draws) -> dict[str, Any] | None:
    """The flip points for one workload, or None when nothing can be priced.

    `stay` is the stay-on-the-API candidate; `candidates` the shortlist's other options (with their samples, pools and
    quality profiles)."""
    eligible = [stay] + [c for c in candidates if c.kind != "frontier_api"
                         and (c.quality_profile or {}).get("parity") is True]
    if not w.has_volume or not math.isfinite(stay.p50) or len(eligible) < 2:
        return None
    pick = _cheapest(eligible, w, 1.0, a, d)
    if pick is None:
        return None

    grid = np.concatenate([np.logspace(math.log10(HORIZON[0]), 0, GRID_POINTS // 2 + 1)[:-1],
                           [1.0], np.logspace(0, math.log10(HORIZON[1]), GRID_POINTS // 2 + 1)[1:]])
    winners = [_cheapest(eligible, w, float(k), a, d) for k in grid]
    here = int(np.argmin(np.abs(np.log(grid))))
    traffic = []
    for direction, indices in (("down", range(here - 1, -1, -1)), ("up", range(here + 1, len(grid)))):
        for i in indices:
            if winners[i] is not pick and winners[i] is not None:
                prev = i + 1 if direction == "down" else i - 1
                lo, hi = sorted((float(grid[prev]), float(grid[i])))
                k = _refine(eligible, w, lo, hi, a, d)
                traffic.append({"direction": direction, "factor": k, "requests_per_second": w.mean_rps * k,
                                "requests_per_month": w.requests_per_month.amount * k, "to": _describe(winners[i])})
                break

    prices = []
    costs = sorted(((_median(c.samples.total), c) for c in eligible if math.isfinite(_median(c.samples.total))),
                   key=lambda t: t[0])
    pick_cost = costs[0][0]
    if pick is not stay:
        fall = 1.0 - pick_cost / stay.p50
        if fall > 0:
            prices.append({"what": "api_falls", "model": stay.model, "change_pct": round(-100 * fall, 1),
                           "to": _describe(stay)})
    if len(costs) > 1:
        runner_cost, runner = costs[1]
        sensitive = pick_cost - _median(pick.samples.ops)   # the part of the pick's cost that follows its price
        if sensitive > 0:
            rise = (runner_cost - _median(pick.samples.ops)) / sensitive - 1.0
            if rise > 0:
                prices.append({"what": "pick_rises", "model": pick.model, "provider": pick.provider,
                               "change_pct": round(100 * rise, 1), "to": _describe(runner)})
    return {"available": True, "pick": _describe(pick) | {"cost_usd_per_month": round(pick_cost, 2)},
            "rule": "the cheapest option that keeps today's quality on public benchmarks, or staying on the API if "
                    "that costs less",
            "current": {"requests_per_second": w.mean_rps, "requests_per_month": w.requests_per_month.amount},
            "traffic": traffic, "prices": prices, "horizon": list(HORIZON),
            "method": ("Every option is re-priced at multiples of today's volume with the shortlist's own cost "
                       "models (hardware is re-sized, per-token options scale), and the nearest change in the "
                       "cheapest option, below and above today's volume, is found by bisection. Price thresholds are "
                       "exact at today's traffic because cost is linear in price."),
            "caveat": ("Cost only: the quality of each option is the public-benchmark prior, held fixed. A flip "
                       "outside 0.001x to 10,000x of today's volume is not searched.")}
