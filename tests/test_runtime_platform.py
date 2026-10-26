"""The runtime layer in the platform: evidence pinned by Discovered, runtime.json, the API, the graph."""
import json
import shutil
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from platform_fixtures import KEY
from test_platform_discovery import bare_repo

from orbis.platform import jobs, sources
from orbis.platform.app import create_app
from orbis.platform.db import Base, make_engine
from orbis.platform.inference import overlay
from orbis.platform.models import Detection, StageRun
from orbis.platform.settings import Settings
from orbis.runtime import analyze

HERE = Path(__file__).resolve().parent
REPO = HERE / "fixtures" / "detect" / "py-openai-chatbot" / "repo"
RUNTIME = HERE / "fixtures" / "runtime"
needs_semgrep = pytest.mark.skipif(shutil.which("semgrep") is None, reason="semgrep isn't installed")

# the chatbot's code calls OpenAI; its traces show that, and an Anthropic call from a service with no code here
TRACES = "\n".join(json.dumps(s) for s in [
    {"traceId": "a", "service_name": "chatbot", "attributes": {"server.address": "api.openai.com",
                                                               "gen_ai.request.model": "gpt-4o-mini"}},
    {"traceId": "b", "service_name": "ghost-worker", "attributes": {"url.full": "https://api.anthropic.com/v1/messages"}},
]).encode()
ALLOCATION = json.dumps({"services": ["chatbot"]}).encode()
PLAN = (RUNTIME / "terraform_plan.json").read_bytes()


def connect_repository(client, project_id, tmp_path) -> None:
    url, _ = bare_repo(tmp_path, REPO)
    response = client.post(f"/api/projects/{project_id}/sources/git",
                           json={"url": url, "token": "glpat-test", "name": "chatbot"})
    assert response.status_code == 201, response.text


@pytest.fixture
def platform(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'orbis.db'}"
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    settings = Settings(database_url=url, object_store=str(tmp_path / "objects"), credential_keys=(KEY,),
                        session_secret="s", worker="off", scan_dir=str(tmp_path / "scans"))
    (tmp_path / "scans").mkdir()
    app = create_app(settings)
    monkeypatch.setitem(sources._config, "github_app", None)
    monkeypatch.setitem(sources._config, "allow_file_urls", True)
    with TestClient(app) as client:
        client.get("/auth/login/github")
        client.app_state = app.state
        yield client


def run_jobs(client) -> None:
    worker = jobs.Worker(client.app_state.sessions, store=client.app_state.store, worker_id="test")
    while worker.run_one():
        pass


def put_evidence(client, project_id, kind, name, data):
    response = client.put(f"/api/projects/{project_id}/evidence/{kind}", params={"name": name}, content=data)
    assert response.status_code == 201, response.text
    return response.json()


def test_before_any_run_the_runtime_view_is_empty(platform):
    project_id = platform.post("/api/projects", json={"name": "chatbot"}).json()["id"]
    view = platform.get(f"/api/projects/{project_id}/runtime").json()
    assert view["run"] is None and view["edges"] == [] and view["runtime_evidence"] is False


@needs_semgrep
def test_discovered_pins_runtime_evidence_and_reconciles_it(platform, tmp_path):
    project_id = platform.post("/api/projects", json={"name": "chatbot"}).json()["id"]
    connect_repository(platform, project_id, tmp_path)
    traces = put_evidence(platform, project_id, "otel_traces", "traces.jsonl", TRACES)
    allocation = put_evidence(platform, project_id, "cost_allocation", "allocation.json", ALLOCATION)
    plan = put_evidence(platform, project_id, "terraform_json", "plan.json", PLAN)
    put_evidence(platform, project_id, "gateway_logs", "litellm.jsonl", b"{}")  # Profiled's, not pinned here

    started = platform.post(f"/api/projects/{project_id}/stages/discovered/runs", json={}).json()["run"]
    assert {i for i in started["inputs"]["snapshot_ids"] if not i.startswith("repo:")} == {
        f"evidence:{e['id']}" for e in (traces, allocation, plan)}
    run_jobs(platform)

    with platform.app_state.sessions() as s:
        run = s.get(StageRun, uuid.UUID(started["id"]))
        assert run.status.value == "succeeded", run.error
        assert run.artifacts[2].endswith("/runtime.json")
        headline = {k: (v.amount, v.unit, v.method.value, v.confidence_tier.value) for k, v in run.headline.items()}
        planned = s.query(Detection).filter(Detection.stage_run_id == run.id, Detection.file == "evidence/plan.json")
        assert {d.service for d in planned} >= {"summarizer", "ranker"}  # Terraform evidence becomes detections
    assert headline["traffic_without_code"] == (1, "services", "measured", "T1_profiled")
    assert headline["in_code_without_traffic"][0] == 0
    assert headline["unallocated_frontier_services"][0] == 1

    view = platform.get(f"/api/projects/{project_id}/runtime").json()
    assert view["run"]["id"] == started["id"]
    edges = {(e["service"], e["provider"]): e for e in view["edges"]}
    assert edges[("chatbot", "openai")]["status"] == "matched"
    assert edges[("chatbot", "openai")]["sources"] == ["static", "runtime:otel"]
    assert edges[("ghost-worker", "anthropic")]["status"] == "traffic_no_code"
    assert [u["service"] for u in view["findings"]["unallocated"]] == ["ghost-worker"]


def test_inference_draws_runtime_edges_as_observed():
    service = {"id": "s1", "type": "application", "name": "checkout-api", "properties": {"kind": "workload"}}
    repo = {"id": "r1", "type": "source", "name": "acme", "properties": {"kind": "repository"}}
    found = analyze([], otel=[("otlp.json", (RUNTIME / "otlp.json").read_bytes())],
                    dns=[("route53.jsonl", (RUNTIME / "route53.jsonl").read_bytes())])
    out = overlay([service, repo], [], [], "2026-10-04T00:00:00+00:00", runtime=found)
    edges = {(r["source_entity"], r["target_entity"], r["source"]) for r in out["relationships"]}
    assert edges == {("s1", "inference:openai", "runtime:otel"), ("s1", "inference:anthropic", "runtime:otel")}
    assert all(r["relationship_class"] == "observed" for r in out["relationships"])
    openai = next(e for e in out["entities"] if e["id"] == "inference:openai")
    assert openai["sources"] == ["runtime"] and openai["properties"]["models"] == ["gpt-4o-mini-2024-07-18"]
    assert {o["service"] for o in out["inference"]["observed"]} == {"checkout-api"}  # the unattributed DNS client: none


@needs_semgrep
def test_a_malformed_terraform_upload_is_reported_not_fatal(platform, tmp_path):
    project_id = platform.post("/api/projects", json={"name": "chatbot"}).json()["id"]
    connect_repository(platform, project_id, tmp_path)
    put_evidence(platform, project_id, "terraform_json", "truncated.json", PLAN[: len(PLAN) // 2])
    started = platform.post(f"/api/projects/{project_id}/stages/discovered/runs", json={}).json()["run"]
    run_jobs(platform)
    with platform.app_state.sessions() as s:
        run = s.get(StageRun, uuid.UUID(started["id"]))
        assert run.status.value == "succeeded", run.error
    view = platform.get(f"/api/projects/{project_id}/runtime").json()
    assert any("truncated.json couldn't be read" in n for n in view["notes"])
