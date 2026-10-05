"""
The price records every collector produces, and the stages price with.

Three kinds, one per question:

  ModelPrice      what a frontier (or any hosted) model costs per token: the
                  "stay on the API" side, and Stage 3's current-spend estimate
                  when the customer's own costs aren't readable
  GpuOffer        a way to get GPU capacity: rent it (on demand, spot,
                  reserved), pay per second (serverless), or buy it
  EndpointOffer   an open-weight model served by someone else, per token
                  (Together, Fireworks, DeepInfra, Baseten, ...): often the
                  right answer for a Door A customer

Every record names its source, when that source was read, and the price
snapshot it was parsed from, so a number can always answer "where did this
come from?". Prices are USD.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any


class SnapshotKind(StrEnum):
    FRONTIER_PRICES = "frontier_prices"      # ModelPrice records
    GPU_OFFERS = "gpu_offers"                # GpuOffer records
    MANAGED_ENDPOINTS = "managed_endpoints"  # EndpointOffer records


class Acquisition(StrEnum):
    ON_DEMAND = "on_demand"        # rent by the hour, no commitment
    SPOT = "spot"                  # rent interruptible capacity
    RESERVED_1Y = "reserved_1y"    # rent with a one-year commitment
    RESERVED_3Y = "reserved_3y"    # rent with a three-year commitment
    SERVERLESS = "serverless"      # pay per GPU-second while busy (Modal, RunPod Serverless, ...)
    BUY = "buy"                    # own the hardware: capex, power, colocation


class VendorKind(StrEnum):
    HYPERSCALER = "hyperscaler"    # AWS, Azure, GCP
    NEOCLOUD = "neocloud"          # Lambda, CoreWeave, Crusoe, Nebius, ... (Shadeform aggregates many)
    SERVERLESS = "serverless"
    MANAGED = "managed"            # per-token open-weight endpoints
    BUY = "buy"                    # hardware vendors and resellers


def _iso(dt: datetime) -> str:
    return dt.isoformat()


@dataclass(frozen=True)
class ModelPrice:
    provider: str                  # orbis.detect Provider value: openai, anthropic, google, bedrock, azure_openai
    model: str                     # normalized model id (orbis.catalog.names.normalize_model)
    input_usd_per_mtok: float
    output_usd_per_mtok: float
    cached_input_usd_per_mtok: float | None
    batch_input_usd_per_mtok: float | None
    batch_output_usd_per_mtok: float | None
    source: str                    # litellm | openrouter | seed:<name> | contracted | costs_api
    retrieved_at: datetime
    snapshot_id: str               # price:<uuid> of the PriceSnapshot, or evidence:<uuid> for contracted rates
    raw_model: str = ""            # the source's own name for it

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {"retrieved_at": _iso(self.retrieved_at)}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ModelPrice:
        return cls(**(d | {"retrieved_at": datetime.fromisoformat(d["retrieved_at"])}))


@dataclass(frozen=True)
class GpuOffer:
    provider: str                  # aws | azure | gcp | lambdalabs | crusoe | modal | runpod | ...
    vendor_kind: VendorKind
    acquisition: Acquisition
    gpu: str                       # canonical id from orbis.catalog.gpus (H100-SXM-80GB, MI300X-192GB, TPU-v6e-32GB)
    gpus_per_instance: int
    instance_type: str             # the provider's own name (p5.48xlarge, ND96isr_H100_v5, gpu_8x_h100)
    region: str | None
    usd_per_gpu_hour: float | None  # rent / serverless: the price per GPU-hour (serverless: per busy GPU-hour)
    capex_usd_per_gpu: float | None  # buy: the purchase price per GPU, system share included
    available: bool | None         # the source says capacity is available now (None: it doesn't say)
    source: str                    # shadeform | aws | azure | gcp | seed:<name>
    retrieved_at: datetime
    snapshot_id: str
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {"retrieved_at": _iso(self.retrieved_at), "vendor_kind": self.vendor_kind.value,
                               "acquisition": self.acquisition.value}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> GpuOffer:
        return cls(**(d | {"retrieved_at": datetime.fromisoformat(d["retrieved_at"]),
                           "vendor_kind": VendorKind(d["vendor_kind"]), "acquisition": Acquisition(d["acquisition"])}))


@dataclass(frozen=True)
class EndpointOffer:
    provider: str                  # together | fireworks | deepinfra | baseten | groq | ...
    model: str                     # canonical open-model id from orbis.catalog.open_models (llama-3.3-70b)
    input_usd_per_mtok: float
    output_usd_per_mtok: float
    quantization: str | None       # fp8, bf16, ... as the source reports it
    context_length: int | None
    source: str                    # openrouter | litellm | seed:<name>
    retrieved_at: datetime
    snapshot_id: str
    raw_model: str = ""
    supports: tuple[str, ...] | None = None  # tools, response_format, vision: as the source lists them; None: unknown

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {"retrieved_at": _iso(self.retrieved_at),
                               "supports": list(self.supports) if self.supports is not None else None}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> EndpointOffer:
        supports = d.get("supports")
        return cls(**(d | {"retrieved_at": datetime.fromisoformat(d["retrieved_at"]),
                           "supports": tuple(supports) if supports is not None else None}))


class PriceStatus(StrEnum):
    VERIFIED = "verified"          # two or more independent sources agree within tolerance
    SINGLE_SOURCE = "single_source"  # only one source has it: usable, labeled
    CONFLICT = "conflict"          # sources disagree: goes to review, never averaged away
    CONTRACTED = "contracted"      # the customer's own negotiated or measured rate: wins over list prices


@dataclass(frozen=True)
class ReconciledPrice:
    provider: str
    model: str
    status: PriceStatus
    chosen: ModelPrice | None      # None on a conflict
    observations: tuple[ModelPrice, ...] = field(default=())
    spread_pct: float = 0.0        # the largest disagreement between sources, on input or output price

    def to_dict(self) -> dict[str, Any]:
        return {"provider": self.provider, "model": self.model, "status": self.status.value,
                "chosen": self.chosen.to_dict() if self.chosen else None,
                "observations": [o.to_dict() for o in self.observations], "spread_pct": self.spread_pct}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ReconciledPrice:
        return cls(d["provider"], d["model"], PriceStatus(d["status"]),
                   ModelPrice.from_dict(d["chosen"]) if d.get("chosen") else None,
                   tuple(ModelPrice.from_dict(o) for o in d.get("observations", ())), float(d.get("spread_pct", 0)))
