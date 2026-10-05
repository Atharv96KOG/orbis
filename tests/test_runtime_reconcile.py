"""Tests for orbis.runtime: code against traffic, per (service, provider), and the cost allocation check."""
import json
from pathlib import Path

import pytest

from orbis import runtime
from orbis.runtime import CodeFinding, normalize_service

D = Path(__file__).resolve().parent / "fixtures" / "runtime"


def files(*names):
    return [(n, (D / n).read_bytes()) for n in names]


def call(service, provider="openai", model="gpt-4o-mini", id_="d", layer="call_site"):
    return CodeFinding(id_, layer, provider, model, service, f"{service}/llm.py", 7)


@pytest.mark.parametrize("a, b", [
    ("services/checkout", "checkout-api"), ("checkout", "Checkout_Service"), ("apps/search/", "search-svc"),
    ("billing", "billing-worker"), ("ledger-api-server", "ledger"),
])
def test_one_service_two_names(a, b):
    assert normalize_service(a) == normalize_service(b) != ""


def test_every_status_and_its_sources():
    code = [call("services/checkout", id_="c1"), call("services/legacy", "anthropic", id_="c2"),
            call("reports", model="gpt-4.1", id_="c3"), call("reports", "azure_openai", None, "c4", layer="config")]
    out = runtime.analyze(code, otel=files("otlp.json", "spans.jsonl"), service_graph=files("service_graph.prom"),
                          dns=files("route53.jsonl", "coredns.log"), egress=files("envoy.jsonl", "squid.log"),
                          aliases=files("aliases.json"))
    edges = {(e["service"], e["provider"]): e for e in out["edges"]}
    checkout = edges[("services/checkout", "openai")]
    assert checkout["status"] == "matched"
    assert checkout["sources"] == ["static", "runtime:dns", "runtime:egress", "runtime:otel"]
    assert checkout["call_sites"] == ["c1"] and checkout["runtime_names"] == ["checkout-api"]
    assert checkout["runtime_count"] == 3 and "gpt-4o-mini-2024-07-18" in checkout["models"]
    assert checkout["evidence"][0] == "static: services/checkout/llm.py:7 (gpt-4o-mini)"

    # traffic the code scan can't see, including a provider the code's own service doesn't call in code
    assert edges[("services/checkout", "anthropic")]["status"] == "traffic_no_code"
    assert edges[("search-api", "openai")]["sources"] == ["runtime:service_graph"]
    assert edges[("recommender", "openai")]["status"] == "traffic_no_code"
    # in code, and the evidence covers the service (reports emits spans) but shows no Azure call
    assert edges[("reports", "azure_openai")]["status"] == "in_code_no_traffic"
    assert edges[("reports", "azure_openai")]["sources"] == ["iac"]
    # in code, and nothing in the evidence covers the service: no claim either way
    assert edges[("services/legacy", "anthropic")]["status"] == "not_covered"

    summary = out["summary"]
    assert (summary["matched"], summary["traffic_no_code"], summary["in_code_no_traffic"], summary["not_covered"]) \
        == (2, 5, 1, 1)
    assert summary["unallocated_frontier_services"] is None and summary["cost_allocation"] is False
    assert [c["client"] for c in out["findings"]["unattributed_clients"]] == ["10.0.2.40", "fd00::5"]
    assert out["notes"][0].startswith("Neither 'in code but no traffic' nor 'traffic but no code' is a bug")
    assert any("lookups, not requests" in n for n in out["notes"])
    assert [e["name"] for e in out["evidence"]] == ["otlp.json", "spans.jsonl", "service_graph.prom", "route53.jsonl",
                                                    "coredns.log", "envoy.jsonl", "squid.log"]


def test_without_runtime_evidence_no_traffic_is_never_claimed():
    out = runtime.analyze([call("services/checkout"), call("services/checkout", layer="dependency")])
    assert [(e["service"], e["status"], e["sources"]) for e in out["edges"]] == [
        ("services/checkout", "no_runtime_evidence", ["static"])]  # a dependency alone isn't an edge
    assert out["runtime_evidence"] is False and out["summary"]["in_code_no_traffic"] == 0


def test_self_hosted_calls_are_not_edges():
    out = runtime.analyze([call("chat", "vllm", "meta-llama/Llama-3.1-8B-Instruct")], otel=files("otlp.json"))
    assert ("chat", "vllm") not in {(e["service"], e["provider"]) for e in out["edges"]}
    assert not any(e["service"] == "support-bot" for e in out["edges"])


def test_the_cost_allocation_names_the_services_nobody_is_charged_for():
    code = [call("services/checkout"), call("services/legacy", "anthropic")]
    out = runtime.analyze(code, otel=files("otlp.json"), service_graph=files("service_graph.prom"),
                          egress=files("envoy.jsonl"), aliases=files("aliases.json"),
                          cost_allocation=files("allocation.json"))
    allocated = {e["service"]: e["allocated"] for e in out["edges"]}
    assert allocated["services/checkout"] is True        # "checkout-api" in the allocation, the same service
    assert allocated["search-api"] is True               # allocated as services/search, its alias
    assert [u["service"] for u in out["findings"]["unallocated"]] == ["ledger", "recommender", "services/legacy"]
    legacy = next(u for u in out["findings"]["unallocated"] if u["service"] == "services/legacy")
    assert legacy == {"service": "services/legacy", "providers": ["anthropic"], "call_sites": 1, "runtime_count": 0}
    assert out["summary"]["unallocated_frontier_services"] == 3 and out["summary"]["cost_allocation"] is True


def test_a_plain_list_allocation_and_bad_json_evidence():
    out = runtime.analyze([call("checkout")], cost_allocation=[("a.json", json.dumps(["checkout-api"]).encode())],
                          aliases=[("bad.json", b"{not json")])
    assert out["edges"][0]["allocated"] is True
    assert any("service aliases bad.json isn't JSON" in n for n in out["notes"])


def test_an_empty_document_has_every_section():
    empty = runtime.empty()
    assert set(empty) == {"version", "runtime_evidence", "evidence", "observations", "covered_services", "edges",
                          "findings", "summary", "notes"}
    assert set(empty["findings"]) == {"matched", "in_code_no_traffic", "traffic_no_code", "not_covered",
                                      "no_runtime_evidence", "unallocated", "unattributed_clients"}
