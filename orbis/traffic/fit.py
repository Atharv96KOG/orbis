"""
The traffic fitter. Statistics of real request arrivals and sizes, with no
assumption that arrivals are Poisson.

Alibaba's ServeGen study of production LLM serving found arrivals often
burstier than Poisson (inter-arrival CV above 1), with the best-fitting family
differing by workload: Gamma for one, Weibull for another, Exponential for a
third. One Poisson rate under-provisions bursty traffic and quietly
invalidates every latency prediction built on it. So:

  - arrivals are split into time windows (an hour by default), so the diurnal
    swing in rate doesn't masquerade as burstiness;
  - in every window with enough requests (MIN_WINDOW_REQUESTS), the
    inter-arrival times are fitted with each candidate family (Exponential,
    Gamma, Weibull, log-normal; location fixed at 0) and the lowest AIC wins.
    AIC, not the KS statistic, selects, since it charges Gamma and Weibull for
    their extra parameter; the KS statistic and p-value are reported as fit
    quality either way;
  - the windows' winners give a family mix, and the burstiness is the pooled
    CV of inter-arrival gaps normalized by their own window's mean gap
    (again: rate changes between windows aren't burstiness).

Peak rate is the p99 of the per-minute request rate over the whole observed
span (empty minutes included), and peak/mean is that over the mean rate.
Token sizes get empirical percentiles plus a log-normal fit; latency gets
percentiles only.

Sample-size thresholds, below which a statistic is reported but not trusted
(the fusion labels it T0):

  MIN_WINDOW_REQUESTS  50    requests in a window before it's fitted
  MIN_FIT_WINDOWS      3     fitted windows before the arrival shape counts
  MIN_SIZE_SAMPLES     200   requests before a token-size distribution counts
  MIN_RATE_REQUESTS    500   requests before peak/mean counts
  MIN_RATE_DAYS        1.0   days of traffic before peak/mean counts
  MIN_VOLUME_DAYS      7.0   days of traffic before a monthly volume counts
"""
from __future__ import annotations

import math
import warnings
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

import numpy as np
from scipy import stats

from orbis.traffic.types import SizeStats, WindowFit

DEFAULT_WINDOW_S = 3600
MIN_WINDOW_REQUESTS = 50
MIN_FIT_WINDOWS = 3
MIN_SIZE_SAMPLES = 200
MIN_RATE_REQUESTS = 500
MIN_RATE_DAYS = 1.0
MIN_VOLUME_DAYS = 7.0
MAX_FIT_WINDOWS = 168  # a week of hourly windows; beyond that, an evenly spaced sample of the qualifying ones

# family -> (scipy distribution, number of free parameters with loc fixed at 0)
FAMILIES = {
    "exponential": (stats.expon, 1),
    "gamma": (stats.gamma, 2),
    "weibull": (stats.weibull_min, 2),
    "lognormal": (stats.lognorm, 2),
}


@dataclass(frozen=True)
class FamilyFit:
    family: str
    params: tuple[float, ...]
    aic: float
    ks_statistic: float
    ks_pvalue: float


def fit_interarrivals(gaps: np.ndarray) -> FamilyFit | None:
    """The best family for positive inter-arrival gaps, by AIC; None if nothing fits."""
    gaps = np.asarray(gaps, dtype=float)
    gaps = gaps[gaps > 0]
    if len(gaps) < 2:
        return None
    best: FamilyFit | None = None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # scipy's optimizer warnings on poorly-conditioned windows
        for family, (dist, k) in FAMILIES.items():
            try:
                params = dist.fit(gaps, floc=0)
                loglik = float(np.sum(dist.logpdf(gaps, *params)))
                if not math.isfinite(loglik):
                    continue
                ks = stats.kstest(gaps, dist.cdf, args=params)
            except Exception:  # noqa: BLE001, S112 -- a family that fails to fit simply isn't chosen
                continue
            aic = 2 * k - 2 * loglik
            if best is None or aic < best.aic:
                best = FamilyFit(family, tuple(float(p) for p in params), aic, float(ks.statistic), float(ks.pvalue))
    return best


@dataclass(frozen=True)
class ArrivalStats:
    n: int
    span_s: float
    windows: tuple[WindowFit, ...]
    family_mix: dict[str, float]
    cv: float | None                 # pooled, window-normalized inter-arrival CV
    mean_rps: float
    peak_rps: float                  # p99 of per-minute rate
    zero_gap_share: float            # gaps of exactly 0: timestamps too coarse to see arrivals
    diurnal: tuple[float, ...]
    weekly: tuple[float, ...]

    @property
    def shape_measured(self) -> bool:
        return len(self.windows) >= MIN_FIT_WINDOWS

    @property
    def rate_measured(self) -> bool:
        return self.n >= MIN_RATE_REQUESTS and self.span_s >= MIN_RATE_DAYS * 86400

    @property
    def peak_to_mean(self) -> float | None:
        return self.peak_rps / self.mean_rps if self.mean_rps > 0 else None


def arrival_stats(timestamps: Sequence[datetime], window_s: int = DEFAULT_WINDOW_S) -> ArrivalStats:
    ts = np.sort(np.array([t.timestamp() for t in timestamps], dtype=float))
    n = len(ts)
    span = float(ts[-1] - ts[0]) if n > 1 else 0.0
    windows: list[WindowFit] = []
    normalized: list[np.ndarray] = []
    zero_gaps = total_gaps = 0
    if n > 1:
        edges = np.floor(ts / window_s).astype(np.int64)
        qualifying = []
        for w in np.unique(edges):
            in_window = ts[edges == w]
            gaps = np.diff(in_window)
            total_gaps += len(gaps)
            zero_gaps += int(np.sum(gaps <= 0))
            positive = gaps[gaps > 0]
            if len(in_window) >= MIN_WINDOW_REQUESTS and len(positive) >= MIN_WINDOW_REQUESTS - 1:
                qualifying.append((w, in_window, positive))
        if len(qualifying) > MAX_FIT_WINDOWS:
            picks = np.linspace(0, len(qualifying) - 1, MAX_FIT_WINDOWS).round().astype(int)
            qualifying = [qualifying[i] for i in sorted(set(picks))]
        for w, in_window, positive in qualifying:
            fit = fit_interarrivals(positive)
            if fit is None:
                continue
            mean_gap = float(np.mean(positive))
            cv = float(np.std(positive) / mean_gap) if mean_gap > 0 else float("nan")
            normalized.append(positive / mean_gap)
            windows.append(WindowFit(datetime.fromtimestamp(float(w) * window_s, UTC).isoformat(), len(in_window),
                                     fit.family, fit.params, fit.aic, fit.ks_statistic, fit.ks_pvalue, cv))
    mix = Counter(w.family for w in windows)
    pooled = np.concatenate(normalized) if normalized else np.array([])
    cv = float(np.std(pooled) / np.mean(pooled)) if len(pooled) > 1 else None

    # per-minute rate over the observed span, empty minutes included
    if n:
        minutes = np.floor((ts - ts[0]) / 60).astype(np.int64)
        per_minute = np.bincount(minutes) / 60.0
        peak = float(np.percentile(per_minute, 99)) if len(per_minute) else 0.0
    else:
        peak = 0.0
    mean = n / span if span > 0 else 0.0
    return ArrivalStats(n=n, span_s=span, windows=tuple(windows),
                        family_mix={f: c / len(windows) for f, c in mix.most_common()} if windows else {},
                        cv=cv, mean_rps=mean, peak_rps=max(peak, mean),
                        zero_gap_share=zero_gaps / total_gaps if total_gaps else 0.0,
                        diurnal=shares([t.hour for t in timestamps], 24), weekly=shares([t.weekday() for t in timestamps], 7))


def shares(keys: Sequence[int], size: int, weights: Sequence[float] | None = None) -> tuple[float, ...]:
    """Share of the total in each of `size` slots; () if there's nothing."""
    totals = np.zeros(size)
    for i, key in enumerate(keys):
        totals[key] += 1 if weights is None else weights[i]
    total = totals.sum()
    return tuple(float(x) for x in totals / total) if total > 0 else ()


def size_stats(values: Sequence[float], method: str = "measured") -> SizeStats | None:
    v = np.asarray([x for x in values if x is not None], dtype=float)
    if len(v) == 0:
        return None
    clipped = np.clip(v, 1, None)
    params: tuple[float, ...] = ()
    if len(clipped) >= 2 and np.ptp(clipped) > 0:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            shape, loc, scale = stats.lognorm.fit(clipped, floc=0)
        params = (float(shape), float(loc), float(scale))
    return SizeStats(n=len(v), mean=float(np.mean(v)), p50=float(np.percentile(v, 50)),
                     p95=float(np.percentile(v, 95)), p99=float(np.percentile(v, 99)), family="lognormal",
                     params=params, method=method)


def prior_size(median: float, sigma: float = 0.6) -> SizeStats:
    """A log-normal token-size distribution from a published median: a prior, labeled as one."""
    z95, z99 = 1.6449, 2.3263
    return SizeStats(n=0, mean=median * math.exp(sigma ** 2 / 2), p50=median, p95=median * math.exp(z95 * sigma),
                     p99=median * math.exp(z99 * sigma), family="lognormal", params=(sigma, 0.0, median),
                     method="prior")


def percentiles(values: Sequence[float | None]) -> dict[str, float] | None:
    v = np.asarray([x for x in values if x is not None], dtype=float)
    if len(v) == 0:
        return None
    return {"p50": float(np.percentile(v, 50)), "p95": float(np.percentile(v, 95)), "p99": float(np.percentile(v, 99)),
            "n": float(len(v))}
