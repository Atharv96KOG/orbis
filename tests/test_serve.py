"""Tests for the one Orbis server: the identity graph at /, the phases, local mode, and orbis-serve."""
import json
import shutil
import uuid
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select

from orbis import serve
from orbis.connect import cli as connect
from orbis.platform import auth, discovery, workspace
from orbis.platform.app import create_app
from orbis.platform.db import Base, make_engine, session_factory
from orbis.platform.models import Detection, Project, Stage, StageRun
from orbis.platform.objectstore import LocalObjectStore
from orbis.platform.settings import Settings

FIXTURES = Path(__file__).resolve().parent / "fixtures"
REPO = FIXTURES / "detect" / "py-openai-chatbot" / "repo"
needs_semgrep = pytest.mark.skipif(shutil.which("semgrep") is None, reason="semgrep isn't installed")
LOCAL = "http://127.0.0.1:8008"
EMBEDDED = '<script type="application/json" id="orbis-data">'


def embedded(html: str):
    return json.loads(html.split(EMBEDDED, 1)[1].split("</script>", 1)[0])


@pytest.fixture
def graph_dir(tmp_path):
    """An orbis-connect output directory, from the Terraform fixture."""
    config = tmp_path / "orbis-connect.yaml"
    config.write_text(yaml.safe_dump({"output": "out", "connectors": {"terraform": {"root": str(FIXTURES / "terraform")}}}))
    assert connect.main(["--config", str(config)]) == 0
    return tmp_path / "out"


def settings(tmp_path, **overrides):
    url = f"sqlite:///{tmp_path / 'orbis.db'}"
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    return Settings(**{"database_url": url, "object_store": str(tmp_path / "objects"), "session_secret": "s",
                       "worker": "off", "auth": "local"} | overrides)


@pytest.fixture
def local(tmp_path, graph_dir):
    with TestClient(create_app(settings(tmp_path, graph_dir=str(graph_dir), project="chatbot")), base_url=LOCAL) as c:
        yield c


# --- the identity graph at / ---------------------------------------------------------

def test_the_root_is_the_identity_graph_with_the_phases_as_a_view(local, graph_dir):
    page = local.get("/")
    assert page.status_code == 200 and "<title>Orbis</title>" in page.text
    data = embedded(page.text)
    assert data["app"] == {"phases": True, "project": None}
    assert len(data["entities"]) == len(json.loads((graph_dir / "graph" / "entities.json").read_text()))
    assert 'id="view-phases"' in page.text and 'id="phases-view"' in page.text


def test_the_standalone_explorer_stays_offline_and_has_no_phases(graph_dir):
    written = (graph_dir / "graph" / "explorer.html").read_text()
    assert "app" not in embedded(written)  # the file orbis-connect writes opens from disk, links nowhere
    assert "connect-src 'none'" in written


# --- local mode ----------------------------------------------------------------------

def test_local_mode_needs_no_sign_in(local):
    me = local.get("/api/me").json()
    assert (me["auth"], me["user"]["provider"], me["org"]["name"]) == ("local", "local", auth.LOCAL_ORG)
    assert local.get("/api/me").json()["user"]["id"] == me["user"]["id"]  # always the one local user


def test_local_mode_answers_only_to_loopback_hosts(local):
    for host in ("127.0.0.1:8008", "localhost:8008", "[::1]:8008"):
        assert local.get("/api/me", headers={"host": host}).status_code == 200
    for host in ("evil.example", "evil.example:8008", "127.0.0.1.evil.example"):  # DNS rebinding
        assert local.get("/api/me", headers={"host": host}).status_code == 403


def test_local_mode_refuses_writes_from_other_sites(local):
    body = {"name": "x"}
    assert local.post("/api/projects", json=body, headers={"origin": "https://evil.example"}).status_code == 403
    assert local.post("/api/projects", json=body, headers={"origin": LOCAL}).status_code == 201
    assert local.get("/api/projects", headers={"origin": "https://evil.example"}).status_code == 200


def test_the_page_is_about_the_project_the_server_is_for(local):
    local.post("/api/projects", json={"name": "other"})
    project = local.post("/api/projects", json={"name": "chatbot"}).json()
    local.post("/api/projects", json={"name": "newest"})
    assert embedded(local.get("/").text)["app"]["project"]["id"] == project["id"]
    response = local.get("/phases", follow_redirects=False)
    assert response.status_code == 302 and response.headers["location"] == "/#view=phases"
    rail = {s["stage"]: s for s in local.get(f"/api/projects/{project['id']}").json()["rail"]}
    assert rail["discovered"]["available"] is True     # discovery has its executor
    assert rail["profiled"]["available"] is True       # M2 brought Profiled's
    assert rail["simulated"]["available"] is True      # M6 brought Simulated's
    assert rail["canaried"]["available"] is True       # M7 brought Canaried's
    assert rail["monitored"]["available"] is True      # M8 brought Monitored's


# --- local discovery -------------------------------------------------------------------

@pytest.fixture
def platform(tmp_path):
    s = settings(tmp_path)
    discovery.configure(s)
    engine = make_engine(s.database_url)
    sessions = session_factory(engine)
    with sessions() as session:
        user = auth.local_user(session)
        project = Project(id=uuid.uuid4(), org_id=user.org_id, name="chatbot")
        session.add(project)
        session.commit()
        yield session, LocalObjectStore(tmp_path / "objects"), project, user
    engine.dispose()


@needs_semgrep
def test_local_discovery_records_a_discovered_run_and_keeps_it_while_nothing_changes(platform, tmp_path):
    session, store, project, user = platform
    repo = tmp_path / "checkout"
    shutil.copytree(REPO, repo)
    run, kept = discovery.discover_local(session, store, project, repo, user=user, repo_name="chatbot")
    assert not kept and run.status.value == "succeeded" and run.snapshot_ids[0].startswith("local:")
    calls = session.scalars(select(Detection).where(Detection.stage_run_id == run.id,
                                                    Detection.layer == "call_site")).all()
    assert sorted(d.line for d in calls) == [9, 17, 22]
    assert session.get(Project, project.id).stage is Stage.DISCOVERED

    again, kept = discovery.discover_local(session, store, project, repo, user=user, repo_name="chatbot")
    assert kept and again.id == run.id  # a restart with nothing changed doesn't stale the later phases

    (repo / "app" / "llm.py").write_text((repo / "app" / "llm.py").read_text().replace("gpt-4.1", "gpt-4.1-mini"))
    changed, kept = discovery.discover_local(session, store, project, repo, user=user, repo_name="chatbot")
    assert not kept and changed.id != run.id and changed.status.value == "succeeded"
    assert len(session.scalars(select(StageRun).where(StageRun.stage == Stage.DISCOVERED)).all()) == 2


def test_a_failed_local_discovery_is_recorded_not_raised(platform, tmp_path, monkeypatch):
    session, store, project, user = platform
    monkeypatch.setitem(discovery._config, "semgrep", "semgrep-that-does-not-exist")
    run, kept = discovery.discover_local(session, store, project, REPO, user=user, repo_name="chatbot")
    assert (kept, run.status.value) == (False, "failed") and "Semgrep isn't installed" in run.error
    assert session.get(Project, project.id).stage is None


def test_snapshots_never_hold_secret_values(tmp_path):
    (tmp_path / ".env").write_text("OPENAI_API_KEY=sk-proj-live-secret\nCHAT_MODEL=gpt-4o\nexport DB_PASSWORD='p@ss'\n")
    data, _ = workspace.snapshot(tmp_path)
    env = workspace.snapshot_text(data, ".env")
    assert env == "OPENAI_API_KEY=\nCHAT_MODEL=gpt-4o\nexport DB_PASSWORD=\n"
    assert b"live-secret" not in data and b"p@ss" not in data


# --- orbis-serve -------------------------------------------------------------------------

@pytest.fixture
def serve_config(tmp_path, monkeypatch):
    repo = tmp_path / "checkout"
    shutil.copytree(REPO, repo)
    config = tmp_path / "orbis-connect.yaml"
    config.write_text(yaml.safe_dump({"output": "out", "connectors": {
        "terraform": {"root": str(FIXTURES / "terraform")},
        "twin": {"root": str(repo), "repository_url": "https://github.com/acme/chatbot"}}}))
    monkeypatch.setenv("ORBIS_DATABASE_URL", f"sqlite:///{tmp_path / 'orbis.db'}")
    monkeypatch.setenv("ORBIS_OBJECT_STORE", str(tmp_path / "objects"))
    started = {}
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: started.update(app=app, **kwargs))
    monkeypatch.setattr(serve, "port_free", lambda port: True)
    return config, started


@needs_semgrep
def test_orbis_serve_discovers_then_serves_on_loopback(serve_config, tmp_path, capsys):
    config, started = serve_config
    assert serve.main(["--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert "1/3  Mapping the system" in out and "Discovered (run" in out and "http://127.0.0.1:8008" in out
    assert (started["host"], started["port"]) == ("127.0.0.1", 8008)
    app_settings = started["app"].state.settings
    assert (app_settings.auth, app_settings.project) == ("local", "chatbot")
    assert Path(app_settings.graph_dir, "graph", "entities.json").is_file()

    assert serve.main(["--config", str(config), "--port", "8010"]) == 0
    assert "unchanged since run" in capsys.readouterr().out
    with TestClient(started["app"], base_url=LOCAL) as client:
        project = next(p for p in client.get("/api/projects").json()["projects"] if p["name"] == "chatbot")
        assert project["repo_url"] == "https://github.com/acme/chatbot" and project["stage"] == "discovered"
        data = embedded(client.get("/").text)
        assert data["app"]["phases"] is True and data["app"]["project"]["name"] == "chatbot"
        # inference leads the graph: the OpenAI endpoint, and CALLS edges from the module that holds each call
        [endpoint] = [e for e in data["entities"] if e["type"] == "inference"]
        assert (endpoint["name"], endpoint["properties"]["call_sites"]) == ("OpenAI API", 3)
        assert sorted(endpoint["properties"]["models"]) == ["gpt-4.1", "gpt-4o-mini", "text-embedding-3-small"]
        module = next(e for e in data["entities"] if e.get("properties", {}).get("path") == "app/llm.py")
        calls = [r for r in data["relationships"] if r["relationship_type"] == "CALLS"]
        assert {(r["source_entity"], r["target_entity"]) for r in calls} == {(module["id"], endpoint["id"])}
        assert {module["id"], endpoint["id"]} <= set(data["inference"]["nodes"])
        assert sorted(c["line"] for c in data["inference"]["call_sites"]) == [9, 17, 22]


def test_orbis_serve_needs_a_repository_and_a_free_port(serve_config, tmp_path, monkeypatch, capsys):
    config, started = serve_config
    bare = tmp_path / "no-twin.yaml"
    bare.write_text(yaml.safe_dump({"connectors": {"terraform": {"root": str(FIXTURES / "terraform")}}}))
    assert serve.main(["--config", str(bare)]) == 2
    assert "give --repo" in capsys.readouterr().err
    monkeypatch.setattr(serve, "port_free", lambda port: False)
    assert serve.main(["--config", str(config)]) == 1
    assert "port 8008 is in use" in capsys.readouterr().err and not started
