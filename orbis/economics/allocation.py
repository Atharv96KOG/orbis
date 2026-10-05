"""
Shortlisting as an allocation problem, the way Berkeley's Melange does it.

Requests differ in size, and the cheapest accelerator for a long prompt is not
the cheapest for a short one. So instead of searching configurations for one
average request, we split traffic into request-size buckets and solve an
integer linear program for the cheapest mix of replicas that carries every
bucket at the SLO:

  minimize    sum_c  price_c * n_c                       (n_c: replicas of config c, integer)
  subject to  sum_c  x_cb = 1                  for each bucket b   (x_cb: share of b sent to c)
              sum_b  lam_b * x_cb / cap_cb <= n_c        for each config c
              sum_c  n_c >= min_replicas

cap_cb is c's sustained requests/s on bucket b's sizes within the SLO (the
roofline, orbis.economics.throughput) and lam_b the bucket's peak rate, with
headroom and the burst-aware utilization ceiling applied. Configs are those of
one provider and acquisition mode (mixing accelerator types inside one
provider is practical; across providers it isn't, so each provider is solved
on its own and the results compete in the shortlist).

The solution becomes Pools for orbis.economics.tco, which prices it with the
full uncertainty (Monte Carlo) and the instance packing the ILP ignores.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp

from orbis.catalog.types import Acquisition, GpuOffer
from orbis.economics.assumptions import Assumptions
from orbis.economics.options import Config, offer_for, price_sigma
from orbis.economics.tco import Pool, burst_factor
from orbis.economics.throughput import estimate
from orbis.economics.workload import HOURS_PER_MONTH, Bucket, Workload


@dataclass(frozen=True)
class Allocation:
    pools: list[Pool]
    replicas: dict[str, int]          # config label -> replicas at the peak, from the ILP
    shares: dict[str, list[float]]    # config label -> share of each bucket it carries
    objective_usd_per_month: float    # the ILP's own cost (point prices, no packing)
    status: str


def _label(c: Config) -> str:
    return f"{c.tp}x{c.gpu}/{c.precision}"


def _monthly(offer: GpuOffer, tp: int, a: Assumptions) -> float:
    if offer.acquisition is Acquisition.BUY:
        from orbis.catalog.gpus import spec
        s = spec(offer.gpu)
        years = a.amortization_years.mode
        per_gpu = (offer.capex_usd_per_gpu * (1 - a.residual_value_pct) / (years * 12)
                   + s.power_kw * a.pue * HOURS_PER_MONTH * a.power_usd_per_kwh + s.power_kw * a.colo_usd_per_kw_month)
    else:
        per_gpu = offer.usd_per_gpu_hour * HOURS_PER_MONTH
    return per_gpu * tp


def allocate(w: Workload, cfgs: list[Config], offers: dict[str, GpuOffer | list[GpuOffer]], a: Assumptions, *,
             buckets: list[Bucket] | None = None, rate_rps: float | None = None, autoscale: bool = False,
             sigmas: dict | None = None) -> Allocation | None:
    """The cheapest replica mix over `cfgs` (each priced by its device's offer in `offers`) for the workload's
    peak (or `rate_rps`). None if no config can carry some bucket."""
    buckets = buckets or w.buckets()
    chosen = {_label(c): o for c in cfgs if (o := offer_for(offers.get(c.gpu), c.tp)) is not None}
    usable = [c for c in cfgs if _label(c) in chosen]
    if not usable:
        return None
    rate = w.peak_rps if rate_rps is None else rate_rps
    u = a.utilization_ceiling.mode * burst_factor(w.arrival_cv)
    lam = np.array([rate * b.share for b in buckets]) * a.headroom.mode / u
    cap = np.zeros((len(usable), len(buckets)))
    for i, c in enumerate(usable):
        for j, b in enumerate(buckets):
            e = estimate(c.model, c.gpu, c.tp, c.precision, input_tokens=b.input_tokens,
                         output_tokens=b.output_tokens, input_p95=b.input_tokens * 1.5, slo_tpot_ms=a.slo_tpot_ms,
                         slo_ttft_ms=a.slo_ttft_ms)
            cap[i, j] = e.requests_per_s if e.meets_slo else 0.0
    if (cap.max(axis=0) <= 0).any():
        return None
    nc, nb = len(usable), len(buckets)
    # variables: n_0..n_{nc-1}, then x_{c,b} row-major
    price = np.array([_monthly(chosen[_label(c)], c.tp, a) for c in usable])
    cost = np.concatenate([price, np.zeros(nc * nb)])
    rows, lo, hi = [], [], []
    for j in range(nb):  # every bucket fully assigned
        row = np.zeros(nc + nc * nb)
        for i in range(nc):
            row[nc + i * nb + j] = 1.0
        rows.append(row), lo.append(1.0), hi.append(1.0)
    for i in range(nc):  # each config's load within its replicas
        row = np.zeros(nc + nc * nb)
        row[i] = -1.0
        for j in range(nb):
            if cap[i, j] > 0:
                row[nc + i * nb + j] = lam[j] / cap[i, j]
        rows.append(row), lo.append(-np.inf), hi.append(0.0)
    row = np.zeros(nc + nc * nb)
    row[:nc] = 1.0
    rows.append(row), lo.append(float(a.min_replicas)), hi.append(np.inf)
    upper = np.concatenate([np.full(nc, np.inf), np.where(cap.reshape(-1) > 0, 1.0, 0.0)])
    integrality = np.concatenate([np.ones(nc), np.zeros(nc * nb)])
    res = milp(cost, constraints=LinearConstraint(np.array(rows), lo, hi), integrality=integrality,
               bounds=Bounds(np.zeros(nc + nc * nb), upper), options={"time_limit": 10})
    if res.x is None:
        return None
    n = np.round(res.x[:nc]).astype(int)
    x = res.x[nc:].reshape(nc, nb)
    pools, replicas, shares = [], {}, {}
    scale = u / a.headroom.mode  # back out headroom and utilization: tco samples them itself
    mean_share = w.mean_rps / max(w.peak_rps, 1e-12)
    for i, c in enumerate(usable):
        if n[i] <= 0 and x[i].sum() <= 1e-9:
            continue
        load = float(sum(lam[j] * x[i, j] / cap[i, j] for j in range(nb) if cap[i, j] > 0)) * scale
        offer = chosen[_label(c)]
        replicas[_label(c)] = int(n[i])
        shares[_label(c)] = [round(float(v), 4) for v in x[i]]
        pools.append(Pool(gpu=c.gpu, tp=c.tp, precision=c.precision, provider=offer.provider,
                          instance_type=offer.instance_type, region=offer.region, acquisition=offer.acquisition,
                          usd_per_gpu_hour=offer.usd_per_gpu_hour, capex_usd_per_gpu=offer.capex_usd_per_gpu,
                          load_units=load, mean_load_units=load * mean_share,
                          price_sigma=price_sigma(offer, sigmas),
                          estimate=c.estimate, gpus_per_instance=offer.gpus_per_instance, autoscale=autoscale,
                          snapshot_id=offer.snapshot_id, source=offer.source,
                          retrieved_at=offer.retrieved_at.isoformat()))
    return Allocation(pools, replicas, shares, float(res.fun), "optimal" if res.status == 0 else res.message)
