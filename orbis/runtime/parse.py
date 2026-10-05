"""
Runtime evidence: who actually talks to which model provider, read from what
the system already emits. No new instrumentation.

  otel           OTel traces: OTLP JSON (resourceSpans/scopeSpans/spans, as the
                 collector's file exporter writes them, one export per line or
                 one per file) and flat JSONL spans. A client span to a provider
                 host (server.address, net.peer.name, http.host, url.full,
                 http.url) or a GenAI span (gen_ai.provider.name / gen_ai.system,
                 with its model) is a call, attributed to the resource's
                 service.name.
  service_graph  OTel service-graph metrics, Prometheus text:
                 traces_service_graph_request_total{client="a",server="b"} 42
  dns            Route 53 Resolver query logs (JSON lines) and CoreDNS log lines.
                 A lookup of a provider host, attributed to the client that made
                 it. Counts are lookups, not requests: resolvers cache.
  egress         proxy access logs: Envoy/Istio JSON, Squid native, and generic
                 JSONL naming a destination host.

A host is a provider only if orbis.detect.config.classify_url says it's a
frontier one, the same classification the code scan uses. A GenAI span whose
server is self-hosted (the OpenAI SDK pointed at vLLM) isn't a frontier call,
whatever its gen_ai.system says.

Every parser reads line by line and never raises on bad input: a line it can't
read is counted as malformed and reported, with a few examples, so the customer
can see what was skipped. Clients a DNS or egress log names only by IP, pod or
instance are mapped to services with the SERVICE_ALIASES evidence and the k8s
pod-name convention; the rest are reported as unattributed, not dropped.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from urllib.parse import urlparse

from orbis.detect.config import classify_url
from orbis.detect.model import FRONTIER, Provider

MAX_EXAMPLES = 3


class RuntimeKind(StrEnum):
    OTEL = "otel"
    SERVICE_GRAPH = "service_graph"
    DNS = "dns"
    EGRESS = "egress"


# gen_ai.provider.name / gen_ai.system (and OpenLLMetry's llm.vendor) values -> providers
GENAI_PROVIDERS = {
    "openai": Provider.OPENAI, "anthropic": Provider.ANTHROPIC, "gcp.gemini": Provider.GOOGLE,
    "gcp.vertex_ai": Provider.GOOGLE, "gcp.gen_ai": Provider.GOOGLE, "gemini": Provider.GOOGLE,
    "vertex_ai": Provider.GOOGLE, "vertexai": Provider.GOOGLE, "google": Provider.GOOGLE,
    "aws.bedrock": Provider.BEDROCK, "bedrock": Provider.BEDROCK, "az.ai.openai": Provider.AZURE_OPENAI,
    "azure.ai.openai": Provider.AZURE_OPENAI, "azure_openai": Provider.AZURE_OPENAI, "azure": Provider.AZURE_OPENAI,
}
PROVIDER_ATTRS = ("gen_ai.provider.name", "gen_ai.system", "llm.vendor", "llm.system", "llm.provider")
MODEL_ATTRS = ("gen_ai.response.model", "gen_ai.request.model", "llm.response.model", "llm.request.model",
               "llm.model_name")
HOST_ATTRS = ("server.address", "net.peer.name", "http.host", "net.host.name", "peer.service")
URL_ATTRS = ("url.full", "http.url")
SERVICE_KEYS = ("service.name", "service_name", "serviceName", "service")


@dataclass(frozen=True)
class Hit:
    """One sighting of a provider call (or lookup) in runtime evidence."""
    kind: RuntimeKind
    client: str                  # as the evidence names it: a service name, IP, pod or instance
    service: str | None          # the service it's attributed to (None: unattributed)
    host: str
    provider: Provider
    model: str | None
    at: str | None               # ISO time, if the evidence says
    count: int = 1
    evidence: str = ""           # the evidence file it came from


@dataclass
class ParseReport:
    name: str
    kind: RuntimeKind
    format: str
    lines: int = 0
    parsed: int = 0              # records read (provider or not)
    malformed: int = 0
    provider_hits: int = 0
    examples: list[str] = field(default_factory=list)  # a few malformed lines, truncated
    notes: list[str] = field(default_factory=list)
    clients: set[str] = field(default_factory=set)     # every client seen, provider or not: the evidence's coverage

    def bad(self, line: str) -> None:
        self.malformed += 1
        if len(self.examples) < MAX_EXAMPLES:
            self.examples.append(line.strip()[:200])

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "kind": self.kind.value, "format": self.format, "lines": self.lines,
                "parsed": self.parsed, "malformed": self.malformed, "provider_hits": self.provider_hits,
                "malformed_examples": self.examples, "notes": self.notes}


# --- client attribution ----------------------------------------------------------------

_POD = re.compile(r"^(?P<base>[a-z0-9]([-a-z0-9]*?[a-z0-9])?)-(?:[a-z0-9]{5,10}-[a-z0-9]{5}|[a-z0-9]{5}|\d+)$")
_NAME = re.compile(r"^[a-z0-9]([-a-z0-9_.]*[a-z0-9])?$")
_HASHY = re.compile(r"\d")


class Aliases:
    """Client -> service, from the SERVICE_ALIASES evidence:

      {"10.0.1.12": "checkout-api", "i-0abc": "batch-worker"}             exact clients
      {"clients": {...}, "prefixes": {"checkout-": "checkout-api"},       or sectioned; "services" maps a runtime
       "services": {"checkout-api": "services/checkout"}}                 service name to the code's service name

    Unknown clients fall back to the k8s pod-name convention (deployment-<replicaset>-<pod>,
    statefulset-<ordinal>); an IP or instance id with no alias stays unattributed.
    """

    def __init__(self, documents: list[dict[str, Any]] | None = None):
        self.clients: dict[str, str] = {}
        self.prefixes: list[tuple[str, str]] = []
        self.services: dict[str, str] = {}
        for doc in documents or []:
            if not isinstance(doc, dict):
                continue
            sectioned = {"clients", "prefixes", "services"} & set(doc)

            def section(value) -> dict:  # a section in the wrong shape (a list, a string) is skipped, not fatal
                return value if isinstance(value, dict) else {}
            clients = section(doc.get("clients")) if sectioned else doc
            self.clients.update({str(k): str(v) for k, v in clients.items() if isinstance(v, str)})
            self.prefixes += [(str(k), str(v)) for k, v in section(doc.get("prefixes")).items() if isinstance(v, str)]
            self.services.update({str(k): str(v) for k, v in section(doc.get("services")).items() if isinstance(v, str)})
        self.prefixes.sort(key=lambda kv: -len(kv[0]))

    def service_of(self, client: str) -> str | None:
        client = client.strip()
        if not client:
            return None
        if client in self.clients:
            return self.clients[client]
        for prefix, service in self.prefixes:
            if client.startswith(prefix):
                return service
        if _ip_like(client) or re.match(r"^(i-[0-9a-f]{8,17}|ip-\d+-\d+-\d+-\d+)\b", client):
            return None  # an address or a machine: only an alias names its service
        name = client.split(".", 1)[0].lower()
        m = _POD.match(name)
        if m and _HASHY.search(name[len(m.group("base")):]):
            return m.group("base")  # a pod: its deployment (or statefulset)
        return name if _NAME.match(name) else None  # a workload or service name as it is


def _ip_like(value: str) -> bool:
    return bool(re.fullmatch(r"[\d.]+|\[?[0-9a-fA-F:]+\]?", value)) and any(c.isdigit() for c in value)


def _strip_port(address: str) -> str:
    address = address.strip()
    if address.startswith("["):
        return address[1:].split("]", 1)[0]
    if address.count(":") == 1:
        return address.rsplit(":", 1)[0]
    return address


# --- host classification ---------------------------------------------------------------

def frontier_host(host_or_url: str | None) -> tuple[str, Provider] | None:
    """(host, provider) if `host_or_url` is a frontier provider's endpoint."""
    if not host_or_url:
        return None
    value = str(host_or_url).strip().rstrip(".")
    try:
        host = (urlparse(value).hostname if "://" in value else _strip_port(value.split("/", 1)[0])) or ""
    except ValueError:  # a malformed URL ("http://[x/") names no host
        return None
    host = host.lower().rstrip(".")
    if not host:
        return None
    provider = classify_url(host)
    return (host, provider) if provider in FRONTIER else None


def _iso_from_nanos(value: Any) -> str | None:
    try:
        return datetime.fromtimestamp(int(value) / 1e9, UTC).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _iso(value: Any) -> str | None:
    """An ISO UTC time from an ISO string or an epoch number (s, ms, us or ns, by magnitude); None if unreadable."""
    from orbis.traffic.records import BadValue, parse_ts
    try:
        return parse_ts(value).isoformat()
    except (BadValue, OverflowError, OSError, ValueError):
        return None


# --- OTel ----------------------------------------------------------------------------

def _any_value(v: Any) -> Any:
    """An OTLP AnyValue ({"stringValue": "x"}, {"intValue": "3"}, ...) as a plain value; plain values pass through."""
    if not isinstance(v, dict):
        return v
    for key in ("stringValue", "boolValue", "doubleValue"):
        if key in v:
            return v[key]
    if "intValue" in v:
        try:
            return int(v["intValue"])
        except (TypeError, ValueError):
            return v["intValue"]
    if "arrayValue" in v:
        array = v["arrayValue"] if isinstance(v["arrayValue"], dict) else {}
        return [_any_value(x) for x in array.get("values") or []]
    if "kvlistValue" in v:
        return _attributes((v["kvlistValue"] or {}).get("values", []))
    return None


def _attributes(attrs: Any) -> dict[str, Any]:
    """OTLP's [{key, value: AnyValue}] list, or a plain dict, as a dict."""
    if isinstance(attrs, dict):
        return {str(k): _any_value(v) for k, v in attrs.items()}
    out = {}
    for item in attrs if isinstance(attrs, list) else []:
        if isinstance(item, dict) and "key" in item:
            out[str(item["key"])] = _any_value(item.get("value"))
    return out


def _span_hit(attrs: dict[str, Any], service: str | None, at: str | None, name: str) -> Hit | None:
    host = next((attrs[a] for a in HOST_ATTRS if attrs.get(a)), None)
    url = next((attrs[a] for a in URL_ATTRS if attrs.get(a)), None)
    model = next((str(attrs[a]) for a in MODEL_ATTRS if attrs.get(a)), None)
    target = frontier_host(url) or frontier_host(host)
    if target is None and (host or url):
        return None  # it names its server, and that server isn't a frontier provider (self-hosted, a gateway, ...)
    if target is None:
        system = next((str(attrs[a]).lower() for a in PROVIDER_ATTRS if attrs.get(a)), None)
        provider = GENAI_PROVIDERS.get(system or "")
        if provider is None:
            return None
        target = (f"{provider.value} (gen_ai attribute)", provider)
    client = service or "unknown"
    return Hit(RuntimeKind.OTEL, client, service, target[0], target[1], model, at, evidence=name)


def _spans_of_export(export: dict[str, Any]):
    """(span, resource attributes) for each span of an OTLP ExportTraceServiceRequest."""
    def items(value) -> list:  # a list of objects; anything else in that place holds nothing readable
        return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []
    for rs in items(export.get("resourceSpans") or export.get("resource_spans")):
        res = rs.get("resource")
        resource = _attributes(res.get("attributes") if isinstance(res, dict) else None)
        for ss in items(rs.get("scopeSpans") or rs.get("scope_spans") or rs.get("instrumentationLibrarySpans")):
            for span in items(ss.get("spans")):
                yield span, resource


def parse_otel(name: str, data: bytes) -> tuple[list[Hit], ParseReport]:
    report = ParseReport(name, RuntimeKind.OTEL, "otlp-json")
    hits: list[Hit] = []
    text = data.decode("utf-8", errors="replace")
    documents: list[tuple[str, Any]] = []
    try:
        whole = json.loads(text)
        documents = [(text, d) for d in (whole if isinstance(whole, list) else [whole])]
        report.lines = 1
    except ValueError:
        for line in text.splitlines():
            if not line.strip():
                continue
            report.lines += 1
            try:
                documents.append((line, json.loads(line)))
            except ValueError:
                report.bad(line)
    flat = 0
    for raw, doc in documents:
        if not isinstance(doc, dict):
            report.bad(raw)
            continue
        if "resourceSpans" in doc or "resource_spans" in doc:
            for span, resource in _spans_of_export(doc):
                if not isinstance(span, dict):
                    report.bad(json.dumps(span)[:200])
                    continue
                report.parsed += 1
                service = resource.get("service.name")
                if service:
                    report.clients.add(str(service))
                hit = _span_hit(_attributes(span.get("attributes")), service and str(service),
                                _iso_from_nanos(span.get("startTimeUnixNano")), name)
                if hit:
                    hits.append(hit)
        elif "attributes" in doc or "traceId" in doc or "trace_id" in doc:
            flat += 1
            report.parsed += 1
            attrs = _attributes(doc.get("attributes"))
            resource = _attributes((doc.get("resource") or {}).get("attributes") if isinstance(doc.get("resource"), dict)
                                   and "attributes" in doc["resource"] else doc.get("resource"))
            service = next((str(src[k]) for src in (resource, doc, attrs) for k in SERVICE_KEYS if src.get(k)), None)
            if service:
                report.clients.add(service)
            at = _iso_from_nanos(doc.get("startTimeUnixNano")) or _iso(doc.get("start_time") or doc.get("timestamp")
                                                                        or doc.get("startTime"))
            hit = _span_hit(attrs, service, at, name)
            if hit:
                hits.append(hit)
        else:
            report.bad(raw)
    if flat:
        report.format = "jsonl-spans" if flat == report.parsed else "mixed"
    report.provider_hits = len(hits)
    if not hits and report.parsed:
        report.notes.append("no span reached a frontier provider")
    return hits, report


# --- service graph -------------------------------------------------------------------

_PROM = re.compile(r"^(?P<metric>[a-zA-Z_:][\w:]*)\{(?P<labels>[^}]*)\}\s+(?P<value>[-+0-9.eE]+|NaN)(\s+\d+)?\s*$")
_LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')


def parse_service_graph(name: str, data: bytes) -> tuple[list[Hit], ParseReport]:
    report = ParseReport(name, RuntimeKind.SERVICE_GRAPH, "prometheus-text")
    hits: list[Hit] = []
    for line in data.decode("utf-8", errors="replace").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        report.lines += 1
        m = _PROM.match(line.strip())
        if not m:
            report.bad(line)
            continue
        if not m.group("metric").endswith("service_graph_request_total"):
            continue
        labels = dict(_LABEL.findall(m.group("labels")))
        client, server = labels.get("client"), labels.get("server")
        try:
            value = float(m.group("value"))
        except ValueError:
            report.bad(line)
            continue
        if not client or not server or not math.isfinite(value):
            report.bad(line)
            continue
        report.parsed += 1
        report.clients.add(client)
        target = frontier_host(server)
        if target and value > 0:
            hits.append(Hit(RuntimeKind.SERVICE_GRAPH, client, client, target[0], target[1], None, None,
                            count=round(value), evidence=name))
    report.provider_hits = len(hits)
    return hits, report


# --- DNS -----------------------------------------------------------------------------

_COREDNS = re.compile(r'\[\w+\]\s+(?P<client>\[[0-9a-fA-F:.]+\]|[\d.]+|[0-9a-fA-F:]+):\d+\s+-\s+\d+\s+'
                      r'"(?P<qtype>\w+)\s+IN\s+(?P<name>\S+)\s')


def parse_dns(name: str, data: bytes, aliases: Aliases) -> tuple[list[Hit], ParseReport]:
    report = ParseReport(name, RuntimeKind.DNS, "unknown")
    hits: list[Hit] = []
    formats: set[str] = set()
    for line in data.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        report.lines += 1
        query, client, at = None, None, None
        if line.lstrip().startswith("{"):
            try:
                record = json.loads(line)
            except ValueError:
                report.bad(line)
                continue
            if not isinstance(record, dict):
                report.bad(line)
                continue
            query = record.get("query_name") or record.get("qname") or record.get("query")
            ids = record.get("srcids") if isinstance(record.get("srcids"), dict) else {}
            client = ids.get("instance") or record.get("srcaddr") or record.get("client") or record.get("client_ip") \
                or record.get("src_ip")
            at = _iso(record.get("query_timestamp") or record.get("timestamp"))
            formats.add("route53-resolver" if "query_name" in record else "json")
        elif m := _COREDNS.search(line):
            query, client = m.group("name"), _strip_port(m.group("client"))
            formats.add("coredns")
        elif re.match(r"^\s*\[(ERROR|WARNING|WARN|DEBUG)\]", line):
            continue  # CoreDNS's own diagnostics, not queries
        else:
            report.bad(line)
            continue
        if not query or not client:
            report.bad(line)
            continue
        report.parsed += 1
        client = str(client)
        report.clients.add(client)
        target = frontier_host(str(query))
        if target:
            hits.append(Hit(RuntimeKind.DNS, client, aliases.service_of(client), target[0], target[1], None, at,
                            evidence=name))
    report.format = "+".join(sorted(formats)) or "unknown"
    report.provider_hits = len(hits)
    return hits, report


# --- egress --------------------------------------------------------------------------

_SQUID = re.compile(r"^\s*(?P<ts>\d+(\.\d+)?)\s+\d+\s+(?P<client>\S+)\s+\S+/\d+\s+\d+\s+(?P<method>[A-Z]+)\s+(?P<url>\S+)")
EGRESS_HOST_KEYS = ("requested_server_name", "authority", ":authority", "x_forwarded_host", "host", "sni",
                    "server_name", "dest_host", "destination_host", "destination", "dest", "url", "upstream_host")
EGRESS_CLIENT_KEYS = ("source_workload", "pod", "pod_name", "workload", "service", "source_service",
                      "downstream_remote_address", "downstream_direct_remote_address", "client", "client_ip",
                      "src_ip", "source_ip", "src", "source")


def _upstream_cluster_host(value: Any) -> str | None:
    """Istio's upstream_cluster "outbound|443||api.openai.com" -> "api.openai.com"."""
    if isinstance(value, str) and value.count("|") == 3:
        return value.rsplit("|", 1)[-1] or None
    return None


def parse_egress(name: str, data: bytes, aliases: Aliases) -> tuple[list[Hit], ParseReport]:
    report = ParseReport(name, RuntimeKind.EGRESS, "unknown")
    hits: list[Hit] = []
    formats: set[str] = set()
    for line in data.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        report.lines += 1
        hosts: list[str] = []
        client, at = None, None
        if line.lstrip().startswith("{"):
            try:
                record = json.loads(line)
            except ValueError:
                report.bad(line)
                continue
            if not isinstance(record, dict):
                report.bad(line)
                continue
            hosts = [str(record[k]) for k in EGRESS_HOST_KEYS if record.get(k)]
            if cluster := _upstream_cluster_host(record.get("upstream_cluster")):
                hosts.insert(0, cluster)
            client = next((str(record[k]) for k in EGRESS_CLIENT_KEYS if record.get(k)), None)
            at = _iso(record.get("start_time") or record.get("timestamp") or record.get("time"))
            formats.add("envoy" if {"upstream_host", "upstream_cluster", "authority"} & set(record) else "json")
        elif m := _SQUID.match(line):
            url = m.group("url")
            hosts = [url if "://" in url else url.split("/", 1)[0]]
            client, at = m.group("client"), _iso(m.group("ts"))
            formats.add("squid")
        else:
            report.bad(line)
            continue
        if not hosts or not client:
            report.bad(line)
            continue
        report.parsed += 1
        client = _strip_port(client) if _ip_like(_strip_port(client)) else client
        report.clients.add(client)
        target = next((t for h in hosts if (t := frontier_host(h))), None)
        if target:
            hits.append(Hit(RuntimeKind.EGRESS, client, aliases.service_of(client), target[0], target[1], None, at,
                            evidence=name))
    report.format = "+".join(sorted(formats)) or "unknown"
    report.provider_hits = len(hits)
    return hits, report


# --- aggregation -----------------------------------------------------------------------

@dataclass
class Observation:
    """Hits of one kind, from one client, to one provider host."""
    kind: RuntimeKind
    client: str
    service: str | None
    provider: Provider
    host: str
    count: int = 0
    first_seen: str | None = None
    last_seen: str | None = None
    models: set[str] = field(default_factory=set)
    evidence: set[str] = field(default_factory=set)

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind.value, "client": self.client, "service": self.service,
                "attributed": self.service is not None, "provider": self.provider.value, "host": self.host,
                "count": self.count, "first_seen": self.first_seen, "last_seen": self.last_seen,
                "models": sorted(self.models), "evidence": sorted(self.evidence)}


def aggregate(hits: list[Hit]) -> list[Observation]:
    grouped: dict[tuple, Observation] = {}
    for h in hits:
        key = (h.kind, h.client, h.service, h.provider, h.host)
        o = grouped.get(key) or grouped.setdefault(key, Observation(h.kind, h.client, h.service, h.provider, h.host))
        o.count += h.count
        if h.at:
            o.first_seen = min(filter(None, (o.first_seen, h.at)))
            o.last_seen = max(filter(None, (o.last_seen, h.at)))
        if h.model:
            o.models.add(h.model)
        if h.evidence:
            o.evidence.add(h.evidence)
    return sorted(grouped.values(), key=lambda o: (o.service or "~", o.provider.value, o.kind.value, o.client))


def coverage(reports: list[ParseReport], aliases: Aliases) -> set[str]:
    """The services the runtime evidence covers at all: those it saw doing anything, provider or not."""
    covered: set[str] = set()
    for r in reports:
        for client in r.clients:
            service = client if r.kind in (RuntimeKind.OTEL, RuntimeKind.SERVICE_GRAPH) else aliases.service_of(client)
            if service:
                covered.add(service)
    return covered

