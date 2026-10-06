"""
Monthly cost of carrying a workload, three ways: stay on the frontier API, pay
a managed open-weight endpoint per token, or run the model on GPUs (rented,
reserved, spot, serverless or bought). Self-hosting costs everything a buyer
would raise in a dispute, not just GPU-hours:

  infra     GPUs sized for the measured peak plus headroom, at a utilization
            ceiling lowered for bursty arrivals, with N+1 redundancy; or busy
            GPU-time for serverless; or amortized capex, power and colocation
  ops       engineering and on-call time, an explicit editable assumption
  other     egress for responses, and observability as a share of the GPU bill
  idle      reported, not added: what's provisioned but unused (already in infra)

The answer is an interval, not a point. Every uncertain input -- achieved
throughput against the roofline, utilization, headroom, ops time, rent prices,
the price of a model whose sources conflict -- is sampled (Monte Carlo, seeded,
so a run is reproducible), and the same draws are shared by every option, so a
saving is computed sample by sample rather than from two independent ranges.

Arrivals are not assumed Poisson. Capacity is sized for the p99 per-minute
rate, and the utilization ceiling is lowered by the arrival coefficient of
variation (a Kingman-style correction: queueing delay grows with (1 + CV^2) / 2
at a given load, so bursty traffic needs more slack for the same latency).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from orbis.catalog.gpus import spec
from orbis.catalog.types import Acquisition, EndpointOffer, PriceStatus, ReconciledPrice
from orbis.economics.assumptions import Assumptions, Ranged
from orbis.economics.throughput import ServingEstimate
from orbis.economics.workload import HOURS_PER_MONTH, Workload

DEFAULT_SAMPLES = 2000
SEED = 20261004


@dataclass(frozen=True)
class Draws:
    """Samples of every uncertain assumption, shared by all the options compared in one run."""
    n: int
    efficiency: np.ndarray
    utilization: np.ndarray
    headroom: np.ndarray
    ops_fte: np.ndarray
    fte_cost: np.ndarray
    amortization_years: np.ndarray
    market: np.ndarray         # standard-normal draws, scaled by each price's own volatility
    uniform: np.ndarray        # U(0,1), for a price somewhere between conflicting sources


def _tri(rng: np.random.Generator, r: Ranged, n: int) -> np.ndarray:
    if r.low == r.high:
        return np.full(n, r.mode)
    return rng.triangular(r.low, r.mode, r.high, n)


def draws(a: Assumptions, n: int = DEFAULT_SAMPLES, seed: int = SEED) -> Draws:
    rng = np.random.default_rng(seed)
    return Draws(n, _tri(rng, a.throughput_efficiency, n), _tri(rng, a.utilization_ceiling, n),
                 _tri(rng, a.headroom, n), _tri(rng, a.ops_fte, n), _tri(rng, a.fte_cost_usd_per_year, n),
                 _tri(rng, a.amortization_years, n), rng.standard_normal(n), rng.uniform(0, 1, n))


VARIED = ("GPU rent and purchase prices (their market's volatility)",
          "real throughput against the analytical estimate",
          "how busy a replica can safely run", "headroom above the peak",
          "engineering time and its cost", "depreciation period (owned hardware)",
          "the price of a model whose sources disagree")


def range_basis(d: Draws) -> dict:
    """How a p10-p90 range was made, in words, for whoever reads it."""
    return {"samples": d.n, "varied": list(VARIED),
            "reading": f"{d.n:,} simulated months, each drawing every uncertain input from its range; p10 and p90 "
                       "are the 10th and 90th percentiles, and 'cheaper in Z%' is the share of those months in "
                       "which the option costs less than the API"}


def fixed_draws(a: Assumptions, n: int = 1) -> Draws:
    """Every assumption at its point value: the deterministic reading (breakeven scans, sensitivity)."""
    def f(r: Ranged) -> np.ndarray:
        return np.full(n, r.mode)
    return Draws(n, f(a.throughput_efficiency), f(a.utilization_ceiling), f(a.headroom), f(a.ops_fte),
                 f(a.fte_cost_usd_per_year), f(a.amortization_years), np.zeros(n), np.full(n, 0.5))


def burst_factor(cv: float) -> float:
    """How far below the utilization ceiling bursty arrivals push a replica (1.0 for Poisson, CV = 1)."""
    return float(np.clip(math.sqrt(2.0 / (1.0 + cv * cv)), 0.6, 1.0)) if cv > 1 else 1.0


@dataclass
class CostSamples:
    total: np.ndarray
    infra: np.ndarray
    ops: np.ndarray
    other: np.ndarray
    replicas: np.ndarray       # at peak (self-hosted); 0 otherwise
    utilization: np.ndarray    # mean busy share of what's provisioned (self-hosted); nan otherwise
    basis: list[str] = field(default_factory=list)  # how it was priced, in words

    def summary(self) -> dict[str, dict[str, float]]:
        def q(x: np.ndarray) -> dict[str, float]:
            x = x[np.isfinite(x)]
            if not len(x):
                return {"p10": math.nan, "p50": math.nan, "p90": math.nan}
            p10, p50, p90 = np.percentile(x, [10, 50, 90])
            return {"p10": round(float(p10), 2), "p50": round(float(p50), 2), "p90": round(float(p90), 2)}
        return {"total": q(self.total), "infra": q(self.infra), "ops": q(self.ops), "other": q(self.other),
                "replicas": q(self.replicas), "utilization": q(self.utilization)}


def _zeros(d: Draws) -> np.ndarray:
    return np.zeros(d.n)


# --- staying on the API ---------------------------------------------------------------

def api_cost(w: Workload, price: ReconciledPrice | None, d: Draws) -> CostSamples:
    """What the workload costs on its current frontier API. Measured spend wins; otherwise tokens x the
    reconciled price (a conflict is sampled across its sources, never averaged into a false point)."""
    if w.spend_usd_per_month is not None:
        spend = np.full(d.n, w.spend_usd_per_month.amount)
        return CostSamples(spend, spend, _zeros(d), _zeros(d), _zeros(d), np.full(d.n, np.nan),
                           [f"measured spend: {w.spend_usd_per_month.source}"])
    if not w.has_volume or w.input_tokens_per_month is None or w.output_tokens_per_month is None:
        nan = np.full(d.n, np.nan)
        return CostSamples(nan, nan, _zeros(d), _zeros(d), _zeros(d), nan, ["no measured volume"])
    if price is None:
        nan = np.full(d.n, np.nan)
        return CostSamples(nan, nan, _zeros(d), _zeros(d), _zeros(d), nan, ["no price for this model"])
    cached = w.cached_input_tokens_per_month.amount if w.cached_input_tokens_per_month else 0.0
    uncached = max(w.input_tokens_per_month.amount - cached, 0.0)
    out = w.output_tokens_per_month.amount

    def cost(p) -> float:
        cached_rate = p.cached_input_usd_per_mtok if p.cached_input_usd_per_mtok is not None else p.input_usd_per_mtok
        return (uncached * p.input_usd_per_mtok + cached * cached_rate + out * p.output_usd_per_mtok) / 1e6

    if price.status is PriceStatus.CONFLICT or price.chosen is None:
        costs = sorted(cost(o) for o in price.observations)
        lo, hi = costs[0], costs[-1]
        total = lo + (hi - lo) * d.uniform
        basis = f"list price in conflict across {len(costs)} sources: sampled between them"
    else:
        total = np.full(d.n, cost(price.chosen))
        basis = f"{price.status.value} price from {price.chosen.source}"
    return CostSamples(total, total, _zeros(d), _zeros(d), _zeros(d), np.full(d.n, np.nan), [basis])


# --- a managed open-weight endpoint ---------------------------------------------------

def endpoint_cost(w: Workload, offer: EndpointOffer, a: Assumptions, d: Draws) -> CostSamples:
    if not w.has_volume or w.input_tokens_per_month is None or w.output_tokens_per_month is None:
        nan = np.full(d.n, np.nan)
        return CostSamples(nan, nan, _zeros(d), _zeros(d), _zeros(d), nan, ["no measured volume"])
    tokens = (w.input_tokens_per_month.amount * offer.input_usd_per_mtok
              + w.output_tokens_per_month.amount * offer.output_usd_per_mtok) / 1e6
    infra = np.full(d.n, tokens)
    ops = a.managed_ops_fte * d.fte_cost / 12.0
    return CostSamples(infra + ops, infra, ops, _zeros(d), _zeros(d), np.full(d.n, np.nan),
                       [f"{offer.provider} per-token price for {offer.model} ({offer.source})"])


# --- running it on GPUs ---------------------------------------------------------------

@dataclass(frozen=True)
class Pool:
    """One kind of replica in a self-hosted option, and the share of the peak load it carries."""
    gpu: str
    tp: int                         # devices per replica
    precision: str
    provider: str
    instance_type: str
    region: str | None
    acquisition: Acquisition
    usd_per_gpu_hour: float | None  # rent, reserved, spot, serverless
    capex_usd_per_gpu: float | None  # buy
    load_units: float               # replicas needed for its share of the peak at roofline speed and 100% busy
    mean_load_units: float          # the same at the mean rate
    price_sigma: float              # lognormal volatility of its price over the horizon
    estimate: ServingEstimate
    gpus_per_instance: int = 1      # capacity is rented or bought in whole instances
    autoscale: bool = False         # follows the diurnal curve hour by hour (else sized for the peak, always on)
    snapshot_id: str = ""
    source: str = ""
    retrieved_at: str = ""          # ISO time its price was read

    def gpu_month_usd(self, d: Draws, a: Assumptions) -> np.ndarray:
        """What one device costs per month (buy: amortized capex less resale, power and colocation)."""
        factor = np.exp(self.price_sigma * d.market)
        if self.acquisition is Acquisition.BUY:
            s = spec(self.gpu)
            capex = self.capex_usd_per_gpu * factor
            amortized = capex * (1 - a.residual_value_pct) / (d.amortization_years * 12.0)
            power = s.power_kw * a.pue * HOURS_PER_MONTH * a.power_usd_per_kwh
            return amortized + power + s.power_kw * a.colo_usd_per_kw_month
        return self.usd_per_gpu_hour * factor * HOURS_PER_MONTH


def self_host_cost(w: Workload, pools: list[Pool], a: Assumptions, d: Draws, *,
                   ops_fte_scale: float = 1.0, redundancy: bool = True) -> CostSamples:
    """A self-hosted option's monthly cost. Always-on pools are sized for the peak; an autoscaled pool follows
    the diurnal curve hour by hour (never below N+1). Serverless pools pay only for busy time. Replicas are
    packed into whole instances: a two-replica service on an eight-GPU box pays for eight GPUs."""
    u = d.utilization * burst_factor(w.arrival_cv)
    speed = d.efficiency
    infra, replicas_peak, provisioned, busy = _zeros(d), _zeros(d), _zeros(d), _zeros(d)
    hourly = w.hourly_peak_rps()
    hour_scale = hourly / max(w.peak_rps, 1e-12)  # each hour's provisioning need relative to the peak
    largest = max(range(len(pools)), key=lambda i: pools[i].load_units) if pools else -1
    basis = []
    for i, p in enumerate(pools):
        per_gpu_month = p.gpu_month_usd(d, a)
        gpus = p.tp
        if p.acquisition is Acquisition.SERVERLESS:
            busy_replica_months = p.mean_load_units / speed * (1 + a.serverless_cold_start_pct)
            infra += busy_replica_months * gpus * per_gpu_month
            busy += p.mean_load_units / speed
            provisioned += busy_replica_months
            basis.append(f"{p.provider} serverless {p.gpu}: billed for busy time plus cold starts")
            continue
        extra = 1 if redundancy and i == largest else 0  # N+1 on the option as a whole
        floor = a.min_replicas if redundancy and i == largest else 1
        gpi = max(p.gpus_per_instance, gpus)
        need = np.ceil(p.load_units * d.headroom / (speed * u))
        n_peak = np.maximum(need + extra, floor)
        replicas_peak += n_peak
        if p.autoscale or p.acquisition is Acquisition.SPOT:
            per_hour = np.ceil(np.outer(p.load_units * d.headroom / (speed * u), hour_scale)) + extra
            per_hour = np.maximum(per_hour, floor)
            billed_gpus = (np.ceil(per_hour * gpus / gpi) * gpi).mean(axis=1)
            replica_months = per_hour.mean(axis=1)
        else:
            billed_gpus = np.ceil(n_peak * gpus / gpi) * gpi
            replica_months = n_peak
        cost = billed_gpus * per_gpu_month
        if p.acquisition is Acquisition.SPOT:
            cost = cost * (1 + a.spot_overhead_pct)
        infra += cost
        provisioned += replica_months
        busy += p.mean_load_units / speed
        basis.append(f"{p.provider} {p.acquisition.value} {p.gpu} x{p.tp} ({p.precision})"
                     + (", autoscaled to the diurnal curve" if p.autoscale else ", sized for the peak, always on"))
    egress = (w.output_tokens_per_month.amount if w.output_tokens_per_month else 0.0) \
        * a.bytes_per_output_token / 1e9 * a.egress_usd_per_gb
    other = infra * a.observability_pct + egress
    serverless_only = pools and all(p.acquisition is Acquisition.SERVERLESS for p in pools)
    fte = (a.serverless_ops_fte * np.ones(d.n) if serverless_only else d.ops_fte) * ops_fte_scale
    ops = fte * d.fte_cost / 12.0 + (0.0 if serverless_only else a.oncall_usd_per_month)
    with np.errstate(divide="ignore", invalid="ignore"):
        utilization = np.where(provisioned > 0, busy / provisioned, np.nan)
    return CostSamples(infra + ops + other, infra, ops, other, replicas_peak, utilization, basis)


# --- the bill: one typical month, line by line ------------------------------------------

def _line(label: str, usd: float, why: str) -> dict:
    return {"label": label, "usd": round(float(usd), 2), "why": why}


def _bill(lines: list[dict], basis: str, **extra) -> dict:
    return {"typical_usd_per_month": round(sum(x["usd"] for x in lines), 2), "lines": lines, "basis": basis} | extra


TYPICAL = "every uncertain input at its middle value (the range above varies them)"


def api_bill(w: Workload, price: ReconciledPrice | None) -> dict | None:
    """The API side, itemized: measured spend, or tokens at the reconciled price."""
    if w.spend_usd_per_month is not None:
        return _bill([_line("Measured spend", w.spend_usd_per_month.amount, "from your own cost export")],
                     "your bill, as measured")
    if not w.has_volume or price is None or price.chosen is None:
        return None
    p = price.chosen
    cached = w.cached_input_tokens_per_month.amount if w.cached_input_tokens_per_month else 0.0
    uncached = max((w.input_tokens_per_month.amount if w.input_tokens_per_month else 0.0) - cached, 0.0)
    out = w.output_tokens_per_month.amount if w.output_tokens_per_month else 0.0
    cached_rate = p.cached_input_usd_per_mtok if p.cached_input_usd_per_mtok is not None else p.input_usd_per_mtok
    lines = [_line("Input tokens", uncached * p.input_usd_per_mtok / 1e6,
                   f"{uncached / 1e6:,.0f}M tokens at ${p.input_usd_per_mtok:g}/M")]
    if cached:
        lines.append(_line("Cached input tokens", cached * cached_rate / 1e6,
                           f"{cached / 1e6:,.0f}M tokens at ${cached_rate:g}/M"))
    lines.append(_line("Output tokens", out * p.output_usd_per_mtok / 1e6,
                       f"{out / 1e6:,.0f}M tokens at ${p.output_usd_per_mtok:g}/M"))
    return _bill(lines, f"monthly tokens at the {price.status.value} price from {p.source}")


def api_cost_by_route(parts: list[tuple[str, Workload, ReconciledPrice | None]], d: Draws) -> CostSamples:
    """Staying on the API for routes on different models: each route at its own model's price (or its measured
    spend), summed. Pricing them all at one model's rate would misstate today's bill."""
    costs = [(model, api_cost(w, price, d)) for model, w, price in parts]
    total = sum((c.total for _, c in costs), _zeros(d))
    basis = [f"{model}: {c.basis[0]}" for model, c in costs if c.basis]
    return CostSamples(total, total, _zeros(d), _zeros(d), _zeros(d), np.full(d.n, np.nan), basis)


def api_bill_by_route(parts: list[tuple[str, Workload, ReconciledPrice | None]]) -> dict | None:
    """api_bill per route, its lines labeled by model; None if any route can't be itemized."""
    lines = []
    for model, w, price in parts:
        bill = api_bill(w, price)
        if bill is None:
            return None
        lines += [x | {"label": f"{model}: {x['label'][0].lower()}{x['label'][1:]}"} for x in bill["lines"]]
    return _bill(lines, "each route's monthly tokens at its own model's price")


def endpoint_bill(w: Workload, offer: EndpointOffer, a: Assumptions) -> dict | None:
    if not w.has_volume or w.input_tokens_per_month is None or w.output_tokens_per_month is None:
        return None
    tin, tout = w.input_tokens_per_month.amount, w.output_tokens_per_month.amount
    fte = a.fte_cost_usd_per_year.mode
    return _bill([
        _line("Input tokens", tin * offer.input_usd_per_mtok / 1e6,
              f"{tin / 1e6:,.0f}M tokens at ${offer.input_usd_per_mtok:g}/M"),
        _line("Output tokens", tout * offer.output_usd_per_mtok / 1e6,
              f"{tout / 1e6:,.0f}M tokens at ${offer.output_usd_per_mtok:g}/M"),
        _line("Integration and upkeep", a.managed_ops_fte * fte / 12,
              f"{a.managed_ops_fte:g} of an engineer (${fte:,.0f}/year loaded)"),
    ], TYPICAL)


def self_host_bill(w: Workload, pools: list[Pool], a: Assumptions) -> dict:
    """A self-hosted option's typical month, line by line. The GPU lines are found by adding one cost at a time
    to a naive sizing (each line is what that step adds), so they sum exactly to the GPU bill."""
    from dataclasses import replace as _replace

    from orbis.economics.workload import Workload as _W
    d = fixed_draws(a)
    one = Ranged(1.0, 1.0, 1.0, "")
    smooth: _W = _replace(w, arrival_cv=1.0)
    bare = _replace(a, headroom=one, utilization_ceiling=one)

    def gpu(workload, assumptions, ps, redundancy) -> float:
        return float(self_host_cost(workload, ps, assumptions, fixed_draws(assumptions), redundancy=redundancy).infra[0])

    serverless = all(p.acquisition is Acquisition.SERVERLESS for p in pools)
    if serverless:
        busy = gpu(w, _replace(a, serverless_cold_start_pct=0.0), pools, True)
        full = gpu(w, a, pools, True)
        gpu_lines = [_line("GPU time while serving", busy, "billed per second, only while requests run"),
                     _line("Cold starts", full - busy, f"loading the model on new replicas (+{a.serverless_cold_start_pct:.0%})")]
    else:
        loose = [_replace(p, gpus_per_instance=p.tp) for p in pools]
        average = [_replace(p, load_units=p.mean_load_units) for p in loose]
        steps = [
            ("GPUs for your average traffic", gpu(smooth, bare, average, False),
             "enough replicas for the mean request rate, running flat out"),
            ("Spare capacity for peaks", gpu(smooth, bare, loose, False),
             f"sized for the busiest minute ({w.peak_rps / max(w.mean_rps, 1e-12):.1f}x the average)"),
            ("Headroom and burst slack", gpu(w, a, loose, False),
             f"{a.headroom.mode:g}x headroom, replicas kept under {a.utilization_ceiling.mode:.0%} busy"
             + (f", lower still for bursty arrivals (CV {w.arrival_cv:.2f})" if w.arrival_cv > 1 else "")),
            ("Backup replica (N+1)", gpu(w, a, loose, True),
             f"one replica down can't take the service down; never fewer than {a.min_replicas}"),
            ("Unused GPUs in whole instances", gpu(w, a, pools, True),
             "capacity is rented or bought by the machine, not by the GPU"),
        ]
        gpu_lines, previous = [], 0.0
        for label, total, why in steps:
            gpu_lines.append(_line(label, max(total - previous, 0.0), why))
            previous = max(total, previous)
    full = self_host_cost(w, pools, a, d)
    infra = float(full.infra[0])
    egress = (w.output_tokens_per_month.amount if w.output_tokens_per_month else 0.0) \
        * a.bytes_per_output_token / 1e9 * a.egress_usd_per_gb
    fte = a.serverless_ops_fte if serverless else a.ops_fte.mode
    lines = gpu_lines + [
        _line("Egress", egress, f"responses leaving the cloud at ${a.egress_usd_per_gb:g}/GB"),
        _line("Monitoring and logging", infra * a.observability_pct, f"{a.observability_pct:.0%} of the GPU bill"),
        _line("Engineering time", fte * a.fte_cost_usd_per_year.mode / 12,
              f"{fte:g} of an engineer (${a.fte_cost_usd_per_year.mode:,.0f}/year loaded) to run and patch it"),
    ]
    if not serverless:
        lines.append(_line("On-call", a.oncall_usd_per_month, "a pager rotation for the service"))
    utilization = float(full.utilization[0]) if np.isfinite(full.utilization[0]) else None
    extra = {"utilization": utilization}
    if utilization is not None:
        extra["idle_usd_per_month"] = round(infra * (1 - utilization), 2)  # already inside the GPU lines
    buy = [p for p in pools if p.acquisition is Acquisition.BUY]
    if buy:
        p, s = buy[0], spec(buy[0].gpu)
        years = a.amortization_years.mode
        extra["per_gpu_month"] = {
            "purchase_amortized": round(p.capex_usd_per_gpu * (1 - a.residual_value_pct) / (years * 12), 2),
            "power": round(s.power_kw * a.pue * HOURS_PER_MONTH * a.power_usd_per_kwh, 2),
            "colocation": round(s.power_kw * a.colo_usd_per_kw_month, 2)}
    return _bill(lines, TYPICAL, **extra)
