"""The runtime layer in the platform: evidence pinned by Discovered, runtime.json, the API, the graph, orbis-serve."""
import json
import shutil
import uuid
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from platform_fixtures import KEY

from orbis import serve
from orbis.platform import auth, discovery, evidence, jobs
from orbis.platform.app import create_app
from orbis.platform.db import Base, make_engine, session_factory
from orbis.platform.inference import overlay
from orbis.platform.models import Detection, Project, StageRun
from orbis.platform.objectstore import LocalObjectStore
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


def zip_dir(root: Path) -> bytes:
    import io
    import zipfile
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        for p in sorted(root.rglob("*")):
            if p.is_file():
                z.writestr(f"repo-main/{p.relative_to(root).as_posix()}", p.read_bytes())
    return buffer.getvalue()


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
    monkeypatch.setitem(discovery._config, "github_app", None)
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
def test_discovered_pins_runtime_evidence_and_reconciles_it(platform):
    project_id = platform.post("/api/projects", json={"name": "chatbot"}).json()["id"]
    platform.put(f"/api/projects/{project_id}/source/zip", content=zip_dir(REPO))
    traces = put_evidence(platform, project_id, "otel_traces", "traces.jsonl", TRACES)
    allocation = put_evidence(platform, project_id, "cost_allocation", "allocation.json", ALLOCATION)
    plan = put_evidence(platform, project_id, "terraform_json", "plan.json", PLAN)
    put_evidence(platform, project_id, "gateway_logs", "litellm.jsonl", b"{}")  # Profiled's, not pinned here

    started = platform.post(f"/api/projects/{project_id}/stages/discovered/runs", json={}).json()["run"]
    assert {i for i in started["inputs"]["snapshot_ids"] if not i.startswith("upload:")} == {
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
    service = {"id": "s1", "type": "application", "name": "checkout-api", "properties": {"kind": "service"}}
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


# --- local discovery ----------------------------------------------------------------------

@pytest.fixture
def local(tmp_path):
    url = f"sqlite:///{tmp_path / 'orbis.db'}"
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    settings = Settings(database_url=url, object_store=str(tmp_path / "objects"), session_secret="s", worker="off",
                        auth="local")
    discovery.configure(settings)
    with session_factory(engine)() as session:
        user = auth.local_user(session)
        project = Project(id=uuid.uuid4(), org_id=user.org_id, name="chatbot")
        session.add(project)
        session.commit()
        yield session, LocalObjectStore(tmp_path / "objects"), project, user
    engine.dispose()


@needs_semgrep
def test_new_evidence_reruns_local_discovery_and_the_same_evidence_keeps_it(local, tmp_path):
    session, store, project, user = local
    repo = tmp_path / "checkout"
    shutil.copytree(REPO, repo)
    first, kept = discovery.discover_local(session, store, project, repo, user=user, repo_name="chatbot")
    assert not kept and first.status.value == "succeeded"

    evidence.store_evidence(session, store, project, "otel_traces", "traces.jsonl", TRACES, actor="system")
    session.commit()
    second, kept = discovery.discover_local(session, store, project, repo, user=user, repo_name="chatbot")
    assert not kept and second.id != first.id and any(s.startswith("evidence:") for s in second.snapshot_ids)
    assert second.headline["traffic_without_code"].amount == 1

    evidence.store_evidence(session, store, project, "otel_traces", "again.jsonl", TRACES, actor="system")  # same bytes
    session.commit()
    third, kept = discovery.discover_local(session, store, project, repo, user=user, repo_name="chatbot")
    assert kept and third.id == second.id


@needs_semgrep
def test_orbis_serve_stores_evidence_before_discovery(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "checkout"
    shutil.copytree(REPO, repo)
    traces = tmp_path / "traces.jsonl"
    traces.write_bytes(TRACES)
    config = tmp_path / "orbis-connect.yaml"
    config.write_text(yaml.safe_dump({"output": "out", "connectors": {"twin": {"root": str(repo)}}}))
    monkeypatch.setenv("ORBIS_DATABASE_URL", f"sqlite:///{tmp_path / 'orbis.db'}")
    monkeypatch.setenv("ORBIS_OBJECT_STORE", str(tmp_path / "objects"))
    import uvicorn
    started = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: started.update(app=app))
    monkeypatch.setattr(serve, "port_free", lambda port: True)

    assert serve.main(["--config", str(config), "--evidence", "nope=x"]) == 2
    assert "unknown evidence kind 'nope'" in capsys.readouterr().err
    assert serve.main(["--config", str(config), "--evidence", f"otel_traces={tmp_path / 'missing'}"]) == 2
    assert "evidence file not found" in capsys.readouterr().err

    assert serve.main(["--config", str(config), "--name", "chatbot", "--evidence", f"otel_traces={traces}"]) == 0
    out = capsys.readouterr().out
    assert "evidence: otel_traces traces.jsonl" in out and "runtime evidence: 1 matched, 1 traffic without code" in out
    with TestClient(started["app"], base_url="http://127.0.0.1:8008") as client:
        project = client.get("/api/projects").json()["projects"][0]
        view = client.get(f"/api/projects/{project['id']}/runtime").json()
        assert view["summary"]["traffic_no_code"] == 1 and view["evidence"][0]["name"] == "traces.jsonl"


@needs_semgrep
def test_a_malformed_terraform_upload_is_reported_not_fatal(platform):
    project_id = platform.post("/api/projects", json={"name": "chatbot"}).json()["id"]
    platform.put(f"/api/projects/{project_id}/source/zip", content=zip_dir(REPO))
    put_evidence(platform, project_id, "terraform_json", "truncated.json", PLAN[: len(PLAN) // 2])
    started = platform.post(f"/api/projects/{project_id}/stages/discovered/runs", json={}).json()["run"]
    run_jobs(platform)
    with platform.app_state.sessions() as s:
        run = s.get(StageRun, uuid.UUID(started["id"]))
        assert run.status.value == "succeeded", run.error
    view = platform.get(f"/api/projects/{project_id}/runtime").json()
    assert any("truncated.json couldn't be read" in n for n in view["notes"])
