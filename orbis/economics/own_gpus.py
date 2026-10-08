"""
Hosted per-token endpoints against running the model on your own GPUs, and the recommendation for a workload.

The two cost differently. A hosted endpoint is a price per token: its bill grows in a straight line with volume.
Your own GPUs are mostly a fixed cost (the engineering and on-call time to run them) plus GPUs added in steps as
volume grows, and sized for the peak with a spare, so how busy they are decides what a token really costs. Where
the lines cross is the volume from which owning pays; often they never cross, because a hosted provider keeps its
GPUs busier than one customer's peaky traffic can.

  compare()          the crossover volume (or never), the fixed / per-volume split, a cost curve over volume, and
                     what would have to be true for owning to pay: more volume, GPUs you already own, steadier
                     traffic
  recommend()        stay on the API, a hosted endpoint, or your own GPUs, and why: from cost at the safe end, and
                     from the customer's answers to where the model may run (own weights, data in their own
                     account, dedicated capacity) which rule hosted endpoints out
"""
from __future__ import annotations

import math
from dataclasses import replace
from typing import Any

import numpy as np

from orbis.economics.assumptions import Assumptions
from orbis.economics.breakeven import _breakeven_factor, _corner, _tokens_per_day
from orbis.economics.tco import fixed_draws, self_host_cost
from orbis.economics.workload import Workload, scaled

CURVE = (0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 32.0)  # volume multiples the cost curve is drawn at
STEADY_PEAK_TO_MEAN = 1.2                             # "steady": a queue-fed pipeline, not people at keyboards
PARITY_WIN_RATE = 0.45


def _big(n: float) -> str:
    return f"{n / 1e9:.1f}B" if n >= 1e9 else f"{n / 1e6:.0f}M" if n >= 1e6 else f"{n:,.0f}"


def hosting_requirements(a: Assumptions) -> list[str]:
    """The customer's answers that rule hosted endpoints out, in words."""
    out = []
    if a.own_weights:
        out.append("you serve fine-tuned or custom weights that no hosted endpoint offers")
    if a.data_in_own_account:
        out.append("your prompts and outputs must stay inside your own cloud account")
    if a.dedicated_capacity:
        out.append("you need dedicated capacity: no shared rate limits, latency you control")
    return out


def at_parity(c) -> bool:
    """Rated about as good as the model it would replace (the same rule the Phase 4 filter uses)."""
    p = c.quality_profile or {}
    if p.get("verdict") not in (None, "not_measured"):
        return p["verdict"] in ("better", "on_par")
    q = c.quality_estimate or {}
    return bool(q.get("available")) and (q.get("win_rate") or 0) >= PARITY_WIN_RATE


def _tokens_month(w: Workload) -> float:
    return (w.input_tokens_per_month.amount if w.input_tokens_per_month else 0.0) \
        + (w.output_tokens_per_month.amount if w.output_tokens_per_month else 0.0)


def _own_cost(w: Workload, pools: list, a: Assumptions, k: float, *, owned: bool = False) -> dict[str, float]:
    """Your own GPUs at k times today's volume, every assumption at its middle value (owned: the GPUs are already
    paid for, so only running them counts)."""
    wk = scaled(w, k)
    ps = [replace(p, load_units=p.load_units * k, mean_load_units=p.mean_load_units * k) for p in pools]
    c = self_host_cost(wk, ps, a, fixed_draws(a))
    infra = float(c.infra[0])
    total = float(c.total[0]) - (infra if owned else 0.0)
    return {"total": total, "fixed": float(c.ops[0]), "gpus": infra, "other": float(c.other[0]),
            "replicas": float(c.replicas[0])}


def _crossing(gap) -> float | None:
    """The smallest volume multiple at which gap(k) <= 0 (owning is no dearer), searched over 1/1000x..10000x."""
    grid = np.logspace(-3, 4, 57)
    gaps = [gap(k) for k in grid]
    if gaps[0] <= 0:
        return 0.0
    for i in range(1, len(grid)):
        if gaps[i - 1] > 0 >= gaps[i]:
            lo, hi = grid[i - 1], grid[i]
            for _ in range(40):
                mid = math.sqrt(lo * hi)
                lo, hi = (mid, hi) if gap(mid) > 0 else (lo, mid)
            return float(hi)
    return None


def compare(w: Workload, hosted, own, a: Assumptions) -> dict[str, Any]:
    """`hosted` and `own` are shortlist Candidates (the cheapest of each at quality parity), either may be None."""
    if hosted is None or own is None or not own.pools or not w.has_volume:
        missing = "a hosted endpoint" if hosted is None else "a self-hosted option" if own is None else "measured volume"
        return {"available": False, "reason": f"nothing to compare: no {missing} for this workload"}
    tokens = _tokens_month(w)
    hosted_today = hosted.p50
    rate = hosted_today / tokens if tokens else None  # dollars per token, integration time included
    if not rate:
        return {"available": False, "reason": "the hosted option has no price at this volume"}
    pools = [p for p in own.pools if p.acquisition.value != "serverless"] or own.pools
    k = {key: _breakeven_factor(w, pools, rate, corner, fixed_draws(corner))
         for key, corner in (("p10", _corner(a, True)), ("p50", a), ("p90", _corner(a, False)))}
    today = _own_cost(w, pools, a, 1.0)
    curve = [{"volume": f, "tokens_per_day": round(_tokens_per_day(w, f)),
              "hosted_usd_per_month": round(rate * tokens * f, 2),
              "own_usd_per_month": round(_own_cost(w, pools, a, f)["total"], 2)} for f in CURVE]
    owned = _crossing(lambda f: _own_cost(w, pools, a, f, owned=True)["total"] - rate * tokens * f)
    steady_w = replace(w, peak_rps=w.mean_rps * STEADY_PEAK_TO_MEAN, arrival_cv=1.0, diurnal=(1 / 24,) * 24)
    ratio = steady_w.peak_rps / max(w.peak_rps, 1e-12)
    steady_pools = [replace(p, load_units=p.load_units * ratio) for p in pools]
    steady = _breakeven_factor(steady_w, steady_pools, rate, a, fixed_draws(a))

    def tpd(f):
        return None if f is None else round(_tokens_per_day(w, f))

    p50 = k["p50"]
    if p50 is not None and p50 <= 1.0:
        verdict = "own_cheaper"
        text = (f"your own GPUs are already cheaper at your volume: they pay from {p50:.2g}x today "
                f"({_big(tpd(p50))} tokens a day)")
    elif p50 is not None:
        verdict = "hosted_cheaper_until"
        text = (f"hosted is cheaper at today's volume; your own GPUs pay from about {p50:.2g}x it "
                f"({_big(tpd(p50))} tokens a day)")
    else:
        verdict = "hosted_always"
        text = ("at these prices hosted stays cheaper at any volume: each step of growth costs more in GPUs "
                "(sized for your peak, with a spare) than the same tokens cost hosted")
    levers = []
    if owned is not None:
        levers.append({"lever": "GPUs you already own (or committed spend)", "volume": owned, "tokens_per_day": tpd(owned),
                       "text": ("pays already" if owned <= 1 else f"pays from {owned:.2g}x today's volume")})
    else:
        levers.append({"lever": "GPUs you already own (or committed spend)", "volume": None, "tokens_per_day": None,
                       "text": "still dearer: running them (people, power) costs more than the hosted tokens"})
    levers.append({"lever": "steady traffic (a queue-fed pipeline, peak about 1.2x the average)", "volume": steady,
                   "tokens_per_day": tpd(steady),
                   "text": ("never pays at these prices" if steady is None else "pays already" if steady <= 1 else
                            f"pays from {steady:.2g}x today's volume")})
    if p50 is not None:
        levers.append({"lever": "more volume, as your traffic is", "volume": p50, "tokens_per_day": tpd(p50),
                       "text": "pays already" if p50 <= 1 else f"pays from {p50:.2g}x today's volume"})
    return {"available": True, "verdict": verdict, "text": text,
            "hosted": {"candidate": label(hosted), "usd_per_month": round(hosted_today, 2),
                       "usd_per_mtok": round(rate * 1e6, 4)},
            "own": {"candidate": label(own),
                    "usd_per_month": round(today["total"], 2), "fixed_usd_per_month": round(today["fixed"], 2),
                    "gpus_usd_per_month": round(today["gpus"], 2), "other_usd_per_month": round(today["other"], 2),
                    "utilization": None if not np.isfinite(own.samples.utilization).any()
                    else round(float(np.nanmedian(own.samples.utilization)), 3)},
            "crossover": {key: v for key, v in k.items()},
            "crossover_tokens_per_day": {key: tpd(v) for key, v in k.items()},
            "tokens_per_day_today": round(_tokens_per_day(w, 1.0)), "curve": curve, "levers": levers,
            "basis": ("every assumption at its middle value; the range comes from the ends that favour and disfavour "
                      "owning. Hosted is its per-token price at your input/output mix plus integration time")}


def label(c) -> str:
    """An option in words: "gpt-oss-120b on a bought MI300X-192GB server", "gpt-oss-20b on coreweave"."""
    if c.kind != "self_host":
        return f"{c.model} on {c.provider}"
    gpus = " + ".join(dict.fromkeys(p.gpu for p in c.pools)) or "GPUs"
    if c.acquisition == "buy":
        return f"{c.model} on a bought {gpus} server"
    return f"{c.model} on {gpus} ({c.provider}, {c.acquisition.replace('_', ' ')})"


def recommend(stay, candidates: list, comparison: dict[str, Any], required: list[str], *,
              ruled_out_hosted=None) -> dict[str, Any] | None:
    """The recommended option for a workload, and why. `candidates` are the shortlist's priced options (not the
    baseline). Only options rated at parity with today's model are recommended when any exist."""
    if not candidates:
        return None
    eligible = [c for c in candidates if at_parity(c)] or candidates
    quality_note = "" if any(at_parity(c) for c in candidates) else \
        " No option is rated on par with today's model, so this one trades some quality for cost."
    hosted = min((c for c in eligible if c.kind == "managed_endpoint"), key=lambda c: c.p50, default=None)
    own = min((c for c in eligible if c.kind == "self_host"), key=lambda c: c.samples.summary()["total"]["p90"],
              default=None)
    api = stay.p50
    if required:
        if own is None:
            return {"kind": "stay_on_api", "candidate": None,
                    "why": "hosted endpoints are ruled out (" + "; ".join(required) + ") and no self-hosted option "
                           "meets your requirements: stay on the API."}
        price_of_rule = (f" The cheapest hosted endpoint would have been about {ruled_out_hosted.p50:,.0f} USD a "
                         "month: that difference is what the requirement costs.") if ruled_out_hosted is not None else ""
        if own.p50 >= api:
            return {"kind": "stay_on_api", "candidate": None,
                    "why": f"hosted endpoints are ruled out ({'; '.join(required)}) and your own GPUs would cost "
                           f"about {own.p50:,.0f} USD a month, more than the {api:,.0f} USD you pay on the API."}
        return {"kind": "own_gpus", "candidate": own,
                "why": f"hosted endpoints are ruled out: {'; '.join(required)}. Your own GPUs: "
                       f"{label(own)}, about {own.p50:,.0f} USD a month against "
                       f"{api:,.0f} USD on the API." + price_of_rule + quality_note}
    best = min((c for c in (hosted, own) if c is not None),
               key=lambda c: c.samples.summary()["total"]["p90"] if c.kind == "self_host" else c.p50)
    if math.isfinite(api) and best.p50 >= api:
        return {"kind": "stay_on_api", "candidate": None,
                "why": f"no option costs less than the {api:,.0f} USD a month you pay on the API today."}
    if best.kind == "self_host":
        return {"kind": "own_gpus", "candidate": best,
                "why": f"your own GPUs cost less than any hosted endpoint at your volume, even sized for the safe end: "
                       f"{best.samples.summary()['total']['p90']:,.0f} USD a month at most, against "
                       f"{hosted.p50:,.0f} USD hosted and {api:,.0f} USD on the API." if hosted else
                       f"your own GPUs ({label(best)}): about {best.p50:,.0f} USD a month against {api:,.0f} USD on "
                       "the API."}
    why = f"a hosted endpoint is cheapest: about {best.p50:,.0f} USD a month against {api:,.0f} USD on the API"
    if comparison.get("available"):
        why += f"; {comparison['text']}"
    return {"kind": "hosted", "candidate": best, "why": why + "." + quality_note}
