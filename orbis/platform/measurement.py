"""
Stage 5's optional real-hardware measurement: rent the locked model's exact GPU, serve it, replay the customer's
own traffic at a few load levels, and record what actually happened -- time to first token, time per output token,
throughput, errors. The point is one real data point Stage 6 can calibrate its cheap, broad config sweep against,
instead of trusting a formula (orbis.economics.throughput's roofline) or someone else's hardware (Vidur's bundled
profiles) all the way down.

No real provider is wired up yet. `StubProvider` -- the only one registered today -- spends no money and touches
no hardware: it answers from the same roofline formula Stage 5's own estimate already computes, with a small
deterministic jitter standing in for real-world variance. That's useful for exercising the whole pipeline (caching,
Stage 6 calibration, the UI) honestly, but it is NOT a measurement: every result it returns carries `stub: true`
and stays tier T0_prior, never T1_calibrated. Wiring a real provider (RunPod, Lambda, ...) means implementing
GpuRentalProvider against their actual API -- rent a GPU, deploy vLLM, replay the trace, record the real numbers,
tear the GPU down under the budget cap -- and registering it in PROVIDERS; nothing else in this module or its
callers needs to change.

Results are cached by (model, GPU, tensor-parallel degree, precision) in the object store, write-once: the same
pair is never measured twice, matching the design's own "the profile is cached" requirement.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from orbis.catalog.open_models import MODELS
from orbis.economics import throughput
from orbis.platform.objectstore import ObjectStore


@dataclass(frozen=True)
class MeasuredPoint:
    """One load level's result."""
    offered_rps: float
    ttft_ms: float
    tpot_ms: float
    e2e_ms: float
    output_tokens_per_s: float
    error_rate: float

    def to_dict(self) -> dict[str, Any]:
        return {"offered_rps": self.offered_rps, "ttft_ms": self.ttft_ms, "tpot_ms": self.tpot_ms,
               "e2e_ms": self.e2e_ms, "output_tokens_per_s": self.output_tokens_per_s,
               "error_rate": self.error_rate}


@dataclass(frozen=True)
class MeasuredProfile:
    """What a measurement run produced for one (model, GPU, TP, precision): a cached, reusable data point. `stub`
    is True unless a real provider produced it -- callers must gate any T1_calibrated label on `not stub`."""
    model: str
    gpu: str
    tensor_parallel: int
    precision: str
    points: tuple[MeasuredPoint, ...]
    provider: str
    stub: bool
    cost_usd: float
    gpu_hours: float
    measured_at: datetime
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {"model": self.model, "gpu": self.gpu, "tensor_parallel": self.tensor_parallel,
               "precision": self.precision, "provider": self.provider, "stub": self.stub,
               "cost_usd": self.cost_usd, "gpu_hours": self.gpu_hours,
               "measured_at": self.measured_at.isoformat(), "source": self.source,
               "tier": "T0_prior" if self.stub else "T1_calibrated",
               "points": [p.to_dict() for p in self.points]}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> MeasuredProfile:
        return MeasuredProfile(model=d["model"], gpu=d["gpu"], tensor_parallel=d["tensor_parallel"],
                               precision=d["precision"],
                               points=tuple(MeasuredPoint(**p) for p in d["points"]),
                               provider=d["provider"], stub=d["stub"], cost_usd=d["cost_usd"],
                               gpu_hours=d["gpu_hours"], measured_at=datetime.fromisoformat(d["measured_at"]),
                               source=d["source"])


class GpuRentalProvider(Protocol):
    """Rents exactly one GPU, serves the model, replays the given load levels against it, tears the GPU down, and
    returns what happened. An implementation owns all of renting/deploying/teardown; callers only see the result
    and never exceed `budget_usd_cap`."""
    name: str

    def measure(self, *, model_id: str, gpu: str, tensor_parallel: int, precision: str, mean_in: float,
               mean_out: float, load_levels_rps: tuple[float, ...], budget_usd_cap: float,
               now: datetime) -> MeasuredProfile: ...


LOAD_LEVELS = (0.25, 0.5, 0.75, 1.0)  # fractions of the roofline-predicted capacity; "3-5 load levels" in the brief


class StubProvider:
    """Spends no money and touches no hardware: answers every load level from orbis.economics.throughput's own
    roofline formula -- the same one Stage 5's estimate already computes for this exact config -- plus a small
    deterministic jitter (seeded by the config itself, so results are reproducible) standing in for the real-world
    variance an actual measurement would show. Every result is tagged `stub=True`."""
    name = "stub"

    def measure(self, *, model_id: str, gpu: str, tensor_parallel: int, precision: str, mean_in: float,
               mean_out: float, load_levels_rps: tuple[float, ...], budget_usd_cap: float,
               now: datetime) -> MeasuredProfile:
        m = MODELS[model_id]
        seed = int(hashlib.sha256(f"{model_id}|{gpu}|{tensor_parallel}|{precision}".encode()).hexdigest()[:8], 16)
        est = throughput.estimate(m, gpu, tensor_parallel, precision, input_tokens=mean_in, output_tokens=mean_out,
                                  slo_tpot_ms=math.inf, slo_ttft_ms=math.inf)
        points = []
        for i, frac in enumerate(load_levels_rps):
            offered = frac * (est.requests_per_s if est.fits else 0.0)
            if not est.fits or frac > 1.0:
                points.append(MeasuredPoint(offered, math.inf, math.inf, math.inf, 0.0, 1.0))
                continue
            jitter = 1.0 + 0.08 * math.sin(seed % 1000 + i)  # deterministic +/-8%: a stand-in for real variance
            # Queueing grows faster than linearly as offered load approaches the estimate's own capacity ceiling;
            # the stub reflects that qualitative shape (still a formula, not a measurement) rather than pretending
            # every load level costs the same as the first.
            load_factor = 1.0 / max(1.0 - frac * 0.6, 0.1)
            points.append(MeasuredPoint(offered, est.ttft_ms * jitter * load_factor, est.tpot_ms * jitter,
                                        (est.ttft_ms + est.tpot_ms * mean_out) * jitter * load_factor,
                                        est.output_tokens_per_s / (jitter * load_factor), 0.0))
        return MeasuredProfile(model=model_id, gpu=gpu, tensor_parallel=tensor_parallel, precision=precision,
                              points=tuple(points), provider=self.name, stub=True, cost_usd=0.0, gpu_hours=0.0,
                              measured_at=now,
                              source="stub: orbis.economics.throughput's own roofline formula, not real hardware")


PROVIDERS: dict[str, GpuRentalProvider] = {"stub": StubProvider()}


def provider_for(name: str) -> GpuRentalProvider:
    if name not in PROVIDERS:
        raise ValueError(f"no GPU rental provider named {name!r}; available: {', '.join(PROVIDERS)}")
    return PROVIDERS[name]


def _cache_key(model: str, gpu: str, tp: int, precision: str) -> str:
    return f"measurements/{model}/{gpu}/tp{tp}/{precision}.json"


def cached(store: ObjectStore, model: str, gpu: str, tp: int, precision: str) -> MeasuredProfile | None:
    key = _cache_key(model, gpu, tp, precision)
    if not store.exists(key):
        return None
    return MeasuredProfile.from_dict(json.loads(store.get(key)))


def measure(store: ObjectStore, provider_name: str, *, model_id: str, gpu: str, tensor_parallel: int,
           precision: str, mean_in: float, mean_out: float, budget_usd_cap: float,
           now: datetime) -> MeasuredProfile:
    """The cached profile for this exact (model, GPU, TP, precision) if one exists; otherwise runs `provider_name`
    once and caches the result, so the same pair is never measured twice."""
    existing = cached(store, model_id, gpu, tensor_parallel, precision)
    if existing is not None:
        return existing
    profile = provider_for(provider_name).measure(model_id=model_id, gpu=gpu, tensor_parallel=tensor_parallel,
                                                   precision=precision, mean_in=mean_in, mean_out=mean_out,
                                                   load_levels_rps=LOAD_LEVELS, budget_usd_cap=budget_usd_cap,
                                                   now=now)
    store.put(_cache_key(model_id, gpu, tensor_parallel, precision), json.dumps(profile.to_dict()).encode())
    return profile
