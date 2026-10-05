"""
Inference, the face of the identity graph. The model calls Discovery found,
laid over orbis-connect's graph so the explorer can lead with them.

Each call site of the project's current Discovered run, as reviewed (a
correction wins, a rejection drops it), becomes:

  - an endpoint node per provider: "OpenAI API", "Anthropic API", ..., or the
    self-hosted engine ("vLLM, self-hosted")
  - a CALLS edge to it, carrying the model and file:line, from the graph entity
    that holds the call. That's the twin's code module at that file, else the
    service of that name, else the repository.

Runtime evidence (the Discovered run's runtime.json, orbis.runtime) adds an
"observed" CALLS edge, sourced "runtime:<kind>" (otel, service_graph, dns,
egress), from each service the evidence saw calling a frontier provider: the
graph's service of that name, else the repository. Code-derived edges stay
"declared", sourced "discovery". A client the evidence couldn't attribute to a
service gets no edge; runtime.json lists it.

The inference path is those endpoints, the entities that call them, and the
services that RUN those modules. Twin services marked as inference nodes
(self-hosted serving) are on it too.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from orbis.detect.model import FRONTIER, Layer, Provider
from orbis.detect.usage import describe as describe_usage
from orbis.platform import stages
from orbis.platform.models import Detection, DetectionStatus, Project, Stage
from orbis.runtime.reconcile import normalize_service

NAMES = {
    Provider.OPENAI: "OpenAI API", Provider.ANTHROPIC: "Anthropic API", Provider.GOOGLE: "Google Gemini API",
    Provider.BEDROCK: "Amazon Bedrock", Provider.AZURE_OPENAI: "Azure OpenAI", Provider.VLLM: "vLLM, self-hosted",
    Provider.SGLANG: "SGLang, self-hosted", Provider.TGI: "TGI, self-hosted", Provider.TRITON: "Triton, self-hosted",
    Provider.SELF_HOSTED: "Self-hosted model server", Provider.UNKNOWN: "Model gateway",
}


def endpoint_id(provider: str) -> str:
    return f"inference:{provider}"


def call_sites(session: Session, project: Project) -> tuple[list[Detection], str | None]:
    """The current Discovered run's call sites, as reviewed, and when that run finished."""
    run = stages.current_run(session, project.id, Stage.DISCOVERED)
    if run is None:
        return [], None
    rows = session.scalars(select(Detection).where(
        Detection.stage_run_id == run.id, Detection.layer == Layer.CALL_SITE,
        Detection.status != DetectionStatus.REJECTED).order_by(Detection.file, Detection.line)).all()
    return list(rows), run.finished_at.isoformat() if run.finished_at else None


def overlay(entities: list[dict], relationships: list[dict], detections: list[Detection],
            seen_at: str | None = None, runtime: dict[str, Any] | None = None) -> dict[str, Any]:
    """{entities, relationships, inference}: what the explorer adds to the graph for inference. `runtime` is the
    Discovered run's runtime.json, if it has one."""
    modules = {e["properties"].get("path"): e for e in entities
               if e.get("properties", {}).get("kind") == "code_module" and e["properties"].get("path")}
    services = {e["name"]: e for e in entities if e.get("properties", {}).get("kind") == "service"}
    repository = next((e for e in entities if e.get("properties", {}).get("kind") == "repository"), None)

    endpoints: dict[str, dict] = {}
    edges, sites, holders = [], [], set()

    def endpoint_for(provider: Provider, source: str) -> dict:
        endpoint = endpoints.get(provider.value)
        if endpoint is None:
            endpoint = endpoints[provider.value] = {
                "id": endpoint_id(provider.value), "type": "inference", "name": NAMES[provider],
                "sources": [source], "external_identities": {"discovery": provider.value},
                "confidence": 1.0, "first_seen": seen_at, "last_seen": seen_at,
                "properties": {"kind": "inference_endpoint", "provider": provider.value,
                               "frontier": provider in FRONTIER, "models": [], "call_sites": 0},
            }
        elif source not in endpoint["sources"]:
            endpoint["sources"].append(source)
        return endpoint

    for d in detections:
        effective = d.effective
        provider = Provider(effective["provider"])
        holder = (modules.get(d.file) or services.get(str(effective["service"]).rsplit("/", 1)[-1]) or repository)
        endpoint = endpoint_for(provider, "discovery")
        props = endpoint["properties"]
        props["call_sites"] += 1
        if effective["model"] and effective["model"] not in props["models"]:
            props["models"].append(effective["model"])
        use = describe_usage(d.usage or [])
        props.setdefault("used_as", [])
        if use not in props["used_as"]:
            props["used_as"].append(use)
        site = {"id": str(d.id), "provider": provider.value, "frontier": provider in FRONTIER,
                "model": effective["model"], "service": effective["service"], "file": d.file, "line": d.line,
                "status": d.status.value, "confidence": d.confidence, "endpoint": endpoint["id"],
                "entity": holder["id"] if holder else None, "evidence": d.evidence,
                "usage": d.usage or [], "use": describe_usage(d.usage or [])}
        sites.append(site)
        if holder:
            holders.add(holder["id"])
            edges.append({
                "id": f"inference:{d.id}", "source_entity": holder["id"], "target_entity": endpoint["id"],
                "relationship_type": "CALLS", "relationship_class": "declared", "confidence": d.confidence,
                "source": "discovery", "first_seen": seen_at, "last_seen": seen_at,
                "evidence": [f"{d.file}:{d.line}", f"model {effective['model'] or 'unresolved'}",
                             f"used as: {describe_usage(d.usage or [])}", *d.evidence],
                "use": describe_usage(d.usage or []),
            })

    by_key = {normalize_service(name): e for name, e in services.items()}
    observed = []
    for o in (runtime or {}).get("observations", []):
        if not o.get("service"):
            continue
        provider = Provider(o["provider"])
        holder = services.get(o["service"]) or by_key.get(normalize_service(o["service"])) or repository
        endpoint = endpoint_for(provider, "runtime")
        props = endpoint["properties"]
        for model in o.get("models", []):
            if model not in props["models"]:
                props["models"].append(model)
        observed.append({"service": o["service"], "provider": provider.value, "kind": o["kind"], "host": o["host"],
                         "count": o["count"], "endpoint": endpoint["id"], "entity": holder["id"] if holder else None})
        if holder:
            holders.add(holder["id"])
            edges.append({
                "id": f"runtime:{o['kind']}:{o['client']}:{provider.value}:{o['host']}",
                "source_entity": holder["id"], "target_entity": endpoint["id"], "relationship_type": "CALLS",
                "relationship_class": "observed", "confidence": 0.9, "source": f"runtime:{o['kind']}",
                "first_seen": o.get("first_seen") or seen_at, "last_seen": o.get("last_seen") or seen_at,
                "evidence": [f"{o['client']} -> {o['host']} x{o['count']}", *o.get("evidence", [])],
            })

    path = set(holders) | {e["id"] for e in endpoints.values()}
    for r in relationships:  # the services that run the calling modules
        if r.get("relationship_type") == "RUNS" and r.get("target_entity") in holders:
            path.add(r["source_entity"])
    path |= {e["id"] for e in services.values() if e.get("properties", {}).get("is_inference_node")}
    return {"entities": list(endpoints.values()), "relationships": edges,
            "inference": {"nodes": sorted(path), "call_sites": sites, "observed": observed}}
