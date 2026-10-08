"""
Is today's traffic different from the traffic the decision was made on? Effect sizes against a noise floor, not p-values.

KS rejects trivially at large n (every real shift, and every harmless one, becomes "significant"), and univariate marginals
miss joint structure (input/output length correlation can move while each mean holds). So:

  joint_sizes   multivariate MMD on the (input, output) token sample, in log space, RBF kernel, median-heuristic bandwidth
  input_size,   1-D Wasserstein distance in log space, in units of the baseline's own spread; PSI alongside as the
  output_size   conventional binned reading
  rate          Page-Hinkley on the daily request-count series, in baseline standard deviations, both directions
  burstiness    the peak-hour to mean-hour ratio, from the hourly counts

Every threshold is a **noise floor measured from the baseline itself**: the same statistic computed between random halves of
the baseline (for the size signals) or between bootstrap resamples of baseline days (for rate and burstiness), at the
current sample's size. A signal is *material* only when it beats the worst the baseline did to itself, so a resample of the
same traffic stays silent and the threshold follows how noisy this customer's traffic actually is.

Material drift = joint_sizes, rate or burstiness. The two marginals say *what* moved but don't trigger alone: three
independent triggers keep the false-alarm rate low enough for a daily check.

The only fixed numbers are the sample-size floors (traffic.fit's own), the 800-point cap that keeps the kernel matrices
small, the number of noise draws, and Page-Hinkley's tolerance of half a baseline standard deviation.
"""
from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

import numpy as np
from scipy import stats as sps

from orbis.drift.samples import Sample
from orbis.traffic.fit import MIN_SIZE_SAMPLES

MIN_SAMPLES = MIN_SIZE_SAMPLES   # per-request sample floor, both sides (traffic.fit.MIN_SIZE_SAMPLES)
MIN_BASE_DAYS = 7                # baseline days before a rate signal means anything (traffic.fit.MIN_VOLUME_DAYS)
MIN_CURRENT_DAYS = 2             # days since the baseline before the rate or burstiness signals are read
MAX_POINTS = 800                 # sample cap for the kernel statistics: bounds the memory of the n x n matrices
SPLITS = 50                      # noise draws for the size signals (the floor is their max: ~2% false alarms)
BOOTSTRAPS = 200                 # noise draws for rate and burstiness
PH_DELTA = 0.5                   # Page-Hinkley tolerates shifts under half a baseline sd
SEED = 20261008                  # a fixed seed: the same two samples always give the same verdict


def _log(a: np.ndarray) -> np.ndarray:
    return np.log1p(np.asarray(a, dtype=float))


def _subsample(x: np.ndarray, n: int, rng: np.random.Generator) -> np.ndarray:
    return x if len(x) <= n else x[rng.choice(len(x), size=n, replace=False)]


# --- the statistics ----------------------------------------------------------------------------

def _sqdist(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    return np.maximum((a * a).sum(1)[:, None] + (b * b).sum(1)[None, :] - 2 * a @ b.T, 0.0)


def bandwidth(z: np.ndarray, rng: np.random.Generator) -> float:
    """The median pairwise distance of a baseline sample: the standard RBF bandwidth that needs no tuning."""
    s = _subsample(z, 400, rng)
    d = np.sqrt(_sqdist(s, s))[np.triu_indices(len(s), 1)]
    med = float(np.median(d)) if len(d) else 1.0
    return med if med > 0 else 1.0


def mmd_effect(x: np.ndarray, y: np.ndarray, sigma: float) -> float:
    """sqrt of the unbiased squared MMD (RBF), floored at 0: an effect size in the kernel's own units."""
    n, m = len(x), len(y)
    kxx = np.exp(-_sqdist(x, x) / (2 * sigma ** 2))
    kyy = np.exp(-_sqdist(y, y) / (2 * sigma ** 2))
    kxy = np.exp(-_sqdist(x, y) / (2 * sigma ** 2))
    mmd2 = (kxx.sum() - np.trace(kxx)) / (n * (n - 1)) + (kyy.sum() - np.trace(kyy)) / (m * (m - 1)) - 2 * kxy.mean()
    return math.sqrt(max(float(mmd2), 0.0))


def wasserstein_effect(base: np.ndarray, cur: np.ndarray, scale: float) -> float:
    """1-D Wasserstein distance (log space), in units of the baseline's spread."""
    return float(sps.wasserstein_distance(base, cur)) / scale


def psi(base: np.ndarray, cur: np.ndarray, bins: int = 10) -> float:
    """Population stability index over the baseline's own deciles (the conventional binned reading)."""
    edges = np.unique(np.quantile(base, np.linspace(0, 1, bins + 1)))
    if len(edges) < 3:
        return 0.0
    edges[0], edges[-1] = -np.inf, np.inf
    pb = np.histogram(base, edges)[0] / len(base)
    pc = np.histogram(cur, edges)[0] / len(cur)
    pb, pc = np.clip(pb, 1e-4, None), np.clip(pc, 1e-4, None)
    return float(((pc - pb) * np.log(pc / pb)).sum())


def page_hinkley(z: np.ndarray, delta: float = PH_DELTA) -> float:
    """The largest Page-Hinkley statistic, either direction, of a series already in baseline standard deviations."""
    best = 0.0
    for sign in (1.0, -1.0):
        m, low = 0.0, 0.0
        for v in z:
            m += sign * v - delta
            low = min(low, m)
            best = max(best, m - low)
    return best


# --- a signal = an effect and the floor the baseline sets for it ---------------------------------

def _signal(name: str, label: str, effect: float, floor: float, **extra: Any) -> dict[str, Any]:
    return {"name": name, "label": label, "assessable": True, "effect": effect, "floor": floor,
            "ratio": (effect / floor) if floor > 0 else None, "material": bool(effect > floor), **extra}


def _unassessable(name: str, label: str, why: str) -> dict[str, Any]:
    return {"name": name, "label": label, "assessable": False, "material": False, "why": why}


def _noise_floor(stat: Callable[[np.ndarray, np.ndarray], float], base: np.ndarray, n_cur: int,
                 rng: np.random.Generator) -> float:
    """The largest `stat` between two disjoint draws from the baseline, the second the size of the current sample."""
    m_cur = min(n_cur, MAX_POINTS)
    if len(base) - m_cur < MIN_SAMPLES:
        m_cur = len(base) // 2
    m_ref = min(len(base) - m_cur, MAX_POINTS)
    worst = 0.0
    for _ in range(SPLITS):
        perm = rng.permutation(len(base))
        worst = max(worst, stat(base[perm[m_cur:m_cur + m_ref]], base[perm[:m_cur]]))
    return worst


def _size_signals(base: Sample, cur: Sample, rng: np.random.Generator) -> list[dict[str, Any]]:
    if base.kind != "requests" or cur.kind != "requests":
        why = "a usage export has daily totals, not per-request sizes"
        return [_unassessable(n, lbl, why) for n, lbl in (("joint_sizes", "Request sizes (input and output together)"),
                                                          ("input_size", "Input length"), ("output_size", "Output length"))]
    if base.n < MIN_SAMPLES or cur.n < MIN_SAMPLES:
        why = f"needs {MIN_SAMPLES} requests on each side; the baseline has {base.n}, the new traffic {cur.n}"
        return [_unassessable(n, lbl, why) for n, lbl in (("joint_sizes", "Request sizes (input and output together)"),
                                                          ("input_size", "Input length"), ("output_size", "Output length"))]
    xb = np.column_stack([_log(base.input_tokens), _log(base.output_tokens)])
    xc = np.column_stack([_log(cur.input_tokens), _log(cur.output_tokens)])
    mu, sd = xb.mean(0), xb.std(0)
    sd = np.where(sd > 0, sd, 1.0)
    zb, zc = (xb - mu) / sd, (xc - mu) / sd
    sigma = bandwidth(zb, rng)

    def stat(a, b):
        return mmd_effect(a, b, sigma)

    out = [_signal("joint_sizes", "Request sizes (input and output together)",
                   stat(_subsample(zb, MAX_POINTS, rng), _subsample(zc, MAX_POINTS, rng)),
                   _noise_floor(stat, zb, len(zc), rng), method="multivariate MMD, RBF, log space")]
    for k, (name, label, raw_b, raw_c) in enumerate((("input_size", "Input length", base.input_tokens, cur.input_tokens),
                                                      ("output_size", "Output length", base.output_tokens,
                                                       cur.output_tokens))):
        zb_k, zc_k = zb[:, k], zc[:, k]

        def w(a, d):
            return wasserstein_effect(a, d, 1.0)  # already in baseline standard-deviation units

        out.append(_signal(name, label, w(zb_k, zc_k), _noise_floor(w, zb_k, len(zc_k), rng),
                           method="Wasserstein-1, log space, baseline sd", psi=psi(zb_k, zc_k),
                           median_before=float(np.median(raw_b)), median_after=float(np.median(raw_c))))
    return out


def _mean_sd(x: np.ndarray) -> tuple[float, float]:
    mu, sd = float(x.mean()), float(x.std(ddof=1)) if len(x) > 1 else 0.0
    return mu, (sd if sd > 0 else max(mu * 0.01, 1.0))


def _rate_signal(base: Sample, cur: Sample, rng: np.random.Generator) -> dict[str, Any]:
    label = "Request rate"
    b, c = base.daily_counts(), cur.daily_counts()
    if len(b) < MIN_BASE_DAYS:
        return _unassessable("rate", label, f"the baseline covers {len(b)} day(s); a rate needs {MIN_BASE_DAYS}")
    if len(c) < MIN_CURRENT_DAYS:
        return _unassessable("rate", label, f"{len(c)} day(s) of new traffic; needs {MIN_CURRENT_DAYS}")
    mu, sd = _mean_sd(b)
    stat = page_hinkley((c - mu) / sd)
    # The floor must include how uncertain the baseline's own mean and spread are (a three-week baseline is a rough
    # yardstick): each draw re-estimates them from a resampled baseline, then scores a resampled "new" series.
    worst = 0.0
    for _ in range(BOOTSTRAPS):
        mu_s, sd_s = _mean_sd(rng.choice(b, size=len(b), replace=True))
        worst = max(worst, page_hinkley((rng.choice(b, size=len(c), replace=True) - mu_s) / sd_s))
    return _signal("rate", label, stat, worst, method="Page-Hinkley on daily requests, baseline sd",
                   level_change=float(c.mean() / mu - 1.0) if mu > 0 else None, per_day_before=mu,
                   per_day_after=float(c.mean()))


def _burst_ratio(hourly: np.ndarray) -> float:
    flat = hourly.reshape(-1)
    mean = float(flat.mean())
    return float(np.percentile(flat, 99) / mean) if mean > 0 else 0.0


def _burst_signal(base: Sample, cur: Sample, rng: np.random.Generator) -> dict[str, Any]:
    label = "Burstiness (peak hour to mean hour)"
    if base.kind != "requests" or cur.kind != "requests":
        return _unassessable("burstiness", label, "a usage export has no hourly counts")
    hb, hc = base.hourly_matrix(), cur.hourly_matrix()
    if len(hb) < MIN_BASE_DAYS or len(hc) < 3:
        return _unassessable("burstiness", label, f"needs {MIN_BASE_DAYS} baseline days and 3 days of new traffic")
    rb, rc = _burst_ratio(hb), _burst_ratio(hc)
    if rb <= 0 or rc <= 0:
        return _unassessable("burstiness", label, "no traffic in the hourly counts")
    worst = max(abs(math.log(max(_burst_ratio(hb[rng.integers(0, len(hb), size=len(hc))]), 1e-9) / rb))
                for _ in range(BOOTSTRAPS))
    return _signal("burstiness", label, abs(math.log(rc / rb)), worst, method="log ratio of p99 hour to mean hour",
                   before=rb, after=rc)


MATERIAL_SIGNALS = ("joint_sizes", "rate", "burstiness")


def compare(base: Sample, cur: Sample) -> dict[str, Any]:
    """Every signal for `cur` against `base`, each with its effect, its noise floor and whether it beats the floor."""
    rng = np.random.default_rng(SEED)
    signals = [*_size_signals(base, cur, rng), _rate_signal(base, cur, rng), _burst_signal(base, cur, rng)]
    material = [s["name"] for s in signals if s["material"] and s["name"] in MATERIAL_SIGNALS]
    assessable = [s["name"] for s in signals if s["assessable"]]
    return {"signals": signals, "material": bool(material), "material_signals": material,
            "assessable_signals": assessable, "baseline": {"kind": base.kind, "n": base.n, "days": round(base.days, 2)},
            "current": {"kind": cur.kind, "n": cur.n, "days": round(cur.days, 2)}}
