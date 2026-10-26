"""
Repository sources: the repositories a project's code comes from, and Orbis's
read-only access to them. A project has one or more; Discovery fetches every
one (orbis.platform.discovery).

Two ways to grant access:

  github  the Orbis GitHub App. The customer installs it with contents: read and metadata: read; Orbis refuses
          an installation that holds any other permission, and for each use mints a token scoped to the one
          repository and read-only, valid for an hour, never stored (orbis.platform.github_app).
  git     any HTTPS git host (GitHub, GitLab, Bitbucket, Azure DevOps, a self-hosted server), with an access token
          the customer creates for Orbis. The token is sealed with the credential keys and opened, audit-logged,
          only to read the repository (orbis.platform.credentials). Where the host says what a token may do,
          Orbis refuses one that can write: a GitHub classic token's scopes, a GitLab token's scopes. Where it
          can't tell (a GitHub fine-grained token, other hosts), the source says read-only is unverified.
          A public repository needs no token: Orbis then holds nothing that could write.

Either way Orbis only lists refs and fetches (git ls-remote, git fetch, orbis.platform.workspace): it never
pushes, and it runs nothing it fetched. Connecting checks access right away, and records the default branch.

Every token mint and every use of a stored token is audit-logged in a transaction of its own, so the record
survives whatever the caller does next.
"""
# No `from __future__ import annotations`: FastAPI resolves the route dependencies (DB, CurrentUser) from live
# annotations.
import json
import re
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from orbis.platform import audit, credentials
from orbis.platform.github_app import (
    REPOSITORY,
    GitHubApp,
    GitHubAppError,
    InstallationToken,
    Transport,
    http_transport,
)
from orbis.platform.models import Credential, Project, RepoSource, SourceKind
from orbis.platform.settings import Settings
from orbis.platform.workspace import SourceError, git_fetch, git_head

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
TOKEN_KIND = "git_token"
# GitHub classic token scopes that can change something; any other scope only reads
GITHUB_WRITE_SCOPES = re.compile(r"^(repo|public_repo|workflow|delete_repo|admin:.*|write:.*|codespace|project)$")
GITLAB_READ_SCOPES = {"read_repository", "read_api", "read_user", "read_registry"}

_config: dict[str, Any] = {"github_app": None, "keys": credentials.KeyRing(()), "transport": http_transport,
                           "allow_file_urls": False}


def configure(settings: Settings, *, github_app: GitHubApp | None = None, transport: Transport | None = None,
              allow_file_urls: bool = False) -> None:
    """What sources are reached with: the GitHub App (if configured), the credential keys, the HTTP transport."""
    _config.update(github_app=github_app or GitHubApp.from_settings(settings),
                   keys=credentials.KeyRing(settings.credential_keys), transport=transport or http_transport,
                   allow_file_urls=allow_file_urls)


class AccessError(ValueError):
    """The repository can't be reached, or not with read-only access."""


def _app() -> GitHubApp:
    if _config["github_app"] is None:
        raise GitHubAppError("the Orbis GitHub App isn't configured: set ORBIS_GITHUB_APP_ID and "
                             "ORBIS_GITHUB_APP_PRIVATE_KEY_FILE")
    return _config["github_app"]


def _mint(session: Session, project: Project, source: RepoSource | None, installation_id: int, repository: str, *,
          actor: str, purpose: str) -> InstallationToken:
    """An installation token, audit-logged in a transaction of its own (committed whatever happens next)."""
    token = _app().installation_token(installation_id, repository)
    with Session(session.get_bind()) as log:
        audit.record(log, actor=actor, action="github_app.installation_token", org_id=project.org_id,
                     target_type="project", target_id=project.id,
                     detail={"installation_id": installation_id, "repository": repository, "purpose": purpose,
                             "source_id": str(source.id) if source else None, "permissions": token.permissions})
        log.commit()
    return token


def _open_token(session: Session, project: Project, source: RepoSource, *, actor: str, purpose: str) -> str:
    """A git source's token, opened (and the use audit-logged) in a transaction of its own."""
    with Session(session.get_bind()) as own:
        try:
            return credentials.use(own, _config["keys"], source.credential_id, org_id=project.org_id, actor=actor,
                                   purpose=purpose)
        except credentials.CredentialError as e:
            raise AccessError(f"{source.name}: the access token can't be used: {e}") from None


# --- checking a token is read-only --------------------------------------------------------

def token_scopes(url: str, token: str) -> tuple[list[str], bool]:
    """(what the host says the token may do, whether that's known). AccessError if it can write."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.strip("/").removesuffix(".git")
    transport = _config["transport"]
    if host in ("github.com", "www.github.com"):
        status, headers, _ = transport("GET", f"https://api.github.com/repos/{path}",
                                       {"Authorization": f"token {token}", "Accept": "application/vnd.github+json",
                                        "User-Agent": "orbis"}, None)
        scopes_header = next((v for k, v in headers.items() if k.lower() == "x-oauth-scopes"), None)
        if status in (401, 403, 404):
            raise AccessError(f"GitHub answered {status} for {path} with this token: it can't read the repository")
        if scopes_header is None:  # a fine-grained token: GitHub doesn't say what it may do
            return [], False
        scopes = sorted(s.strip() for s in scopes_header.split(",") if s.strip())
        writable = [s for s in scopes if GITHUB_WRITE_SCOPES.match(s)]
        if writable:
            raise AccessError(f"this GitHub token can write ({', '.join(writable)}). Give Orbis a fine-grained "
                              "token with Contents: read-only, or install the Orbis GitHub App")
        return scopes, True
    if "gitlab" in host:
        status, _, body = transport("GET", f"{parsed.scheme}://{parsed.netloc}/api/v4/personal_access_tokens/self",
                                    {"PRIVATE-TOKEN": token, "User-Agent": "orbis"}, None)
        if status != 200:
            return [], False
        try:
            scopes = sorted(json.loads(body).get("scopes", []))
        except (ValueError, AttributeError):
            return [], False
        writable = [s for s in scopes if s not in GITLAB_READ_SCOPES]
        if writable:
            raise AccessError(f"this GitLab token can do more than read ({', '.join(writable)}). Give Orbis a token "
                              "with only read_repository")
        return scopes, True
    return [], False


def _username(url: str, given: str | None) -> str:
    """Who the host takes the token from: given, else what each host expects for a token."""
    if given:
        return given
    host = (urlparse(url).hostname or "").lower()
    if "gitlab" in host:
        return "oauth2"
    if "bitbucket" in host:
        return "x-token-auth"
    return "x-access-token"


def check_url(url: str) -> str:
    url = url.strip()
    parsed = urlparse(url)
    if parsed.scheme != "https" and not (_config["allow_file_urls"] and parsed.scheme == "file"):
        raise AccessError("a repository URL must start with https://")
    if parsed.username or parsed.password:
        raise AccessError("put the access token in its own field, not in the URL")
    if parsed.scheme == "https" and not parsed.hostname:
        raise AccessError(f"{url!r} isn't a repository URL")
    return url


def _name(given: str | None, url_or_repository: str) -> str:
    name = (given or url_or_repository.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")).strip()
    if not NAME.match(name) or name in (".", ".."):
        raise AccessError(f"{name!r} can't name a repository: use letters, digits, '.', '_' and '-'")
    return name


# --- adding and removing sources ------------------------------------------------------------

def sources_of(session: Session, project_id: uuid.UUID) -> list[RepoSource]:
    return list(session.scalars(select(RepoSource).where(RepoSource.project_id == project_id)
                                .order_by(RepoSource.name)))


def _add(session: Session, project: Project, source: RepoSource, *, actor: str) -> RepoSource:
    if any(s.name == source.name for s in sources_of(session, project.id)):
        raise AccessError(f"this project already has a repository named {source.name!r}; give this one another name")
    session.add(source)
    audit.record(session, actor=actor, action="repo_source.connect", org_id=project.org_id, target_type="project",
                 target_id=project.id, detail={"kind": source.kind.value, "name": source.name, "url": source.url,
                                               "read_only": source.read_only})
    return source


def add_github(session: Session, project: Project, installation_id: int, repository: str, *, actor: str,
               name: str | None = None, created_by: uuid.UUID | None = None) -> RepoSource:
    """Connect a repository through the Orbis GitHub App, after checking the installation is read-only."""
    app = _app()
    app.check_installation(installation_id)
    token = _mint(session, project, None, installation_id, repository, actor=actor, purpose="connect the repository")
    repo = app.repository(token, repository)
    return _add(session, project, RepoSource(
        id=uuid.uuid4(), project_id=project.id, name=_name(name, repo.full_name), kind=SourceKind.GITHUB,
        url=repo.clone_url, default_branch=repo.default_branch, github_installation_id=installation_id,
        github_repository=repo.full_name, read_only="enforced", created_by=created_by), actor=actor)


def add_git(session: Session, project: Project, url: str, token: str | None, *, actor: str,
            name: str | None = None, branch: str | None = None, username: str | None = None,
            created_by: uuid.UUID | None = None) -> RepoSource:
    """Connect a repository on any HTTPS git host, with an access token or (public) without one. A token is checked
    (it reads the repository, and can't write where the host says so) and stored sealed."""
    url = check_url(url)
    token = (token or "").strip() or None
    name = _name(name, url)
    scopes, verified = token_scopes(url, token) if token else ([], True)
    username = _username(url, username)
    branch, _head = git_head(url, branch or None, token=token, username=username,
                             allow_file=_config["allow_file_urls"])
    credential = credentials.store(
        session, _config["keys"], org_id=project.org_id, project_id=project.id, kind=TOKEN_KIND,
        name=f"{project.name}/{name} repository token {uuid.uuid4().hex[:6]}", secret=token, scopes=scopes,
        actor=actor, created_by=created_by) if token else None
    read_only = "public" if not token else "verified" if verified else "unverified"
    return _add(session, project, RepoSource(
        id=uuid.uuid4(), project_id=project.id, name=name, kind=SourceKind.GIT, url=url, default_branch=branch,
        credential_id=credential.id if credential else None, username=username, read_only=read_only,
        created_by=created_by), actor=actor)


def remove(session: Session, project: Project, source: RepoSource, *, actor: str) -> None:
    """Disconnect a repository; its stored token, if any, is revoked."""
    if source.credential_id:
        credentials.revoke(session, source.credential_id, org_id=project.org_id, actor=actor)
    audit.record(session, actor=actor, action="repo_source.disconnect", org_id=project.org_id, target_type="project",
                 target_id=project.id, detail={"name": source.name, "url": source.url})
    session.delete(source)


# --- reading a source ------------------------------------------------------------------------

def head(session: Session, project: Project, source: RepoSource, *, actor: str) -> str:
    """The commit at the head of the source's default branch, now."""
    if source.kind is SourceKind.GITHUB:
        token = _mint(session, project, source, source.github_installation_id, source.github_repository,
                      actor=actor, purpose="resolve the commit to scan")
        return _app().head_commit(token, source.github_repository, source.default_branch)
    token = _open_token(session, project, source, actor=actor, purpose="resolve the commit to scan") \
        if source.credential_id else None
    return git_head(source.url, source.default_branch, token=token, username=source.username,
                    allow_file=_config["allow_file_urls"])[1]


def fetch(session: Session, project: Project, source: RepoSource, commit: str, dest: Path, *, actor: str) -> None:
    """Check out exactly `commit` of the source into `dest` (shallow, nothing run, .git removed)."""
    if source.kind is SourceKind.GITHUB:
        token = _mint(session, project, source, source.github_installation_id, source.github_repository,
                      actor=actor, purpose=f"fetch {commit[:12]}")
        fetched = git_fetch(dest, source.url, commit, token=token.token, allow_file=_config["allow_file_urls"])
    else:
        token = _open_token(session, project, source, actor=actor, purpose=f"fetch {commit[:12]}") \
            if source.credential_id else None
        fetched = git_fetch(dest, source.url, commit, token=token, username=source.username,
                            allow_file=_config["allow_file_urls"])
    if fetched != commit:
        raise SourceError(f"{source.name}: fetched {fetched}, not the pinned commit {commit}")


def source_json(source: RepoSource, credential: Credential | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"id": str(source.id), "name": source.name, "kind": source.kind.value, "url": source.url,
                           "default_branch": source.default_branch, "read_only": source.read_only,
                           "created_at": source.created_at.isoformat() if source.created_at else None}
    if source.kind is SourceKind.GITHUB:
        out |= {"repository": source.github_repository, "installation_id": source.github_installation_id}
    elif credential is not None:
        out |= {"token": {"scopes": credential.scopes, "revoked": credential.revoked_at is not None,
                          "last_used_at": credential.last_used_at.isoformat() if credential.last_used_at else None}}
    return out


# --- the API --------------------------------------------------------------------------------

class GitHubSourceIn(BaseModel):
    installation_id: int = Field(gt=0)
    repository: str = Field(pattern=REPOSITORY.pattern)
    name: str | None = Field(default=None, max_length=100)


class GitSourceIn(BaseModel):
    url: str = Field(min_length=9, max_length=500)
    token: SecretStr | None = None  # none: a public repository
    branch: str | None = Field(default=None, max_length=200)
    name: str | None = Field(default=None, max_length=100)
    username: str | None = Field(default=None, max_length=100)


def register_routes(app: FastAPI, *, DB, CurrentUser, own_project) -> None:
    """Add the repository sources API to the platform app."""
    from orbis.platform.audit import user_actor

    def listing(session: Session, project: Project) -> dict[str, Any]:
        rows = sources_of(session, project.id)
        tokens = {c.id: c for c in session.scalars(select(Credential).where(
            Credential.id.in_([s.credential_id for s in rows if s.credential_id])))}
        return {"sources": [source_json(s, tokens.get(s.credential_id)) for s in rows],
                "github_app": _config["github_app"] is not None,
                "can_store_tokens": _config["keys"].can_seal}

    def added(session: Session, add) -> dict[str, Any]:
        try:
            source = add()
            session.commit()
        except (AccessError, SourceError, GitHubAppError) as e:
            session.rollback()
            raise HTTPException(503 if "isn't configured" in str(e) else 422, str(e)) from None
        except credentials.CredentialError as e:
            session.rollback()
            raise HTTPException(503, str(e)) from None
        except IntegrityError:
            session.rollback()
            raise HTTPException(409, "that repository is already connected") from None
        return source_json(source)

    @app.get("/api/projects/{project_id}/sources")
    def list_sources(project_id: uuid.UUID, user: CurrentUser, session: DB):
        return listing(session, own_project(session, user, project_id))

    @app.post("/api/projects/{project_id}/sources/github", status_code=201)
    def add_github_source(project_id: uuid.UUID, body: GitHubSourceIn, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        return added(session, lambda: add_github(session, project, body.installation_id, body.repository,
                                                 name=body.name, actor=user_actor(user.id), created_by=user.id))

    @app.post("/api/projects/{project_id}/sources/git", status_code=201)
    def add_git_source(project_id: uuid.UUID, body: GitSourceIn, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        token = body.token.get_secret_value() if body.token else None
        return added(session, lambda: add_git(session, project, body.url, token,
                                              name=body.name, branch=body.branch, username=body.username,
                                              actor=user_actor(user.id), created_by=user.id))

    @app.delete("/api/projects/{project_id}/sources/{source_id}", status_code=204)
    def remove_source(project_id: uuid.UUID, source_id: uuid.UUID, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        source = session.get(RepoSource, source_id)
        if source is None or source.project_id != project.id:
            raise HTTPException(404, "No such repository")
        remove(session, project, source, actor=user_actor(user.id))
        session.commit()
        return Response(status_code=204)
