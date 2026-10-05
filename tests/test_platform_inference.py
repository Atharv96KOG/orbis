"""Tests for orbis.platform.inference: Discovery's model calls overlaid on the identity graph."""
import uuid

from orbis.detect.model import Layer
from orbis.platform.inference import endpoint_id, overlay
from orbis.platform.models import Detection, DetectionStatus

MODULE = {"id": "m1", "type": "source", "name": "apps/chat/src/llm_client.py",
          "properties": {"kind": "code_module", "path": "apps/chat/src/llm_client.py"}}
SERVICE = {"id": "s1", "type": "application", "name": "chat", "properties": {"kind": "service"}}
ENGINE = {"id": "s2", "type": "application", "name": "llm", "properties": {"kind": "service", "is_inference_node": True}}
REPO = {"id": "r1", "type": "source", "name": "orbis-test", "properties": {"kind": "repository"}}
ENTITIES = [MODULE, SERVICE, ENGINE, REPO]
RUNS = [{"source_entity": "s1", "relationship_type": "RUNS", "target_entity": "m1"}]


def detection(file, line, provider="openai", model="gpt-4.1", service="apps/chat", **kwargs):
    return Detection(id=uuid.uuid4(), project_id=uuid.uuid4(), stage_run_id=uuid.uuid4(), layer=Layer.CALL_SITE,
                     file=file, line=line, provider=provider, model=model, service=service,
                     evidence=["semgrep: py-openai-call"], confidence=0.9,
                     status=kwargs.pop("status", DetectionStatus.PROPOSED), **kwargs)


def test_a_call_site_becomes_an_endpoint_and_a_calls_edge_from_its_module():
    out = overlay(ENTITIES, RUNS, [detection("apps/chat/src/llm_client.py", 126)], "2026-10-02T00:00:00+00:00")
    [endpoint] = out["entities"]
    assert (endpoint["id"], endpoint["type"], endpoint["name"]) == (endpoint_id("openai"), "inference", "OpenAI API")
    assert endpoint["properties"] | {} == {"kind": "inference_endpoint", "provider": "openai", "frontier": True,
                                           "models": ["gpt-4.1"], "call_sites": 1, "used_as": ["Text generation"]}
    [edge] = out["relationships"]
    assert (edge["source_entity"], edge["relationship_type"], edge["target_entity"]) == ("m1", "CALLS", endpoint["id"])
    assert edge["evidence"][:3] == ["apps/chat/src/llm_client.py:126", "model gpt-4.1", "used as: Text generation"]
    assert edge["use"] == "Text generation" and out["inference"]["call_sites"][0]["use"] == "Text generation"
    # the path: the endpoint, the module that calls it, the service that runs it, and self-hosted serving
    assert out["inference"]["nodes"] == sorted(["inference:openai", "m1", "s1", "s2"])
    [site] = out["inference"]["call_sites"]
    assert (site["entity"], site["endpoint"], site["model"], site["frontier"]) == ("m1", "inference:openai", "gpt-4.1", True)


def test_a_call_with_no_module_hangs_off_its_service_or_the_repository():
    out = overlay(ENTITIES, RUNS, [detection("apps/chat/other.py", 3), detection("tools/x.py", 9, service="tools")])
    assert [r["source_entity"] for r in out["relationships"]] == ["s1", "r1"]
    assert out["entities"][0]["properties"]["call_sites"] == 2


def test_corrections_win_and_self_hosted_calls_get_their_own_endpoint():
    corrected = detection("apps/chat/src/llm_client.py", 126, correction={"model": "gpt-4.1-mini"},
                          status=DetectionStatus.CORRECTED)
    local = detection("apps/chat/src/llm_client.py", 140, provider="vllm", model="meta-llama/Llama-3.1-8B-Instruct")
    out = overlay(ENTITIES, RUNS, [corrected, local])
    by_id = {e["id"]: e for e in out["entities"]}
    assert by_id["inference:openai"]["properties"]["models"] == ["gpt-4.1-mini"]
    assert by_id["inference:vllm"]["name"] == "vLLM, self-hosted"
    assert by_id["inference:vllm"]["properties"]["frontier"] is False


def test_nothing_found_adds_nothing_but_self_hosted_serving():
    out = overlay(ENTITIES, RUNS, [])
    assert (out["entities"], out["relationships"], out["inference"]["call_sites"]) == ([], [], [])
    assert out["inference"]["nodes"] == ["s2"]
