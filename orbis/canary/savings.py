"""
Verified savings, IPMVP Option D style: a comparison against a modelled counterfactual, agreed before the change.

The six clauses of the Orbis M&V plan, and where this code keeps each:

  1 counterfactual defined first   baseline = the tokens the canary arm actually served, priced at the frontier API
                                   rates pinned in the lock (the "stay on the API at the current mix" counterfactual,
                                   on post-change volume, so growth doesn't look like a saving)
  2 actuals come from the bill     post = the real infrastructure bill (FOCUS EffectiveCost) + the API cost of any
                                   canary request that fell back to the API
  3 every disputed cost included   the bill is the whole infrastructure cost for the period, idle capacity and
                                   engineering aside: ops_usd is added from the lock's own assumption
  4 holdout stays on the API       the holdout arm is the concurrent control; it checks the pinned rates against the
                                   provider's own bill when the bill carries that figure
  5 billed on the lower bound      `floor_usd_per_month` is a one-sided 95% lower bound on the mean daily saving across
                                   bill periods; it exists only with MIN_PERIODS periods, and it is None, not a guess,
                                   below that
  6 audit rights                   every period is returned line by line, with its inputs

The saving is the one measured at the canary's share of traffic. It is not extrapolated to a full cutover: that would be
a prediction, not a verification.
"""
from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from scipy import stats

from orbis.canary.bill import BillPeriod
from orbis.canary.measure import CANARY, HOLDOUT, CanaryRequest

DAYS_PER_MONTH = 30.4375
MIN_PERIODS = 7  # a week of daily bills: below it a day-to-day bound would be understated (LBNL's warning)
LOWER_BOUND_ONE_SIDED = 0.95


@dataclass(frozen=True)
class Rates:
    """The frontier API's per-million-token prices the lock pinned: the counterfactual's price list."""
    input_usd_per_mtok: float
    output_usd_per_mtok: float
    model: str
    snapshot_ids: tuple[str, ...]

    def cost(self, input_tokens: float, output_tokens: float) -> float:
        return (input_tokens * self.input_usd_per_mtok + output_tokens * self.output_usd_per_mtok) / 1e6


def rates_from_prices(prices: Sequence[dict], model: str) -> Rates | None:
    """The input and output rates out of a candidate's `prices` list, or None when it doesn't carry both."""
    by_side = {}
    for p in prices or []:
        if str(p.get("unit", "")).startswith("USD/Mtok"):
            by_side[str(p.get("what", "")).rsplit(" ", 1)[-1]] = p
    if "input" not in by_side or "output" not in by_side:
        return None
    return Rates(by_side["input"]["amount"], by_side["output"]["amount"], model,
                 tuple(sorted({p["snapshot_id"] for p in by_side.values() if p.get("snapshot_id")})))


def verify(requests: Sequence[CanaryRequest], periods: Sequence[BillPeriod], rates: Rates, *,
           ops_usd_per_month: float = 0.0) -> dict:
    lines, savings_per_day = [], []
    for p in periods:
        mine = [r for r in requests if r.arm == CANARY and p.start <= r.ts < p.end]
        if not mine:
            lines.append({"start": p.start.isoformat(), "end": p.end.isoformat(), "skipped": "no canary traffic in this period"})
            continue
        t_in, t_out = sum(r.input_tokens for r in mine), sum(r.output_tokens for r in mine)
        fall = [r for r in mine if r.fallback]
        baseline = rates.cost(t_in, t_out)
        residual = rates.cost(sum(r.input_tokens for r in fall), sum(r.output_tokens for r in fall))
        ops = ops_usd_per_month * p.days / DAYS_PER_MONTH
        post = p.infra_usd + residual + ops
        saving = baseline - post
        line = {"start": p.start.isoformat(), "end": p.end.isoformat(), "days": round(p.days, 4),
                "canary_requests": len(mine), "input_tokens": t_in, "output_tokens": t_out,
                "baseline_usd": round(baseline, 2), "infra_usd": round(p.infra_usd, 2),
                "residual_api_usd": round(residual, 2), "ops_usd": round(ops, 2), "saving_usd": round(saving, 2)}
        control = [r for r in requests if r.arm == HOLDOUT and p.start <= r.ts < p.end]
        if p.api_usd is not None and control:
            priced = rates.cost(sum(r.input_tokens for r in control), sum(r.output_tokens for r in control))
            line["holdout_priced_usd"] = round(priced, 2)
            line["holdout_billed_usd"] = round(p.api_usd, 2)
            line["pinned_rates_vs_bill"] = round(p.api_usd / priced, 4) if priced > 0 else None
        lines.append(line)
        savings_per_day.append(saving / p.days)
    measured = [ln for ln in lines if "skipped" not in ln]
    out: dict = {"periods": lines, "counted_periods": len(measured),
                 "rates": {"model": rates.model, "input_usd_per_mtok": rates.input_usd_per_mtok,
                           "output_usd_per_mtok": rates.output_usd_per_mtok, "snapshot_ids": list(rates.snapshot_ids)},
                 "basis": "baseline = measured canary tokens x the lock's pinned frontier rates; post = the bill + "
                          "fallback API + ops; measured at the canary's share of traffic, not extrapolated"}
    if not measured:
        return out | {"total_saving_usd": None, "mean_saving_usd_per_month": None, "floor_usd_per_month": None,
                      "floor_reason": "no bill period overlaps canary traffic"}
    days = sum(ln["days"] for ln in measured)
    total = sum(ln["saving_usd"] for ln in measured)
    mean_day = total / days
    out |= {"total_saving_usd": round(total, 2), "days": round(days, 3),
            "mean_saving_usd_per_month": round(mean_day * DAYS_PER_MONTH, 2)}
    n = len(savings_per_day)
    if n >= MIN_PERIODS:
        arr = np.asarray(savings_per_day)
        se = float(arr.std(ddof=1)) / math.sqrt(n)
        bound = float(arr.mean() - stats.t.ppf(LOWER_BOUND_ONE_SIDED, n - 1) * se)
        out |= {"floor_usd_per_month": round(bound * DAYS_PER_MONTH, 2), "floor_reason": None,
                "floor_basis": f"one-sided {LOWER_BOUND_ONE_SIDED:.0%} lower bound on the mean daily saving over {n} periods"}
    else:
        out |= {"floor_usd_per_month": None, "floor_basis": None,
                "floor_reason": f"{n} bill period(s): a floor needs at least {MIN_PERIODS} to bound day-to-day variation"}
    return out
