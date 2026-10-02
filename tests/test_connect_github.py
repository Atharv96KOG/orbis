"""
Tests for orbis.connect.connectors.github -- every GitHub API response is a
mock served by a fake transport; no token, no network.
"""
import base64
import json
import re
import urllib.request
from urllib.parse import parse_qsl, urlsplit

import pytest
import yaml
from connect_fixtures import make_obs

from orbis.connect.connectors.github import (
    GitHubConnector,
    GitHubError,
    urllib_transport,
    workflow_triggers,
)
from orbis.connect.models import (
    EntityType,
    RelationshipClass,
    RelationshipType,
    entity_id,
)
from orbis.connect.pipeline import run_connect

TOKEN = "ghp_test-token-must-never-leak"
API = "https://api.github.com"
CLUSTER_ARN = "arn:aws:eks:us-east-1:111111111111:cluster/prod"
LAMBDA_ARN = "arn:aws:lambda:us-east-1:111111111111:function:thumbnailer"
ROLE_ARN = "arn:aws:iam::111111111111:role/deploy"

CI_YML = f"""
name: CI
on: [push, pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: aws-actions/configure-aws-credentials@v4
        with:
          role-to-assume: {ROLE_ARN}
      - run: pytest
  preview:
    runs-on: ubuntu-latest
    environment: ${{{{ github.head_ref }}}}
    steps:
      - run: aws eks update-kubeconfig --name prod --region us-east-1
"""

DEPLOY_YML = f"""
name: Deploy
on:
  push:
    branches: [main]
  workflow_dispatch:
jobs:
  deploy:
    runs-on: ubuntu-latest
    environment: production
    env:
      CLUSTER_ARN: {CLUSTER_ARN}
    steps:
      - uses: aws-actions/configure-aws-credentials@v4
        with:
          role-to-assume: {ROLE_ARN}
      - run: aws eks update-kubeconfig --name prod --region us-east-1 && kubectl apply -k deploy/
  thumbnails:
    runs-on: ubuntu-latest
    environment:
      name: staging
      url: https://staging.example.com
    steps:
      - run: aws lambda update-function-code --function-name {LAMBDA_ARN} --zip-file fileb://out.zip
"""

CODEOWNERS = """# Default owners
*        @acme/platform
/docs/   @Alice docs-team@example.com
/api/    @acme/platform @bob
"""


def contents(text):
    return {"type": "file", "encoding": "base64", "content": base64.b64encode(text.encode()).decode()}


def page(next_url=None):
    return {"Link": f'<{next_url}>; rel="next", <{next_url}>; rel="last"'} if next_url else {}


WEB = {"id": 101, "name": "web", "full_name": "acme/web", "visibility": "public", "default_branch": "main",
       "archived": False, "topics": ["api", "python"], "language": "Python",
       "html_url": "https://github.com/acme/web", "private": False}
INFRA = {"id": 102, "name": "infra", "full_name": "acme/infra", "visibility": "private", "default_branch": "trunk",
         "archived": True, "topics": [], "language": "HCL", "html_url": "https://github.com/acme/infra"}

# (path, query params) -> (status, headers, json body). Anything absent is a 404.
ORG_ROUTES = {
    ("/orgs/acme", ()): (200, {}, {"id": 1, "login": "acme", "name": "Acme Inc", "description": "Widgets",
                                   "html_url": "https://github.com/acme"}),
    ("/orgs/acme/repos", (("per_page", "100"), ("type", "all"))):
        (200, page(f"{API}/orgs/acme/repos?per_page=100&type=all&page=2"), [WEB]),
    ("/orgs/acme/repos", (("page", "2"), ("per_page", "100"), ("type", "all"))): (200, {}, [INFRA]),

    ("/repos/acme/web/actions/workflows", (("per_page", "100"),)):
        (200, page(f"{API}/repos/acme/web/actions/workflows?per_page=100&page=2"),
         {"total_count": 3, "workflows": [
             {"id": 201, "name": "CI", "path": ".github/workflows/ci.yml", "state": "active",
              "html_url": "https://github.com/acme/web/blob/main/.github/workflows/ci.yml"}]}),
    ("/repos/acme/web/actions/workflows", (("page", "2"), ("per_page", "100"))):
        (200, {}, {"total_count": 3, "workflows": [
            {"id": 202, "name": "Deploy", "path": ".github/workflows/deploy.yml", "state": "active"},
            {"id": 203, "name": "CodeQL", "path": "dynamic/github-code-scanning/codeql", "state": "active"}]}),
    ("/repos/acme/web/contents/.github/workflows/ci.yml", (("ref", "main"),)): (200, {}, contents(CI_YML)),
    ("/repos/acme/web/contents/.github/workflows/deploy.yml", (("ref", "main"),)): (200, {}, contents(DEPLOY_YML)),
    ("/repos/acme/web/contents/CODEOWNERS", (("ref", "main"),)): (200, {}, contents(CODEOWNERS)),
    # acme/infra: Actions disabled (404), no CODEOWNERS anywhere (404)
}


class FakeGitHub:
    def __init__(self, routes):
        self.routes = routes
        self.requests = []

    def __call__(self, url, headers):
        parts = urlsplit(url)
        assert f"{parts.scheme}://{parts.netloc}" == API
        self.requests.append((parts.path, headers))
        key = (parts.path, tuple(sorted(parse_qsl(parts.query))))
        status, resp_headers, body = self.routes.get(key, (404, {}, {"message": "Not Found"}))
        return status, resp_headers, json.dumps(body).encode()


@pytest.fixture(autouse=True)
def token(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)


def collect(routes=ORG_ROUTES, owner="acme", **kwargs):
    fake = FakeGitHub(routes)
    return GitHubConnector(owner, transport=fake, **kwargs).collect(), fake


def by_id(observations):
    return {o.external_id: o for o in observations}


# --- org, repos, workflows --------------------------------------------------------

def test_org_metadata():
    org = by_id(collect()[0])["org:acme"]
    assert org.source == "github" and org.entity_type == EntityType.IDENTITY
    assert org.attributes == {"github_type": "Organization", "github_id": 1, "login": "acme", "name": "Acme Inc",
                              "description": "Widgets", "url": "https://github.com/acme"}


def test_repo_fields():
    web = by_id(collect()[0])["repo:101"]
    assert web.entity_type == EntityType.SOURCE
    assert web.attributes == {
        "github_type": "Repository", "github_id": 101, "name": "web", "full_name": "acme/web",
        "visibility": "public", "default_branch": "main", "archived": False, "topics": ["api", "python"],
        "language": "Python", "url": "https://github.com/acme/web", "provider_id": "https://github.com/acme/web",
    }


def test_repos_and_workflows_follow_pagination():
    obs = by_id(collect()[0])
    assert obs["repo:102"].attributes["archived"] is True  # page 2 of repos
    assert "workflow:202" in obs  # page 2 of workflows


def test_workflow_name_path_and_triggers():
    obs = by_id(collect()[0])
    assert obs["workflow:201"].attributes["triggers"] == ["pull_request", "push"]
    deploy = obs["workflow:202"].attributes
    assert (deploy["name"], deploy["path"]) == ("Deploy", ".github/workflows/deploy.yml")
    assert deploy["triggers"] == ["push", "workflow_dispatch"]


def test_dynamic_workflows_and_repos_without_actions_are_skipped():
    obs = by_id(collect()[0])
    assert "workflow:203" not in obs
    assert not any(o.attributes.get("repository") == "acme/infra" for o in obs.values())


@pytest.mark.parametrize("yml, triggers", [
    ("on: push", ["push"]),
    ("on: [push, release]", ["push", "release"]),
    ("on:\n  schedule:\n    - cron: '0 0 * * *'\n  workflow_dispatch:", ["schedule", "workflow_dispatch"]),
    ("name: no triggers", []),
])
def test_trigger_forms(yml, triggers):
    assert workflow_triggers(yaml.safe_load(yml)) == triggers


def test_user_owner_falls_back_from_orgs():
    routes = {
        ("/users/alice", ()): (200, {}, {"id": 7, "login": "alice", "type": "User", "name": "Alice"}),
        ("/users/alice/repos", (("per_page", "100"), ("type", "owner"))): (200, {}, [{**WEB, "full_name": "alice/web"}]),
    }
    obs = by_id(collect(routes, owner="alice")[0])
    assert obs["user:alice"].attributes["github_type"] == "User"
    assert obs["repo:101"].relationships[0]["from"] == "user:alice"


def test_unknown_owner_is_an_error():
    with pytest.raises(GitHubError, match="nobody"):
        collect({}, owner="nobody")


# --- relationships ----------------------------------------------------------------

@pytest.fixture
def graph():
    result = run_connect(collect()[0])
    assert result.unresolved == []
    return result.graph


def node(external_id):
    """The canonical entity ID: a repo is keyed by its URL (its provider_id), the rest by GitHub ID."""
    repo_urls = {f"repo:{r['id']}": r["html_url"] for r in (WEB, INFRA)}
    if external_id in repo_urls:
        return entity_id(EntityType.SOURCE, "provider_id", repo_urls[external_id])
    types = {"org": EntityType.IDENTITY, "workflow": EntityType.SOURCE,
             "environment": EntityType.SOURCE, "team": EntityType.IDENTITY, "user": EntityType.IDENTITY}
    return entity_id(types[external_id.split(":")[0]], "github", external_id)


def edge(g, source, target):
    [data] = (g.get_edge_data(source, target) or {None: None}).values()
    return data


def test_org_contains_repo_and_repo_contains_workflow(graph):
    for source, target in [("org:acme", "repo:101"), ("org:acme", "repo:102"), ("repo:101", "workflow:201"),
                           ("repo:101", "workflow:202")]:
        e = edge(graph, node(source), node(target))
        assert (e["relationship_type"], e["relationship_class"]) == ("CONTAINS", RelationshipClass.STRUCTURAL)


def test_deploy_relationships_only_for_explicit_targets(graph):
    deploy = node("workflow:202")
    targets = {
        node("environment:101:production"),
        node("environment:101:staging"),
        entity_id(EntityType.CONTAINER, "arn", CLUSTER_ARN),
        entity_id(EntityType.COMPUTE, "arn", LAMBDA_ARN),
    }
    deployed_to = {v for _, v, d in graph.out_edges(deploy, data=True) if d["relationship_type"] == "DEPLOYED_TO"}
    assert deployed_to == targets
    for target in targets:
        assert edge(graph, deploy, target)["relationship_class"] == RelationshipClass.DECLARED


def test_no_deploy_relationship_from_ambiguous_references(graph):
    # ci.yml has an IAM role ARN, an `environment:` expression, and a name-only
    # `update-kubeconfig --name prod` -- none of which clearly names a target
    ci = node("workflow:201")
    assert not [d for _, _, d in graph.out_edges(ci, data=True) if d["relationship_type"] == "DEPLOYED_TO"]
    assert not any(":iam:" in d["properties"].get("arn", "") for _, d in graph.nodes(data=True))


def test_deploy_evidence_names_the_job(graph):
    e = edge(graph, node("workflow:202"), node("environment:101:production"))
    assert e["evidence"] == ["github:workflow:202", ".github/workflows/deploy.yml jobs.deploy.environment"]


def test_deploy_target_merges_with_the_aws_entity():
    aws_cluster = make_obs("aws", CLUSTER_ARN, entity_type=EntityType.CONTAINER, arn=CLUSTER_ARN, name="prod",
                           region="us-east-1", account="111111111111")
    g = run_connect([*collect()[0], aws_cluster]).graph
    cluster = g.nodes[entity_id(EntityType.CONTAINER, "arn", CLUSTER_ARN)]
    assert cluster["sources"] == ["aws", "github"]
    assert g.has_edge(node("workflow:202"), entity_id(EntityType.CONTAINER, "arn", CLUSTER_ARN))


# --- CODEOWNERS -------------------------------------------------------------------

def test_codeowners_is_off_by_default():
    observations, fake = collect()
    assert not any("CODEOWNERS" in path for path, _ in fake.requests)
    assert not any(o.attributes["github_type"] in ("Team", "User") for o in observations)


def test_codeowners_owners_and_relationships():
    observations, fake = collect(include_codeowners=True)
    obs = by_id(observations)
    assert obs["team:acme/platform"].attributes == {"github_type": "Team", "login": "acme/platform",
                                                    "name": "@acme/platform"}
    assert {"user:alice", "user:bob"} <= obs.keys()
    assert not any("example.com" in json.dumps(o.attributes) for o in observations)  # email owner skipped

    g = run_connect(observations).graph
    e = edge(g, node("repo:101"), node("team:acme/platform"))
    assert (e["relationship_type"], e["relationship_class"]) == ("OWNED_BY", RelationshipClass.DECLARED)
    assert e["evidence"] == ["github:repo:101", "CODEOWNERS:2 *", "CODEOWNERS:4 /api/"]
    # looked in .github/ first, then the root, where it was found
    paths = [p for p, _ in fake.requests if "CODEOWNERS" in p and "acme/web" in p]
    assert paths == ["/repos/acme/web/contents/.github/CODEOWNERS", "/repos/acme/web/contents/CODEOWNERS"]


# --- read-only, no cloning, auth ------------------------------------------------------

ALLOWED_PATHS = re.compile(
    r"^/(orgs|users)/[\w-]+(/repos)?$"
    r"|^/repos/[\w-]+/[\w.-]+/actions/workflows$"
    r"|^/repos/[\w-]+/[\w.-]+/contents/(\.github/workflows/[\w.-]+\.ya?ml|(\.github/|docs/)?CODEOWNERS)$"
    r"|^/repos/[\w-]+/[\w.-]+/git/blobs/\w+$"
)


def test_only_metadata_workflow_and_codeowners_endpoints_are_read():
    _, fake = collect(include_codeowners=True)
    assert fake.requests
    for path, _ in fake.requests:
        assert ALLOWED_PATHS.match(path), path


def test_authenticates_with_github_token():
    _, fake = collect()
    assert all(h["Authorization"] == f"Bearer {TOKEN}" for _, h in fake.requests)
    assert all(h["X-GitHub-Api-Version"] == "2022-11-28" for _, h in fake.requests)


def test_token_never_lands_in_observations():
    observations, _ = collect(include_codeowners=True)
    assert TOKEN not in json.dumps([o.__dict__ for o in observations], default=str)


def test_missing_token_is_an_error(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN")
    with pytest.raises(ValueError, match="GITHUB_TOKEN"):
        GitHubConnector("acme", transport=FakeGitHub({}))


def test_http_errors_raise_without_leaking_the_token():
    routes = {("/orgs/acme", ()): (403, {}, {"message": "rate limited"})}
    with pytest.raises(GitHubError) as exc:
        collect(routes)
    assert "403" in str(exc.value) and TOKEN not in str(exc.value)


def test_default_transport_only_sends_get(monkeypatch):
    sent = []

    class Response:
        status, headers = 200, {}
        def read(self): return b"{}"
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(request, timeout):
        sent.append(request)
        return Response()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    urllib_transport(f"{API}/orgs/acme", {"Authorization": "Bearer x"})
    [request] = sent
    assert request.get_method() == "GET" and request.data is None


# --- GitHub Enterprise, private user repos, large files, reusable workflows -----------

def test_github_enterprise_api_url():
    ghes = "https://github.example.com/api/v3"
    routes = {(f"/api/v3{path}", params): resp for (path, params), resp in ORG_ROUTES.items()}
    seen = []

    def transport(url, headers):
        seen.append(url)
        parts = urlsplit(url)
        assert f"{parts.scheme}://{parts.netloc}" == "https://github.example.com"
        status, h, body = routes.get((parts.path, tuple(sorted(parse_qsl(parts.query)))), (404, {}, {}))
        h = {k: v.replace(API, ghes) for k, v in h.items()}  # Link headers point at the GHES host
        return status, h, json.dumps(body).encode()

    obs = by_id(GitHubConnector("acme", transport=transport, api_url=ghes).collect())
    assert {"repo:101", "repo:102", "workflow:202"} <= obs.keys()
    assert all(u.startswith(ghes) for u in seen)


def test_api_url_must_be_https():
    with pytest.raises(ValueError, match="https"):
        GitHubConnector("acme", transport=FakeGitHub({}), api_url="http://github.example.com/api/v3")


def test_a_users_own_private_repos_come_from_the_authenticated_endpoint():
    routes = {
        ("/users/alice", ()): (200, {}, {"id": 7, "login": "alice", "type": "User"}),
        ("/user", ()): (200, {}, {"login": "Alice"}),
        ("/user/repos", (("affiliation", "owner"), ("per_page", "100"), ("visibility", "all"))):
            (200, {}, [{**INFRA, "full_name": "alice/infra", "visibility": "private"}]),
    }
    obs = by_id(collect(routes, owner="alice")[0])
    assert obs["repo:102"].attributes["visibility"] == "private"


def test_other_users_and_app_tokens_fall_back_to_public_repos():
    routes = {
        ("/users/alice", ()): (200, {}, {"id": 7, "login": "alice", "type": "User"}),
        ("/user", ()): (403, {}, {"message": "Resource not accessible by integration"}),
        ("/users/alice/repos", (("per_page", "100"), ("type", "owner"))): (200, {}, [{**WEB, "full_name": "alice/web"}]),
    }
    assert "repo:101" in by_id(collect(routes, owner="alice")[0])


def test_workflow_files_over_1mb_are_read_through_the_blob_api():
    routes = dict(ORG_ROUTES)
    routes[("/repos/acme/web/contents/.github/workflows/deploy.yml", (("ref", "main"),))] = \
        (200, {}, {"type": "file", "encoding": "none", "content": "", "sha": "abc123", "size": 2_000_000})
    routes[("/repos/acme/web/git/blobs/abc123", ())] = (200, {}, contents(DEPLOY_YML))
    obs = by_id(collect(routes)[0])
    assert obs["workflow:202"].attributes["triggers"] == ["push", "workflow_dispatch"]


def test_reusable_workflow_calls_become_calls_edges():
    caller = """
name: Release
on: push
jobs:
  build:
    uses: ./.github/workflows/ci.yml
  scan:
    uses: other-org/security/.github/workflows/scan.yml@v2
"""
    routes = dict(ORG_ROUTES)
    routes[("/repos/acme/web/actions/workflows", (("page", "2"), ("per_page", "100")))] = (200, {}, {"workflows": [
        {"id": 202, "name": "Deploy", "path": ".github/workflows/deploy.yml", "state": "active"},
        {"id": 204, "name": "Release", "path": ".github/workflows/release.yml", "state": "active"}]})
    routes[("/repos/acme/web/contents/.github/workflows/release.yml", (("ref", "main"),))] = (200, {}, contents(caller))
    observations, _ = collect(routes)
    release = by_id(observations)["workflow:204"]
    assert release.attributes["calls_workflows"] == ["acme/web/.github/workflows/ci.yml",
                                                     "other-org/security/.github/workflows/scan.yml"]
    calls = [r for r in release.relationships if r["relationship_type"] == RelationshipType.CALLS]
    assert [(r["target"], r["relationship_class"]) for r in calls] == [("workflow:201", RelationshipClass.DECLARED)]
    assert run_connect(observations).unresolved == []  # the other-org call isn't a dangling edge


# --- S3 deploys in deployment jobs ------------------------------------------------

@pytest.mark.parametrize("script, buckets", [
    ("aws s3 sync ./dist s3://acme-site --delete", ["acme-site"]),
    ("npm run build && aws s3 cp build/ s3://acme-site/assets/ --recursive --cache-control max-age=60",
     ["acme-site"]),
    ("aws s3 cp s3://acme-artifacts/build.zip .", []),          # a download, not a deploy
    ("aws s3 sync dist s3://${{ env.BUCKET }}", []),             # not a literal bucket
    ("aws s3 ls s3://acme-site", []),
    ("aws s3 sync --exclude '*.map' dist s3://acme-site", ["acme-site"]),
])
def test_s3_upload_destinations(script, buckets):
    from orbis.connect.connectors.github import s3_upload_destinations
    assert list(s3_upload_destinations(script)) == buckets


def test_s3_upload_is_a_deploy_target_only_in_a_deployment_job():
    doc = yaml.safe_load("""
jobs:
  deploy:
    environment: production
    steps:
      - run: aws s3 sync ./dist s3://acme-site
  cache:
    steps:
      - run: aws s3 sync ./node_modules s3://acme-cache
""")
    from orbis.connect.connectors.github import deploy_targets
    targets = [t for t, _ in deploy_targets(doc, ".github/workflows/site.yml", {"id": 1, "full_name": "acme/site"})]
    assert [t[0] for t in targets] == ["environment:1:production", "arn:aws:s3:::acme-site"]


# --- rate limits and retries ------------------------------------------------------

def scripted(*responses):
    """A transport returning the given (status, headers) in order, then 200s."""
    queue = list(responses)

    def transport(url, headers):
        status, h = queue.pop(0) if queue else (200, {})
        return status, h, b'{"ok": true}'
    return transport


def client(transport, **kwargs):
    from orbis.connect.connectors.github import GitHubClient
    waits = []
    return GitHubClient("t", transport, sleep=waits.append, clock=lambda: 1000.0, **kwargs), waits


def test_waits_out_a_primary_rate_limit_then_retries():
    c, waits = client(scripted((403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1030"})))
    assert c.get("/orgs/acme") == {"ok": True}
    assert waits == [31.0]


def test_honours_retry_after_for_secondary_limits():
    c, waits = client(scripted((429, {"Retry-After": "5"}), (403, {"Retry-After": "7"})))
    assert c.get("/orgs/acme") == {"ok": True}
    assert waits == [5.0, 7.0]


def test_retries_server_errors_with_backoff():
    c, waits = client(scripted((502, {}), (503, {})))
    assert c.get("/orgs/acme") == {"ok": True}
    assert waits == [1.0, 2.0]


def test_gives_up_when_the_wait_is_too_long():
    c, _ = client(scripted((403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "99999"})), max_wait=60)
    with pytest.raises(GitHubError, match="rate limited"):
        c.get("/orgs/acme")


def test_gives_up_after_max_retries():
    c, waits = client(scripted(*[(500, {})] * 10), max_retries=3)
    with pytest.raises(GitHubError, match="after 4 attempts"):
        c.get("/orgs/acme")
    assert len(waits) == 3


def test_a_plain_403_is_not_retried():
    c, waits = client(scripted((403, {})))
    with pytest.raises(GitHubError, match="403"):
        c.get("/orgs/acme")
    assert waits == []


def test_token_is_registered_for_redaction():
    from orbis.connect import secrets
    collect()
    assert TOKEN in secrets.known()


# --- a named list of repositories --------------------------------------------------

def test_named_repositories_are_fetched_directly_and_nothing_else_is_listed():
    routes = dict(ORG_ROUTES)
    routes[("/repos/acme/web", ())] = (200, {}, WEB)
    fake = FakeGitHub(routes)
    connector = GitHubConnector("acme", transport=fake, repositories=["https://github.com/acme/web.git", "gone"])
    obs = by_id(connector.collect())
    assert "repo:101" in obs and "repo:102" not in obs
    assert "workflow:202" in obs  # its workflows are still read
    assert not any(path.endswith("/repos") for path, _ in fake.requests)  # no listing at all
    assert connector.warnings == ["acme/gone: not found, or the token can't see it"]
    assert obs["repo:101"].relationships[0]["evidence"] == ["GET /repos/acme/web"]


@pytest.mark.parametrize("given", ["orbis-test", "acme/orbis-test", "https://github.com/acme/orbis-test.git",
                                   "https://github.com/acme/orbis-test/"])
def test_repository_names_are_normalized(given):
    from orbis.connect.connectors.github import _repo_name
    assert _repo_name(given) == "orbis-test"
