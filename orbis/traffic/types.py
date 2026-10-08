"""
The traffic fingerprint: the shape Stage 2 (Profiled) writes and every stage
after it prices from.

One RouteFingerprint per route: a (provider, model) pair, and the service when
the source names it. Per call site where the evidence allows, per model where
only a usage export does.

Every number that later stages compute with is a provenance Value. Its method
says where it came from: `measured` from the customer's own logs or usage
export, `prior` when the archetype filled a gap. Its tier follows from that:
T1_profiled for a measured property with enough samples behind it, T0_prior
otherwise. A route with no traffic at all says so (volume is None), rather than
carrying an invented number.

Stored as fingerprints.json on the Profiled run:

  {"generated_at", "window_s", "sources": [SourceReport], "routes": [RouteFingerprint],
   "unmatched": {"detected_without_traffic": [...], "traffic_without_detection": [...]}}
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from orbis.platform.provenance import Tier, Value


def _v(d: dict | None) -> Value | None:
    return Value.from_dict(d) if d else None


def _d(v: Value | None) -> dict | None:
    return v.to_dict() if v else None


@dataclass(frozen=True)
class SizeStats:
    """A token-length distribution: empirical percentiles, plus the fitted family (log-normal by default)."""
    n: int
    mean: float
    p50: float
    p95: float
    p99: float
    family: str
    params: tuple[float, ...]
    method: str                  # measured | prior

    def to_dict(self) -> dict[str, Any]:
        return {"n": self.n, "mean": self.mean, "p50": self.p50, "p95": self.p95, "p99": self.p99,
                "family": self.family, "params": list(self.params), "method": self.method}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> SizeStats:
        return cls(int(d["n"]), float(d["mean"]), float(d["p50"]), float(d["p95"]), float(d["p99"]), d["family"],
                   tuple(d.get("params", ())), d["method"])


@dataclass(frozen=True)
class WindowFit:
    """The inter-arrival fit of one time window: every candidate family was fitted, the best AIC won."""
    start: str                   # ISO time of the window's start
    n: int                       # requests in the window
    family: str                  # exponential | gamma | weibull | lognormal
    params: tuple[float, ...]
    aic: float
    ks_statistic: float
    ks_pvalue: float
    cv: float                    # coefficient of variation of inter-arrival times in the window

    def to_dict(self) -> dict[str, Any]:
        return {"start": self.start, "n": self.n, "family": self.family, "params": list(self.params),
                "aic": self.aic, "ks_statistic": self.ks_statistic, "ks_pvalue": self.ks_pvalue, "cv": self.cv}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> WindowFit:
        return cls(d["start"], int(d["n"]), d["family"], tuple(d.get("params", ())), float(d["aic"]),
                   float(d["ks_statistic"]), float(d["ks_pvalue"]), float(d["cv"]))


@dataclass(frozen=True)
class RouteFingerprint:
    provider: str                              # orbis.detect Provider value
    model: str                                 # normalized (orbis.catalog.names.normalize_model)
    service: str | None                        # None: the source doesn't say (a usage export)
    models_seen: tuple[str, ...]               # the raw names the sources used
    detection_ids: tuple[str, ...]             # Discovered's call sites this route matches

    # volume, per 30-day month; None when no source measured it (no traffic yet)
    requests_per_month: Value | None
    input_tokens_per_month: Value | None
    output_tokens_per_month: Value | None
    cached_input_tokens_per_month: Value | None
    spend_usd_per_month: Value | None          # measured from a cost export, when there is one
    observed_days: float                       # how many days of traffic the volume is computed from

    # rate and arrival shape
    mean_rps: Value | None
    peak_rps: Value | None                     # p99 of the per-minute request rate
    peak_to_mean: Value | None
    arrival_cv: Value | None                   # inter-arrival CV: >1 is burstier than Poisson
    arrival_family_mix: dict[str, float]       # family -> share of fitted windows it won
    arrival_windows: tuple[WindowFit, ...]
    diurnal: tuple[float, ...]                 # 24 shares of daily traffic by UTC hour; () if unknown
    weekly: tuple[float, ...]                  # 7 shares by weekday (Monday first); () if unknown

    # request shape
    input_tokens: SizeStats | None
    output_tokens: SizeStats | None
    latency_e2e_ms: dict[str, float] | None    # {"p50", "p95", "p99"} of the current provider's latency
    latency_ttft_ms: dict[str, float] | None

    tier: Tier
    tier_reasons: tuple[str, ...]              # why the tier is what it is
    sources: dict[str, str] = field(default_factory=dict)  # property -> the evidence it came from
    archetype: str | None = None               # the archetype that filled gaps, if one did
    usage: tuple = ()                          # how the route is used: its call sites' signals, plus measured ones
    #                                            ({tag, strength, evidence}, orbis.detect.usage)
    sample_key: str | None = None              # the Profiled run's request-sample artifact for this route, if any
    sample_n: int = 0                          # how many real requests are in that sample

    @property
    def has_volume(self) -> bool:
        return self.requests_per_month is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider, "model": self.model, "service": self.service,
            "models_seen": list(self.models_seen), "detection_ids": list(self.detection_ids),
            "requests_per_month": _d(self.requests_per_month),
            "input_tokens_per_month": _d(self.input_tokens_per_month),
            "output_tokens_per_month": _d(self.output_tokens_per_month),
            "cached_input_tokens_per_month": _d(self.cached_input_tokens_per_month),
            "spend_usd_per_month": _d(self.spend_usd_per_month), "observed_days": self.observed_days,
            "mean_rps": _d(self.mean_rps), "peak_rps": _d(self.peak_rps), "peak_to_mean": _d(self.peak_to_mean),
            "arrival_cv": _d(self.arrival_cv), "arrival_family_mix": self.arrival_family_mix,
            "arrival_windows": [w.to_dict() for w in self.arrival_windows],
            "diurnal": list(self.diurnal), "weekly": list(self.weekly),
            "input_tokens": self.input_tokens.to_dict() if self.input_tokens else None,
            "output_tokens": self.output_tokens.to_dict() if self.output_tokens else None,
            "latency_e2e_ms": self.latency_e2e_ms, "latency_ttft_ms": self.latency_ttft_ms,
            "tier": self.tier.value, "tier_reasons": list(self.tier_reasons), "sources": self.sources,
            "archetype": self.archetype, "usage": list(self.usage),
            "sample_key": self.sample_key, "sample_n": self.sample_n,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> RouteFingerprint:
        return cls(
            provider=d["provider"], model=d["model"], service=d.get("service"),
            models_seen=tuple(d.get("models_seen", ())), detection_ids=tuple(d.get("detection_ids", ())),
            requests_per_month=_v(d.get("requests_per_month")),
            input_tokens_per_month=_v(d.get("input_tokens_per_month")),
            output_tokens_per_month=_v(d.get("output_tokens_per_month")),
            cached_input_tokens_per_month=_v(d.get("cached_input_tokens_per_month")),
            spend_usd_per_month=_v(d.get("spend_usd_per_month")), observed_days=float(d.get("observed_days", 0)),
            mean_rps=_v(d.get("mean_rps")), peak_rps=_v(d.get("peak_rps")), peak_to_mean=_v(d.get("peak_to_mean")),
            arrival_cv=_v(d.get("arrival_cv")), arrival_family_mix=dict(d.get("arrival_family_mix", {})),
            arrival_windows=tuple(WindowFit.from_dict(w) for w in d.get("arrival_windows", ())),
            diurnal=tuple(d.get("diurnal", ())), weekly=tuple(d.get("weekly", ())),
            input_tokens=SizeStats.from_dict(d["input_tokens"]) if d.get("input_tokens") else None,
            output_tokens=SizeStats.from_dict(d["output_tokens"]) if d.get("output_tokens") else None,
            latency_e2e_ms=d.get("latency_e2e_ms"), latency_ttft_ms=d.get("latency_ttft_ms"),
            tier=Tier(d["tier"]), tier_reasons=tuple(d.get("tier_reasons", ())), sources=dict(d.get("sources", {})),
            archetype=d.get("archetype"), usage=tuple(d.get("usage", ())),
            sample_key=d.get("sample_key"), sample_n=int(d.get("sample_n", 0)),
        )
