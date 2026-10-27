"""Tests for orbis.platform.app -- stub sign-in, the project and stage API, credentials, and the web shell."""
import json
import uuid

import pytest
from fastapi.testclient import TestClient
from platform_fixtures import KEY, SHA, generic_stages  # noqa: F401 -- fixture
from sqlalchemy import select

from orbis.platform import auth
from orbis.platform.app import create_app
from orbis.platform.db import Base, make_engine, session_factory
from orbis.platform.models import AuditLog, Org, Project
from orbis.platform.settings import Settings, SettingsError

SECRET = "sk-admin-api-test-" + "y" * 20



pytestmark = pytest.mark.usefixtures("generic_stages")  # M0's stage machine, without discovery

def settings(tmp_path, **overrides):
    return Settings(**{"database_url": f"sqlite:///{tmp_path / 'orbis.db'}", "object_store": str(tmp_path / "objects"),
                       "credential_keys": (KEY,), "session_secret": "test-secret", "worker": "off"} | overrides)


@pytest.fixture
def app_settings(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'orbis.db'}")
    Base.metadata.create_all(engine)
    engine.dispose()
    return settings(tmp_path)


@pytest.fixture
def client(app_settings):
    with TestClient(create_app(app_settings)) as c:
        yield c


@pytest.fixture
def signed_in(client):
    response = client.get("/auth/login/github", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/"
    return client


def db(app_settings):
    return session_factory(make_engine(app_settings.database_url))()


# --- sign-in ----------------------------------------------------------------------

def test_signed_out_requests_are_refused(client):
    for path in ("/api/me", "/api/projects", f"/api/projects/{uuid.uuid4()}", "/api/credentials"):
        assert client.get(path).status_code == 401
    assert client.post("/api/projects", json={"name": "x"}).status_code == 401


def test_stub_sign_in_sets_a_session_and_is_audited(signed_in, app_settings):
    cookie = signed_in.cookies[auth.COOKIE]
    me = signed_in.get("/api/me").json()
    assert me["user"]["provider"] == "github" and me["org"]["name"] == auth.DEV_ORG and me["auth"] == "stub"
    assert auth.read_session("test-secret", cookie) == uuid.UUID(me["user"]["id"])
    with db(app_settings) as s:
        [login] = s.scalars(select(AuditLog).where(AuditLog.action == "auth.login")).all()
        assert login.detail == {"provider": "github", "stub": True}


def test_github_and_google_stub_users_share_the_development_org(client):
    client.get("/auth/login/github")
    github = client.get("/api/me").json()
    client.get("/auth/login/google")
    google = client.get("/api/me").json()
    assert github["user"]["id"] != google["user"]["id"] and github["org"] == google["org"]


def test_forged_or_expired_sessions_are_refused(client, signed_in):
    user_id = signed_in.get("/api/me").json()["user"]["id"]
    for token in (auth.sign_session("wrong-secret", uuid.UUID(user_id)), f"{user_id}.9999999999.deadbeef", "junk"):
        client.cookies.clear()
        client.cookies.set(auth.COOKIE, token)
        assert client.get("/api/me").status_code == 401
    from datetime import UTC, datetime
    expired = auth.sign_session("test-secret", uuid.UUID(user_id), now=datetime(2020, 1, 1, tzinfo=UTC))
    client.cookies.clear()
    client.cookies.set(auth.COOKIE, expired)
    assert client.get("/api/me").status_code == 401


def test_sign_out_clears_the_session(signed_in):
    assert signed_in.post("/auth/logout").status_code == 204
    assert signed_in.get("/api/me").status_code == 401


def test_sign_in_can_be_turned_off(tmp_path, app_settings):
    with TestClient(create_app(settings(tmp_path, auth="off"))) as c:
        assert c.get("/auth/login/github").status_code == 503
    with TestClient(create_app(app_settings)) as c:
        assert c.get("/auth/login/gitlab").status_code == 404


# --- projects and stages ----------------------------------------------------------

def test_a_project_and_its_stage_rail(signed_in):
    created = signed_in.post("/api/projects", json={"name": "  checkout-service ",
                                                    "repo_url": "https://github.com/acme/checkout"})
    assert created.status_code == 201
    project = created.json()
    assert (project["name"], project["stage"], project["stage_label"]) == ("checkout-service", None, None)
    assert signed_in.post("/api/projects", json={"name": "checkout-service"}).status_code == 409
    assert [p["id"] for p in signed_in.get("/api/projects").json()["projects"]] == [project["id"]]

    page = signed_in.get(f"/api/projects/{project['id']}").json()
    assert [s["stage"] for s in page["rail"]][:3] == ["discovered", "profiled", "roi_assessed"]
    assert [(s["status"], s["can_start"]) for s in page["rail"]] == [("ready", True)] + [("blocked", False)] * 8

    blocked = signed_in.post(f"/api/projects/{project['id']}/stages/profiled/runs", json={})
    assert blocked.status_code == 409 and blocked.json()["detail"] == "Profiled needs a current Discovered run first"

    started = signed_in.post(f"/api/projects/{project['id']}/stages/discovered/runs",
                             json={"commit_sha": SHA, "snapshot_ids": ["prices-1"]})
    assert started.status_code == 202
    run = started.json()["run"]
    assert run["status"] == "queued" and run["inputs"]["commit_sha"] == SHA
    assert run["inputs"]["snapshot_ids"] == ["prices-1"] and run["inputs"]["code_version"]
    assert signed_in.post(f"/api/projects/{project['id']}/stages/discovered/runs", json={}).status_code == 409

    job = signed_in.get(f"/api/jobs/{started.json()['job_id']}").json()
    assert (job["kind"], job["status"], [e["kind"] for e in job["events"]]) == ("stage_run", "queued", ["queued"])
    runs = signed_in.get(f"/api/projects/{project['id']}/runs?stage=discovered").json()["runs"]
    assert [r["id"] for r in runs] == [run["id"]]
    assert signed_in.get(f"/api/projects/{project['id']}").json()["rail"][0]["status"] == "queued"


@pytest.mark.parametrize("body, message", [
    ({"name": " "}, "a project needs a name"),
    ({"name": "x", "repo_url": "git@github.com:acme/x.git"}, "must start with https://"),
])
def test_project_input_is_checked(signed_in, body, message):
    response = signed_in.post("/api/projects", json=body)
    assert response.status_code == 422 and message in str(response.json()["detail"])


def test_an_unknown_stage_is_refused(signed_in):
    project = signed_in.post("/api/projects", json={"name": "p"}).json()
    assert signed_in.post(f"/api/projects/{project['id']}/stages/deployed/runs", json={}).status_code == 422


def test_another_orgs_projects_are_invisible(signed_in, app_settings):
    with db(app_settings) as s:
        org = Org(id=uuid.uuid4(), name="Someone else")
        theirs = Project(id=uuid.uuid4(), org_id=org.id, name="secret-project")
        s.add_all([org, theirs])
        s.commit()
    assert signed_in.get("/api/projects").json()["projects"] == []
    assert signed_in.get(f"/api/projects/{theirs.id}").status_code == 404
    assert signed_in.post(f"/api/projects/{theirs.id}/stages/discovered/runs", json={}).status_code == 404


# --- credentials ------------------------------------------------------------------

def test_the_credentials_api_never_returns_the_secret(signed_in):
    created = signed_in.post("/api/credentials", json={"kind": "openai_admin_key", "name": "OpenAI admin",
                                                       "secret": SECRET, "scopes": ["usage.read"]})
    assert created.status_code == 201
    listed = signed_in.get("/api/credentials")
    for response in (created, listed):
        assert SECRET not in response.text
    [credential] = listed.json()["credentials"]
    assert (credential["name"], credential["scopes"], credential["revoked"]) == ("OpenAI admin", ["usage.read"], False)
    assert signed_in.delete(f"/api/credentials/{credential['id']}").status_code == 204
    assert signed_in.get("/api/credentials").json()["credentials"][0]["revoked"] is True


def test_storing_a_credential_needs_a_key(tmp_path, app_settings):
    with TestClient(create_app(settings(tmp_path, credential_keys=()))) as c:
        c.get("/auth/login/github")
        response = c.post("/api/credentials", json={"kind": "k", "name": "n", "secret": SECRET})
        assert response.status_code == 503 and "ORBIS_CREDENTIAL_KEYS" in response.json()["detail"]
        assert SECRET not in response.text


# --- the web shell ----------------------------------------------------------------

def test_the_one_page_is_the_explorer_titled_orbis_and_talking_only_to_itself(signed_in):
    page = signed_in.get("/")
    assert page.status_code == 200
    assert "<title>Orbis</title>" in page.text and 'id="enso-ring"' in page.text and 'id="view-phases"' in page.text
    assert "connect-src 'self'" in page.text and "connect-src 'none'" not in page.text
    assert page.headers["content-security-policy"] == "frame-ancestors 'none'"
    data = json.loads(page.text.split('id="orbis-data">', 1)[1].split("</script>", 1)[0])
    assert data["app"] == {"phases": True, "project": None} and data["entities"] == []
    for path in ("/phases", f"/phases/{uuid.uuid4()}"):  # the phases are a view of the page now
        moved = signed_in.get(path, follow_redirects=False)
        assert moved.status_code == 302 and moved.headers["location"] == "/#view=phases"


def test_the_page_needs_a_session_outside_local_mode(client, tmp_path):
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/auth/login/github"
    with TestClient(create_app(settings(tmp_path, auth="off"))) as c:
        assert c.get("/").status_code == 401


# --- startup ----------------------------------------------------------------------

def test_the_app_refuses_an_unmigrated_database(tmp_path):
    with pytest.raises(RuntimeError, match="alembic upgrade head"), TestClient(create_app(settings(tmp_path))):
        pass


def test_settings_come_from_the_environment():
    s = Settings.from_env({"ORBIS_DATABASE_URL": "postgresql+psycopg://db/orbis", "ORBIS_WORKER": "off",
                           "ORBIS_CREDENTIAL_KEYS": f" {KEY} , ", "ORBIS_AUTH": "off"})
    assert (s.database_url, s.worker, s.credential_keys, s.auth) == ("postgresql+psycopg://db/orbis", "off", (KEY,), "off")
    assert Settings.from_env({}).database_url == "sqlite:///orbis-data/orbis.db" and Settings.from_env({}).session_secret
    with pytest.raises(SettingsError, match="ORBIS_WORKER"):
        Settings.from_env({"ORBIS_WORKER": "process"})
