"""
Read-only GitHub connector.

Authenticates with the GITHUB_TOKEN environment variable and reads one org
(or user) through the REST API -- github.com, or GitHub Enterprise Server via
`api_url` -- using GET requests only. It never clones a repo or reads source
code: the only file contents it fetches are workflow files under
.github/workflows/ and, if asked, CODEOWNERS. Files over the contents API's
1 MB limit are read through the git blobs API.

Emits:
  the org/user                   identity  org CONTAINS repo
  repos                          source    repo CONTAINS workflow
  workflows (name, path, triggers)  source  workflow CALLS workflow (reusable)
  deploy targets                 see below workflow DEPLOYED_TO target
  CODEOWNERS teams/users         identity  repo OWNED_BY owner  (optional)

A user's private repos are listed when the token belongs to that user (via
/user/repos); otherwise only what /users/{owner}/repos shows. With
`repositories`, only those repos are read -- each fetched directly with
GET /repos/{owner}/{name}, nothing else listed -- and one that can't be found
is a warning. A repo's URL is
its provider_id, so other connectors (e.g. the repository connector) can match it.

A deploy relationship is only created when a workflow job names its target
outright -- never inferred from a name or command:
  - `environment: production` (GitHub's own deployment-target concept); an
    expression like `${{ inputs.env }}` is not a clear target and is skipped
  - a literal ARN of a deployable AWS resource (EKS/ECS cluster, ECS service,
    Lambda function). IAM role ARNs (`role-to-assume`) are credentials, not
    targets.
  - inside a job that declares an `environment:` (a deployment job), an
    `aws s3 sync|cp <local> s3://bucket` whose destination is a literal bucket;
    bucket names are globally unique, so the target is unambiguous.
The ARN lets identity resolution merge the target with the entity the AWS
connector collected.

A reusable workflow call (`jobs.<id>.uses`) becomes a CALLS edge when the
called workflow is in the collected org; calls into other orgs are listed in
the `calls_workflows` attribute only.

Rate limits are waited out (up to `max_wait` seconds per wait) and 5xx
responses are retried with backoff. Dynamic workflows (CodeQL default setup
etc.) have no file and are skipped. CODEOWNERS email owners are skipped; only
@user and @org/team are kept.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shlex
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlencode

import yaml

from orbis.connect import secrets
from orbis.connect.connectors.base import Connector
from orbis.connect.models import (
    EntityType,
    Observation,
    RelationshipClass,
    RelationshipType,
)

API_URL = "https://api.github.com"
CODEOWNERS_PATHS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")

DEPLOYABLE_ARN = re.compile(
    r"arn:aws[a-z-]*:(?P<service>eks|ecs|lambda):(?P<region>[a-z0-9-]+):(?P<account>\d{12}):"
    r"(?P<resource>(?:cluster|service)/[\w./-]+|function:[\w-]+)"
)
DEPLOY_TARGET_TYPES = {"eks": EntityType.CONTAINER, "ecs": EntityType.CONTAINER, "lambda": EntityType.COMPUTE}
BUCKET_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
# `aws s3 sync|cp` options that take a value, so the value isn't mistaken for a path
S3_VALUE_OPTIONS = {
    "--exclude", "--include", "--acl", "--cache-control", "--content-type", "--content-encoding",
    "--content-disposition", "--content-language", "--expires", "--metadata", "--metadata-directive",
    "--storage-class", "--sse", "--sse-kms-key-id", "--sse-c", "--sse-c-key", "--region", "--profile",
    "--endpoint-url", "--grants", "--website-redirect", "--expected-size", "--page-size", "--source-region",
}
REUSABLE_WORKFLOW = re.compile(r"^(?:(?P<repo>[\w.-]+/[\w.-]+)/|\./)(?P<path>\.github/workflows/[^@]+?)(?:@.*)?$")

RETRY_STATUSES = {500, 502, 503, 504}

# (url, request headers) -> (status, response headers, body)
Transport = Callable[[str, dict[str, str]], tuple[int, dict[str, str], bytes]]


class GitHubError(RuntimeError):
    pass


def urllib_transport(url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read()


class GitHubClient:
    """GET-only REST client with Link-header pagination, rate-limit waits and retries. A 404 reads as None."""

    def __init__(self, token: str, transport: Transport = urllib_transport, api_url: str = API_URL,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time,
                 max_retries: int = 5, max_wait: float = 900):
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "orbis-connect",
        }
        self._transport = transport
        self.api_url = api_url.rstrip("/")
        self._sleep, self._clock = sleep, clock
        self.max_retries, self.max_wait = max_retries, max_wait

    def get(self, path: str, **params) -> Any:
        return self._request(self._url(path, params))[0]

    def paginate(self, path: str, key: str | None = None, **params) -> Iterator[dict[str, Any]]:
        url = self._url(path, {"per_page": 100, **params})
        while url:
            data, url = self._request(url)
            if data is None:
                return
            yield from (data[key] if key else data)

    def _url(self, path: str, params: dict[str, Any]) -> str:
        return f"{self.api_url}{path}" + (f"?{urlencode(params)}" if params else "")

    def _request(self, url: str) -> tuple[Any, str | None]:
        for attempt in range(self.max_retries + 1):
            status, raw_headers, body = self._transport(url, self._headers)
            headers = {k.lower(): v for k, v in raw_headers.items()}
            wait = self._wait_for(status, headers, attempt)
            if wait is None:
                break
            if attempt == self.max_retries:
                raise GitHubError(f"GET {url} returned HTTP {status} after {attempt + 1} attempts")
            if wait > self.max_wait:
                raise GitHubError(f"GET {url}: rate limited for {wait:.0f}s, longer than max_wait {self.max_wait:.0f}s")
            self._sleep(wait)

        if status == 404:
            return None, None
        if status != 200:
            raise GitHubError(f"GET {url} returned HTTP {status}")
        next_url = re.search(r'<([^>]+)>;\s*rel="next"', headers.get("link", ""))
        return json.loads(body), next_url.group(1) if next_url else None

    def _wait_for(self, status: int, headers: dict[str, str], attempt: int) -> float | None:
        """Seconds to wait before retrying, or None if the response is final."""
        rate_limited = status == 429 or (status == 403 and (
            headers.get("x-ratelimit-remaining") == "0" or "retry-after" in headers))
        if rate_limited:
            if "retry-after" in headers:
                return float(headers["retry-after"])
            if "x-ratelimit-reset" in headers:
                return max(0.0, float(headers["x-ratelimit-reset"]) - self._clock()) + 1
            return 60.0
        if status in RETRY_STATUSES:
            return float(2 ** attempt)
        return None


class GitHubConnector(Connector):
    def __init__(self, owner: str, include_codeowners: bool = False,
                 transport: Transport = urllib_transport, source: str = "github", api_url: str = API_URL,
                 sleep: Callable[[float], None] = time.sleep, repositories: list[str] | None = None):
        token = os.environ.get("GITHUB_TOKEN")
        if not token:
            raise ValueError("GITHUB_TOKEN is not set")
        if not api_url.startswith("https://"):
            raise ValueError("api_url must be an https:// URL")
        secrets.register(token)
        self.owner = owner
        self.include_codeowners = include_codeowners
        self.client = GitHubClient(token, transport, api_url, sleep=sleep)
        self.source = source
        self.repositories = [_repo_name(r) for r in repositories or []]

    def collect(self) -> list[Observation]:
        self._observed_at = datetime.now(UTC)
        self._warnings: list[str] = []
        self._calls: list[tuple[Observation, str, str, str]] = []  # (caller, repo, path, evidence)
        observations: dict[str, Observation] = {}  # keyed by external_id: an owner can recur across repos

        org = self.client.get(f"/orgs/{self.owner}")
        if org is not None:
            owner_id, github_type = f"org:{org['login'].lower()}", "Organization"
            repos_path, repos_params = f"/orgs/{self.owner}/repos", {"type": "all"}
        else:
            org = self.client.get(f"/users/{self.owner}")
            if org is None:
                raise GitHubError(f"no GitHub org or user named {self.owner!r}")
            owner_id, github_type = f"user:{org['login'].lower()}", org.get("type", "User")
            if self.repositories:
                repos_path, repos_params = None, {}
            elif (self._authenticated_login() or "").lower() == org["login"].lower():
                repos_path, repos_params = "/user/repos", {"affiliation": "owner", "visibility": "all"}
            else:
                repos_path, repos_params = f"/users/{self.owner}/repos", {"type": "owner"}

        observations[owner_id] = self._observation(owner_id, EntityType.IDENTITY, github_type, {
            "github_id": org["id"], "login": org["login"], "name": org.get("name") or org["login"],
            "description": org.get("description"), "url": org.get("html_url"),
        }, [])

        repos = self._named_repos() if self.repositories else self.client.paginate(repos_path, **repos_params)
        for repo in repos:
            repo_id = f"repo:{repo['id']}"
            evidence = f"GET /repos/{repo['full_name']}" if self.repositories else f"GET {repos_path}"
            relationships = [_edge(owner_id, RelationshipType.CONTAINS, repo_id, RelationshipClass.STRUCTURAL,
                                   evidence)]
            if self.include_codeowners:
                for owner_obs, evidence in self._codeowners(repo):
                    observations.setdefault(owner_obs.external_id, owner_obs)
                    relationships.append(_edge(repo_id, RelationshipType.OWNED_BY, owner_obs.external_id,
                                               RelationshipClass.DECLARED, evidence))
            observations[repo_id] = self._observation(repo_id, EntityType.SOURCE, "Repository", {
                "github_id": repo["id"], "name": repo["name"], "full_name": repo["full_name"],
                "visibility": repo.get("visibility"), "default_branch": repo.get("default_branch"),
                "archived": repo.get("archived"), "topics": repo.get("topics"),
                "language": repo.get("language"), "url": repo.get("html_url"), "provider_id": repo.get("html_url"),
            }, relationships)

            for obs in self._workflows(repo, repo_id):
                observations.setdefault(obs.external_id, obs)

        workflows = {
            (o.attributes["repository"].lower(), o.attributes["path"]): o.external_id
            for o in observations.values() if o.attributes["github_type"] == "Workflow"
        }
        for caller, called_repo, path, evidence in self._calls:
            called = workflows.get((called_repo.lower(), path))
            if called:
                caller.relationships.append(_edge(caller.external_id, RelationshipType.CALLS, called,
                                                  RelationshipClass.DECLARED, evidence))

        return list(observations.values())

    def _named_repos(self) -> Iterator[dict]:
        for name in self.repositories:
            repo = self.client.get(f"/repos/{self.owner}/{name}")
            if repo is None:
                self._warnings.append(f"{self.owner}/{name}: not found, or the token can't see it")
                continue
            yield repo

    def _authenticated_login(self) -> str | None:
        try:  # an installation token (GitHub App) can't call /user; that's fine
            me = self.client.get("/user")
        except GitHubError:
            return None
        return me.get("login") if me else None

    def _workflows(self, repo: dict, repo_id: str) -> Iterator[Observation]:
        full_name = repo["full_name"]
        listing = f"/repos/{full_name}/actions/workflows"
        for wf in self.client.paginate(listing, key="workflows"):
            path = wf["path"]
            if not path.startswith(".github/workflows/"):
                continue  # dynamic workflow, no file behind it
            wf_id = f"workflow:{wf['id']}"
            relationships = [_edge(repo_id, RelationshipType.CONTAINS, wf_id, RelationshipClass.STRUCTURAL,
                                   f"GET {listing}")]
            attributes = {
                "github_id": wf["id"], "name": wf.get("name"), "path": path, "state": wf.get("state"),
                "url": wf.get("html_url"), "repository": full_name,
            }

            text = self._file(full_name, path, repo.get("default_branch"))
            try:
                doc = yaml.safe_load(text) if text else None
            except yaml.YAMLError as e:
                doc, attributes["parse_error"] = None, str(e).splitlines()[0]
            calls = []
            if isinstance(doc, dict):
                attributes["triggers"] = workflow_triggers(doc)
                for target, evidence in deploy_targets(doc, path, repo):
                    yield self._observation(*target)
                    relationships.append(_edge(wf_id, RelationshipType.DEPLOYED_TO, target[0],
                                               RelationshipClass.DECLARED, evidence))
                calls = list(reusable_workflow_calls(doc, path, full_name))
                if calls:
                    attributes["calls_workflows"] = [f"{r}/{p}" for r, p, _ in calls]

            observation = self._observation(wf_id, EntityType.SOURCE, "Workflow", attributes, relationships)
            self._calls += [(observation, r, p, evidence) for r, p, evidence in calls]
            yield observation

    def _codeowners(self, repo: dict) -> Iterator[tuple[Observation, str]]:
        for path in CODEOWNERS_PATHS:  # GitHub's own lookup order; first one found wins
            text = self._file(repo["full_name"], path, repo.get("default_branch"))
            if text is None:
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                tokens = line.strip().split()
                if not tokens or tokens[0].startswith("#"):
                    continue
                for owner in tokens[1:]:
                    if not owner.startswith("@"):
                        continue  # email owner
                    login = owner[1:].lower()
                    kind = "Team" if "/" in login else "User"
                    owner_id = f"{kind.lower()}:{login}"
                    yield (self._observation(owner_id, EntityType.IDENTITY, kind, {"login": login, "name": owner}, []),
                           f"{path}:{lineno} {tokens[0]}")
            return

    def _file(self, full_name: str, path: str, ref: str | None) -> str | None:
        params = {"ref": ref} if ref else {}
        data = self.client.get(f"/repos/{full_name}/contents/{quote(path)}", **params)
        if not data or data.get("type", "file") != "file":
            return None  # missing, or a directory
        if data.get("encoding") != "base64" and data.get("sha"):
            # over the contents API's 1 MB limit: the blob API serves up to 100 MB
            data = self.client.get(f"/repos/{full_name}/git/blobs/{data['sha']}")
        if not data or data.get("encoding") != "base64":
            return None
        return base64.b64decode(data["content"]).decode("utf-8", errors="replace")

    def _observation(self, external_id: str, entity_type: EntityType, github_type: str,
                     attributes: dict[str, Any], relationships: list[dict[str, Any]]) -> Observation:
        attrs = {"github_type": github_type, **attributes}
        return Observation(
            source=self.source,
            source_type="api",
            observed_at=self._observed_at,
            external_id=external_id,
            entity_type=entity_type,
            attributes={k: v for k, v in attrs.items() if v is not None},
            relationships=relationships,
            provenance={"github_type": github_type, "owner": self.owner},
        )


def _repo_name(value: str) -> str:
    # "orbis-test", "owner/orbis-test" or "https://github.com/owner/orbis-test.git" -> "orbis-test"
    return value.strip().rstrip("/").removesuffix(".git").rsplit("/", 1)[-1]


def _edge(source: str, relationship_type: RelationshipType, target: str,
          relationship_class: RelationshipClass, evidence: str) -> dict[str, Any]:
    return {"from": source, "relationship_type": relationship_type, "target": target,
            "relationship_class": relationship_class, "evidence": [evidence]}


def workflow_triggers(doc: dict) -> list[str]:
    # YAML 1.1 reads a bare `on:` key as boolean True
    on = doc.get("on", doc.get(True))
    if isinstance(on, str):
        return [on]
    if isinstance(on, list):
        return sorted(str(e) for e in on)
    if isinstance(on, dict):
        return sorted(str(e) for e in on)
    return []


def reusable_workflow_calls(doc: dict, path: str, full_name: str) -> Iterator[tuple[str, str, str]]:
    """(repo, workflow path, evidence) for every job that calls a reusable workflow."""
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return
    for job_id, job in jobs.items():
        uses = job.get("uses") if isinstance(job, dict) else None
        m = REUSABLE_WORKFLOW.match(uses) if isinstance(uses, str) else None
        if m:
            yield m.group("repo") or full_name, m.group("path"), f"{path} jobs.{job_id}.uses"


def deploy_targets(doc: dict, path: str, repo: dict) -> Iterator[tuple[tuple, str]]:
    """(observation args, evidence) for every deploy target a workflow's jobs name outright."""
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return
    for job_id, job in jobs.items():
        if not isinstance(job, dict):
            continue

        env = job.get("environment")
        env_name = env.get("name") if isinstance(env, dict) else env
        if isinstance(env_name, str) and env_name and "${{" not in env_name:
            yield ((f"environment:{repo['id']}:{env_name}", EntityType.SOURCE, "Environment",
                    {"name": env_name, "repository": repo["full_name"]}, []),
                   f"{path} jobs.{job_id}.environment")

        for text in _strings(job):
            for m in DEPLOYABLE_ARN.finditer(text):
                arn, resource = m.group(0), m.group("resource")
                yield ((arn, DEPLOY_TARGET_TYPES[m.group("service")], "DeployTarget", {
                    "arn": arn, "provider": "aws", "region": m.group("region"), "account": m.group("account"),
                    "name": re.split(r"[/:]", resource)[-1],
                }, []), f"{path} jobs.{job_id}")

        if env:  # a deployment job: an upload to a literal bucket is a deploy to that bucket
            for step in job.get("steps") or []:
                script = step.get("run") if isinstance(step, dict) else None
                for bucket in s3_upload_destinations(script) if isinstance(script, str) else ():
                    arn = f"arn:aws:s3:::{bucket}"
                    yield ((arn, EntityType.STORAGE, "DeployTarget", {
                        "arn": arn, "provider": "aws", "provider_id": bucket, "name": bucket,
                    }, []), f"{path} jobs.{job_id} aws s3 -> s3://{bucket}")


def s3_upload_destinations(script: str) -> Iterator[str]:
    """Buckets that `aws s3 sync|cp <local> s3://bucket[/prefix]` uploads to. Downloads don't count."""
    for line in script.replace("\\\n", " ").splitlines():
        for command in re.split(r"&&|\|\||;|\|", line):
            try:
                tokens = shlex.split(command)
            except ValueError:
                continue
            for i in range(len(tokens) - 2):
                if tokens[i:i + 2] == ["aws", "s3"] and tokens[i + 2] in ("sync", "cp"):
                    args = _positional(tokens[i + 3:])
                    if len(args) >= 2 and args[-1].startswith("s3://") and not args[0].startswith("s3://"):
                        bucket = args[-1][len("s3://"):].split("/", 1)[0]
                        if BUCKET_NAME.fullmatch(bucket):
                            yield bucket
                    break


def _positional(tokens: list[str]) -> list[str]:
    out, skip = [], False
    for token in tokens:
        if skip:
            skip = False
        elif token.startswith("--"):
            skip = token in S3_VALUE_OPTIONS
        else:
            out.append(token)
    return out


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)
