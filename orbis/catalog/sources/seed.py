"""
Seeds: dated price lists bundled with Orbis (orbis/catalog/seed/*.json), for
what no live API publishes: serverless per-second GPU prices, purchase quotes,
TPU list prices when there's no GCP key.

A seed is never presented as live. It carries its own retrieved_at (the day
its numbers were read, not the day it was loaded), so the staleness check
flags it like any other snapshot past its age; every entry names the page it
came from, and an entry no page backed says "unverified" in its notes.

Format:
  {"name": "...", "kind": "gpu_offers" | "managed_endpoints" | "frontier_prices",
   "retrieved_at": ISO time, "note": "...", "sources": ["https://..."],
   "records": [<GpuOffer / EndpointOffer / ModelPrice fields, minus source, retrieved_at, snapshot_id>]}
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from orbis.catalog.types import EndpointOffer, GpuOffer, ModelPrice, SnapshotKind

PARSER_VERSION = "seed-1"
SEED_DIR = Path(__file__).resolve().parent.parent / "seed"


def seed_files() -> list[Path]:
    return sorted(SEED_DIR.glob("*.json"))


def header(raw: bytes) -> dict:
    data = json.loads(raw)
    return {"name": data["name"], "kind": SnapshotKind(data["kind"]),
            "retrieved_at": datetime.fromisoformat(data["retrieved_at"])}


def parse(raw: bytes, *, snapshot_id: str, retrieved_at: datetime) -> list[GpuOffer | EndpointOffer | ModelPrice]:
    data = json.loads(raw)
    kind, source = SnapshotKind(data["kind"]), f"seed:{data['name']}"
    out = []
    for r in data.get("records", []):
        common = {"source": source, "retrieved_at": retrieved_at.isoformat(), "snapshot_id": snapshot_id}
        if kind is SnapshotKind.GPU_OFFERS:
            out.append(GpuOffer.from_dict({"region": None, "available": None, "usd_per_gpu_hour": None,
                                           "capex_usd_per_gpu": None, "notes": ""} | r | common))
        elif kind is SnapshotKind.MANAGED_ENDPOINTS:
            out.append(EndpointOffer.from_dict({"quantization": None, "context_length": None, "raw_model": ""}
                                               | r | common))
        else:
            out.append(ModelPrice.from_dict({"cached_input_usd_per_mtok": None, "batch_input_usd_per_mtok": None,
                                             "batch_output_usd_per_mtok": None, "raw_model": ""} | r | common))
    return out
