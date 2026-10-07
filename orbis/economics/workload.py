"""
A workload: the traffic an option has to carry, read from Stage 2's route
fingerprints. One route, or several routes pooled (routes that would move to
the same open model share its replicas).

It carries the volume (per 30-day month) and its provenance, the rate and
arrival shape that size capacity, and request-size buckets for the
allocation: Melange's observation is that the cheapest accelerator differs by
request size, so the shortlist solves for a mix over size buckets rather than
one average request.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from orbis.platform.provenance import Value, derive
from orbis.traffic.types import RouteFingerprint, SizeStats

SECONDS_PER_MONTH = 30 * 24 * 3600
HOURS_PER_MONTH = 730.0  # the convention cloud prices use
DEFAULT_INPUT = SizeStats(0, 1000.0, 800.0, 3000.0, 6000.0, "lognormal", (0.8, 0.0, 800.0), "prior")
DEFAULT_OUTPUT = SizeStats(0, 250.0, 200.0, 700.0, 1200.0, "lognormal", (0.7, 0.0, 200.0), "prior")


@dataclass(frozen=True)
class Bucket:
    share: float           # of requests
    input_tokens: float    # mean within the bucket
    output_tokens: float


@dataclass(frozen=True)
class Workload:
    name: str
    routes: tuple[RouteFingerprint, ...]
    requests_per_month: Value | None
    input_tokens_per_month: Value | None
    output_tokens_per_month: Value | None
    cached_input_tokens_per_month: Value | None
    spend_usd_per_month: Value | None     # measured, when every route's spend was
    mean_rps: float
    peak_rps: float
    arrival_cv: float
    diurnal: tuple[float, ...]            # 24 shares; flat if unknown
    input_tokens: SizeStats
    output_tokens: SizeStats
    shape_measured: bool
    notes: tuple[str, ...] = field(default=())

    @property
    def has_volume(self) -> bool:
        return self.requests_per_month is not None and self.requests_per_month.amount > 0

    def hourly_peak_rps(self) -> np.ndarray:
        """The peak request rate to provision for in each UTC hour: the hour's mean rate scaled so the busiest
        hour reaches the measured peak (the per-minute burst rides on top of the diurnal curve)."""
        shares = np.asarray(self.diurnal, dtype=float)
        hourly_mean = self.mean_rps * 24.0 * shares
        burst = self.peak_rps / max(hourly_mean.max(), 1e-12)
        return hourly_mean * max(burst, 1.0)

    def buckets(self, n_per_axis: int = 3, seed: int = 7) -> list[Bucket]:
        """Request-size buckets: quantile bins of the input and output length distributions (treated as
        independent), each with its share of requests and its mean sizes."""
        rng = np.random.default_rng(seed)
        ins = _sample(self.input_tokens, rng)
        outs = _sample(self.output_tokens, rng)
        qi = np.quantile(ins, np.linspace(0, 1, n_per_axis + 1))
        qo = np.quantile(outs, np.linspace(0, 1, n_per_axis + 1))
        bi = np.clip(np.searchsorted(qi, ins, side="right") - 1, 0, n_per_axis - 1)
        bo = np.clip(np.searchsorted(qo, outs, side="right") - 1, 0, n_per_axis - 1)
        out = []
        for i in range(n_per_axis):
            for j in range(n_per_axis):
                share_i, share_o = (bi == i).mean(), (bo == j).mean()
                if share_i * share_o <= 0:
                    continue
                out.append(Bucket(float(share_i * share_o), float(ins[bi == i].mean()), float(outs[bo == j].mean())))
        total = sum(b.share for b in out)
        return [Bucket(b.share / total, b.input_tokens, b.output_tokens) for b in out]


def _sample(s: SizeStats, rng: np.random.Generator, n: int = 20_000) -> np.ndarray:
    if s.family == "lognormal" and len(s.params) == 3 and s.params[0] > 0:
        shape, loc, scale = s.params
        return np.maximum(rng.lognormal(math.log(max(scale, 1e-9)), shape, n) + loc, 1.0)
    # an empirical summary without a fit: a log-normal through its median and p95
    sigma = max(math.log(max(s.p95, s.p50 + 1) / max(s.p50, 1)) / 1.645, 0.05)
    return np.maximum(rng.lognormal(math.log(max(s.p50, 1.0)), sigma, n), 1.0)


def _sum(values: list[Value | None], source: str) -> Value | None:
    if not values or any(v is None for v in values):
        return None
    return derive(sum(v.amount for v in values), values, source=source)


def from_routes(name: str, routes: list[RouteFingerprint]) -> Workload:
    """Pool routes into one workload. Volume is the sum (None if any route's is unknown, rather than a partial
    sum passed off as the whole). Sizes come from the route with the most traffic that has a measured shape."""
    if not routes:
        raise ValueError("a workload needs at least one route")
    notes: list[str] = []
    src = "orbis.economics.workload:pool"
    requests = _sum([r.requests_per_month for r in routes], src)
    missing = [f"{r.provider}/{r.model}" for r in routes if r.requests_per_month is None]
    if missing:
        notes.append(f"no measured volume for {', '.join(missing)}: the workload's volume is unknown")
    mean_rps = sum(r.mean_rps.amount for r in routes if r.mean_rps) or (
        requests.amount / SECONDS_PER_MONTH if requests else 0.0)
    # bursts on different routes rarely coincide exactly: sum of peaks is the conservative bound
    peak_rps = sum(r.peak_rps.amount for r in routes if r.peak_rps) or mean_rps * 3.0
    if not any(r.peak_rps for r in routes) and mean_rps:
        notes.append("no measured peak: assumed 3x the mean rate (prior)")
    by_volume = sorted(routes, key=lambda r: r.requests_per_month.amount if r.requests_per_month else 0, reverse=True)
    shaped = next((r for r in by_volume if r.input_tokens and r.input_tokens.method == "measured"), None)
    lead = shaped or by_volume[0]
    cvs = [(r.arrival_cv.amount, r.requests_per_month.amount if r.requests_per_month else 1.0)
           for r in routes if r.arrival_cv]
    cv = sum(c * w for c, w in cvs) / sum(w for _, w in cvs) if cvs else 1.5
    if not cvs:
        notes.append("no measured arrival CV: assumed 1.5, bursty (prior)")
    weights = [(np.asarray(r.diurnal, float), r.requests_per_month.amount if r.requests_per_month else 1.0)
               for r in routes if len(r.diurnal) == 24]
    if weights:
        curve = sum(d * w for d, w in weights)
        diurnal = tuple(float(x) for x in curve / curve.sum())
    else:
        diurnal = tuple([1 / 24] * 24)
        notes.append("no diurnal curve measured: provisioned flat across the day")
    spends = [r.spend_usd_per_month for r in routes]
    return Workload(
        name=name, routes=tuple(routes), requests_per_month=requests,
        input_tokens_per_month=_sum([r.input_tokens_per_month for r in routes], src),
        output_tokens_per_month=_sum([r.output_tokens_per_month for r in routes], src),
        cached_input_tokens_per_month=_sum([r.cached_input_tokens_per_month for r in routes], src),
        spend_usd_per_month=_sum(spends, src) if all(spends) else None,
        mean_rps=float(mean_rps), peak_rps=float(max(peak_rps, mean_rps)), arrival_cv=float(cv), diurnal=diurnal,
        input_tokens=lead.input_tokens or DEFAULT_INPUT, output_tokens=lead.output_tokens or DEFAULT_OUTPUT,
        shape_measured=shaped is not None, notes=tuple(notes),
    )


def scaled(w: Workload, factor: float) -> Workload:
    """The same workload at `factor` times the volume (for breakeven and growth scenarios)."""
    def sc(v: Value | None) -> Value | None:
        return None if v is None else Value(v.amount * factor, v.unit, v.source, v.retrieved_at, v.method,
                                            v.confidence_tier)
    return Workload(w.name, w.routes, sc(w.requests_per_month), sc(w.input_tokens_per_month),
                    sc(w.output_tokens_per_month), sc(w.cached_input_tokens_per_month), sc(w.spend_usd_per_month),
                    w.mean_rps * factor, w.peak_rps * factor, w.arrival_cv, w.diurnal, w.input_tokens,
                    w.output_tokens, w.shape_measured, w.notes)
