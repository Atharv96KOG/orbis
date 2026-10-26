"""Tests for repository access (the GitHub App, git with a token), the Discovered stage, the System Graph it
builds, and the review loop."""
import base64
import io
import json
import os
import shutil
import stat
import subprocess
import uuid
import zipfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient
from platform_fixtures import KEY
from sqlalchemy import select

from orbis.connect import secrets as secret_registry
from orbis.detect import eval as detect_eval
from orbis.platform import discovery, jobs, sources, workspace
from orbis.platform.app import create_app
from orbis.platform.db import Base, make_engine
from orbis.platform.github_app import READ_ONLY, GitHubApp, GitHubAppError
from orbis.platform.models import AuditLog, Credential, RepoSource, StageRun
from orbis.platform.settings import Settings

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "detect"
needs_semgrep = pytest.mark.skipif(shutil.which("semgrep") is None, reason="semgrep isn't installed")


def make_zip(entries: dict[str, bytes], *, symlink: str | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        for name, data in entries.items():
            z.writestr(name, data)
        if symlink:
            info = zipfile.ZipInfo(symlink)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(info, "/etc/passwd")
    return buffer.getvalue()


# --- snapshots ---------------------------------------------------------------------

@pytest.mark.parametrize("entries, symlink, message", [
    ({"../evil.py": b"x"}, None, "leaves the archive"),
    ({"/etc/cron.d/x": b"x"}, None, "leaves the archive"),
    ({"a/../../evil": b"x"}, None, "leaves the archive"),
    ({"C:/x.py": b"x"}, None, "leaves the archive"),
    ({"ok.py": b"x"}, "link", "symlinks aren't allowed"),
])
def test_an_unsafe_archive_is_never_unpacked(tmp_path, entries, symlink, message):
    with pytest.raises(workspace.SourceError, match=message):
        workspace.extract_zip(make_zip(entries, symlink=symlink), tmp_path / "out")


def test_size_and_count_limits_hold_while_unpacking(tmp_path, monkeypatch):
    with pytest.raises(workspace.SourceError, match="not a zip"):
        workspace.extract_zip(b"PK not really", tmp_path / "x")
    monkeypatch.setattr(workspace, "MAX_FILES", 2)
    with pytest.raises(workspace.SourceError, match="more than 2 entries"):
        workspace.extract_zip(make_zip({"a": b"", "b": b"", "c": b""}), tmp_path / "y")
    monkeypatch.setattr(workspace, "MAX_FILES", 100)
    monkeypatch.setattr(workspace, "MAX_UNPACKED_BYTES", 1000)
    with pytest.raises(workspace.SourceError, match="unpacks to more than"):
        workspace.extract_zip(make_zip({"big.txt": b"0" * 5000}), tmp_path / "out")


def test_a_snapshot_is_deterministic(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "skip.js").write_text("y")
    first, digest = workspace.snapshot(tmp_path)
    os.utime(tmp_path / "a.py", (0, 0))
    assert workspace.snapshot(tmp_path) == (first, digest)
    assert workspace.snapshot_files(first) == ["a.py"]


# --- git ----------------------------------------------------------------------------

def git(cwd, *args):
    env = {"PATH": os.environ["PATH"], "HOME": str(cwd), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "init.defaultBranch=main",
                           *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def bare_repo(tmp_path: Path, source: Path, name: str = "bare") -> tuple[str, str]:
    """A bare repository holding `source`, and its head commit."""
    work = tmp_path / f"{name}-work"
    shutil.copytree(source, work)
    (work / "hooks-would-run.sh").write_text("touch /tmp/orbis-pwned\n")
    os.symlink("/etc/passwd", work / "secrets-link")
    git(work, "init", "-q")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "initial")
    git(tmp_path, "clone", "-q", "--bare", str(work), str(tmp_path / f"{name}.git"))
    git(tmp_path / f"{name}.git", "config", "uploadpack.allowAnySHA1InWant", "true")
    return f"file://{tmp_path / f'{name}.git'}", git(work, "rev-parse", "HEAD")


def test_git_fetch_checks_out_one_commit_and_no_git_metadata(tmp_path):
    url, head = bare_repo(tmp_path, FIXTURES / "py-openai-chatbot" / "repo")
    for ref in ("main", head):
        dest = tmp_path / f"checkout-{ref[:7]}"
        assert workspace.git_fetch(dest, url, ref, allow_file=True) == head
        assert (dest / "app" / "llm.py").is_file() and not (dest / ".git").exists()
        link = dest / "secrets-link"
        assert link.is_file() and not link.is_symlink() and link.read_text() == "/etc/passwd"


def test_git_head_reads_a_branch_without_fetching_it(tmp_path):
    url, head = bare_repo(tmp_path, FIXTURES / "py-openai-chatbot" / "repo")
    assert workspace.git_head(url, allow_file=True) == ("main", head)
    assert workspace.git_head(url, "main", allow_file=True) == ("main", head)
    with pytest.raises(workspace.SourceError, match="has no branch 'nope'"):
        workspace.git_head(url, "nope", allow_file=True)
    with pytest.raises(workspace.SourceError, match="only https://"):
        workspace.git_head(url)


def test_git_fetch_only_speaks_https(tmp_path):
    url, _ = bare_repo(tmp_path, FIXTURES / "py-openai-chatbot" / "repo")
    with pytest.raises(workspace.SourceError, match="only https://"):
        workspace.git_fetch(tmp_path / "x", url, "main")
    with pytest.raises(workspace.SourceError, match="only https://"):
        workspace.git_fetch(tmp_path / "y", "ssh://git@github.com/acme/x.git", "main")


# --- the GitHub App -------------------------------------------------------------------

KEY_PEM = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY_PEM.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())


class FakeGitHub:
    """GitHub's App endpoints, recorded."""

    def __init__(self, clone_url="https://github.com/acme/chatbot.git", head="a" * 40,
                 installation_permissions=READ_ONLY, token_permissions=READ_ONLY):
        self.requests = []
        self.clone_url, self.head = clone_url, head
        self.installation_permissions, self.token_permissions = installation_permissions, token_permissions
        self.token = "ghs_" + uuid.uuid4().hex + "faketoken"

    def __call__(self, method, url, headers, body):
        self.requests.append((method, url, headers, json.loads(body) if body else None))
        path = url.removeprefix("https://api.github.com")
        if path == "/app/installations/7" and method == "GET":
            return 200, {}, json.dumps({"id": 7, "permissions": self.installation_permissions}).encode()
        if path == "/app/installations/7/access_tokens" and method == "POST":
            return 201, {}, json.dumps({"token": self.token, "expires_at": "2026-10-03T00:00:00Z",
                                        "permissions": self.token_permissions}).encode()
        if path == "/repos/acme/chatbot":
            return 200, {}, json.dumps({"full_name": "acme/chatbot", "default_branch": "main",
                                        "clone_url": self.clone_url, "private": True}).encode()
        if path == "/repos/acme/chatbot/commits/main":
            return 200, {}, json.dumps({"sha": self.head}).encode()
        return 404, {}, b'{"message": "Not Found"}'


def b64url_decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def test_the_app_authenticates_with_a_short_lived_rs256_jwt():
    app = GitHubApp("123", PEM, transport=FakeGitHub(), clock=lambda: 1_800_000_000)
    header, claims, signature = app.jwt().split(".")
    assert json.loads(b64url_decode(header)) == {"alg": "RS256", "typ": "JWT"}
    payload = json.loads(b64url_decode(claims))
    assert payload["iss"] == "123" and payload["exp"] - payload["iat"] <= 600
    KEY_PEM.public_key().verify(b64url_decode(signature), f"{header}.{claims}".encode(), padding.PKCS1v15(),
                                hashes.SHA256())


def test_tokens_are_scoped_to_one_repository_and_read_only():
    github = FakeGitHub()
    app = GitHubApp("123", PEM, transport=github)
    token = app.installation_token(7, "acme/chatbot")
    method, url, headers, body = github.requests[-1]
    assert (method, url.endswith("/app/installations/7/access_tokens")) == ("POST", True)
    assert body == {"repositories": ["chatbot"], "permissions": {"contents": "read", "metadata": "read"}}
    assert headers["Authorization"].startswith("Bearer ey")
    assert token.token in secret_registry.known()  # redacted wherever it might appear
    with pytest.raises(GitHubAppError, match="more than read"):
        GitHubApp("123", PEM, transport=FakeGitHub(token_permissions={"contents": "write"})).installation_token(
            7, "acme/chatbot")
    with pytest.raises(GitHubAppError, match="isn't a repository name"):
        app.installation_token(7, "acme/chatbot; rm -rf /")


def test_an_installation_that_can_write_is_refused():
    assert GitHubApp("1", PEM, transport=FakeGitHub()).check_installation(7) == READ_ONLY
    with pytest.raises(GitHubAppError, match=r"can write \(contents, pull_requests\)"):
        GitHubApp("1", PEM, transport=FakeGitHub(installation_permissions={
            "contents": "write", "metadata": "read", "pull_requests": "write"})).check_installation(7)


# --- access tokens -------------------------------------------------------------------------

def host(status=200, headers=None, body=b"{}"):
    calls = []

    def transport(method, url, request_headers, data):
        calls.append((method, url, request_headers))
        return status, headers or {}, body
    transport.calls = calls
    return transport


def test_a_github_classic_token_that_can_write_is_refused(monkeypatch):
    monkeypatch.setitem(sources._config, "transport", host(headers={"X-OAuth-Scopes": "repo, read:org"}))
    with pytest.raises(sources.AccessError, match=r"can write \(repo\)"):
        sources.token_scopes("https://github.com/acme/chatbot.git", "ghp_x")
    monkeypatch.setitem(sources._config, "transport", host(headers={"X-OAuth-Scopes": "read:org"}))
    assert sources.token_scopes("https://github.com/acme/chatbot", "ghp_x") == (["read:org"], True)


def test_a_github_fine_grained_token_is_unverified_and_must_read_the_repository(monkeypatch):
    transport = host()
    monkeypatch.setitem(sources._config, "transport", transport)
    assert sources.token_scopes("https://github.com/acme/chatbot.git", "github_pat_x") == ([], False)
    assert transport.calls[0][1] == "https://api.github.com/repos/acme/chatbot"
    monkeypatch.setitem(sources._config, "transport", host(status=404))
    with pytest.raises(sources.AccessError, match="can't read the repository"):
        sources.token_scopes("https://github.com/acme/chatbot.git", "github_pat_x")


def test_a_gitlab_token_must_be_read_only(monkeypatch):
    monkeypatch.setitem(sources._config, "transport", host(body=b'{"scopes": ["read_repository"]}'))
    assert sources.token_scopes("https://gitlab.example.com/acme/chatbot.git", "glpat-x") == (["read_repository"], True)
    monkeypatch.setitem(sources._config, "transport", host(body=b'{"scopes": ["api", "read_repository"]}'))
    with pytest.raises(sources.AccessError, match=r"more than read \(api\)"):
        sources.token_scopes("https://gitlab.example.com/acme/chatbot.git", "glpat-x")


@pytest.mark.parametrize("url, message", [
    ("http://github.com/acme/x.git", "must start with https://"),
    ("ssh://git@github.com/acme/x.git", "must start with https://"),
    ("https://user:ghp_secret@github.com/acme/x.git", "not in the URL"),
])
def test_a_repository_url_is_https_and_holds_no_credentials(url, message):
    with pytest.raises(sources.AccessError, match=message):
        sources.check_url(url)


# --- the Discovered stage, end to end ---------------------------------------------------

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
        client.settings, client.app_state = settings, app.state
        yield client


def run_jobs(client) -> None:
    worker = jobs.Worker(client.app_state.sessions, store=client.app_state.store, worker_id="test")
    while worker.run_one():
        pass


def new_project(client, name="chatbot") -> str:
    return client.post("/api/projects", json={"name": name}).json()["id"]


def connect_git(client, project_id, url, name, token="glpat-read-only-token-for-tests"):
    return client.post(f"/api/projects/{project_id}/sources/git", json={"url": url, "token": token, "name": name})


def test_discovered_needs_a_repository_first(platform):
    project_id = new_project(platform)
    response = platform.post(f"/api/projects/{project_id}/stages/discovered/runs", json={})
    assert response.status_code == 409 and "Connect a repository" in response.json()["detail"]
    assert platform.get(f"/api/projects/{project_id}/sources").json()["sources"] == []


def test_the_github_app_must_be_configured(platform):
    project_id = new_project(platform)
    response = platform.post(f"/api/projects/{project_id}/sources/github",
                             json={"installation_id": 7, "repository": "acme/chatbot"})
    assert response.status_code == 503 and "ORBIS_GITHUB_APP_ID" in response.json()["detail"]
    assert platform.get(f"/api/projects/{project_id}/sources").json()["github_app"] is False


def test_a_token_source_is_checked_sealed_and_revoked_with_it(platform, tmp_path):
    url, _ = bare_repo(tmp_path, FIXTURES / "py-openai-chatbot" / "repo")
    project_id = new_project(platform)
    token = "glpat-" + uuid.uuid4().hex
    missing = connect_git(platform, project_id, url.replace("bare.git", "missing.git"), "chatbot", token)
    assert missing.status_code == 422 and "git ls-remote failed" in missing.json()["detail"]
    assert token not in missing.text

    connected = connect_git(platform, project_id, url, "chatbot", token)
    assert connected.status_code == 201, connected.text
    source = connected.json()
    assert (source["kind"], source["default_branch"], source["read_only"]) == ("git", "main", "unverified")
    assert token not in connected.text
    again = connect_git(platform, project_id, url, "chatbot", token)
    assert again.status_code == 422 and "already has a repository named 'chatbot'" in again.json()["detail"]

    with platform.app_state.sessions() as s:
        stored = s.get(Credential, s.get(RepoSource, uuid.UUID(source["id"])).credential_id)
        assert stored.kind == "git_token" and token.encode() not in stored.ciphertext
        assert all(token not in json.dumps(a.detail) for a in s.scalars(select(AuditLog)))
    assert platform.delete(f"/api/projects/{project_id}/sources/{source['id']}").status_code == 204
    assert platform.get(f"/api/projects/{project_id}/sources").json()["sources"] == []
    with platform.app_state.sessions() as s:
        assert s.get(Credential, stored.id).revoked_at is not None


@needs_semgrep
def test_discovery_of_a_repository_and_the_review_loop(platform, tmp_path):
    url, head = bare_repo(tmp_path, FIXTURES / "py-openai-chatbot" / "repo")
    project_id = new_project(platform)
    source = connect_git(platform, project_id, url, "chatbot").json()

    started = platform.post(f"/api/projects/{project_id}/stages/discovered/runs", json={})
    assert started.status_code == 202
    inputs = started.json()["run"]["inputs"]
    assert inputs["commit_sha"] == head and inputs["snapshot_ids"] == [f"repo:{source['id']}@{head}"]
    run_jobs(platform)

    with platform.app_state.sessions() as s:
        run = s.get(StageRun, uuid.UUID(started.json()["run"]["id"]))
        assert run.status.value == "succeeded", run.error
        snapshot_key, detections_key, runtime_key, graph_key = run.artifacts
        assert run.headline["frontier_services"].amount == 1 and "traffic_without_code" not in run.headline
        uses = s.scalars(select(AuditLog).where(AuditLog.action == "credential.use")).all()
        assert [u.detail["purpose"] for u in uses] == ["resolve the commit to scan", f"fetch {head[:12]}"]
    store = platform.app_state.store
    found = json.loads(store.get(runtime_key))
    assert found["runtime_evidence"] is False and [e["status"] for e in found["edges"]] == ["no_runtime_evidence"]
    assert workspace.snapshot_files(store.get(snapshot_key))[0] == "chatbot/Dockerfile"
    assert json.loads(store.get(detections_key))["ruleset_version"].startswith("orbis-rules@")
    graph = json.loads(store.get(graph_key))
    repository = next(e for e in graph["entities"] if e["properties"].get("kind") == "repository")
    assert (repository["name"], repository["properties"]["url"]) == ("chatbot", url)

    view = platform.get(f"/api/projects/{project_id}/detections").json()
    assert [s["service"] for s in view["services"]] == ["chatbot"]
    detections = view["services"][0]["detections"]
    calls = [d for d in detections if d["layer"] == "call_site"]
    assert [(d["file"], d["line"], d["provider"], d["model"]) for d in calls] == [
        ("chatbot/app/llm.py", 9, "openai", "gpt-4o-mini"), ("chatbot/app/llm.py", 17, "openai", "gpt-4.1"),
        ("chatbot/app/llm.py", 22, "openai", "text-embedding-3-small")]
    assert all(d["status"] == "proposed" and d["evidence"] for d in detections)
    first, second, third = (d["id"] for d in calls)
    base = f"/api/projects/{project_id}/detections"

    assert platform.post(f"{base}/{first}/confirm").json()["detection"]["status"] == "confirmed"
    unchanged = platform.post(f"{base}/{second}/correct", json={"model": "gpt-4.1"})
    assert unchanged.status_code == 422 and "nothing changed" in unchanged.json()["detail"]
    corrected = platform.post(f"{base}/{second}/correct", json={"model": "gpt-4.1-mini", "note": "pinned in prod"})
    assert corrected.status_code == 200
    assert corrected.json()["detection"]["effective"]["model"] == "gpt-4.1-mini"
    assert corrected.json()["test_case"]["expected"] == {"provider": "openai", "model": "gpt-4.1-mini",
                                                         "service": "chatbot"}
    rejected = platform.post(f"{base}/{third}/correct", json={"reject": True})
    assert rejected.json()["detection"]["status"] == "rejected" and rejected.json()["test_case"]["expected"] is None
    added = platform.post(base, json={"file": "chatbot/app/main.py", "line": 11, "provider": "anthropic",
                                      "model": "claude-3-5-haiku-latest", "note": "through a wrapper"})
    assert added.status_code == 201 and added.json()["detection"]["status"] == "added"
    assert added.json()["detection"]["service"] == "chatbot" and added.json()["test_case"]["detected"] is None
    for body, message in (({"file": "nope.py", "line": 1, "provider": "openai"}, "isn't in the scanned snapshot"),
                          ({"file": "chatbot/app/main.py", "line": 999, "provider": "openai"}, "has 15 lines")):
        response = platform.post(base, json=body)
        assert response.status_code == 422 and message in response.json()["detail"]

    cases = platform.get(f"/api/projects/{project_id}/detector-test-cases").json()["test_cases"]
    assert [c["action"] for c in cases] == ["corrected", "rejected", "added"]
    assert len({c["snapshot_sha256"] for c in cases}) == 1 and all(c["detector_version"] or c["action"] == "added"
                                                                    for c in cases)

    # each correction replays against its snapshot; the detector hasn't learned them yet, so all three fail
    replayed = detect_eval.replay(discovery.correction_cases(tmp_path / "replay", platform.settings))
    assert [(c.file, c.line, ok) for c, ok, _ in replayed] == [
        ("chatbot/app/llm.py", 17, False), ("chatbot/app/llm.py", 22, False), ("chatbot/app/main.py", 11, False)]
    assert "expected openai gpt-4.1-mini, got openai gpt-4.1" in replayed[0][2]


@needs_semgrep
def test_discovery_reads_every_repository_and_maps_them_into_one_graph(platform, tmp_path):
    app_url, app_head = bare_repo(tmp_path, FIXTURES / "selfhosted-tgi-k8s" / "repo", "app")
    infra_url, infra_head = bare_repo(tmp_path, FIXTURES / "selfhosted-vllm-terraform" / "repo", "infra")
    project_id = new_project(platform, "shop")
    app_source = connect_git(platform, project_id, app_url, "app").json()
    infra_source = connect_git(platform, project_id, infra_url, "infra").json()

    asked = platform.post(f"/api/projects/{project_id}/stages/discovered/runs", json={"commit_sha": app_head})
    assert asked.status_code == 409 and "several repositories" in asked.json()["detail"]
    started = platform.post(f"/api/projects/{project_id}/stages/discovered/runs", json={})
    inputs = started.json()["run"]["inputs"]
    assert inputs["commit_sha"] is None
    assert sorted(inputs["snapshot_ids"]) == sorted([f"repo:{app_source['id']}@{app_head}",
                                                    f"repo:{infra_source['id']}@{infra_head}"])
    run_jobs(platform)

    view = platform.get(f"/api/projects/{project_id}/detections").json()
    files = {d["file"].split("/", 1)[0] for s in view["services"] for d in s["detections"]}
    assert files == {"app", "infra"}  # every finding names its repository

    graph = platform.get(f"/api/projects/{project_id}/graph").json()
    assert graph["status"] == "COMPLETE" and graph["run"]["snapshot_ids"] == sorted(inputs["snapshot_ids"])
    by_kind = {}
    for e in graph["entities"]:
        by_kind.setdefault(e["properties"].get("kind"), []).append(e)
    assert sorted(e["name"] for e in by_kind["repository"]) == ["app", "infra"]
    assert sorted(e["name"] for e in by_kind["workload"]) == ["completion-api", "tgi"]
    assert [e["name"] for e in by_kind["root_module"]] == ["infra"]
    assert {c["name"] for c in graph["connectors"]} == {"repository", "terraform:infra/infra"}
    names = {e["id"]: e["name"] for e in graph["entities"]}
    edges = {(names[r["source_entity"]], r["relationship_type"], names[r["target_entity"]]): r
             for r in graph["relationships"]}
    depends = edges[("completion-api", "DEPENDS_ON", "tgi")]  # OPENAI_BASE_URL=http://tgi.llm.svc.cluster.local/v1
    assert "app/k8s/api.yaml:13 OPENAI_BASE_URL names host tgi" in depends["evidence"]
    assert ("infra", "CONTAINS", "infra") in edges  # the infra repository holds its Terraform root
    # every relationship carries the evidence it rests on
    assert all(r["evidence"] for r in graph["relationships"])


@needs_semgrep
def test_discovery_through_the_github_app(platform, tmp_path, monkeypatch):
    url, head = bare_repo(tmp_path, FIXTURES / "py-anthropic-support" / "repo")
    github = FakeGitHub(clone_url=url, head=head)
    monkeypatch.setitem(sources._config, "github_app", GitHubApp("123", PEM, transport=github))
    project_id = new_project(platform, "support")

    connected = platform.post(f"/api/projects/{project_id}/sources/github",
                              json={"installation_id": 7, "repository": "acme/chatbot"})
    assert connected.status_code == 201 and connected.json()["default_branch"] == "main"
    assert connected.json()["read_only"] == "enforced" and connected.json()["name"] == "chatbot"
    started = platform.post(f"/api/projects/{project_id}/stages/discovered/runs", json={})
    assert started.json()["run"]["inputs"]["commit_sha"] == head  # pinned when the run was created
    run_jobs(platform)

    view = platform.get(f"/api/projects/{project_id}/detections").json()
    assert view["run"]["commit_sha"] == head
    calls = [(d["line"], d["provider"], d["model"]) for s in view["services"] for d in s["detections"]
             if d["layer"] == "call_site"]
    assert calls == [(10, "anthropic", "claude-3-5-sonnet-20241022"), (19, "anthropic", "claude-3-5-haiku-20241022")]
    with platform.app_state.sessions() as s:
        mints = s.scalars(select(AuditLog).where(AuditLog.action == "github_app.installation_token")).all()
        purposes = [m.detail["purpose"] for m in mints]
        assert purposes == ["connect the repository", "resolve the commit to scan", f"fetch {head[:12]}"]
        assert all(github.token not in json.dumps(m.detail) for m in mints)
        events = s.scalars(select(AuditLog.detail)).all()
        assert all(github.token not in json.dumps(e) for e in events)


def test_an_installation_with_write_access_is_not_connected(platform, monkeypatch):
    github = FakeGitHub(installation_permissions={"contents": "write", "metadata": "read"})
    monkeypatch.setitem(sources._config, "github_app", GitHubApp("123", PEM, transport=github))
    project_id = new_project(platform)
    response = platform.post(f"/api/projects/{project_id}/sources/github",
                             json={"installation_id": 7, "repository": "acme/chatbot"})
    assert response.status_code == 422 and "read-only" in response.json()["detail"]
    assert not any(method == "POST" for method, *_ in github.requests)  # no token was ever minted
    assert platform.get(f"/api/projects/{project_id}/sources").json()["sources"] == []


@needs_semgrep
def test_a_public_repository_needs_no_token_and_orbis_then_holds_none(platform, tmp_path):
    url, head = bare_repo(tmp_path, FIXTURES / "py-openai-chatbot" / "repo")
    project_id = new_project(platform)
    source = platform.post(f"/api/projects/{project_id}/sources/git", json={"url": url, "name": "chatbot"}).json()
    assert (source["read_only"], source.get("token")) == ("public", None)
    started = platform.post(f"/api/projects/{project_id}/stages/discovered/runs", json={})
    assert started.json()["run"]["inputs"]["commit_sha"] == head
    run_jobs(platform)
    with platform.app_state.sessions() as s:
        assert s.scalars(select(Credential)).all() == []
        assert s.get(StageRun, uuid.UUID(started.json()["run"]["id"])).status.value == "succeeded"
