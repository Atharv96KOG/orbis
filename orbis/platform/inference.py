"""
Inference, the face of the System Graph. The model calls Discovery found,
laid over the graph so the explorer can lead with them.

Each call site of the project's current Discovered run, as reviewed (a
correction wins, a rejection drops it), becomes:

  - an endpoint node per provider: "OpenAI API", "Anthropic API", ..., or the
    self-hosted engine ("vLLM, self-hosted")
  - a CALLS edge to it, carrying the model and file:line, from the graph entity
    whose files hold the call: the component of that service (the directory
    with its build marker), else the repository the file is in

Runtime evidence (the Discovered run's runtime.json, orbis.runtime) adds an
"observed" CALLS edge, sourced "runtime:<kind>" (otel, service_graph, dns,
egress), from each service the evidence saw calling a frontier provider: the
graph's workload or component of that name. A service the graph has no entity
for gets no edge; runtime.json and the rail list it.

Configuration that points at a provider (the Discovered run's config layer) adds one "declared" CALLS edge
per holder and provider, sourced "discovery:config". A Terraform finding is held by the block that encloses
its file and line (an IAM grant of bedrock:InvokeModel, an inference profile); a setting in a Kubernetes or
compose file by the workload whose definition holds that line; anything else by the component or
repository the file is in. Every edge names the file and line it rests on.

The inference path is those endpoints, the entities that call them, the
workloads that RUN those components, and workloads or components that serve a
model themselves (a serving-engine image).
"""
from __future__ import annotations

import posixpath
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


def call_sites(session: Session, project: Project, layer: Layer = Layer.CALL_SITE) -> tuple[list[Detection], str | None]:
    """The current Discovered run's call sites (or another layer's findings), as reviewed, and when that run finished."""
    run = stages.current_run(session, project.id, Stage.DISCOVERED)
    if run is None:
        return [], None
    rows = session.scalars(select(Detection).where(
        Detection.stage_run_id == run.id, Detection.layer == layer,
        Detection.status != DetectionStatus.REJECTED).order_by(Detection.file, Detection.line)).all()
    return list(rows), run.finished_at.isoformat() if run.finished_at else None


class Holders:
    """Which graph entity a finding at a file and line belongs to."""

    def __init__(self, entities: list[dict]):
        self.components: dict[str, dict] = {}
        self.repositories: dict[str, dict] = {}
        self.workloads: dict[str, list[dict]] = {}  # file -> workloads defined in it
        self.by_name: dict[str, list[dict]] = {}
        self.blocks: dict[str, list[tuple[int, dict]]] = {}  # "<terraform root label>/<file>" -> [(line, entity)]
        for e in entities:
            props = e.get("properties", {})
            kind = props.get("kind")
            if kind == "component":
                self.components[props.get("path", e["name"])] = e
            elif kind == "repository" and props.get("path"):
                self.repositories[props["path"]] = e
            elif kind == "workload" and props.get("file"):
                self.workloads.setdefault(props["file"], []).append(e)
            if kind in ("component", "workload"):
                self.by_name.setdefault(normalize_service(e["name"].rsplit("/", 1)[-1]), []).append(e)
            label = next((s.split(":", 1)[1] for s in e.get("sources", []) if s.startswith("terraform:")), None)
            if label and kind in ("resource", "module", "data_source") and props.get("file"):
                self.blocks.setdefault(posixpath.normpath(f"{label}/{props['file']}"), []).append((int(props.get("line") or 0), e))

    def of_file(self, file: str, service: str) -> tuple[dict | None, str]:
        """The component of `service`, else the repository `file` is in."""
        if service in self.components:
            return self.components[service], "the component holding this file"
        repository = self.repositories.get(file.split("/", 1)[0])
        return (repository, "the repository holding this file") if repository else (None, "")

    def of_config(self, file: str, line: int, service: str) -> tuple[dict | None, str]:
        """(the entity a config finding belongs to, why), or (None, "") when the graph has none."""
        if file.endswith(".tf"):
            entries = self.blocks.get(file, [])
            enclosing = [(start, e) for start, e in entries if start <= line]
            if enclosing:
                return max(enclosing, key=lambda t: t[0])[1], "the Terraform block at this line"
        for workload in self.workloads.get(file, []):
            props = workload["properties"]
            if int(props.get("line") or 0) <= line <= int(props.get("end_line") or 0):
                return workload, "the workload this line defines"
        return self.of_file(file, service)

    def of_service(self, name: str) -> dict | None:
        """The one workload or component named `name` (normalized), if exactly one is."""
        found = self.by_name.get(normalize_service(name.rsplit("/", 1)[-1]), [])
        return found[0] if len(found) == 1 else None


def overlay(entities: list[dict], relationships: list[dict], detections: list[Detection],
            seen_at: str | None = None, runtime: dict[str, Any] | None = None,
            configured: list[Detection] = ()) -> dict[str, Any]:
    """{entities, relationships, inference}: what the explorer adds to the graph for inference. `runtime` is the
    Discovered run's runtime.json, if it has one; `configured`, the run's config-layer findings."""
    holders = Holders(entities)

    endpoints: dict[str, dict] = {}
    edges, sites, holding = [], [], set()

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
        holder, _why = holders.of_file(d.file, str(effective["service"]))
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
            holding.add(holder["id"])
            edges.append({
                "id": f"inference:{d.id}", "source_entity": holder["id"], "target_entity": endpoint["id"],
                "relationship_type": "CALLS", "relationship_class": "declared", "confidence": d.confidence,
                "source": "discovery", "first_seen": seen_at, "last_seen": seen_at,
                "evidence": [f"{d.file}:{d.line}", f"model {effective['model'] or 'unresolved'}",
                             f"used as: {describe_usage(d.usage or [])}", *d.evidence],
                "use": describe_usage(d.usage or []),
            })

    observed = []
    for o in (runtime or {}).get("observations", []):
        if not o.get("service"):
            continue
        provider = Provider(o["provider"])
        holder = holders.of_service(o["service"])
        endpoint = endpoint_for(provider, "runtime")
        props = endpoint["properties"]
        for model in o.get("models", []):
            if model not in props["models"]:
                props["models"].append(model)
        observed.append({"service": o["service"], "provider": provider.value, "kind": o["kind"], "host": o["host"],
                         "count": o["count"], "endpoint": endpoint["id"], "entity": holder["id"] if holder else None})
        if holder:
            holding.add(holder["id"])
            edges.append({
                "id": f"runtime:{o['kind']}:{o['client']}:{provider.value}:{o['host']}",
                "source_entity": holder["id"], "target_entity": endpoint["id"], "relationship_type": "CALLS",
                "relationship_class": "observed", "confidence": 0.9, "source": f"runtime:{o['kind']}",
                "first_seen": o.get("first_seen") or seen_at, "last_seen": o.get("last_seen") or seen_at,
                "evidence": [f"{o['client']} -> {o['host']} x{o['count']}", *o.get("evidence", [])],
            })

    configs: dict[tuple[str, str], dict] = {}  # one edge per holder and provider, however many settings
    for d in configured:
        effective = d.effective
        holder, why = holders.of_config(d.file, d.line, str(effective["service"]))
        if holder is None:
            continue
        provider = Provider(effective["provider"])
        endpoint = endpoint_for(provider, "discovery")
        if effective["model"] and effective["model"] not in endpoint["properties"]["models"]:
            endpoint["properties"]["models"].append(effective["model"])
        edge = configs.get((holder["id"], provider.value))
        if edge is None:
            edge = configs[(holder["id"], provider.value)] = {
                "id": f"config:{holder['id']}:{provider.value}", "source_entity": holder["id"],
                "target_entity": endpoint["id"], "relationship_type": "CALLS", "relationship_class": "declared",
                "confidence": d.confidence, "source": "discovery:config", "first_seen": seen_at, "last_seen": seen_at,
                "evidence": [why], "settings": 0, "models": []}
        edge["settings"] += 1
        if effective["model"] and effective["model"] not in edge["models"]:
            edge["models"].append(effective["model"])
        if len(edge["evidence"]) < 6:
            edge["evidence"].append(f"{d.file}:{d.line} {'; '.join(d.evidence)}")
        holding.add(holder["id"])
    for edge in configs.values():
        edge["evidence"].insert(1, f"{edge['settings']} setting(s); models: {', '.join(edge['models']) or 'not named'}")
        edges.append(edge)

    path = set(holding) | {e["id"] for e in endpoints.values()}
    for r in relationships:  # the workloads that run the calling components
        if r.get("relationship_type") == "RUNS" and r.get("target_entity") in holding:
            path.add(r["source_entity"])
    path |= {e["id"] for e in entities if e.get("properties", {}).get("is_inference_node")}
    return {"entities": list(endpoints.values()), "relationships": edges,
            "inference": {"nodes": sorted(path), "call_sites": sites, "observed": observed}}
