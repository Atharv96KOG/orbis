"""
Grading a prediction against what was measured, and the one place a configuration can earn the calibrated tier.

A *pair* is one window of the canary: the load it saw, what the simulator predicted for that load, and what was
measured. Pairs are validated in whole groups, never by random split:

  load buckets   windows are grouped by the load they saw (orbis.canary.measure.bucket_windows); a bucket is a regime
  held out       alternate buckets (the 2nd, 4th ...) are held out *whole*. Near-identical neighbouring windows can't
                 leak from calibration into validation, and the held-out buckets span the load range, the high-load
                 regime included -- where Vidur's error is known to grow (the paper's 85% vs 95% finding)
  calibration    split conformal on the other buckets' relative residuals |measured - predicted| / predicted
  validation     did the held-out measurements land inside the interval the calibration buckets produced?

Never calibrated against simulator output: a pair's `measured` is always the customer's own measurement.

T2 (earn_tier) needs, for every metric the customer constrained, all of:
  - at least T2_MIN_HELDOUT held-out pairs                        (NEXT_STEPS: "the plan says >= 20")
  - held-out coverage not significantly below nominal             (one-sided exact binomial test, alpha 0.05)
  - held-out MAPE at most T2_MAX_MAPE                             (IMPLEMENTATION_PLAN step 6: no upgrade above 15%)
Anything less is T1 with the unmet conditions listed. Nothing else in the codebase assigns T2.
"""
from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from scipy import stats

from orbis.platform.provenance import Tier

T2_MIN_HELDOUT = 20
T2_MAX_MAPE = 0.15
NOMINAL = 0.90
BINOM_ALPHA = 0.05
MIN_CALIBRATION = math.ceil(1 / (1 - NOMINAL)) - 1  # the smallest set whose conformal quantile is finite at NOMINAL
GRADED = ("ttft_p50", "ttft_p90", "tpot_p50", "tpot_p90", "e2e_p50", "e2e_p90")
SLO_METRIC = {"ttft_p90": "slo_ttft_ms", "tpot_p90": "slo_tpot_ms"}


@dataclass(frozen=True)
class Pair:
    bucket: int
    load_rps: float
    start: str
    predicted: dict[str, float]
    measured: dict[str, float]


def conformal_quantile(residuals: Sequence[float], level: float = NOMINAL) -> float | None:
    """The split-conformal half-width (relative) at `level`, with the finite-sample correction; None when the set is
    too small for the level to be finite."""
    n = len(residuals)
    if n < MIN_CALIBRATION:
        return None
    q = min(math.ceil((n + 1) * level) / n, 1.0)
    return float(np.quantile(np.asarray(residuals, dtype=float), q))


def split(pairs: Sequence[Pair]) -> tuple[list[Pair], list[Pair]]:
    """(calibration, held out), by whole buckets: alternate buckets, in order of load, are held out."""
    buckets = sorted({p.bucket for p in pairs})
    held = {b for i, b in enumerate(buckets) if i % 2 == 1}
    return [p for p in pairs if p.bucket not in held], [p for p in pairs if p.bucket in held]


def _usable(pairs: Sequence[Pair], metric: str) -> list[tuple[float, float, Pair]]:
    out = []
    for p in pairs:
        pred, meas = p.predicted.get(metric), p.measured.get(metric)
        if pred is not None and meas is not None and pred > 0 and meas > 0:
            out.append((pred, meas, p))
    return out


def grade_metric(pairs: Sequence[Pair], metric: str, *, slo: float | None = None) -> dict:
    cal, held = split(pairs)
    c, h = _usable(cal, metric), _usable(held, metric)
    q = conformal_quantile([abs(m - p) / p for p, m, _ in c])
    out: dict = {"metric": metric, "calibration_pairs": len(c), "heldout_pairs": len(h), "interval_half_width": q,
                 "nominal_coverage": NOMINAL}
    if h:
        errs = np.asarray([(p - m) / m for p, m, _ in h])
        out["mape"] = float(np.mean(np.abs(errs)))
        out["median_signed_error"] = float(np.median(errs))
        if q is not None:
            covered = sum(abs(m - p) <= q * p for p, m, _ in h)
            out["coverage"] = covered / len(h)
            out["covered"] = covered
            out["coverage_p_value"] = float(stats.binomtest(covered, len(h), NOMINAL, alternative="less").pvalue)
        if slo is not None:
            out["decision_agreement"] = sum((p <= slo) == (m <= slo) for p, m, _ in h) / len(h)
    return out


def by_bucket(pairs: Sequence[Pair], capacity_rps: float | None = None) -> list[dict]:
    """Error per load bucket, never pooled: the regime is exactly where a decision is made."""
    groups: dict[int, list[Pair]] = defaultdict(list)
    for p in pairs:
        groups[p.bucket].append(p)
    out = []
    for b in sorted(groups):
        g = groups[b]
        row: dict = {"bucket": b, "windows": len(g), "load_rps": float(np.median([p.load_rps for p in g])),
                     "role": "held out" if b in {x.bucket for x in split(pairs)[1]} else "calibration"}
        if capacity_rps:
            row["load_fraction_of_capacity"] = row["load_rps"] / capacity_rps
        for metric in GRADED:
            u = _usable(g, metric)
            if u:
                row[f"{metric}_mape"] = float(np.mean([abs(p - m) / m for p, m, _ in u]))
        out.append(row)
    return out


def grade(pairs: Sequence[Pair], *, slo: dict[str, float | None] | None = None,
          capacity_rps: float | None = None) -> dict:
    slo = slo or {}
    metrics = {m: grade_metric(pairs, m, slo=slo.get(SLO_METRIC.get(m, ""))) for m in GRADED}
    return {"pairs": len(pairs), "buckets": len({p.bucket for p in pairs}), "metrics": metrics,
            "by_bucket": by_bucket(pairs, capacity_rps)}


def earn_tier(graded: dict, constrained: Sequence[str]) -> tuple[Tier, list[str]]:
    """(tier, why not T2). The only function that returns the calibrated tier."""
    reasons: list[str] = []
    if graded["pairs"] == 0:
        return Tier.T0_PRIOR, ["no (predicted, measured) pairs: nothing was predicted for the load that was measured"]
    if graded["buckets"] < 2:
        reasons.append("only one load level was seen: whole load buckets can't be held out, so nothing was "
                       "validated on traffic it wasn't calibrated on")
    for metric in constrained:
        g = graded["metrics"].get(metric) or {}
        label = metric.replace("_", " ").replace("ttft", "TTFT").replace("tpot", "TPOT")
        n = g.get("heldout_pairs", 0)
        if n < T2_MIN_HELDOUT:
            reasons.append(f"{label}: {n} held-out pair(s), needs {T2_MIN_HELDOUT}")
            continue
        if g.get("coverage") is None:
            reasons.append(f"{label}: the calibration buckets are too small to form a {NOMINAL:.0%} interval")
            continue
        if g["coverage_p_value"] <= BINOM_ALPHA:
            reasons.append(f"{label}: held-out coverage {g['coverage']:.0%} is significantly below the nominal "
                           f"{NOMINAL:.0%} (p={g['coverage_p_value']:.3f})")
        if g["mape"] > T2_MAX_MAPE:
            reasons.append(f"{label}: held-out error {g['mape']:.1%} exceeds {T2_MAX_MAPE:.0%}")
    if not constrained:
        reasons.append("no constrained metric to grade")
    return (Tier.T2_CALIBRATED if not reasons else Tier.T1_PROFILED), reasons
