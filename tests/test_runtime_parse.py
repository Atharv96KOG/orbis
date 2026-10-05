"""Tests for orbis.runtime.parse: runtime evidence of who calls which frontier provider."""
import json
from pathlib import Path

import pytest

from orbis.detect.model import Provider
from orbis.runtime.parse import (
    Aliases,
    RuntimeKind,
    aggregate,
    coverage,
    frontier_host,
    parse_dns,
    parse_egress,
    parse_otel,
    parse_service_graph,
)

D = Path(__file__).resolve().parent / "fixtures" / "runtime"


def read(name: str) -> bytes:
    return (D / name).read_bytes()


ALIASES = Aliases([json.loads(read("aliases.json"))])


# --- hosts ----------------------------------------------------------------------------

@pytest.mark.parametrize("value, expected", [
    ("api.openai.com", ("api.openai.com", Provider.OPENAI)),
    ("api.openai.com.", ("api.openai.com", Provider.OPENAI)),            # DNS's trailing dot
    ("api.anthropic.com:443", ("api.anthropic.com", Provider.ANTHROPIC)),
    ("https://eastus.openai.azure.com/openai/deployments/x", ("eastus.openai.azure.com", Provider.AZURE_OPENAI)),
    ("bedrock-runtime.eu-west-1.amazonaws.com", ("bedrock-runtime.eu-west-1.amazonaws.com", Provider.BEDROCK)),
    ("generativelanguage.googleapis.com", ("generativelanguage.googleapis.com", Provider.GOOGLE)),
    ("vllm.default.svc.cluster.local", None),                            # self-hosted
    ("openrouter.ai", None),                                             # a gateway, not a frontier provider
    ("api.openai.com.evil.example", None),
    ("", None),
])
def test_only_frontier_provider_hosts_count(value, expected):
    assert frontier_host(value) == expected


# --- OTel -----------------------------------------------------------------------------

def test_otlp_json_client_and_genai_spans_are_attributed_to_their_service():
    hits, report = parse_otel("otlp.json", read("otlp.json"))
    assert (report.format, report.parsed, report.malformed, report.provider_hits) == ("otlp-json", 4, 0, 2)
    assert [(h.service, h.provider, h.host, h.model) for h in hits] == [
        ("checkout-api", Provider.OPENAI, "api.openai.com", "gpt-4o-mini-2024-07-18"),   # response model wins
        ("checkout-api", Provider.ANTHROPIC, "api.anthropic.com", None),                  # a bare HTTP client span
    ]
    assert hits[0].at == "2026-09-21T14:13:20+00:00"
    # the OpenAI SDK pointed at vLLM says gen_ai.system=openai, but its server is self-hosted: not a frontier call
    assert not any(h.service == "support-bot" for h in hits)
    assert report.clients == {"checkout-api", "support-bot", "reports"}  # coverage counts services that called nothing


def test_flat_jsonl_spans_read_old_and_new_attribute_names_and_skip_bad_lines():
    hits, report = parse_otel("spans.jsonl", read("spans.jsonl"))
    assert (report.format, report.lines, report.parsed, report.malformed) == ("jsonl-spans", 4, 3, 1)
    assert report.examples == ["this line is not json"]
    assert [(h.service, h.provider, h.model) for h in hits] == [
        ("billing-worker", Provider.ANTHROPIC, "claude-3-5-haiku-20241022"),  # gen_ai.system (the old name)
        ("reports", Provider.OPENAI, "gpt-4.1"),                              # OpenLLMetry's llm.vendor, any case
    ]


def test_an_otlp_collector_file_export_has_one_request_per_line():
    line = json.dumps(json.loads(read("otlp.json")))
    hits, report = parse_otel("export.jsonl", f"{line}\n{line}\n".encode())
    assert (report.lines, report.parsed, len(hits)) == (2, 8, 4)


def test_nothing_reaching_a_provider_is_said_so():
    span = {"traceId": "t", "attributes": {"http.url": "http://orders.internal/x"}, "service_name": "orders"}
    hits, report = parse_otel("quiet.jsonl", json.dumps(span).encode())
    assert hits == [] and report.notes == ["no span reached a frontier provider"]


# --- service graph --------------------------------------------------------------------

def test_service_graph_edges_to_providers_carry_their_request_counts():
    hits, report = parse_service_graph("sg.prom", read("service_graph.prom"))
    assert [(h.client, h.provider, h.count) for h in hits] == [("search-api", Provider.OPENAI, 1520)]
    assert (report.parsed, report.malformed, report.examples) == (3, 1, ["garbage{"])
    assert report.clients == {"search-api", "checkout-api"}  # a zero-count edge still shows the service is covered


# --- DNS ------------------------------------------------------------------------------

def test_route53_resolver_logs_attribute_by_instance_then_address():
    hits, report = parse_dns("r53.jsonl", read("route53.jsonl"), ALIASES)
    assert report.format == "route53-resolver" and (report.parsed, report.malformed) == (3, 1)
    assert [(h.client, h.service, h.provider) for h in hits] == [
        ("i-0abc12345def67890", "checkout-api", Provider.OPENAI),
        ("10.0.2.40", None, Provider.BEDROCK),  # no alias for the address: unattributed, not dropped
    ]
    assert hits[0].at == "2026-09-30T10:01:02+00:00"


def test_coredns_query_lines_with_ipv4_and_ipv6_clients():
    hits, report = parse_dns("coredns.log", read("coredns.log"), ALIASES)
    assert report.format == "coredns" and (report.parsed, report.malformed) == (4, 0)  # its [ERROR] lines aren't queries
    assert [(h.client, h.service, h.host) for h in hits] == [
        ("10.244.1.17", "billing-worker", "api.anthropic.com"), ("10.244.1.17", "billing-worker", "api.anthropic.com"),
        ("fd00::5", None, "api.openai.com")]


# --- egress ---------------------------------------------------------------------------

def test_envoy_logs_use_the_istio_cluster_or_sni_and_name_the_workload():
    hits, report = parse_egress("envoy.jsonl", read("envoy.jsonl"), ALIASES)
    assert (report.parsed, report.malformed) == (3, 0)
    assert [(h.client, h.service, h.provider, h.host) for h in hits] == [
        ("recommender-6f9c8d7b4d-qk2lp", "recommender", Provider.OPENAI, "api.openai.com"),  # pod -> deployment
        ("10.244.7.7", "ledger", Provider.AZURE_OPENAI, "eastus-prod.openai.azure.com"),      # an alias prefix
    ]


def test_squid_connect_lines():
    hits, report = parse_egress("squid.log", read("squid.log"), ALIASES)
    assert [(h.client, h.service, h.host) for h in hits] == [("10.0.1.12", "checkout-api", "api.openai.com")]
    assert (report.parsed, report.malformed, report.format) == (2, 1, "squid")


@pytest.mark.parametrize("parser", [parse_dns, parse_egress])
def test_binary_garbage_never_raises(parser):
    hits, report = parser("junk.bin", bytes(range(256)) * 4 + b"\n{\n[]\n", ALIASES)
    assert hits == [] and report.malformed >= 2


# --- attribution and aggregation ------------------------------------------------------

@pytest.mark.parametrize("client, service", [
    ("10.0.1.12", "checkout-api"), ("10.0.9.9", None), ("i-0abc12345def67890", "checkout-api"),
    ("i-0fff00000000aaaaa", None), ("checkout-api-7d9f8c6b5-x2x9q", "checkout-api"), ("redis-0", "redis"),
    ("web-store", "web-store"), ("ip-10-0-1-12.ec2.internal", None), ("10.244.7.200", "ledger"),
])
def test_clients_map_to_services(client, service):
    assert ALIASES.service_of(client) == service


def test_aggregation_counts_and_spans_time():
    hits, _ = parse_dns("coredns.log", read("coredns.log"), ALIASES)
    observations = aggregate(hits)
    first = next(o for o in observations if o.service == "billing-worker")
    assert (first.kind, first.count, first.evidence) == (RuntimeKind.DNS, 2, {"coredns.log"})
    reports = [parse_dns("coredns.log", read("coredns.log"), ALIASES)[1]]
    assert coverage(reports, ALIASES) == {"billing-worker"}  # 10.244.1.30 and fd00::5 have no alias


@pytest.mark.parametrize("value", ["1700000000.123", 1700000000, 1700000000123, 1700000000123456, 1700000000123456789])
def test_epoch_timestamps_in_any_unit_land_in_the_right_year(value):
    from orbis.runtime.parse import _iso
    assert _iso(value).startswith("2023-11-14T22:13:20")


def test_profiling_and_the_runtime_layer_match_service_names_the_same_way():
    from orbis.runtime.reconcile import normalize_service
    from orbis.traffic.fingerprint import service_key
    for name in ("services/checkout-api", "checkout-api-svc", "checkout-deployment", "Checkout_svc", "billing"):
        assert service_key(name) == normalize_service(name)


def test_short_replicaset_hashes_still_resolve_to_the_deployment():
    from orbis.runtime.parse import Aliases
    assert Aliases().service_of("billing-worker-5c7d9-abcde") == "billing-worker"
    assert Aliases().service_of("chatbot-7d9f8c6b5-x2x9q") == "chatbot"
