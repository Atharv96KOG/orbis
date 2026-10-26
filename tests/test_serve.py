"""Tests for the one Orbis server: the System Graph at /, the phases, local mode, and orbis-serve."""
import json
import shutil
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from platform_fixtures import KEY
from test_platform_discovery import bare_repo, run_jobs

from orbis import serve
from orbis.connect import cli as connect
from orbis.platform import auth, sources, workspace
from orbis.platform.app import create_app
from orbis.platform.db import Base, make_engine
from orbis.platform.settings import Settings

FIXTURES = Path(__file__).resolve().parent / "fixtures"
REPO = FIXTURES / "detect" / "py-openai-chatbot" / "repo"
needs_semgrep = pytest.mark.skipif(shutil.which("semgrep") is None, reason="semgrep isn't installed")
LOCAL = "http://127.0.0.1:8008"
EMBEDDED = '<script type="application/json" id="orbis-data">'


def embedded(html: str):
    return json.loads(html.split(EMBEDDED, 1)[1].split("</script>", 1)[0])


def settings(tmp_path, **overrides):
    url = f"sqlite:///{tmp_path / 'orbis.db'}"
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    return Settings(**{"database_url": url, "object_store": str(tmp_path / "objects"), "session_secret": "s",
                       "worker": "off", "auth": "local", "credential_keys": (KEY,)} | overrides)


@pytest.fixture
def local(tmp_path, monkeypatch):
    app = create_app(settings(tmp_path))
    with TestClient(app, base_url=LOCAL) as c:
        monkeypatch.setitem(sources._config, "allow_file_urls", True)
        c.app_state = app.state
        yield c


# --- the System Graph at / -------------------------------------------------------------

def test_before_any_project_the_page_is_an_empty_graph_with_the_phases_as_a_view(local):
    page = local.get("/")
    assert page.status_code == 200 and "<title>Orbis</title>" in page.text
    data = embedded(page.text)
    assert data["app"] == {"phases": True, "project": None}
    assert data["entities"] == [] and data["relationships"] == []
    assert 'id="view-phases"' in page.text and 'id="phases-view"' in page.text


@needs_semgrep
def test_the_page_shows_the_graph_discovery_mapped_with_inference_leading(local, tmp_path):
    url, head = bare_repo(tmp_path, REPO)
    project = local.post("/api/projects", json={"name": "chatbot"}).json()
    assert local.post(f"/api/projects/{project['id']}/sources/git",
                      json={"url": url, "token": "glpat-test", "name": "chatbot"}).status_code == 201
    assert local.post(f"/api/projects/{project['id']}/stages/discovered/runs", json={}).status_code == 202
    run_jobs(local)

    data = embedded(local.get("/").text)
    assert data["app"]["project"]["name"] == "chatbot" and data["run"]["commit_sha"] == head
    api = local.get(f"/api/projects/{project['id']}/graph").json()
    assert {e["id"] for e in api["entities"]} == {e["id"] for e in data["entities"]}
    # inference leads the graph: the OpenAI endpoint, called from the repository that holds each call
    [endpoint] = [e for e in data["entities"] if e["type"] == "inference"]
    assert (endpoint["name"], endpoint["properties"]["call_sites"]) == ("OpenAI API", 3)
    assert sorted(endpoint["properties"]["models"]) == ["gpt-4.1", "gpt-4o-mini", "text-embedding-3-small"]
    repository = next(e for e in data["entities"] if e["properties"].get("kind") == "repository")
    calls = [r for r in data["relationships"] if r["relationship_type"] == "CALLS"]
    assert {(r["source_entity"], r["target_entity"]) for r in calls} == {(repository["id"], endpoint["id"])}
    assert all(r["evidence"][0].startswith("chatbot/app/") for r in calls)
    assert {repository["id"], endpoint["id"]} <= set(data["inference"]["nodes"])
    assert sorted(c["line"] for c in data["inference"]["call_sites"]) == [9, 17, 22]


def test_the_standalone_explorer_stays_offline_and_has_no_phases(tmp_path):
    config = tmp_path / "orbis-connect.yaml"
    config.write_text(yaml.safe_dump({"output": "out", "connectors": {"terraform": {"root": str(FIXTURES / "terraform")}}}))
    assert connect.main(["--config", str(config)]) == 0
    written = (tmp_path / "out" / "graph" / "explorer.html").read_text()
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


def test_the_page_is_about_the_project_asked_for_else_the_newest(local):
    asked = local.post("/api/projects", json={"name": "chatbot"}).json()
    newest = local.post("/api/projects", json={"name": "newest"}).json()
    assert embedded(local.get("/").text)["app"]["project"]["id"] == newest["id"]
    assert embedded(local.get(f"/?project={asked['id']}").text)["app"]["project"]["id"] == asked["id"]
    assert embedded(local.get("/?project=not-a-uuid").text)["app"]["project"]["id"] == newest["id"]
    response = local.get("/phases", follow_redirects=False)
    assert response.status_code == 302 and response.headers["location"] == "/#view=phases"
    rail = local.get(f"/api/projects/{asked['id']}").json()["rail"]
    assert all(stage["available"] for stage in rail)  # every stage has its executor


def test_snapshots_never_hold_secret_values(tmp_path):
    (tmp_path / ".env").write_text("OPENAI_API_KEY=sk-proj-live-secret\nCHAT_MODEL=gpt-4o\nexport DB_PASSWORD='p@ss'\n")
    data, _ = workspace.snapshot(tmp_path)
    env = workspace.snapshot_text(data, ".env")
    assert env == "OPENAI_API_KEY=\nCHAT_MODEL=gpt-4o\nexport DB_PASSWORD=\n"
    assert b"live-secret" not in data and b"p@ss" not in data


# --- orbis-serve -------------------------------------------------------------------------

@pytest.fixture
def started(tmp_path, monkeypatch):
    monkeypatch.setenv("ORBIS_DATABASE_URL", f"sqlite:///{tmp_path / 'data' / 'orbis.db'}")
    monkeypatch.setenv("ORBIS_OBJECT_STORE", str(tmp_path / "data" / "objects"))
    started = {}
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: started.update(app=app, **kwargs))
    monkeypatch.setattr(serve, "port_free", lambda port: True)
    return started


def test_orbis_serve_migrates_then_serves_on_loopback_only(started, capsys):
    assert serve.main([]) == 0
    assert "http://127.0.0.1:8008" in capsys.readouterr().out
    assert (started["host"], started["port"]) == ("127.0.0.1", 8008)
    assert (started["app"].state.settings.auth, started["app"].state.settings.worker) == ("local", "thread")
    with TestClient(started["app"], base_url=LOCAL) as client:
        assert client.get("/api/projects").json()["projects"] == []  # the schema is there, and empty
    assert serve.main(["--port", "8010"]) == 0 and started["port"] == 8010  # migrating again is a no-op


def test_orbis_serve_needs_a_free_port(started, monkeypatch, capsys):
    monkeypatch.setattr(serve, "port_free", lambda port: False)
    assert serve.main([]) == 1
    assert "port 8008 is in use" in capsys.readouterr().err and not started
