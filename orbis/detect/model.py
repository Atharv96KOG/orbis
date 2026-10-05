"""What a detector reports: a Finding, the shape of a Detection record."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class Layer(StrEnum):
    DEPENDENCY = "dependency"  # a manifest declares an SDK
    CALL_SITE = "call_site"    # code that sends a request to a model
    CONFIG = "config"          # env vars, base URLs, IaC resources
    ENGINE = "engine"          # a self-hosted serving engine is deployed


class Provider(StrEnum):
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    GOOGLE = "google"
    BEDROCK = "bedrock"
    AZURE_OPENAI = "azure_openai"
    VLLM = "vllm"
    SGLANG = "sglang"
    TGI = "tgi"
    TRITON = "triton"
    SELF_HOSTED = "self_hosted"  # an OpenAI-compatible server that isn't a provider, engine unknown
    UNKNOWN = "unknown"          # a gateway or framework whose provider the code doesn't say


FRONTIER = frozenset({Provider.OPENAI, Provider.ANTHROPIC, Provider.GOOGLE, Provider.BEDROCK, Provider.AZURE_OPENAI})
ENGINES = frozenset({Provider.VLLM, Provider.SGLANG, Provider.TGI, Provider.TRITON})


@dataclass(frozen=True)
class Finding:
    layer: Layer
    file: str  # relative to the repository root, "/"-separated
    line: int
    provider: Provider
    model: str | None  # None: unresolved
    service: str
    evidence: tuple[str, ...] = field(default=())
    confidence: float = 0.5
    usage: tuple = field(default=(), compare=False)  # orbis.detect.usage Signals: how this call is used

    @property
    def frontier(self) -> bool:
        return self.provider in FRONTIER

    def to_dict(self) -> dict[str, Any]:
        out = {"layer": self.layer.value, "file": self.file, "line": self.line, "provider": self.provider.value,
               "model": self.model, "service": self.service, "evidence": list(self.evidence),
               "confidence": round(self.confidence, 2)}
        if self.usage:
            out["usage"] = [u.to_dict() if hasattr(u, "to_dict") else u for u in self.usage]
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Finding:
        return cls(Layer(data["layer"]), data["file"], int(data["line"]), Provider(data["provider"]), data.get("model"),
                   data["service"], tuple(data.get("evidence", ())), float(data.get("confidence", 0.5)))
