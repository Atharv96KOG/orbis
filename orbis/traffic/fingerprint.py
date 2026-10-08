"""
Fusion: per-request records and usage buckets from every source, into one
RouteFingerprint per route (orbis.traffic.types).

Which source answers which question:

  volume      usage exports first: they cover every request the provider
              billed, where a gateway log covers only the traffic through
              that gateway. Per-request logs give volume only when there's
              no export for the model.
  spend       cost exports, attributed to a model when the line names one
              (OpenAI's line items, Anthropic's grouped results). Never
              estimated here: a list-price estimate is Stage 3's job.
  shape       per-request records: gateway logs, else OTel GenAI spans (never
              both for one model, so the same request isn't counted twice).
              Arrival shape, peak, token sizes, latency.
  gaps        the published archetype priors in orbis.fingerprint.archetypes,
              labeled as priors (method prior, tier T0).

A route is (provider, normalized model, service). An export has no service, so
when per-request logs show several services calling one model, the export's
volume is split by their request shares (and marked derived). A route with no
traffic at all (a call site Discovery found, nothing measured) gets volume
None and prior shape: "we don't know yet", never an invented number.

Duplicate buckets (the same export uploaded twice, or uploaded and pulled from
the admin API) are counted once: buckets are keyed by time, provider, model,
project and tier.

The tier is computed, not asserted: T1_profiled only when the volume is
measured over at least MIN_VOLUME_DAYS, the token sizes and arrival shape are
measured over enough samples, and the peak is measured; T0_prior otherwise,
with tier_reasons saying what's missing.
"""
from __future__ import annotations

import hashlib
import math
import random
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from orbis.catalog.names import normalize_model
from orbis.detect.model import FRONTIER, Provider
from orbis.detect.usage import merge as merge_usage
from orbis.fingerprint.archetypes import ARCHETYPES, Archetype
from orbis.platform.provenance import TIER_RANK, Method, Tier, Value
from orbis.traffic import fit
from orbis.traffic.records import RequestRecord, UsageBucket
from orbis.traffic.types import RouteFingerprint

MONTH_DAYS = 30.0
MONTH_S = MONTH_DAYS * 86400
MIN_LOG_SPAN_S = 3600  # per-request logs shorter than this measure shape, never a monthly volume
SAMPLE_SIZE = 10000  # a route's request sample (3.2 of the Stage 5/6 brief): up to this many real requests,
                     # kept so Stage 5/6 can replay the real input/output relation and arrival pattern instead
                     # of independent fitted distributions.


def _request_sample(rows: Sequence[RequestRecord], route_key: tuple) -> list[RequestRecord]:
    """Up to SAMPLE_SIZE real requests for this route, chosen uniformly at random (every request in `rows` is
    already in memory, so a plain uniform sample is exact -- no need for a streaming reservoir algorithm). The
    seed is derived from the route's own identity, so re-fingerprinting the same traffic picks the same sample."""
    if len(rows) <= SAMPLE_SIZE:
        return list(rows)
    seed = int(hashlib.sha256(repr(route_key).encode()).hexdigest()[:8], 16)
    return random.Random(seed).sample(list(rows), SAMPLE_SIZE)

# Peak/mean when nothing measured it: Orbis's default priors per archetype, an editable assumption (diurnal
# interactive traffic runs a few times its mean at peak; sharply bursty API/batch traffic more). Always T0.
PRIOR_PEAK_TO_MEAN = {"conversation": 3.0, "coding": 2.5, "api_batch": 4.0, "coding_agent": 2.0}
PEAK_PRIOR_SOURCE = "orbis default peak/mean prior for the {name} archetype"


@dataclass(frozen=True)
class DetectionRef:
    """A call site of the current Discovered run, as reviewed (its effective provider, model and service)."""
    id: str
    provider: str
    model: str | None
    service: str
    usage: tuple = ()  # the call site's usage signals (orbis.detect.usage), as dicts


def archetype_for(model: str | None) -> Archetype:
    if model and re.search(r"code|codex|codestral", model):
        return ARCHETYPES["coding"]
    if model and re.search(r"embed", model):
        return ARCHETYPES["api_batch"]
    return ARCHETYPES["conversation"]


def service_key(name: str | None) -> str:
    """A service name reduced for matching: services/checkout-api, checkout_svc and Checkout all meet."""
    from orbis.runtime.reconcile import (
        normalize_service,  # one rule for every stage that matches service names
    )
    return normalize_service(name)


def _weakest(*tiers: Tier) -> Tier:
    return min(tiers, key=TIER_RANK.__getitem__)


class _Builder:
    """Values for one route, with their sources recorded as they're made."""

    def __init__(self, retrieved_at: datetime, now: datetime):
        self.retrieved_at, self.now = retrieved_at, now
        self.sources: dict[str, str] = {}
        self.reasons: list[str] = []

    def value(self, prop: str, amount: float, unit: str, source: str, method: Method, tier: Tier,
              retrieved_at: datetime | None = None) -> Value:
        self.sources[prop] = source
        when = self.now if method is Method.PRIOR else (retrieved_at or self.retrieved_at)
        return Value(float(amount), unit, source, when, method, tier)


@dataclass
class _Volume:
    requests: float | None
    input: float | None
    output: float | None
    cached: float | None
    days: float
    source: str
    hourly: bool                  # buckets of an hour or less: they show a diurnal curve
    buckets: list[UsageBucket]
    partial_requests: bool = False  # some buckets had no request count: requests scaled from the ones that did
    overlapping: tuple[str, ...] = ()  # sources left out where they overlapped another in time


def _dedupe(buckets: Iterable[UsageBucket]) -> list[UsageBucket]:
    seen, out = set(), []
    for b in buckets:
        key = (b.start, b.end, b.provider, b.raw_model, b.project, b.batch, b.is_cost, b.line_item)
        if key in seen:
            continue
        seen.add(key)
        out.append(b)
    return out


def _one_per_time(rows: list[UsageBucket]) -> tuple[list[UsageBucket], list[str]]:
    """One source per stretch of time: an uploaded export and an admin pull of the same usage, grouped by
    different keys, can't be matched row by row, so where two sources overlap in time only the one with the most
    volume counts (equal for a duplicate; the whole beats a partial export). Returns (rows, dropped sources)."""
    by_source: dict[str, list[UsageBucket]] = defaultdict(list)
    for b in rows:
        by_source[b.source].append(b)
    if len(by_source) < 2:
        return rows, []

    def weight(bs):
        return sum((b.input_tokens or 0) + (b.output_tokens or 0) + (b.cost_usd or 0) + (b.requests or 0) for b in bs)

    order = sorted(by_source, key=lambda src: (-weight(by_source[src]), src))
    kept: list[UsageBucket] = []
    dropped: list[str] = []
    for src in order:
        fresh = [b for b in by_source[src] if not any(b.start < k.end and k.start < b.end for k in kept)]
        if len(fresh) < len(by_source[src]):
            dropped.append(src)
        kept.extend(fresh)
    return kept, dropped


def _dedupe_records(records: Sequence[RequestRecord]) -> list[RequestRecord]:
    """The same request seen in two evidence files (a log uploaded twice, overlapping exports) counts once:
    within one source every row counts; across sources, a request matching on time, model, tokens, latency and
    service is the same request."""
    by_key: dict[tuple, dict[str, list[RequestRecord]]] = defaultdict(lambda: defaultdict(list))
    for r in records:
        key = (r.ts, r.provider, r.model, r.service, r.input_tokens, r.output_tokens, r.latency_ms)
        by_key[key][r.source].append(r)
    out: list[RequestRecord] = []
    for groups in by_key.values():
        out.extend(max(groups.values(), key=len))
    return sorted(out, key=lambda r: r.ts)


def _bucket_volume(rows: list[UsageBucket], dropped: Sequence[str] = ()) -> _Volume:
    # the span the exports cover, empty buckets included, so an idle day still counts as a day
    start = min(b.window_start or b.start for b in rows)
    end = max(b.window_end or b.end for b in rows)
    days = (end - start).total_seconds() / 86400
    counted = [b for b in rows if b.requests is not None]
    requests = None
    if len(counted) == len(rows):
        requests = float(sum(b.requests for b in rows))
    elif counted and all(b.input_tokens for b in counted):
        # some rows count requests and some don't: scale the counted ones by their share of input tokens
        counted_input = sum(b.input_tokens for b in counted)
        all_input = sum(b.input_tokens or 0 for b in rows)
        requests = sum(b.requests for b in counted) * all_input / counted_input if counted_input else None

    def total(attr):
        values = [getattr(b, attr) for b in rows]
        return None if all(v is None for v in values) else float(sum(v or 0 for v in values))

    sources = sorted({b.source for b in rows})
    return _Volume(requests, total("input_tokens"), total("output_tokens"), total("cached_input_tokens"), days,
                   ", ".join(sources), all(b.days <= 1 / 24 + 1e-9 for b in rows), rows,
                   partial_requests=bool(counted) and len(counted) < len(rows), overlapping=tuple(dropped))


def fuse(*, requests: Sequence[RequestRecord] = (), gateway_sources: set[str] | frozenset[str] = frozenset(),
         buckets: Sequence[UsageBucket] = (), detections: Sequence[DetectionRef] = (),
         retrieved_at: dict[str, datetime] | None = None, now: datetime,
         window_s: int = fit.DEFAULT_WINDOW_S) -> dict:
    """The fingerprints document: {"routes": [RouteFingerprint], "unmatched": {...}, "unattributed": {...}}.

    `gateway_sources` names the sources of `requests` that are gateway logs (the rest are traces); for a model seen
    in both, the gateway's records are used. `retrieved_at` maps a source to when it was read.
    """
    retrieved_at = retrieved_at or {}
    buckets = _dedupe(buckets)

    # per-request records: one source family per (provider, model)
    by_pair: dict[tuple[str, str], list[RequestRecord]] = defaultdict(list)
    for r in _dedupe_records(requests):
        by_pair[(r.provider, r.model)].append(r)
    chosen: dict[tuple[str, str], list[RequestRecord]] = {}
    for pair, rows in by_pair.items():
        gateway = [r for r in rows if r.source in gateway_sources]
        chosen[pair] = gateway or rows

    usage: dict[tuple[str, str], list[UsageBucket]] = defaultdict(list)
    costs: dict[tuple[str, str], list[UsageBucket]] = defaultdict(list)
    unattributed_cost: list[UsageBucket] = []
    for b in buckets:
        if b.is_cost:
            (costs[(b.provider, b.model)] if b.model else unattributed_cost).append(b)
        elif b.model:
            usage[(b.provider, b.model)].append(b)

    routes: list[RouteFingerprint] = []
    route_samples: list[list[RequestRecord]] = []
    for pair in sorted(set(chosen) | set(usage) | set(costs)):
        records = chosen.get(pair, [])
        by_service: dict[str | None, list[RequestRecord]] = defaultdict(list)
        for r in records:
            by_service[r.service].append(r)
        if not by_service:
            by_service[None] = []
        total_records = sum(len(v) for v in by_service.values())
        volume = _bucket_volume(*_one_per_time(usage[pair])) if usage.get(pair) else None
        spend = _bucket_volume(*_one_per_time(costs[pair])) if costs.get(pair) else None
        for service, rows in sorted(by_service.items(), key=lambda kv: (kv[0] is None, kv[0] or "")):
            share = len(rows) / total_records if total_records else 1.0
            routes.append(_route(pair, service, rows, share, len(by_service) > 1, volume, spend, retrieved_at, now,
                                 window_s))
            route_samples.append(_request_sample(rows, (*pair, service)))

    routes, unmatched = _match(routes, detections, now)
    route_samples += [[] for _ in range(len(routes) - len(route_samples))]  # routes _match() added have no traffic
    unattributed = None
    if unattributed_cost:
        rows, dropped = _one_per_time(unattributed_cost)
        v = _bucket_volume(rows, dropped)
        total = sum(b.cost_usd or 0 for b in rows)
        unattributed = {"spend_usd_per_month": total / max(v.days, 1e-9) * MONTH_DAYS, "observed_days": v.days,
                        "sources": v.source}
    return {"routes": routes, "route_samples": route_samples, "unmatched": unmatched,
           "unattributed_spend": unattributed}


def _when(retrieved_at: dict[str, datetime], sources: Iterable[str], now: datetime) -> datetime:
    times = [retrieved_at[s] for s in sources if s in retrieved_at]
    return min(times) if times else now


def _route(pair, service, rows: list[RequestRecord], share: float, split: bool, volume: _Volume | None,
           spend: _Volume | None, retrieved_at, now, window_s) -> RouteFingerprint:
    provider, model = pair
    arche = archetype_for(model)
    row_sources = sorted({r.source for r in rows})
    b = _Builder(_when(retrieved_at, row_sources or ([volume.source] if volume else []), now), now)
    reasons = b.reasons
    used_prior = False
    log_source = ", ".join(row_sources)

    # --- per-request statistics -------------------------------------------------------
    arrivals = fit.arrival_stats([r.ts for r in rows], window_s) if len(rows) > 1 else None
    tokens_in = fit.size_stats([r.input_tokens for r in rows if r.input_tokens is not None])
    tokens_out = fit.size_stats([r.output_tokens for r in rows if r.output_tokens is not None])
    share_tier = Tier.T1_PROFILED if len(rows) >= fit.MIN_SIZE_SAMPLES else Tier.T0_PRIOR

    # --- volume -------------------------------------------------------------------------
    requests_pm = input_pm = output_pm = cached_pm = None
    observed_days = 0.0
    if volume is not None:
        observed_days = volume.days
        tier = Tier.T1_PROFILED if volume.days >= fit.MIN_VOLUME_DAYS else Tier.T0_PRIOR
        if tier is Tier.T0_PRIOR:
            reasons.append(f"usage export covers {volume.days:.1f} days (< {fit.MIN_VOLUME_DAYS:.0f}): "
                           "monthly volume is extrapolated")
        if volume.overlapping:
            reasons.append(f"{', '.join(volume.overlapping)} overlapped another usage source in time: that "
                           "stretch is counted once, from the source with the most volume")
        scale = MONTH_DAYS / max(volume.days, 1e-9)
        method, src = Method.MEASURED, volume.source
        if split:
            method, tier = Method.DERIVED, _weakest(tier, share_tier)
            src = f"{volume.source}, split by request share {share:.1%} from {log_source}"
            reasons.append("export volume is split across services by the per-request logs' shares")
        when = _when(retrieved_at, volume.source.split(", "), now)

        def monthly(prop, total, unit):
            if total is None:
                return None
            return b.value(prop, total * scale * share, unit, src, method, tier, when)

        input_pm = monthly("input_tokens_per_month", volume.input, "tokens/month")
        output_pm = monthly("output_tokens_per_month", volume.output, "tokens/month")
        cached_pm = monthly("cached_input_tokens_per_month", volume.cached, "tokens/month")
        if volume.requests is not None:
            requests_pm = monthly("requests_per_month", volume.requests, "requests/month")
            if volume.partial_requests:
                requests_pm = Value(requests_pm.amount, requests_pm.unit, requests_pm.source + " (request counts "
                                    "missing on some buckets: scaled by input tokens)", requests_pm.retrieved_at,
                                    Method.DERIVED, requests_pm.confidence_tier)
                reasons.append("some export buckets have no request count: requests scaled from the ones that do")
        elif input_pm is not None:
            # the export doesn't count requests (Anthropic's): tokens over mean tokens per request
            if tokens_in is not None and tokens_in.n >= fit.MIN_SIZE_SAMPLES:
                per, per_src, per_tier = tokens_in.mean, f"mean input tokens per request from {log_source}", share_tier
            else:
                per = fit.prior_size(arche.median_input_tokens).mean
                per_src, per_tier, used_prior = f"{arche.source} prior input size", Tier.T0_PRIOR, True
            requests_pm = b.value("requests_per_month", input_pm.amount / per, "requests/month",
                                  f"input tokens/month ({src}) / {per:.0f} ({per_src})", Method.DERIVED,
                                  _weakest(input_pm.confidence_tier, per_tier), when)
            reasons.append("the usage export has no request count: requests are input tokens over mean request size")
    elif rows and (max(r.ts for r in rows) - min(r.ts for r in rows)).total_seconds() < MIN_LOG_SPAN_S:
        observed_days = (max(r.ts for r in rows) - min(r.ts for r in rows)).total_seconds() / 86400
        reasons.append(f"per-request logs cover under {MIN_LOG_SPAN_S // 3600} hour: too little to extrapolate a "
                       "month from; no volume until a longer log or a usage export")
    elif rows:
        span_s = (max(r.ts for r in rows) - min(r.ts for r in rows)).total_seconds()
        observed_days = span_s / 86400
        tier = Tier.T1_PROFILED if observed_days >= fit.MIN_VOLUME_DAYS else Tier.T0_PRIOR
        if tier is Tier.T0_PRIOR:
            reasons.append(f"per-request logs cover {observed_days:.2f} days (< {fit.MIN_VOLUME_DAYS:.0f}): monthly "
                           "volume is extrapolated; a usage export would measure it")
        reasons.append("volume from per-request logs: complete only if every request goes through that gateway")
        scale = MONTH_S / span_s
        when = b.retrieved_at

        def monthly_rows(prop, attr, unit):
            values = [getattr(r, attr) for r in rows]
            if all(v is None for v in values):
                return None
            return b.value(prop, sum(v or 0 for v in values) * scale, unit, log_source, Method.MEASURED, tier, when)

        requests_pm = b.value("requests_per_month", len(rows) * scale, "requests/month", log_source, Method.MEASURED,
                              tier, when)
        input_pm = monthly_rows("input_tokens_per_month", "input_tokens", "tokens/month")
        output_pm = monthly_rows("output_tokens_per_month", "output_tokens", "tokens/month")
        cached_pm = monthly_rows("cached_input_tokens_per_month", "cached_input_tokens", "tokens/month")

    spend_pm = None
    if spend is not None:
        total_cost = sum(c.cost_usd or 0 for c in spend.buckets)
        tier = Tier.T1_PROFILED if spend.days >= fit.MIN_VOLUME_DAYS else Tier.T0_PRIOR
        method, src = Method.MEASURED, spend.source
        if split:
            method, tier = Method.DERIVED, _weakest(tier, share_tier)
            src = f"{spend.source}, split by request share {share:.1%}"
        spend_pm = b.value("spend_usd_per_month", total_cost / max(spend.days, 1e-9) * MONTH_DAYS * share, "USD/month",
                           src, method, tier, _when(retrieved_at, spend.source.split(", "), now))

    # --- rate ---------------------------------------------------------------------------
    mean_rps = peak_rps = peak_to_mean = None
    if requests_pm is not None:
        mean_rps = b.value("mean_rps", requests_pm.amount / MONTH_S, "requests/s", requests_pm.source,
                           Method.DERIVED if requests_pm.method is not Method.MEASURED else Method.MEASURED,
                           requests_pm.confidence_tier, requests_pm.retrieved_at)
    if arrivals is not None and arrivals.peak_to_mean is not None and arrivals.n >= 2:
        tier = Tier.T1_PROFILED if arrivals.rate_measured else Tier.T0_PRIOR
        if tier is Tier.T0_PRIOR:
            reasons.append(f"peak/mean from {arrivals.n} requests over {arrivals.span_s / 86400:.2f} days (needs "
                           f"{fit.MIN_RATE_REQUESTS} over {fit.MIN_RATE_DAYS:.0f} day)")
        peak_to_mean = b.value("peak_to_mean", arrivals.peak_to_mean, "ratio",
                               f"p99 per-minute rate / mean rate, {log_source}", Method.MEASURED, tier)
    elif volume is not None and volume.hourly and volume.requests:
        hourly = defaultdict(float)
        for row in volume.buckets:
            hourly[row.start] += row.requests or 0
        counts = np.array(list(hourly.values()))
        if len(counts) >= 24 and counts.mean() > 0:
            peak_to_mean = b.value("peak_to_mean", float(np.percentile(counts, 99) / counts.mean()), "ratio",
                                   f"p99 hourly / mean hourly requests, {volume.source}", Method.MEASURED,
                                   Tier.T0_PRIOR)
            reasons.append("peak/mean from hourly buckets, which understate per-minute peaks")
    if peak_to_mean is None:
        used_prior = True
        peak_to_mean = b.value("peak_to_mean", PRIOR_PEAK_TO_MEAN[arche.name], "ratio",
                               PEAK_PRIOR_SOURCE.format(name=arche.name), Method.PRIOR, Tier.T0_PRIOR)
        reasons.append("peak/mean is a prior: no per-request arrivals were measured")
    if mean_rps is not None:
        peak_rps = b.value("peak_rps", mean_rps.amount * peak_to_mean.amount, "requests/s",
                           f"mean rate x peak/mean ({peak_to_mean.source})", Method.DERIVED,
                           _weakest(mean_rps.confidence_tier, peak_to_mean.confidence_tier),
                           min(mean_rps.retrieved_at, peak_to_mean.retrieved_at))

    # --- arrival shape --------------------------------------------------------------------
    arrival_cv, mix, windows = None, {}, ()
    if arrivals is not None and arrivals.cv is not None:
        windows, mix = arrivals.windows, arrivals.family_mix
        tier = Tier.T1_PROFILED if arrivals.shape_measured else Tier.T0_PRIOR
        if tier is Tier.T0_PRIOR:
            reasons.append(f"arrival shape from {len(windows)} fitted windows (needs {fit.MIN_FIT_WINDOWS} of "
                           f"{fit.MIN_WINDOW_REQUESTS}+ requests)")
        arrival_cv = b.value("arrival_cv", arrivals.cv, "cv", f"window-normalized inter-arrival CV, {log_source}",
                             Method.MEASURED, tier)
        if arrivals.zero_gap_share > 0.2:
            reasons.append(f"{arrivals.zero_gap_share:.0%} of inter-arrival gaps are 0: timestamps are too coarse "
                           "to resolve arrivals")
    else:
        used_prior = True
        arrival_cv = b.value("arrival_cv", arche.coefficient_of_variation, "cv", f"{arche.source} archetype prior",
                             Method.PRIOR, Tier.T0_PRIOR)
        reasons.append("arrival burstiness is a prior: no windows had enough requests to fit")

    # --- request shape ----------------------------------------------------------------------
    in_stats, out_stats = tokens_in, tokens_out
    for label, current, median, attr in (("input", tokens_in, arche.median_input_tokens, "input"),
                                         ("output", tokens_out, arche.median_output_tokens, "output")):
        if current is not None and current.n >= fit.MIN_SIZE_SAMPLES:
            b.sources[f"{label}_tokens"] = log_source
            continue
        if current is not None:
            reasons.append(f"{label} token sizes from only {current.n} requests (needs {fit.MIN_SIZE_SAMPLES})")
            b.sources[f"{label}_tokens"] = log_source
            continue
        mean_from_export = _export_mean(volume, attr)
        if mean_from_export:
            stats_ = fit.prior_size(mean_from_export / math.exp(0.6 ** 2 / 2))
            b.sources[f"{label}_tokens"] = f"{arche.source} log-normal shape, mean anchored to {volume.source}"
        else:
            stats_ = fit.prior_size(median)
            b.sources[f"{label}_tokens"] = f"{arche.source} archetype prior"
        used_prior = True
        reasons.append(f"{label} token-size distribution is a prior (no per-request logs)")
        if label == "input":
            in_stats = stats_
        else:
            out_stats = stats_

    diurnal = arrivals.diurnal if arrivals is not None else ()
    weekly = arrivals.weekly if arrivals is not None and arrivals.span_s >= 7 * 86400 else ()
    if not diurnal and volume is not None and volume.hourly:
        diurnal = fit.shares([row.start.hour for row in volume.buckets], 24,
                             [float(row.requests or row.input_tokens or 0) for row in volume.buckets])
    if not weekly and volume is not None and volume.days >= 7:
        weekly = fit.shares([row.start.weekday() for row in volume.buckets], 7,
                            [float(row.requests or row.input_tokens or 0) for row in volume.buckets])

    # --- tier ------------------------------------------------------------------------------
    t1 = (requests_pm is not None and requests_pm.confidence_tier is Tier.T1_PROFILED
          and in_stats is not None and in_stats.method == "measured" and in_stats.n >= fit.MIN_SIZE_SAMPLES
          and out_stats is not None and out_stats.method == "measured" and out_stats.n >= fit.MIN_SIZE_SAMPLES
          and arrival_cv.confidence_tier is Tier.T1_PROFILED and peak_to_mean.confidence_tier is Tier.T1_PROFILED)
    if requests_pm is None:
        reasons.insert(0, "no traffic measured for this route: volume unknown")
    return RouteFingerprint(
        provider=provider, model=model, service=service,
        models_seen=tuple(sorted({r.raw_model for r in rows} | ({x.raw_model for x in volume.buckets if x.raw_model}
                                                                  if volume else set()))),
        detection_ids=(), requests_per_month=requests_pm, input_tokens_per_month=input_pm,
        output_tokens_per_month=output_pm, cached_input_tokens_per_month=cached_pm, spend_usd_per_month=spend_pm,
        observed_days=round(observed_days, 3), mean_rps=mean_rps, peak_rps=peak_rps, peak_to_mean=peak_to_mean,
        arrival_cv=arrival_cv, arrival_family_mix=mix, arrival_windows=windows, diurnal=diurnal, weekly=weekly,
        input_tokens=in_stats, output_tokens=out_stats,
        latency_e2e_ms=fit.percentiles([r.latency_ms for r in rows]),
        latency_ttft_ms=fit.percentiles([r.ttft_ms for r in rows]),
        tier=Tier.T1_PROFILED if t1 else Tier.T0_PRIOR, tier_reasons=tuple(dict.fromkeys(reasons)),
        sources=b.sources, archetype=arche.name if used_prior else None,
        usage=tuple(_measured_usage(rows, volume)))


def _measured_usage(rows, volume) -> list[dict]:
    """What the traffic itself shows about how the route is used: requests sent through the Batch API, and
    responses streamed (a first-token time is recorded only for a streamed response)."""
    out = []
    buckets = volume.buckets if volume is not None else []
    flagged = [x for x in buckets if x.batch is not None]
    if flagged:
        def size(x):  # requests where the export counts them (OpenAI), else input tokens (Anthropic)
            return x.requests if x.requests is not None else (x.input_tokens or 0)
        total = sum(size(x) for x in flagged)
        share = sum(size(x) for x in flagged if x.batch) / total if total else 0.0
        if share >= 0.5:
            out.append({"tag": "batch", "strength": "measured",
                        "evidence": f"{share:.0%} of usage went through the Batch API (usage export)"})
    if len(rows) >= 50:
        share = sum(1 for r in rows if r.ttft_ms is not None) / len(rows)
        if share >= 0.5:
            out.append({"tag": "streaming", "strength": "measured",
                        "evidence": f"{share:.0%} of logged requests were streamed (first-token times recorded)"})
            out.append({"tag": "interactive", "strength": "measured", "evidence": "streamed responses (gateway logs)"})
    return out


def _export_mean(volume: _Volume | None, attr: str) -> float | None:
    if volume is None or not volume.requests:
        return None
    total = volume.input if attr == "input" else volume.output
    return total / volume.requests if total else None


def prior_route(provider: str, model: str | None, service: str | None, detection_ids: tuple[str, ...],
                now: datetime, why: str) -> RouteFingerprint:
    """A route Discovery found with no traffic measured: shape from the archetype, volume unknown."""
    arche = archetype_for(model)
    b = _Builder(now, now)
    peak = b.value("peak_to_mean", PRIOR_PEAK_TO_MEAN[arche.name], "ratio", PEAK_PRIOR_SOURCE.format(name=arche.name),
                   Method.PRIOR, Tier.T0_PRIOR)
    cv = b.value("arrival_cv", arche.coefficient_of_variation, "cv", f"{arche.source} archetype prior", Method.PRIOR,
                 Tier.T0_PRIOR)
    b.sources["input_tokens"] = b.sources["output_tokens"] = f"{arche.source} archetype prior"
    return RouteFingerprint(
        provider=provider, model=model or "unresolved", service=service, models_seen=(), detection_ids=detection_ids,
        requests_per_month=None, input_tokens_per_month=None, output_tokens_per_month=None,
        cached_input_tokens_per_month=None, spend_usd_per_month=None, observed_days=0.0, mean_rps=None, peak_rps=None,
        peak_to_mean=peak, arrival_cv=cv, arrival_family_mix={}, arrival_windows=(), diurnal=(), weekly=(),
        input_tokens=fit.prior_size(arche.median_input_tokens), output_tokens=fit.prior_size(arche.median_output_tokens),
        latency_e2e_ms=None, latency_ttft_ms=None, tier=Tier.T0_PRIOR,
        tier_reasons=("no traffic measured for this route: volume unknown", why), sources=b.sources,
        archetype=arche.name)


def _match(routes: list[RouteFingerprint], detections: Sequence[DetectionRef], now: datetime):
    """Attach Discovery's call sites to routes; add a prior route for each detected model with no traffic."""
    from dataclasses import replace

    attached: dict[int, list[str]] = defaultdict(list)
    leftover: list[DetectionRef] = []
    for d in detections:
        model = normalize_model(d.model) if d.model else None
        same = [i for i, r in enumerate(routes) if r.provider == d.provider and (model is None or r.model == model)]
        if model is None and len(same) > 1:
            by_service = [i for i in same if routes[i].service and service_key(routes[i].service) == service_key(d.service)]
            same = by_service if len(by_service) == 1 else []
        elif len(same) > 1:
            by_service = [i for i in same if routes[i].service and service_key(routes[i].service) == service_key(d.service)]
            same = by_service or same
        if same:
            for i in same:
                attached[i].append(d.id)
        else:
            leftover.append(d)
    by_id = {d.id: d for d in detections}
    routes = [replace(r, detection_ids=tuple(sorted(attached.get(i, []))),
                      usage=tuple(merge_usage([r.usage, *(by_id[x].usage for x in attached.get(i, []))])))
              for i, r in enumerate(routes)]

    detected_without_traffic, not_fingerprinted = [], []
    groups: dict[tuple[str, str | None], list[DetectionRef]] = defaultdict(list)
    for d in leftover:
        groups[(d.provider, normalize_model(d.model) if d.model else None)].append(d)
    for (provider, model), ds in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
        entry = {"provider": provider, "model": model, "services": sorted({d.service for d in ds}),
                 "detection_ids": sorted(d.id for d in ds)}
        if Provider(provider) in FRONTIER:
            detected_without_traffic.append(entry)
            service = ds[0].service if len({d.service for d in ds}) == 1 else None
            why = "model unresolved in code: matched to no traffic" if model is None else \
                "detected in code; no usage export, gateway log or trace shows traffic for it"
            routes.append(replace(prior_route(provider, model, service, tuple(entry["detection_ids"]), now, why),
                                  usage=tuple(merge_usage([d.usage for d in ds]))))
        else:
            not_fingerprinted.append(entry | {"reason": "self-hosted or unknown endpoint: its traffic isn't read here"})
    traffic_without_detection = [
        {"provider": r.provider, "model": r.model, "service": r.service,
         "requests_per_month": r.requests_per_month.amount if r.requests_per_month else None}
        for r in routes if not r.detection_ids and r.has_volume]
    return routes, {"detected_without_traffic": detected_without_traffic,
                    "traffic_without_detection": traffic_without_detection, "not_fingerprinted": not_fingerprinted}

