"""Tests for orbis.connect.connectors.repository and Terraform root discovery: what repositories declare, and only
what they declare."""
from pathlib import Path

from orbis.connect.connectors.repository import RepositoryConnector
from orbis.connect.connectors.terraform import TerraformConnector, find_roots
from orbis.connect.pipeline import run_connect

SAMPLE = Path(__file__).resolve().parent / "fixtures" / "repositories" / "support-app"

COMPOSE = """\
services:
  api:
    build: ./api
    image: 123456789012.dkr.ecr.us-east-1.amazonaws.com/shop/api:1.4
    depends_on: [db]
    environment:
      LLM_URL: http://llm:8000/v1
      DB_PASSWORD: http://db:5432
      HOMEPAGE: https://example.com
  db:
    image: postgres:16
  llm:
    image: vllm/vllm-openai:v0.6.3
    deploy:
      replicas: 2
"""


def write(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


def graph(workspace: Path, repositories: dict[str, str | None]):
    observations = RepositoryConnector(workspace, repositories).collect()
    g = run_connect(observations).graph
    names = {n: d["name"] for n, d in g.nodes(data=True)}
    edges = {(names[u], d["relationship_type"].value, names[v]): d for u, v, d in g.edges(data=True)}
    return g, names, edges


def test_compose_services_their_dependencies_and_the_code_they_build(tmp_path):
    write(tmp_path, {"shop/docker-compose.yml": COMPOSE, "shop/api/Dockerfile": "FROM python:3.12-slim\n",
                     "shop/api/pyproject.toml": "[project]\nname = 'api'\n"})
    g, _, edges = graph(tmp_path, {"shop": "https://github.com/acme/shop"})
    entities = {(d["properties"]["kind"], d["name"]): d["properties"] for _, d in g.nodes(data=True)}
    assert entities[("repository", "shop")]["provider_id"] == "https://github.com/acme/shop"
    assert entities[("component", "shop/api")]["markers"] == ["shop/api/Dockerfile", "shop/api/pyproject.toml"]
    assert entities[("component", "shop/api")]["base_image"] == "python:3.12-slim"
    assert (entities[("workload", "llm")]["serving_engine"], entities[("workload", "llm")]["replicas"]) == ("vllm", 2)
    assert entities[("image_repository", "shop/api")]["arn"] == "arn:aws:ecr:us-east-1:123456789012:repository/shop/api"

    assert edges[("api", "DEPENDS_ON", "db")]["evidence"][-1] == "shop/docker-compose.yml:5 depends_on db"
    assert edges[("api", "DEPENDS_ON", "llm")]["evidence"][-1] == "shop/docker-compose.yml:7 LLM_URL names host llm"
    assert edges[("api", "RUNS", "shop/api")]["evidence"][-1] == "shop/docker-compose.yml:3 build: shop/api"
    assert ("shop", "CONTAINS", "api") in edges and ("shop", "CONTAINS", "shop/api") in edges
    # the ECR repository the image comes from, with the ARN AWS and Terraform know it by
    ecr = edges[("api", "DEPLOYED_FROM", "shop/api")]
    assert ecr["evidence"][-1] == "shop/docker-compose.yml:4 image"
    # a secret's value is never read, and a URL naming no workload links nothing
    assert len([e for e in edges if e[1] == "DEPENDS_ON"]) == 2


def test_kubernetes_workloads_are_reached_through_the_services_that_select_them(tmp_path):
    g, _, edges = graph(SAMPLE.parent, {"support-app": None})
    assert edges[("support-api", "DEPENDS_ON", "inference-svc")]["evidence"][-1] == (
        "support-app/k8s/deployment.yaml:19 LLM_ENDPOINT names host inference-svc")
    assert edges[("support-api", "DEPENDS_ON", "orders-db")]["evidence"][-1] == (
        "support-app/k8s/deployment.yaml:21 DATABASE_URL names host orders-db")
    inference = next(d for _, d in g.nodes(data=True) if d["name"] == "inference-svc")
    assert inference["properties"]["is_inference_node"] is True and inference["properties"]["gpu_count"] == 1

    write(tmp_path, {"app/k8s/api.yaml": """\
apiVersion: apps/v1
kind: Deployment
metadata: {name: api}
spec:
  template:
    metadata: {labels: {app: api}}
    spec:
      containers:
        - name: api
          env: [{name: BACKEND, value: "http://model.serving.svc.cluster.local"}]
---
apiVersion: apps/v1
kind: StatefulSet
metadata: {name: model-server}
spec:
  template:
    metadata: {labels: {app: model, tier: gpu}}
    spec:
      containers: [{name: m, image: "ghcr.io/huggingface/text-generation-inference:2.4"}]
---
apiVersion: v1
kind: Service
metadata: {name: model}
spec: {selector: {app: model}}
"""})
    _, _, edges = graph(tmp_path, {"app": None})
    assert edges[("api", "DEPENDS_ON", "model-server")]["evidence"][-1] == "app/k8s/api.yaml:10 BACKEND names host model"


def test_a_name_more_than_one_workload_has_links_nothing(tmp_path):
    deployment = "apiVersion: apps/v1\nkind: Deployment\nmetadata: {{name: {name}}}\nspec:\n  template:\n    spec:\n" \
                 "      containers: [{{name: c, env: [{{name: TARGET, value: '{target}'}}]}}]\n"
    write(tmp_path, {"a/k8s/worker.yaml": deployment.format(name="worker", target="none"),
                     "b/k8s/worker.yaml": deployment.format(name="worker", target="none"),
                     "c/k8s/caller.yaml": deployment.format(name="caller", target="http://worker:80")})
    g, _, edges = graph(tmp_path, {"a": None, "b": None, "c": None})
    assert not [e for e in edges if e[1] == "DEPENDS_ON"]
    assert sum(1 for _, d in g.nodes(data=True) if d["name"] == "worker") == 2  # two workloads, never merged


def test_helm_templates_and_unreadable_yaml_declare_nothing(tmp_path):
    write(tmp_path, {"chart/Chart.yaml": "name: shop\n",
                     "chart/templates/deploy.yaml": "kind: Deployment\nmetadata:\n  name: {{ .Release.Name }}\n",
                     "chart/values.yaml": "image: {repository: nginx}\n",
                     "chart/broken.yaml": "kind: Deployment\n  bad: [indent\n"})
    connector = RepositoryConnector(tmp_path, {"chart": None})
    observations = connector.collect()
    assert not [o for o in observations if o.attributes.get("kind") == "workload"]
    assert connector.warnings == ["chart/broken.yaml: not readable as YAML; skipped"]


def test_terraform_roots_are_the_directories_no_other_uses_as_a_module(tmp_path):
    write(tmp_path, {"aws/main.tf": 'module "net" {\n  source = "../modules/net"\n}\n',
                     "aws/bootstrap/main.tf": 'resource "aws_s3_bucket" "state" {}\n',
                     "modules/net/main.tf": 'resource "aws_vpc" "main" {}\n',
                     ".terraform/modules/x/main.tf": 'resource "aws_vpc" "vendored" {}\n'})
    assert find_roots(tmp_path) == [(tmp_path / "aws").resolve(), (tmp_path / "aws" / "bootstrap").resolve()]


def test_a_module_source_outside_the_repository_is_not_read(tmp_path):
    write(tmp_path, {"repo/infra/main.tf": 'module "x" {\n  source = "../../outside"\n}\n',
                     "outside/main.tf": 'resource "aws_vpc" "leaked" {}\n'})
    connector = TerraformConnector(tmp_path / "repo" / "infra", boundary=tmp_path / "repo")
    addresses = {o.external_id for o in connector.collect()}
    assert "module.x.aws_vpc.leaked" not in addresses and "module.x" in addresses
    assert connector.warnings == ["main.tf:1: module.x's source is outside the repository; not read"]
