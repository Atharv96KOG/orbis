"""
The Orbis GitHub App: read-only access to a customer's repository.

The customer installs the App on their account with two permissions:
contents: read and metadata: read. Orbis authenticates as the App with a
JWT that lasts ten minutes, signed RS256 by the App's private key. That key
is read from ORBIS_GITHUB_APP_PRIVATE_KEY_FILE, a file rather than an env
var, which child processes would inherit.

For each use, Orbis mints an installation token scoped to the one repository
and to read-only permissions. Tokens last an hour, are registered for
redaction and are never stored; callers audit-log every mint.

Connecting checks the installation itself: Orbis refuses one that holds any
permission beyond read.
"""
from __future__ import annotations

import base64
import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from orbis.connect import secrets as secret_registry

API_URL = "https://api.github.com"
READ_ONLY = {"contents": "read", "metadata": "read"}
REPOSITORY = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")

Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], bytes]]


def http_transport(method: str, url: str, headers: dict[str, str], body: bytes | None):
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read()


class GitHubAppError(RuntimeError):
    pass


@dataclass(frozen=True)
class InstallationToken:
    token: str
    expires_at: str
    permissions: dict[str, str]


@dataclass(frozen=True)
class Repository:
    full_name: str
    default_branch: str
    clone_url: str
    private: bool


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class GitHubApp:
    def __init__(self, app_id: str, private_key_pem: bytes, *, api_url: str = API_URL,
                 transport: Transport = http_transport, clock: Callable[[], float] = time.time):
        key = serialization.load_pem_private_key(private_key_pem, password=None)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise GitHubAppError("the GitHub App private key must be an RSA key (GitHub issues RSA keys)")
        self.app_id = str(app_id)
        self._key = key
        self.api_url = api_url.rstrip("/")
        self._transport, self._clock = transport, clock

    @classmethod
    def from_settings(cls, settings) -> GitHubApp | None:
        if not (settings.github_app_id and settings.github_app_private_key_file):
            return None
        pem = Path(settings.github_app_private_key_file).read_bytes()
        return cls(settings.github_app_id, pem, api_url=settings.github_api_url)

    def jwt(self) -> str:
        now = int(self._clock())
        header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
        claims = _b64url(json.dumps({"iat": now - 60, "exp": now + 540, "iss": self.app_id},
                                    separators=(",", ":")).encode())
        signing_input = f"{header}.{claims}".encode()
        signature = self._key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        return f"{header}.{claims}.{_b64url(signature)}"

    def _request(self, method: str, path: str, *, auth: str, body: dict | None = None) -> tuple[int, dict]:
        headers = {"Authorization": auth, "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "orbis"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        status, _headers, raw = self._transport(method, f"{self.api_url}{path}", headers, data)
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            payload = {}
        return status, payload if isinstance(payload, dict) else {"items": payload}

    def _fail(self, what: str, status: int, payload: dict) -> GitHubAppError:
        return GitHubAppError(f"{what}: GitHub answered {status}: {payload.get('message', 'no message')}")

    def check_installation(self, installation_id: int) -> dict[str, str]:
        """The installation's permissions; GitHubAppError unless every one is read-only."""
        status, payload = self._request("GET", f"/app/installations/{int(installation_id)}", auth=f"Bearer {self.jwt()}")
        if status != 200:
            raise self._fail(f"installation {installation_id}", status, payload)
        permissions = payload.get("permissions", {})
        writable = sorted(name for name, level in permissions.items() if level != "read")
        if writable:
            raise GitHubAppError(f"installation {installation_id} can write ({', '.join(writable)}); Orbis needs an "
                                 "installation with read-only permissions (contents: read, metadata: read)")
        return permissions

    def installation_token(self, installation_id: int, repository: str) -> InstallationToken:
        """A token for one repository, with read-only permissions, valid for an hour."""
        if not REPOSITORY.match(repository):
            raise GitHubAppError(f"{repository!r} isn't a repository name (owner/name)")
        status, payload = self._request(
            "POST", f"/app/installations/{int(installation_id)}/access_tokens", auth=f"Bearer {self.jwt()}",
            body={"repositories": [repository.split("/", 1)[1]], "permissions": READ_ONLY})
        if status != 201 or "token" not in payload:
            raise self._fail(f"a token for {repository}", status, payload)
        token = InstallationToken(payload["token"], payload.get("expires_at", ""), payload.get("permissions", {}))
        secret_registry.register(token.token)
        if any(level != "read" for level in token.permissions.values()):
            raise GitHubAppError(f"GitHub granted more than read access for {repository}; refusing to use the token")
        return token

    def repository(self, token: InstallationToken, repository: str) -> Repository:
        status, payload = self._request("GET", f"/repos/{repository}", auth=f"token {token.token}")
        if status != 200:
            raise self._fail(repository, status, payload)
        return Repository(payload["full_name"], payload["default_branch"], payload["clone_url"],
                          bool(payload.get("private")))

    def head_commit(self, token: InstallationToken, repository: str, ref: str) -> str:
        status, payload = self._request("GET", f"/repos/{repository}/commits/{ref}", auth=f"token {token.token}")
        if status != 200 or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", payload.get("sha", "")):
            raise self._fail(f"{repository}@{ref}", status, payload)
        return payload["sha"]
