"""
Stage 6's engine: the cheapest way to run the locked model on the locked GPU that meets the workload's requirements,
sized for its required peak, with the settings to launch it.

After the lock, the model, the GPU type, the provider and the way of buying are fixed. What is still open, and what
moves the bill, is:

  how many replicas     the biggest lever: sized for the required peak (measured peak x growth), with headroom, a
                        utilization ceiling that bursty arrivals lower, and one spare replica (N+1)
  GPUs per replica      tensor parallelism within one instance: fewer, bigger replicas vs more, smaller ones
  precision             within what the customer allowed: fp8 roughly doubles what a GPU with native fp8 serves
  the batch limit       vLLM's --max-num-seqs: more concurrent sequences per replica, until time per token breaks
                        the requirement
  fixed or autoscaled   on-demand capacity can follow the daily curve; reserved and owned capacity can't

Each setting is priced with the same cost model Stage 4 used (orbis.economics.tco.self_host_cost), so the answer is
directly comparable with the shortlist's figure. Replicas are counted per draw with the same rule tco uses; the
deployment is sized at the 90th percentile of those draws (the safe size: enough in 9 cases out of 10 of what the
real speed turns out to be), and the cost is reported as its P10-P90 range.

How fast one replica really is, is the largest uncertainty (assumptions.throughput_efficiency: 0.6x-1.3x the
roofline). A Stage 5 measurement replaces that range with a calibrated one (calibrate below), which shrinks the safe
size: `value_of_measuring` prices that shrink before anyone spends a GPU-hour on it.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np

from orbis.catalog.open_models import OpenModel
from orbis.catalog.types import Acquisition, GpuOffer
from orbis.economics.assumptions import Assumptions, Ranged
from orbis.economics.tco import Pool, burst_factor, draws, self_host_cost
from orbis.economics.throughput import ServingEstimate, estimate, replica_shapes
from orbis.economics.workload import Workload, scaled

BATCH_CAPS = (8, 16, 32, 64, 128, 256)  # --max-num-seqs values worth testing below what memory and the SLO allow
SAFE_QUANTILE = 90                       # the deployment is sized at this percentile of the replica draws
MEASURED_TOLERANCE = 0.07                # the speed error a registration run leaves (two runs agree within ~10%)
MAX_OPTIONS_SHOWN = 8
COMMITMENT_MONTHS = {Acquisition.RESERVED_1Y: 12, Acquisition.RESERVED_3Y: 36}


@dataclass(frozen=True)
class Requirements:
    """What a configuration must meet (the lock's confirmed requirements, with the constraints panel's overrides)."""
    ttft_ms: float
    tpot_ms: float
    growth: float = 1.0
    min_replicas: int = 2
    precisions: tuple[str, ...] = ("bf16", "fp8")
    max_budget_usd_per_month: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"ttft_ms": self.ttft_ms, "tpot_ms": self.tpot_ms, "growth": self.growth,
                "min_replicas": self.min_replicas, "precisions": list(self.precisions),
                "max_budget_usd_per_month": self.max_budget_usd_per_month}


@dataclass(frozen=True)
class Setting:
    """One way to run a replica: GPUs per replica, precision, and the batch limit."""
    tp: int
    precision: str
    max_num_seqs: int
    estimate: ServingEstimate

    @property
    def label(self) -> str:
        return f"{self.tp}x {self.estimate.gpu} {self.precision}, max {self.max_num_seqs} sequences"

    @property
    def key(self) -> str:
        return f"tp{self.tp}-{self.precision}-seqs{self.max_num_seqs}"


@dataclass
class Option:
    """A setting, fixed or autoscaled, priced and sized."""
    setting: Setting
    autoscale: bool
    cost: dict[str, float]              # total monthly cost P10/P50/P90 (fixed sizes: of exactly what's deployed)
    infra_p50: float
    ops_p50: float
    replicas: dict[str, float]          # replicas at the peak, P10/P50/P90 of the draws
    safe_replicas: int                  # what to deploy: the 90th percentile
    gpus: int                           # GPUs billed at the safe size, packed into whole instances
    autoscale_min: int | None = None    # the floor an autoscaler should hold (quietest hour), when autoscaled
    notes: list[str] = field(default_factory=list)

    @property
    def safe_cost(self) -> float:
        return self.cost["p90"]

    def to_dict(self) -> dict[str, Any]:
        e = self.setting.estimate
        return {"key": self.setting.key + ("-auto" if self.autoscale else ""), "label": self.setting.label,
                "tp": self.setting.tp, "precision": self.setting.precision,
                "max_num_seqs": self.setting.max_num_seqs, "autoscale": self.autoscale,
                "per_replica": {"requests_per_s": round(e.requests_per_s, 3), "ttft_ms": round(e.ttft_ms, 1),
                                "tpot_ms": round(e.tpot_ms, 2), "output_tokens_per_s": round(e.output_tokens_per_s, 1),
                                "batch": e.batch, "max_batch": e.max_batch,
                                "weights_gb": e.weights_gb, "kv_gb_per_sequence": round(e.kv_gb_per_sequence, 4)},
                "cost_usd_per_month": self.cost, "infra_usd_per_month_p50": round(self.infra_p50, 2),
                "ops_usd_per_month_p50": round(self.ops_p50, 2), "replicas": self.replicas,
                "safe_replicas": self.safe_replicas, "gpus": self.gpus, "autoscale_min": self.autoscale_min,
                "notes": self.notes}


def _q(x: np.ndarray, digits: int = 2) -> dict[str, float]:
    x = x[np.isfinite(x)]
    if not len(x):
        return {"p10": math.nan, "p50": math.nan, "p90": math.nan}
    p10, p50, p90 = np.percentile(x, [10, 50, 90])
    return {"p10": round(float(p10), digits), "p50": round(float(p50), digits), "p90": round(float(p90), digits)}


def settings(model: OpenModel, offer: GpuOffer, w: Workload, req: Requirements) -> tuple[list[Setting], list[str]]:
    """Every (GPUs per replica, precision, batch limit) on the locked GPU that fits and meets the latency
    requirements at the workload's request sizes; and why the rest don't."""
    out: list[Setting] = []
    why_not: list[str] = []
    instance = max(offer.gpus_per_instance, 1)
    for tp, precision in replica_shapes(model, offer.gpu, req.precisions):
        if tp > instance and offer.acquisition is not Acquisition.SERVERLESS:
            why_not.append(f"{tp} GPUs per replica: the {offer.instance_type} instance has {instance}")
            continue

        def at(cap: int | None, tp=tp, precision=precision) -> ServingEstimate:
            return estimate(model, offer.gpu, tp, precision, input_tokens=w.input_tokens.mean,
                            output_tokens=w.output_tokens.mean, input_p95=w.input_tokens.p95,
                            slo_tpot_ms=req.tpot_ms, slo_ttft_ms=req.ttft_ms, batch_cap=cap)

        best = at(None)  # the largest batch memory and the time-per-token requirement allow
        if not best.meets_slo:
            why_not.append(f"{tp}x {offer.gpu} {precision}: {best.reason}")
            continue
        for cap in sorted({c for c in BATCH_CAPS if c < best.batch} | {best.batch}):
            e = best if cap == best.batch else at(cap)
            if e.meets_slo and e.requests_per_s > 0:
                out.append(Setting(tp, precision, cap, e))
    return out, why_not


def _pool(s: Setting, offer: GpuOffer, w: Workload, autoscale: bool, sigma: float) -> Pool:
    rps = s.estimate.requests_per_s
    return Pool(gpu=offer.gpu, tp=s.tp, precision=s.precision, provider=offer.provider,
                instance_type=offer.instance_type, region=offer.region, acquisition=offer.acquisition,
                usd_per_gpu_hour=offer.usd_per_gpu_hour, capex_usd_per_gpu=offer.capex_usd_per_gpu,
                load_units=w.peak_rps / rps, mean_load_units=w.mean_rps / rps, price_sigma=sigma,
                estimate=s.estimate, gpus_per_instance=offer.gpus_per_instance, autoscale=autoscale,
                snapshot_id=offer.snapshot_id, source=offer.source, retrieved_at=offer.retrieved_at.isoformat())


def _replica_draws(pool: Pool, w: Workload, a: Assumptions, d, min_replicas: int, rate_scale: float = 1.0) -> np.ndarray:
    """Replicas needed at the peak in each draw: the rule tco.self_host_cost uses (headroom over the speed it
    really reaches and the utilization bursty traffic allows, plus one spare, never below the floor)."""
    u = d.utilization * burst_factor(w.arrival_cv)
    need = np.ceil(pool.load_units * rate_scale * d.headroom / (d.efficiency * u))
    return np.maximum(need + 1, min_replicas)


def price(s: Setting, offer: GpuOffer, w: Workload, a: Assumptions, d, req: Requirements, *, autoscale: bool,
          sigma: float) -> Option:
    pool = _pool(s, offer, w, autoscale, sigma)
    costs = self_host_cost(w, [pool], replace(a, min_replicas=req.min_replicas), d)
    reps = _replica_draws(pool, w, a, d, req.min_replicas)
    safe = int(np.percentile(reps, SAFE_QUANTILE))
    gpi = max(offer.gpus_per_instance, s.tp)
    gpus = math.ceil(safe * s.tp / gpi) * gpi
    option = Option(s, autoscale, _q(costs.total), float(np.median(costs.infra)), float(np.median(costs.ops)),
                    _q(reps, 1), safe, gpus)
    if offer.acquisition is not Acquisition.SERVERLESS and not autoscale:
        # what this deployment costs as deployed: exactly `gpus` GPUs, whatever the speed turns out to be (the
        # draws then vary only prices, engineering time and the like), not the cost of a size each draw picks
        infra = gpus * pool.gpu_month_usd(d, a) * (1 + (a.spot_overhead_pct if offer.acquisition is Acquisition.SPOT
                                                        else 0.0))
        egress = costs.other - costs.infra * a.observability_pct
        total = infra + costs.ops + infra * a.observability_pct + egress
        option.cost, option.infra_p50 = _q(total), float(np.median(infra))
    if offer.acquisition is not Acquisition.SERVERLESS and gpus // s.tp > safe:
        # whole instances are paid for either way: run a replica on every GPU group they hold, for free headroom
        option.notes.append(f"{safe} replicas are needed; {gpus // s.tp} fit in the {gpus} GPUs paid for, so all "
                            f"{gpus // s.tp} run (spare capacity at no extra cost)")
        option.safe_replicas = gpus // s.tp
    if autoscale:
        quiet = float(np.min(w.hourly_peak_rps())) / max(w.peak_rps, 1e-12)
        option.autoscale_min = int(np.percentile(_replica_draws(pool, w, a, d, req.min_replicas, quiet),
                                                 SAFE_QUANTILE))
    if offer.acquisition is Acquisition.SERVERLESS:
        option.notes.append("serverless: billed for busy time; the safe size is the most workers to allow at the peak")
    return option


def calibrated(a: Assumptions, efficiency: float, tolerance: float = MEASURED_TOLERANCE,
               why: str = "measured on the locked GPU in Stage 5") -> Assumptions:
    """The assumptions with the speed range replaced by a measured one: the roofline's 0.6x-1.3x becomes the
    measured ratio plus or minus the measurement's own error."""
    return replace(a, throughput_efficiency=Ranged(efficiency, efficiency * (1 - tolerance),
                                                   efficiency * (1 + tolerance), why))


def options(model: OpenModel, offer: GpuOffer, w: Workload, a: Assumptions, req: Requirements, *, sigma: float,
            samples: int = 2000) -> tuple[list[Option], list[str]]:
    """Every setting priced (fixed, and autoscaled where the capacity can follow the day), cheapest safe cost first."""
    found, why_not = settings(model, offer, w, req)
    d = draws(a, samples)
    follows_day = offer.acquisition is Acquisition.ON_DEMAND and max(w.diurnal) > 1.25 / 24  # a flat day: nothing
    out = []
    for s in found:
        for auto in ((False, True) if follows_day else (False,)):
            out.append(price(s, offer, w, a, d, req, autoscale=auto, sigma=sigma))
    out.sort(key=lambda o: (o.safe_cost, o.cost["p50"], o.setting.estimate.ttft_ms, o.setting.estimate.tpot_ms))
    return out, why_not


def value_of_measuring(model: OpenModel, offer: GpuOffer, w: Workload, a: Assumptions, req: Requirements,
                       best: Option, *, sigma: float, samples: int = 2000) -> dict[str, Any]:
    """What a Stage 5 measurement is expected to save: the safe deployment sized on today's speed range, against the
    same deployment sized on a measured range of +-MEASURED_TOLERANCE around today's middle estimate. If the
    measurement lands elsewhere the saving moves with it, so this is an expectation, not a promise."""
    mid = a.throughput_efficiency.mode
    narrowed = calibrated(a, mid, why="expected after a Stage 5 measurement (today's middle estimate)")
    after = price(best.setting, offer, w, narrowed, draws(narrowed, samples), req, autoscale=best.autoscale,
                  sigma=sigma)
    monthly = max(best.safe_cost - after.safe_cost, 0.0)
    months = COMMITMENT_MONTHS.get(offer.acquisition)
    if offer.acquisition is Acquisition.BUY:
        months = round(a.amortization_years.mode * 12)
    return {"safe_replicas_now": best.safe_replicas, "safe_replicas_after": after.safe_replicas,
            "gpus_now": best.gpus, "gpus_after": after.gpus,
            "safe_cost_now": round(best.safe_cost, 2), "safe_cost_after": round(after.safe_cost, 2),
            "saving_usd_per_month": round(monthly, 2),
            "commitment_months": months,
            "saving_over_commitment_usd": round(monthly * months, 2) if months else None,
            "speed_range_now": [a.throughput_efficiency.low, a.throughput_efficiency.high],
            "speed_range_after": [round(mid * (1 - MEASURED_TOLERANCE), 3), round(mid * (1 + MEASURED_TOLERANCE), 3)],
            "basis": (f"the deployment sized for 9 cases in 10 of how fast a replica really is: today that speed is "
                      f"known to {a.throughput_efficiency.low:g}-{a.throughput_efficiency.high:g}x the estimate, "
                      f"after a measurement to about +-{MEASURED_TOLERANCE:.0%}")}


def scenarios(best: Option, model: OpenModel, offer: GpuOffer, w: Workload, a: Assumptions, req: Requirements, *,
              sigma: float, samples: int = 2000) -> list[dict[str, Any]]:
    """The chosen setting at today's traffic, at the required growth, and at double that."""
    factors = sorted({1.0, req.growth, req.growth * 2})
    d = draws(a, samples)
    out = []
    for f in factors:
        o = price(best.setting, offer, scaled(w, f) if f != 1.0 else w, a, d, req, autoscale=best.autoscale,
                  sigma=sigma)
        label = "today's traffic" if f == 1.0 else ("the growth you planned for" if f == req.growth
                                                    else f"{f:g}x today (stress)")
        out.append({"label": label, "growth": f, "peak_rps": round(w.peak_rps * f, 3),
                    "safe_replicas": o.safe_replicas, "gpus": o.gpus, "cost_usd_per_month": o.cost})
    return out


def latency_tradeoff(model: OpenModel, offer: GpuOffer, w: Workload, a: Assumptions, req: Requirements, *,
                     sigma: float, samples: int = 2000) -> list[dict[str, Any]]:
    """What tighter latency targets would cost: the cheapest safe deployment with the first-token target at a
    quarter and half of yours, and the time-per-token target at half and three quarters (a tighter time per token
    forces a smaller batch, so more replicas; a tighter first token, more GPUs per replica)."""
    rows = []
    for metric, field_name, fracs, floor in (("first token", "ttft_ms", (0.25, 0.5), 50.0),
                                             ("time per output token", "tpot_ms", (0.5, 0.75), 5.0),
                                             ("yours", None, (1.0,), 0.0)):
        for frac in fracs:
            changed = req if field_name is None else replace(req, **{field_name: max(getattr(req, field_name) * frac,
                                                                                    floor)})
            found, _ = options(model, offer, w, a, changed, sigma=sigma, samples=samples)
            rows.append({"metric": metric, "ttft_ms": round(changed.ttft_ms), "tpot_ms": round(changed.tpot_ms, 1),
                         "is_requirement": field_name is None,
                         "safe_cost_usd_per_month": round(found[0].safe_cost, 2) if found else None,
                         "setting": found[0].setting.label if found else None, "feasible": bool(found)})
    return rows


def measure_advice(best: Option, value: dict[str, Any] | None, quote: float | None, a: Assumptions,
                   req: Requirements, acquisition: Acquisition) -> dict[str, Any]:
    """Whether a Stage 5 measurement is worth running, and why: the money it saves by shrinking the safe size, the
    commitment it de-risks (buying or reserving for months), and the latency risk (at the slow end of today's speed
    range, the chosen batch limit would break a target). Measuring is recommended for any one of them; otherwise
    it's optional, and the reason is said plainly rather than selling a run that changes nothing."""
    e, slow = best.setting.estimate, a.throughput_efficiency.low
    reasons, fine = [], []
    tpot_slow, ttft_slow = e.tpot_ms / slow, e.ttft_ms / slow
    if tpot_slow > req.tpot_ms or ttft_slow > req.ttft_ms:
        which = (f"time per token would be {tpot_slow:.0f} ms against your {req.tpot_ms:.0f} ms target"
                 if tpot_slow > req.tpot_ms else
                 f"first token would take {ttft_slow:.0f} ms against your {req.ttft_ms:.0f} ms target")
        reasons.append(f"latency risk: if the GPU is at the slow end of the estimate ({slow:g}x), {which}")
    else:
        fine.append("latency holds even at the slow end of the estimate")
    months = (value or {}).get("commitment_months")
    if acquisition in (Acquisition.BUY, Acquisition.RESERVED_1Y, Acquisition.RESERVED_3Y) and months:
        at_stake = best.safe_cost * months
        reasons.append(f"commitment: about {at_stake:,.0f} USD over {months} months is decided on this sizing")
    saving = (value or {}).get("saving_usd_per_month") or 0.0
    horizon = months or 12
    if quote and saving * horizon >= 5 * quote:
        reasons.append(f"sizing: measuring is expected to save {saving:,.0f} USD a month, against a "
                       f"{quote:,.0f} USD test")
    elif acquisition is Acquisition.SERVERLESS:
        fine.append("you pay for busy time only, so the size barely changes the bill")
    elif value is not None and value.get("gpus_now") == value.get("gpus_after"):
        fine.append(f"you'd buy or rent {value['gpus_now']} GPUs either way (whole instances)")
    return {"recommended": bool(reasons), "reasons": reasons, "already_fine": fine,
            "summary": ("Measure before you commit: " + "; ".join(reasons)) if reasons else
                       ("Optional: " + "; ".join(fine) + ". Measure if you want the latency confirmed on hardware.")}


def plan(model: OpenModel, offer: GpuOffer, w: Workload, a: Assumptions, req: Requirements, *, sigma: float,
         calibration: dict[str, Any] | None = None, samples: int = 2000) -> dict[str, Any]:
    """The deployment: the cheapest safe option at the required growth, or a refusal naming the binding requirement.
    `calibration` (from `calibrate`) replaces the speed range with a measured one."""
    if calibration is not None:
        a = calibrated(a, calibration["efficiency"], calibration.get("tolerance", MEASURED_TOLERANCE))
    wg = scaled(w, req.growth) if req.growth != 1.0 else w
    found, why_not = options(model, offer, wg, a, req, sigma=sigma, samples=samples)
    over_budget = []
    if req.max_budget_usd_per_month is not None:
        over_budget = [o for o in found if o.safe_cost > req.max_budget_usd_per_month]
        found = [o for o in found if o.safe_cost <= req.max_budget_usd_per_month]
    base = {"requirements": req.to_dict(), "speed_range": [a.throughput_efficiency.low, a.throughput_efficiency.high],
            "measured": calibration is not None, "considered": len(found) + len(over_budget),
            "ruled_out": why_not}
    if not found:
        fixes = []
        if over_budget:
            fixes.append(f"raise the budget to {over_budget[0].safe_cost:,.0f} USD a month (the cheapest that meets "
                         "the latency requirements)")
        if "fp8" not in req.precisions:
            fixes.append("allow fp8 precision")
        fixes += [f"relax the first-token target above {req.ttft_ms:.0f} ms",
                  f"relax the time-per-token target above {req.tpot_ms:.0f} ms",
                  "go back to Stage 4 and lock a bigger GPU"]
        binding = ("budget" if over_budget else
                   "latency: no setting on this GPU meets both targets at your request sizes")
        return base | {"refused": True, "binding": binding, "fixes": fixes,
                       "reason": "; ".join(why_not) if why_not and not over_budget else binding}
    best = found[0]
    return base | {"refused": False, "best": best, "options": found[:MAX_OPTIONS_SHOWN],
                   "scenarios": scenarios(best, model, offer, w, a, req, sigma=sigma, samples=samples),
                   "tradeoff": latency_tradeoff(model, offer, wg, a, req, sigma=sigma, samples=samples),
                   "value_of_measuring": None if calibration is not None else value_of_measuring(
                       model, offer, wg, a, req, best, sigma=sigma, samples=samples)}


def calibrate(points: list[dict[str, Any]], s: Setting, req: Requirements) -> dict[str, Any]:
    """A measured setting's real capacity per replica, and how it compares with the estimate.

    `points` are its load levels, each {"rate", "achieved_rps", "ttft_p95_ms", "tpot_p95_ms", "failed"}. The
    capacity is the highest load that kept up (served at least 95% of the offered rate, under 1% failed) while both
    latency percentiles stayed within the requirements. The efficiency is that capacity over the estimate's own
    requests per second at efficiency 1, the factor the rest of the plan scales by."""
    ok = [p for p in points
          if p.get("achieved_rps") and p.get("rate") and p["achieved_rps"] >= 0.95 * p["rate"]
          and (p.get("failed") or 0) <= 0.01 * max(p.get("completed") or 1, 1)
          and p.get("ttft_p95_ms") is not None and p["ttft_p95_ms"] <= req.ttft_ms
          and p.get("tpot_p95_ms") is not None and p["tpot_p95_ms"] <= req.tpot_ms]
    predicted = s.estimate.requests_per_s
    if not ok:
        return {"setting": s.key, "capacity_rps": None, "efficiency": None, "levels": len(points),
                "reason": "no measured load level kept up within both latency requirements"}
    capacity = max(p["achieved_rps"] for p in ok)
    return {"setting": s.key, "capacity_rps": round(capacity, 4), "predicted_rps": round(predicted, 4),
            "efficiency": round(capacity / predicted, 4) if predicted else None, "tolerance": MEASURED_TOLERANCE,
            "levels": len(points), "passing_levels": len(ok)}
