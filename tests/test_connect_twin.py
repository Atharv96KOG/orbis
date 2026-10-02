"""Tests for orbis.connect.connectors.twin, against demo/sample_repo (the twin's own fixture)."""
from pathlib import Path

import pytest
from connect_fixtures import make_obs

from orbis.connect.connectors.twin import TwinConnector
from orbis.connect.models import (
    EntityType,
    RelationshipClass,
    RelationshipType,
    entity_id,
)
from orbis.connect.pipeline import run_connect

SAMPLE_REPO = Path(__file__).resolve().parent.parent / "demo" / "sample_repo"
REPO_URL = "https://github.com/acme/support-agent"


@pytest.fixture(scope="module")
def observations():
    return TwinConnector(SAMPLE_REPO, repository_url=REPO_URL).collect()


def by_id(observations):
    return {o.external_id: o for o in observations}


def test_services_and_code_modules(observations):
    obs = by_id(observations)
    inference = obs["service:inference-svc"]
    assert inference.entity_type == EntityType.APPLICATION
    assert inference.attributes["serving_engine"] == "vllm" and inference.attributes["is_inference_node"] is True
    main = obs["module:app/main.py"]
    assert main.entity_type == EntityType.SOURCE
    assert (main.attributes["language"], main.attributes["role_hint"]) == ("python", "llm_client")


def test_twin_edges_become_relationships(observations):
    api = by_id(observations)["service:support-api"]
    rels = {(r["relationship_type"], r["target"]): r for r in api.relationships}
    depends = rels[(RelationshipType.DEPENDS_ON, "service:inference-svc")]
    assert (depends["relationship_class"], depends["confidence"]) == (RelationshipClass.DECLARED, 1.0)
    runs = rels[(RelationshipType.RUNS, "module:app/main.py")]
    assert runs["confidence"] == 0.6  # the twin's own "medium": a heuristic name match


def test_repository_contains_everything_and_merges_with_the_github_repo(observations):
    github_repo = make_obs("github", "repo:301", entity_type=EntityType.SOURCE, provider_id=REPO_URL,
                           name="support-agent")
    result = run_connect([*observations, github_repo])
    assert result.unresolved == []
    repo = result.graph.nodes[entity_id(EntityType.SOURCE, "provider_id", REPO_URL)]
    assert repo["sources"] == ["github", "twin"]
    contained = {result.graph.nodes[v]["external_identities"]["twin"]
                 for _, v, d in result.graph.out_edges(entity_id(EntityType.SOURCE, "provider_id", REPO_URL), data=True)
                 if d["relationship_type"] == "CONTAINS"}
    assert {"service:support-api", "module:app/main.py"} <= contained


def test_without_a_repository_url_the_repo_stands_alone():
    obs = by_id(TwinConnector(SAMPLE_REPO).collect())
    assert "provider_id" not in obs["repository"].attributes
    assert obs["repository"].attributes["name"] == "sample_repo"


ECR = "767398067510.dkr.ecr.ap-south-1.amazonaws.com"
CHAT_ARN = "arn:aws:ecr:ap-south-1:767398067510:repository/team-chat"
AGENT_ARN = "arn:aws:ecr:ap-south-1:767398067510:repository/team/agent"


def kustomized_repo(root):
    deployment = ("apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: chat\nspec:\n  template:\n    spec:\n"
                  "      containers:\n        - name: chat\n          image: chat\n")
    daemonset = ("apiVersion: apps/v1\nkind: DaemonSet\nmetadata:\n  name: agent\nspec:\n  template:\n    spec:\n"
                 f"      containers:\n        - name: agent\n          image: {ECR}/team/agent:1.2\n")
    kustomization = ("apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nimages:\n"
                     f"  - name: chat\n    newName: {ECR}/team-chat\n    newTag: v1\n"
                     "  - name: other\n    newName: docker.io/library/nginx\n")
    for rel, text in (("k8s/base/chat.yaml", deployment), ("k8s/base/agent.yaml", daemonset),
                      ("k8s/overlays/dev/kustomization.yaml", kustomization)):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


def test_services_link_to_the_ecr_repository_their_image_comes_from(tmp_path):
    obs = by_id(TwinConnector(kustomized_repo(tmp_path)).collect())
    [chat_link] = [r for r in obs["service:chat"].relationships if r["relationship_type"] == RelationshipType.DEPLOYED_FROM]
    assert (chat_link["target"], chat_link["relationship_class"]) == (CHAT_ARN, RelationshipClass.DECLARED)
    assert chat_link["evidence"] == ["k8s/overlays/dev/kustomization.yaml: images[chat].newName"]
    [agent_link] = [r for r in obs["service:agent"].relationships if r["relationship_type"] == RelationshipType.DEPLOYED_FROM]
    assert agent_link["target"] == AGENT_ARN  # a DaemonSet, its image already an ECR URI (tag dropped)
    repo = obs[CHAT_ARN]
    assert repo.entity_type == EntityType.CONTAINER
    assert repo.attributes == {"kind": "image_repository", "name": "team-chat", "uri": f"{ECR}/team-chat", "arn": CHAT_ARN}
    assert not any("nginx" in ext for ext in obs)  # only ECR images have an identity to join


def test_an_image_repository_merges_with_what_aws_sees(tmp_path):
    aws_repo = make_obs("aws", CHAT_ARN, entity_type=EntityType.CONTAINER, arn=CHAT_ARN, name="team-chat")
    result = run_connect([*TwinConnector(kustomized_repo(tmp_path)).collect(), aws_repo])
    repo = result.graph.nodes[entity_id(EntityType.CONTAINER, "arn", CHAT_ARN)]
    assert repo["sources"] == ["aws", "twin"]
    assert any(d["relationship_type"] == "DEPLOYED_FROM" for *_, d in result.graph.in_edges(repo["id"], data=True))


def test_an_unreadable_kustomization_is_a_warning(tmp_path):
    (tmp_path / "kustomization.yaml").write_text("images: [unclosed\n")
    connector = TwinConnector(tmp_path)
    connector.collect()
    assert connector.warnings == ["kustomization.yaml: could not be read as YAML; skipped"]
