"""
Reconciliation: what the code says calls a frontier provider, against what
the runtime evidence shows calling one. Per (service, provider) edge.

Each edge lists the evidence behind it, by source:

  static               a call site the code scan found (orbis.detect, call_site layer)
  iac                  config, IaC or Terraform naming the provider for that service (config / engine layers)
  runtime:otel         OTel spans
  runtime:service_graph
  runtime:dns
  runtime:egress

and gets one status:

  matched              in the code and in the traffic
  in_code_no_traffic   in the code; the runtime evidence covers the service and shows no call to that provider
                       (dead code, a feature flag, a batch job outside the window, ...)
  traffic_no_code      in the traffic; the code scan found no call (a vendored SDK, another repository, a
                       notebook, a hand-rolled HTTP client, ...)
  not_covered          in the code; the runtime evidence doesn't cover the service at all, so it says nothing
  no_runtime_evidence  in the code; no runtime evidence was provided

Neither of the first two mismatches is a bug in Orbis or in the customer's
system: both are findings, and both matter for cost (spend nobody inventoried,
or code that would cost money if it went live). "No traffic" is only ever
claimed where the evidence covers the service.

With a cost allocation (COST_ALLOCATION evidence), every service seen calling a
frontier provider, in code or in traffic, is checked against it: those it
doesn't cover are unallocated, spend nobody is charged for.

Service names meet across sources through normalize_service (a code path
"services/checkout" and a runtime "checkout-api" are the same service) and the
"services" section of the SERVICE_ALIASES evidence.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from orbis.detect.model import FRONTIER, Provider
from orbis.runtime.parse import Aliases, Observation, ParseReport

_SUFFIX = re.compile(r"(-(api|svc|service|server|app|backend|worker|deployment|deploy))+$")
STATUSES = ("matched", "in_code_no_traffic", "traffic_no_code", "not_covered", "no_runtime_evidence")
NOT_A_BUG = ("Neither 'in code but no traffic' nor 'traffic but no code' is a bug. The first is code that would "
             "spend money if it ran (dead code, a feature flag, a job outside the evidence's window); the second is "
             "spend the code scan can't see (another repository, a vendored SDK, a notebook, a hand-rolled client).")


def normalize_service(name: str | None) -> str:
    """A key two sources' names for one service share: basename, lowercase, no -api/-svc/... suffix, alphanumerics."""
    if not name:
        return ""
    n = str(name).strip().rstrip("/").rsplit("/", 1)[-1].lower()
    n = re.sub(r"[^a-z0-9]+", "-", n).strip("-")
    n = _SUFFIX.sub("", n) or n
    return re.sub(r"[^a-z0-9]", "", n)


@dataclass(frozen=True)
class CodeFinding:
    """A Discovered detection, as reviewed (its effective fields)."""
    id: str
    layer: str           # call_site | config | dependency | engine
    provider: str
    model: str | None
    service: str
    file: str
    line: int


@dataclass
class Edge:
    service: str                                   # the code's name for it when the code knows it, else the runtime's
    provider: str
    runtime_names: set[str] = field(default_factory=set)
    sources: set[str] = field(default_factory=set)
    evidence: list[str] = field(default_factory=list)
    call_sites: list[str] = field(default_factory=list)  # detection ids
    models: set[str] = field(default_factory=set)
    runtime_count: int = 0
    status: str = ""
    allocated: bool | None = None                  # None: no cost allocation given

    def to_dict(self) -> dict[str, Any]:
        return {"service": self.service, "provider": self.provider, "runtime_names": sorted(self.runtime_names),
                "sources": sorted(self.sources, key=_source_order), "evidence": self.evidence[:20],
                "call_sites": self.call_sites, "models": sorted(self.models), "runtime_count": self.runtime_count,
                "status": self.status, "allocated": self.allocated}


def _source_order(source: str) -> tuple[int, str]:
    return ({"static": 0, "iac": 1}.get(source, 2), source)


def _allocation_keys(documents: list[Any], aliases: Aliases) -> set[str] | None:
    """The normalized services a cost allocation covers: {"services": [...]} or {"allocations": {service: center}}."""
    if not documents:
        return None
    keys: set[str] = set()
    for doc in documents:
        names: list[str] = []
        if isinstance(doc, list):
            names = [str(x) for x in doc]
        elif isinstance(doc, dict):
            services, allocations = doc.get("services"), doc.get("allocations")
            names = [str(x) for x in services] if isinstance(services, list) else []
            names += [str(k) for k in allocations] if isinstance(allocations, dict) else []
        for n in names:
            keys.add(normalize_service(n))
            keys.add(normalize_service(aliases.services.get(n, n)))
    keys.discard("")
    return keys


def reconcile(code: list[CodeFinding], observations: list[Observation], reports: list[ParseReport],
              covered: set[str], aliases: Aliases, cost_allocation: list[Any] | None = None) -> dict[str, Any]:
    """The edges and findings of runtime.json (see orbis.runtime.analyze for the whole document)."""
    runtime_evidence = bool(reports)
    edges: dict[tuple[str, str], Edge] = {}
    names: dict[str, str] = {}  # normalized -> the display name (the code's, when the code has the service)

    def key_of(service: str) -> str:
        return normalize_service(aliases.services.get(service, service))

    for f in code:
        if Provider(f.provider) not in FRONTIER or f.layer not in ("call_site", "config", "engine"):
            continue
        k = key_of(f.service)
        names.setdefault(k, f.service)
        e = edges.setdefault((k, f.provider), Edge(names[k], f.provider))
        if f.layer == "call_site":
            e.sources.add("static")
            e.call_sites.append(f.id)
            e.evidence.append(f"static: {f.file}:{f.line}" + (f" ({f.model})" if f.model else ""))
        else:
            e.sources.add("iac")
            e.evidence.append(f"iac: {f.file}:{f.line}")
        if f.model:
            e.models.add(f.model)

    unattributed = []
    for o in observations:
        if o.service is None:
            unattributed.append({"client": o.client, "provider": o.provider.value, "host": o.host, "count": o.count,
                                 "kind": o.kind.value, "evidence": sorted(o.evidence)})
            continue
        k = key_of(o.service)
        names.setdefault(k, o.service)
        e = edges.setdefault((k, o.provider.value), Edge(names[k], o.provider.value))
        e.sources.add(f"runtime:{o.kind.value}")
        e.runtime_names.add(o.service)
        e.runtime_count += o.count
        e.models |= o.models
        e.evidence.append(f"runtime:{o.kind.value}: {o.client} -> {o.host} x{o.count}"
                          + (f" in {', '.join(sorted(o.evidence))}" if o.evidence else ""))

    covered_keys = {key_of(s) for s in covered}
    allocation = _allocation_keys(cost_allocation or [], aliases)
    for (k, _provider), e in edges.items():
        in_code = bool(e.sources & {"static", "iac"})
        in_traffic = any(s.startswith("runtime:") for s in e.sources)
        if in_code and in_traffic:
            e.status = "matched"
        elif in_traffic:
            e.status = "traffic_no_code"
        elif not runtime_evidence:
            e.status = "no_runtime_evidence"
        elif k in covered_keys:
            e.status = "in_code_no_traffic"
        else:
            e.status = "not_covered"
        if allocation is not None and (e.sources & {"static"} or in_traffic):
            e.allocated = k in allocation

    ordered = sorted(edges.values(), key=lambda e: (STATUSES.index(e.status), e.service, e.provider))
    findings: dict[str, list[dict]] = {s: [e.to_dict() for e in ordered if e.status == s] for s in STATUSES}
    unallocated: dict[str, dict] = defaultdict(lambda: {"providers": set(), "call_sites": 0, "runtime_count": 0})
    for e in ordered:
        if e.allocated is False:
            u = unallocated[e.service]
            u["providers"].add(e.provider)
            u["call_sites"] += len(e.call_sites)
            u["runtime_count"] += e.runtime_count
    findings["unallocated"] = [{"service": s, "providers": sorted(u["providers"]), "call_sites": u["call_sites"],
                                "runtime_count": u["runtime_count"]} for s, u in sorted(unallocated.items())]
    findings["unattributed_clients"] = unattributed

    frontier_services = {e.service for e in ordered if e.sources & {"static"} or e.runtime_count}
    summary = {
        "frontier_services": len(frontier_services),
        **{s: len(findings[s]) for s in STATUSES},
        "unallocated_frontier_services": len(findings["unallocated"]) if allocation is not None else None,
        "unattributed_clients": len(unattributed),
        "runtime_evidence": runtime_evidence,
        "cost_allocation": allocation is not None,
    }
    return {"edges": [e.to_dict() for e in ordered], "findings": findings, "summary": summary}
