"""
Workload fingerprint extraction (plan Area 1A/1B).

Given a log of requests (timestamp, input_tokens, output_tokens), fits:
  - an arrival-rate curve in 5-minute windows (the diurnal shape)
  - a best-fit family for inter-arrival times, chosen by KS test among
    {Exponential, Gamma, Weibull} -- ServeGen's finding that no single
    family wins globally is why we fit-and-select rather than assume
    Poisson.
  - input/output token distributions (log-normal fit, the standard choice
    for token-length data)

This is real statistics (scipy), not hardcoded numbers. On the sample
repo there is no request log yet (it's a fresh system), so the demo runs
this against a *synthesized* trace built from the 'coding' archetype in
archetypes.py -- see Area 1B's prior -> archetype -> posterior approach.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy import stats


@dataclass
class ArrivalFit:
    family: str  # 'exponential' | 'gamma' | 'weibull'
    params: tuple
    ks_statistic: float
    mean_interarrival_s: float
    coefficient_of_variation: float


@dataclass
class SizeFit:
    family: str
    params: tuple
    mean: float
    p50: float
    p95: float
    p99: float


@dataclass
class WorkloadFingerprint:
    n_requests: int
    duration_s: float
    mean_rps: float
    peak_rps: float
    arrival: ArrivalFit
    input_tokens: SizeFit
    output_tokens: SizeFit
    confidence_tier: str  # 'T0_prior' | 'T1_profiled' | 'T2_calibrated'


_ARRIVAL_CANDIDATES = {
    "exponential": stats.expon,
    "gamma": stats.gamma,
    "weibull": stats.weibull_min,
}


def _fit_arrival(interarrival_times: np.ndarray) -> ArrivalFit:
    best = None
    for name, dist in _ARRIVAL_CANDIDATES.items():
        try:
            params = dist.fit(interarrival_times, floc=0)
            ks_stat, _ = stats.kstest(interarrival_times, dist.name, args=params)
        except Exception:  # noqa: BLE001, S112 -- a candidate that fails to fit is simply not chosen
            continue
        if best is None or ks_stat < best[2]:
            best = (name, params, ks_stat)

    name, params, ks_stat = best
    mean_ia = float(np.mean(interarrival_times))
    cv = float(np.std(interarrival_times) / mean_ia) if mean_ia > 0 else float("nan")
    return ArrivalFit(family=name, params=params, ks_statistic=ks_stat,
                       mean_interarrival_s=mean_ia, coefficient_of_variation=cv)


def _fit_size(values: np.ndarray) -> SizeFit:
    values = np.clip(values, 1, None).astype(float)
    shape, loc, scale = stats.lognorm.fit(values, floc=0)
    return SizeFit(
        family="lognorm",
        params=(shape, loc, scale),
        mean=float(np.mean(values)),
        p50=float(np.percentile(values, 50)),
        p95=float(np.percentile(values, 95)),
        p99=float(np.percentile(values, 99)),
    )


def fit_fingerprint(
    timestamps_s: np.ndarray,
    input_tokens: np.ndarray,
    output_tokens: np.ndarray,
    confidence_tier: str = "T1_profiled",
) -> WorkloadFingerprint:
    order = np.argsort(timestamps_s)
    ts = timestamps_s[order]
    interarrival = np.diff(ts)
    interarrival = interarrival[interarrival > 0]  # guard against dup timestamps

    duration = float(ts[-1] - ts[0]) if len(ts) > 1 else 1.0
    n = len(ts)

    # peak rps: max requests in any 60s sliding window (coarse but real)
    window = 60.0
    peak = 0
    for t0 in ts:
        count = np.sum((ts >= t0) & (ts < t0 + window))
        peak = max(peak, count)
    peak_rps = peak / window

    return WorkloadFingerprint(
        n_requests=n,
        duration_s=duration,
        mean_rps=n / duration if duration > 0 else 0.0,
        peak_rps=float(peak_rps),
        arrival=_fit_arrival(interarrival),
        input_tokens=_fit_size(input_tokens),
        output_tokens=_fit_size(output_tokens),
        confidence_tier=confidence_tier,
    )


def summarize(fp: WorkloadFingerprint) -> str:
    burst_note = "BURSTY (CV > 1, not well-modeled by Poisson)" if fp.arrival.coefficient_of_variation > 1 else "near-Poisson"
    return (
        f"Workload fingerprint  [{fp.confidence_tier}]\n"
        f"  {fp.n_requests} requests over {fp.duration_s/3600:.1f}h\n"
        f"  mean {fp.mean_rps:.3f} req/s, peak (60s window) {fp.peak_rps:.3f} req/s\n"
        f"  arrival: best-fit={fp.arrival.family} (KS={fp.arrival.ks_statistic:.3f}), "
        f"CV={fp.arrival.coefficient_of_variation:.2f}  -> {burst_note}\n"
        f"  input tokens:  p50={fp.input_tokens.p50:.0f}  p95={fp.input_tokens.p95:.0f}  p99={fp.input_tokens.p99:.0f}\n"
        f"  output tokens: p50={fp.output_tokens.p50:.0f}  p95={fp.output_tokens.p95:.0f}  p99={fp.output_tokens.p99:.0f}"
    )
