"""
Smart routing: a cascade that sends the easy share of a workload's requests to a cheaper model and keeps the rest
on the model the customer runs today.

Nothing here is a fixed number. Every figure comes from the customer's measured traffic, the benchmark evidence or
a priced source, and a step that has no evidence gives no plan, never an invented one:

  Request sizes   The distribution Stage 2 fitted to the customer's own measured input sizes. With no measured sizes
                  (a prior, too few requests, or no usage export with token counts) there is no routing plan: the
                  response says what to add.
  Which requests  The smallest by input size. Orbis only has size statistics, no per-request difficulty, so size is
                  the one split it can compute; it is a proxy and the response says so. Orbis doesn't route traffic:
                  this is the saving a size rule in the customer's gateway would produce.
  How many        As many as the evidence supports, not a grid. The cheap model's share is capped at the lower bound
                  of the 95% Wilson interval on the fraction of the counted benchmarks (orbis.catalog.benchmarks,
                  chosen for this workload's use cases) on which it matches or beats today's model. Matching 3 of 3
                  is thin evidence and supports far less than 100%; matching 70 of 100 supports nearly 70%. A
                  model with no benchmark evidence isn't offered. Savings only grow with the share, so the
                  recommendation is the cap, and the curve below it is returned at every percent for the person to
                  choose from.
  Token share     Short requests carry fewer tokens than their share of requests. The tokens below each size are
                  integrated from the fitted distribution itself (its quantile function), not a formula that
                  assumes a shape.
  Cost            The cheap share at the endpoint's per-token price plus the managed-endpoint ops cost from the
                  assumptions; the rest at today's cost, which is the shortlist's own baseline (measured spend when
                  there is one).

One assumption remains, and it is stated in the response: output length is independent of input length (the usage
data has no joint distribution). The plan is an estimate to test on real prompts, not a guarantee.
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np
from scipy import stats

from orbis.economics.assumptions import Assumptions
from orbis.economics.tco import Draws
from orbis.economics.workload import Workload

QUANTILE_POINTS = 4000  # resolution of the numerical integral over the size distribution; not a modeling choice
Z95 = 1.959964  # the normal quantile for a 95% interval
PASSING = ("better", "on_par")  # a benchmark verdict that supports routing to the cheap model
INDEPENDENCE = ("Output length is assumed independent of input length: Stage 2 keeps the two size distributions "
                "separately, so the easy requests are assumed to carry their share of the output tokens.")


def _src(v) -> str:
    return f"{v.source} ({v.method.value}, {v.confidence_tier.value}, read {v.retrieved_at.date().isoformat()})"


def _usd(x: float) -> str:
    return f"${x:,.2f}"


def _distribution(w: Workload):
    """The measured input-size distribution Stage 2 fitted, or None with the reason there isn't one."""
    s = w.input_tokens
    if s.method != "measured":
        return None, ("request sizes weren't measured on your traffic (they're a prior for this kind of workload): "
                      "add a usage export or traces that carry token counts per request")
    if s.family != "lognormal" or len(s.params) != 3:
        return None, f"the fitted size distribution ({s.family}) can't be integrated"
    shape, loc, scale = s.params
    return stats.lognorm(shape, loc=loc, scale=scale), None


def _token_mass_below(dist) -> np.ndarray:
    """Share of all input tokens carried by the smallest fraction of requests: entry k is the smallest k/N requests."""
    sizes = np.maximum(dist.ppf((np.arange(QUANTILE_POINTS) + 0.5) / QUANTILE_POINTS), 0.0)
    return np.concatenate([[0.0], np.cumsum(sizes) / sizes.sum()])


def _supported_share(matching: int, counted: int) -> float:
    """The share of requests the benchmark evidence supports moving: the lower bound of the 95% Wilson interval on
    the fraction of counted benchmarks the cheap model matches. Matching 3 of 3 is thin evidence, so it supports less
    than 100%; matching 70 of 100 supports nearly 70%."""
    z = Z95
    p = matching / counted
    centre = p + z * z / (2 * counted)
    spread = z * math.sqrt(p * (1 - p) / counted + z * z / (4 * counted * counted))
    return max(0.0, (centre - spread) / (1 + z * z / counted))


def _parity(profile: dict | None) -> tuple[int, int]:
    """(counted benchmarks where the model matches or beats today's, counted benchmarks) for this workload."""
    rows = [r for r in (profile or {}).get("rows", []) if r.get("counted")]
    return sum(1 for r in rows if r["verdict"] in PASSING), len(rows)


def plan(w: Workload, baseline_usd: float, price, cheap: list, a: Assumptions, d: Draws,
         best_single_usd: float | None = None, baseline_basis: list[str] | None = None) -> dict[str, Any] | None:
    """The routing plan for a workload: {"available": True, ...}, {"available": False, "reason": ...} when the
    evidence isn't there, or None when there is nothing to plan (no volume or no price for today's model).

    `price` is the reconciled price of today's model; `cheap` the managed-endpoint candidates (objects with an
    `endpoint` and a `quality_profile`)."""
    chosen = getattr(price, "chosen", None)
    if (chosen is None or not w.has_volume or w.input_tokens_per_month is None or w.output_tokens_per_month is None
            or not math.isfinite(baseline_usd) or baseline_usd <= 0):
        return None
    dist, why_not = _distribution(w)
    if dist is None:
        return {"available": False, "reason": why_not}
    t_in, t_out = w.input_tokens_per_month.amount, w.output_tokens_per_month.amount
    today_full = t_in * chosen.input_usd_per_mtok + t_out * chosen.output_usd_per_mtok
    if today_full <= 0:
        return None
    ops = a.managed_ops_fte * float(np.median(d.fte_cost)) / 12.0
    mass = _token_mass_below(dist)

    options, skipped, unprofitable = [], [], 0
    for c in cheap:
        e = c.endpoint
        if e is None:
            continue
        ok, counted = _parity(c.quality_profile)
        if not counted:
            skipped.append(f"{c.model}: not measured on the benchmarks counted for this workload")
            continue
        if not ok:
            skipped.append(f"{c.model}: matches today's model on none of the {counted} benchmarks counted")
            continue
        cap = _supported_share(ok, counted)
        if cap < 0.01:
            skipped.append(f"{c.model}: matches today's model on {ok} of {counted} benchmarks counted, too little to support routing any traffic")
            continue
        curve = []
        for pct in range(1, int(cap * 100 + 1e-9) + 1):
            q = pct / 100
            in_share = float(mass[round(q * QUANTILE_POINTS)])
            easy_today = (in_share * t_in * chosen.input_usd_per_mtok + q * t_out * chosen.output_usd_per_mtok) / today_full
            hard_usd = baseline_usd * (1.0 - easy_today)
            easy_usd = (in_share * t_in * e.input_usd_per_mtok + q * t_out * e.output_usd_per_mtok) / 1e6 + ops
            total = hard_usd + easy_usd
            curve.append({"pct": pct, "input_tokens_up_to": round(float(dist.ppf(min(q, 1 - 0.5 / QUANTILE_POINTS)))), "token_share": round(in_share, 4),
                          "easy_usd": round(easy_usd, 2), "hard_usd": round(hard_usd, 2),
                          "total_usd": round(total, 2), "saving_usd": round(baseline_usd - total, 2),
                          "saving_pct": round(100 * (baseline_usd - total) / baseline_usd, 1)})
        curve = [s for s in curve if s["saving_usd"] > 0]
        if not curve:
            skipped.append(f"{c.model}: routing to it wouldn't save money after its ops cost")
            unprofitable += 1
            continue
        best = max(curve, key=lambda s: s["saving_usd"])
        options.append({"model": c.model, "provider": c.provider, "verdict": (c.quality_profile or {}).get("verdict"),
                        "quality_summary": (c.quality_profile or {}).get("summary"),
                        "quality_sources": [s["name"] for s in (c.quality_profile or {}).get("sources", [])],
                        "benchmarks": [{k: r.get(k) for k in ("benchmark", "capability", "name", "source", "today", "candidate",
                                                               "gap", "verdict", "counted", "candidate_link")}
                                       for r in (c.quality_profile or {}).get("rows", [])],
                        "parity": {"matching": ok, "counted": counted, "max_share_pct": int(cap * 100 + 1e-9),
                                   "basis": "lower bound of the 95% Wilson interval on matching/counted"},
                        "price": {"input_usd_per_mtok": e.input_usd_per_mtok, "output_usd_per_mtok": e.output_usd_per_mtok,
                                  "source": e.source, "snapshot_id": e.snapshot_id,
                                  "retrieved_at": e.retrieved_at.date().isoformat()},
                        "curve": curve, "recommended_pct": best["pct"]})
    if not options:
        out: dict[str, Any] = {"available": False, "skipped": skipped}
        if unprofitable:
            out["reason"] = (f"routing doesn't pay at this volume: today's bill is {_usd(baseline_usd)} a month, and the "
                             f"ops cost of adding a second endpoint ({_usd(ops)} a month) is about as large as the most "
                             "routing could save")
            out["today_usd_per_month"] = round(baseline_usd, 2)
            if best_single_usd is not None and best_single_usd < baseline_usd:
                out["best_single_usd_per_month"] = round(best_single_usd, 2)
                out["instead"] = ("Switching the whole workload to the cheapest option on the list below costs "
                                  f"{_usd(best_single_usd)} a month, saving {_usd(baseline_usd - best_single_usd)}. At "
                                  "this size one move beats a cascade.")
        else:
            out["reason"] = "no cheaper model has benchmark evidence that supports routing to it"
        return out
    options.sort(key=lambda o: -next(s for s in o["curve"] if s["pct"] == o["recommended_pct"])["saving_usd"])
    top = options[0]
    top_total = next(s for s in top["curve"] if s["pct"] == top["recommended_pct"])["total_usd"]
    in_stats = w.input_tokens
    return {"available": True, "today_usd_per_month": round(baseline_usd, 2),
            "best_single_usd_per_month": round(best_single_usd, 2) if best_single_usd is not None else None,
            "hard_model": price.model, "options": options[:4], "recommended": top["model"], "skipped": skipped,
            "beats_single": best_single_usd is None or top_total < best_single_usd,
            "request_sizes": {"input_p50": round(in_stats.p50), "input_p95": round(in_stats.p95), "n": in_stats.n},
            "evidence": [
                {"what": "Today's monthly cost", "value": _usd(baseline_usd),
                 "source": "; ".join(baseline_basis or []) or "the shortlist baseline"},
                {"what": "Today's price",
                 "value": f"{chosen.model}: ${chosen.input_usd_per_mtok:g} in / ${chosen.output_usd_per_mtok:g} out per M tokens",
                 "source": f"{chosen.source}, snapshot {chosen.snapshot_id}, read {chosen.retrieved_at.date().isoformat()}"},
                {"what": "Monthly input tokens", "value": f"{t_in:,.0f}", "source": _src(w.input_tokens_per_month)},
                {"what": "Monthly output tokens", "value": f"{t_out:,.0f}", "source": _src(w.output_tokens_per_month)},
                {"what": "Request sizes", "value": f"input median {in_stats.p50:,.0f}, p95 {in_stats.p95:,.0f} tokens",
                 "source": f"measured on {in_stats.n:,} requests; fitted {in_stats.family} distribution (Stage 2)"},
                {"what": "Ops cost of a cheap endpoint", "value": f"{_usd(ops)} per month",
                 "source": f"assumption: {a.managed_ops_fte:g} FTE for a per-token endpoint, at the median FTE cost"}],
            "method": ("The easy requests are the smallest by input size. The tokens they carry are integrated from the "
                       "fitted size distribution. How much can move is capped by the lower bound of the 95% "
                       "confidence interval on the share of counted benchmarks the cheap model matches or beats "
                       "today's model on."),
            "assumptions": [INDEPENDENCE, ("Orbis doesn't route traffic: this is the saving a size rule in your "
                                            "gateway would produce, as an estimate.")],
            "caveat": ("Request size is a weak proxy for difficulty: some short requests are hard and some long ones "
                       "are easy. Test the split on your own prompts before routing live traffic.")}
