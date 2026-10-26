"""Tests for orbis.platform.inference: Discovery's model calls overlaid on the System Graph."""
import uuid

from orbis.detect.model import Layer
from orbis.platform.inference import endpoint_id, overlay
from orbis.platform.models import Detection, DetectionStatus

COMPONENT = {"id": "c1", "type": "application", "name": "shop/apps/chat",
             "properties": {"kind": "component", "path": "shop/apps/chat", "repository": "shop"}}
WORKLOAD = {"id": "w1", "type": "application", "name": "chat",
            "properties": {"kind": "workload", "file": "shop/deploy/chat.yaml", "line": 1, "end_line": 30}}
ENGINE = {"id": "w2", "type": "application", "name": "llm",
          "properties": {"kind": "workload", "file": "shop/deploy/llm.yaml", "line": 1, "end_line": 20,
                         "is_inference_node": True}}
REPO = {"id": "r1", "type": "source", "name": "shop", "properties": {"kind": "repository", "path": "shop"}}
ENTITIES = [COMPONENT, WORKLOAD, ENGINE, REPO]
RUNS = [{"source_entity": "w1", "relationship_type": "RUNS", "target_entity": "c1"}]


def detection(file, line, provider="openai", model="gpt-4.1", service="shop/apps/chat", **kwargs):
    return Detection(id=uuid.uuid4(), project_id=uuid.uuid4(), stage_run_id=uuid.uuid4(), layer=Layer.CALL_SITE,
                     file=file, line=line, provider=provider, model=model, service=service,
                     evidence=["semgrep: py-openai-call"], confidence=0.9,
                     status=kwargs.pop("status", DetectionStatus.PROPOSED), **kwargs)


def test_a_call_site_becomes_an_endpoint_and_a_calls_edge_from_its_component():
    out = overlay(ENTITIES, RUNS, [detection("shop/apps/chat/src/llm_client.py", 126)], "2026-10-02T00:00:00+00:00")
    [endpoint] = out["entities"]
    assert (endpoint["id"], endpoint["type"], endpoint["name"]) == (endpoint_id("openai"), "inference", "OpenAI API")
    assert endpoint["properties"] | {} == {"kind": "inference_endpoint", "provider": "openai", "frontier": True,
                                           "models": ["gpt-4.1"], "call_sites": 1, "used_as": ["Text generation"]}
    [edge] = out["relationships"]
    assert (edge["source_entity"], edge["relationship_type"], edge["target_entity"]) == ("c1", "CALLS", endpoint["id"])
    assert edge["evidence"][:3] == ["shop/apps/chat/src/llm_client.py:126", "model gpt-4.1", "used as: Text generation"]
    assert edge["use"] == "Text generation" and out["inference"]["call_sites"][0]["use"] == "Text generation"
    # the path: the endpoint, the component that calls it, the workload that runs it, and self-hosted serving
    assert out["inference"]["nodes"] == sorted(["inference:openai", "c1", "w1", "w2"])
    [site] = out["inference"]["call_sites"]
    assert (site["entity"], site["endpoint"], site["model"], site["frontier"]) == ("c1", "inference:openai", "gpt-4.1", True)


def test_a_call_outside_any_component_hangs_off_the_repository_holding_it_or_nothing():
    out = overlay(ENTITIES, RUNS, [detection("shop/tools/x.py", 9, service="shop"),
                                   detection("elsewhere/x.py", 3, service="elsewhere")])
    assert [r["source_entity"] for r in out["relationships"]] == ["r1"]  # no graph entity holds elsewhere/
    assert out["entities"][0]["properties"]["call_sites"] == 2
    assert [s["entity"] for s in out["inference"]["call_sites"]] == ["r1", None]


def test_corrections_win_and_self_hosted_calls_get_their_own_endpoint():
    corrected = detection("shop/apps/chat/src/llm_client.py", 126, correction={"model": "gpt-4.1-mini"},
                          status=DetectionStatus.CORRECTED)
    local = detection("shop/apps/chat/src/llm_client.py", 140, provider="vllm", model="meta-llama/Llama-3.1-8B-Instruct")
    out = overlay(ENTITIES, RUNS, [corrected, local])
    by_id = {e["id"]: e for e in out["entities"]}
    assert by_id["inference:openai"]["properties"]["models"] == ["gpt-4.1-mini"]
    assert by_id["inference:vllm"]["name"] == "vLLM, self-hosted"
    assert by_id["inference:vllm"]["properties"]["frontier"] is False


def test_nothing_found_adds_nothing_but_self_hosted_serving():
    out = overlay(ENTITIES, RUNS, [])
    assert (out["entities"], out["relationships"], out["inference"]["call_sites"]) == ([], [], [])
    assert out["inference"]["nodes"] == ["w2"]


TF = "terraform:infra/aws"
CLUSTER = {"id": "eks", "type": "infrastructure", "name": "eks", "sources": [TF],
           "properties": {"kind": "module", "address": "module.eks", "name": "eks", "module_path": "", "file": "main.tf",
                          "line": 69}}
POLICY = {"id": "pol", "type": "infrastructure", "name": "app", "sources": [TF],
          "properties": {"kind": "resource", "address": "module.iam.aws_iam_policy.app", "module_path": "module.iam",
                         "file": "modules/iam/main.tf", "line": 270}}
ROLE = {"id": "role", "type": "identity", "name": "app", "sources": [TF],
        "properties": {"kind": "resource", "address": "module.iam.aws_iam_role.app", "module_path": "module.iam",
                       "file": "modules/iam/main.tf", "line": 300}}
VALUES = {"id": "r2", "type": "source", "name": "values", "properties": {"kind": "repository", "path": "values"}}


def config(file, line, provider="openai", model="gpt-4o", service="values"):
    d = detection(file, line, provider=provider, model=model, service=service)
    d.layer, d.evidence = Layer.CONFIG, [f"config: {model}"]
    return d


def test_configured_inference_hangs_off_the_entity_whose_file_and_line_declare_it():
    # an IAM grant is held by the Terraform block that encloses it; a workload's env by that workload; a Helm values
    # file by the repository it's in -- never by a cluster it might run on. One edge per holder, however many
    found = [config("infra/aws/modules/iam/main.tf", 288, "bedrock", None, service="infra/aws"),
             config("values/services.yaml", 46), config("values/agents/a.yaml", 90),
             config("values/services.yaml", 43, model="text-embedding-3-small"),
             config("shop/deploy/chat.yaml", 12, service="shop")]
    out = overlay([CLUSTER, POLICY, ROLE, VALUES, *ENTITIES], RUNS, [], configured=found)
    edges = {(r["source_entity"], r["target_entity"]): r for r in out["relationships"]}
    assert set(edges) == {("pol", "inference:bedrock"), ("r2", "inference:openai"), ("w1", "inference:openai")}
    values = edges[("r2", "inference:openai")]
    assert (values["relationship_type"], values["source"], values["settings"]) == ("CALLS", "discovery:config", 3)
    assert values["models"] == ["gpt-4o", "text-embedding-3-small"]
    assert values["evidence"][0] == "the repository holding this file"
    assert edges[("w1", "inference:openai")]["evidence"][0] == "the workload this line defines"
    assert "eks" not in out["inference"]["nodes"]


def test_configured_inference_with_nowhere_to_hang_adds_no_edge():
    out = overlay([POLICY], [], [], configured=[config("values/services.yaml", 46),
                                                config("other/root/main.tf", 3, "bedrock", None)])
    assert out["relationships"] == [] and out["inference"]["nodes"] == []
