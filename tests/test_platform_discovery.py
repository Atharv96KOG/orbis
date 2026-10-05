"""Tests for repository access (GitHub App, git, zip), the Discovered stage, and the review loop."""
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
from orbis.platform import discovery, jobs, workspace
from orbis.platform.app import create_app
from orbis.platform.db import Base, make_engine
from orbis.platform.github_app import READ_ONLY, GitHubApp, GitHubAppError
from orbis.platform.models import AuditLog, StageRun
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


def zip_dir(root: Path, top: str = "repo-main") -> bytes:
    return make_zip({f"{top}/{p.relative_to(root).as_posix()}": p.read_bytes()
                     for p in sorted(root.rglob("*")) if p.is_file()})


# --- zip ----------------------------------------------------------------------------

@pytest.mark.parametrize("entries, symlink, message", [
    ({"../evil.py": b"x"}, None, "leaves the archive"),
    ({"/etc/cron.d/x": b"x"}, None, "leaves the archive"),
    ({"a/../../evil": b"x"}, None, "leaves the archive"),
    ({"C:/x.py": b"x"}, None, "leaves the archive"),
    ({"ok.py": b"x"}, "link", "symlinks aren't allowed"),
    ({}, None, "empty"),
])
def test_unsafe_uploads_are_refused(entries, symlink, message):
    with pytest.raises(workspace.SourceError, match=message):
        workspace.check_zip(make_zip(entries, symlink=symlink))


def test_size_and_count_limits_hold_while_unpacking(tmp_path, monkeypatch):
    with pytest.raises(workspace.SourceError, match="not a zip"):
        workspace.check_zip(b"PK not really")
    monkeypatch.setattr(workspace, "MAX_FILES", 2)
    with pytest.raises(workspace.SourceError, match="more than 2 entries"):
        workspace.check_zip(make_zip({"a": b"", "b": b"", "c": b""}))
    monkeypatch.setattr(workspace, "MAX_FILES", 100)
    monkeypatch.setattr(workspace, "MAX_UNPACKED_BYTES", 1000)
    with pytest.raises(workspace.SourceError, match="unpacks to more than"):
        workspace.extract_zip(make_zip({"big.txt": b"0" * 5000}), tmp_path / "out")


def test_an_upload_unpacks_without_its_top_level_directory(tmp_path):
    workspace.extract_zip(make_zip({"repo-main/app/x.py": b"print(1)", "repo-main/README": b"hi"}), tmp_path / "out")
    assert sorted(p.relative_to(tmp_path / "out").as_posix() for p in (tmp_path / "out").rglob("*") if p.is_file()) \
        == ["README", "app/x.py"]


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


def bare_repo(tmp_path: Path, source: Path) -> tuple[str, str]:
    """A bare repository holding `source`, and its head commit."""
    work = tmp_path / "work"
    shutil.copytree(source, work)
    (work / "hooks-would-run.sh").write_text("touch /tmp/orbis-pwned\n")
    os.symlink("/etc/passwd", work / "secrets-link")
    git(work, "init", "-q")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "initial")
    git(tmp_path, "clone", "-q", "--bare", str(work), str(tmp_path / "bare.git"))
    git(tmp_path / "bare.git", "config", "uploadpack.allowAnySHA1InWant", "true")
    return f"file://{tmp_path / 'bare.git'}", git(work, "rev-parse", "HEAD")


def test_git_fetch_checks_out_one_commit_and_no_git_metadata(tmp_path):
    url, head = bare_repo(tmp_path, FIXTURES / "py-openai-chatbot" / "repo")
    for ref in ("main", head):
        dest = tmp_path / f"checkout-{ref[:7]}"
        assert workspace.git_fetch(dest, url, ref, allow_file=True) == head
        assert (dest / "app" / "llm.py").is_file() and not (dest / ".git").exists()
        link = dest / "secrets-link"
        assert link.is_file() and not link.is_symlink() and link.read_text() == "/etc/passwd"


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
    monkeypatch.setitem(discovery._config, "github_app", None)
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


def upload(client, project_id, data: bytes):
    return client.put(f"/api/projects/{project_id}/source/zip", content=data,
                      headers={"Content-Type": "application/zip"})


def test_discovered_needs_a_repository_first(platform):
    project_id = new_project(platform)
    response = platform.post(f"/api/projects/{project_id}/stages/discovered/runs", json={})
    assert response.status_code == 409 and "Connect a GitHub repository or upload a zip" in response.json()["detail"]
    assert platform.get(f"/api/projects/{project_id}/source").status_code == 404


def test_uploads_are_checked_and_limited(platform, monkeypatch):
    project_id = new_project(platform)
    bad = upload(platform, project_id, make_zip({"../escape.py": b"x"}))
    assert bad.status_code == 422 and "leaves the archive" in bad.json()["detail"]
    monkeypatch.setattr(discovery, "MAX_UPLOAD_BYTES", 10)
    assert upload(platform, project_id, b"x" * 100).status_code == 413
    assert platform.get(f"/api/projects/{project_id}/source").status_code == 404


def test_the_github_app_must_be_configured(platform):
    project_id = new_project(platform)
    response = platform.put(f"/api/projects/{project_id}/source/github",
                            json={"installation_id": 7, "repository": "acme/chatbot"})
    assert response.status_code == 503 and "ORBIS_GITHUB_APP_ID" in response.json()["detail"]


@needs_semgrep
def test_discovery_of_an_uploaded_zip_and_the_review_loop(platform, tmp_path):
    project_id = new_project(platform)
    data = zip_dir(FIXTURES / "py-openai-chatbot" / "repo")
    source = upload(platform, project_id, data).json()
    assert source["kind"] == "zip" and len(source["sha256"]) == 64

    started = platform.post(f"/api/projects/{project_id}/stages/discovered/runs", json={})
    assert started.status_code == 202
    assert started.json()["run"]["inputs"]["snapshot_ids"] == [f"upload:{source['sha256']}"]
    run_jobs(platform)

    with platform.app_state.sessions() as s:
        run = s.get(StageRun, uuid.UUID(started.json()["run"]["id"]))
        assert run.status.value == "succeeded", run.error
        snapshot_key, detections_key, runtime_key = run.artifacts
        assert run.headline["frontier_services"].amount == 1 and "traffic_without_code" not in run.headline
    store = platform.app_state.store
    found = json.loads(store.get(runtime_key))
    assert found["runtime_evidence"] is False and [e["status"] for e in found["edges"]] == ["no_runtime_evidence"]
    assert workspace.snapshot_files(store.get(snapshot_key))[0] == "Dockerfile"
    assert json.loads(store.get(detections_key))["ruleset_version"].startswith("orbis-rules@")

    view = platform.get(f"/api/projects/{project_id}/detections").json()
    assert [s["service"] for s in view["services"]] == ["chatbot"]
    detections = view["services"][0]["detections"]
    calls = [d for d in detections if d["layer"] == "call_site"]
    assert [(d["line"], d["provider"], d["model"]) for d in calls] == [
        (9, "openai", "gpt-4o-mini"), (17, "openai", "gpt-4.1"), (22, "openai", "text-embedding-3-small")]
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
    added = platform.post(base, json={"file": "app/main.py", "line": 11, "provider": "anthropic",
                                      "model": "claude-3-5-haiku-latest", "note": "through a wrapper"})
    assert added.status_code == 201 and added.json()["detection"]["status"] == "added"
    assert added.json()["test_case"]["detected"] is None
    for body, message in (({"file": "nope.py", "line": 1, "provider": "openai"}, "isn't in the scanned snapshot"),
                          ({"file": "app/main.py", "line": 999, "provider": "openai"}, "has 15 lines")):
        response = platform.post(base, json=body)
        assert response.status_code == 422 and message in response.json()["detail"]

    cases = platform.get(f"/api/projects/{project_id}/detector-test-cases").json()["test_cases"]
    assert [c["action"] for c in cases] == ["corrected", "rejected", "added"]
    assert len({c["snapshot_sha256"] for c in cases}) == 1 and all(c["detector_version"] or c["action"] == "added"
                                                                    for c in cases)

    # each correction replays against its snapshot; the detector hasn't learned them yet, so all three fail
    replayed = detect_eval.replay(discovery.correction_cases(tmp_path / "replay", platform.settings))
    assert [(c.file, c.line, ok) for c, ok, _ in replayed] == [
        ("app/llm.py", 17, False), ("app/llm.py", 22, False), ("app/main.py", 11, False)]
    assert "expected openai gpt-4.1-mini, got openai gpt-4.1" in replayed[0][2]


@needs_semgrep
def test_discovery_through_the_github_app(platform, tmp_path, monkeypatch):
    url, head = bare_repo(tmp_path, FIXTURES / "py-anthropic-support" / "repo")
    github = FakeGitHub(clone_url=url, head=head)
    monkeypatch.setitem(discovery._config, "github_app", GitHubApp("123", PEM, transport=github))
    monkeypatch.setitem(discovery._config, "allow_file_urls", True)
    project_id = new_project(platform, "support")

    connected = platform.put(f"/api/projects/{project_id}/source/github",
                             json={"installation_id": 7, "repository": "acme/chatbot"})
    assert connected.status_code == 200 and connected.json()["default_branch"] == "main"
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
        assert purposes[:2] == ["connect the repository", "resolve the commit to scan"]
        assert purposes[2].startswith("clone for run ") and len(mints) == 3
        assert all(github.token not in json.dumps(m.detail) for m in mints)
        events = s.scalars(select(AuditLog.detail)).all()
        assert all(github.token not in json.dumps(e) for e in events)


def test_an_installation_with_write_access_is_not_connected(platform, monkeypatch):
    github = FakeGitHub(installation_permissions={"contents": "write", "metadata": "read"})
    monkeypatch.setitem(discovery._config, "github_app", GitHubApp("123", PEM, transport=github))
    project_id = new_project(platform)
    response = platform.put(f"/api/projects/{project_id}/source/github",
                            json={"installation_id": 7, "repository": "acme/chatbot"})
    assert response.status_code == 422 and "read-only" in response.json()["detail"]
    assert not any(method == "POST" for method, *_ in github.requests)  # no token was ever minted
    assert platform.get(f"/api/projects/{project_id}/source").status_code == 404
