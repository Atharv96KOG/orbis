"""The Profiled stage end to end: pinned evidence, admin API pulls, fingerprints.json, headline, the API."""
import json
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from platform_fixtures import KEY
from sqlalchemy import select

from orbis.detect.model import Layer
from orbis.platform import jobs, profiling, stages
from orbis.platform.app import create_app
from orbis.platform.db import Base, make_engine
from orbis.platform.models import (
    AuditLog,
    Detection,
    DetectionStatus,
    Project,
    Stage,
    StageRun,
)
from orbis.platform.provenance import Method, Tier
from orbis.platform.settings import Settings

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "traffic"


@pytest.fixture
def platform(tmp_path):
    url = f"sqlite:///{tmp_path / 'orbis.db'}"
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    settings = Settings(database_url=url, object_store=str(tmp_path / "objects"), credential_keys=(KEY,),
                        session_secret="s", worker="off")
    app = create_app(settings)
    with TestClient(app) as client:
        client.get("/auth/login/github")
        client.app_state = app.state
        yield client


def run_jobs(client) -> None:
    worker = jobs.Worker(client.app_state.sessions, store=client.app_state.store, worker_id="test")
    while worker.run_one():
        pass


def discovered(client, detections) -> str:
    """A project with a finished Discovered run holding these (provider, model, service) call sites."""
    project_id = client.post("/api/projects", json={"name": f"p-{uuid.uuid4().hex[:6]}"}).json()["id"]
    with client.app_state.sessions() as s:
        project = s.get(Project, uuid.UUID(project_id))
        run = stages.start_run(s, project, Stage.DISCOVERED, inline=True)
        stages.mark_running(run)
        for i, (provider, model, service) in enumerate(detections):
            s.add(Detection(id=uuid.uuid4(), project_id=project.id, stage_run_id=run.id, layer=Layer.CALL_SITE,
                            file=f"{service}/llm.py", line=10 + i, provider=provider, model=model, service=service,
                            evidence=["test"], confidence=0.9, detector_version="1.0.0",
                            status=DetectionStatus.PROPOSED))
        stages.complete_run(s, run)
        s.commit()
    return project_id


def upload(client, project_id, kind, name):
    response = client.put(f"/api/projects/{project_id}/evidence/{kind}", params={"name": name},
                          content=(FIXTURES / name).read_bytes())
    assert response.status_code == 201, response.text
    return response.json()


def start(client, project_id):
    response = client.post(f"/api/projects/{project_id}/stages/profiled/runs", json={})
    assert response.status_code == 202, response.text
    run_jobs(client)
    return client.get(f"/api/projects/{project_id}/runs", params={"stage": "profiled"}).json()["runs"][0]


def test_profiled_from_uploaded_evidence(platform):
    project_id = discovered(platform, [("openai", "gpt-4o-mini", "services/checkout"),
                                       ("anthropic", "claude-sonnet-4-5", "services/support")])
    usage = upload(platform, project_id, "usage_export", "openai_usage_completions.json")
    upload(platform, project_id, "usage_export", "openai_costs.json")
    upload(platform, project_id, "gateway_logs", "litellm_spend_logs.jsonl")
    upload(platform, project_id, "otel_traces", "otel_otlp.json")
    run = start(platform, project_id)
    assert run["status"] == "succeeded", run["error"]
    assert f"evidence:{usage['id']}" in run["inputs"]["snapshot_ids"]

    doc = platform.get(f"/api/projects/{project_id}/fingerprints").json()
    assert doc["run"]["id"] == run["id"] and doc["no_traffic"] is False
    reports = {r["name"]: r for r in doc["sources"]}
    assert reports["litellm_spend_logs.jsonl"]["rejected"] == 4
    assert reports["otel_otlp.json"]["legacy_otel_attributes"] == 1
    routes = {(r["provider"], r["model"], r["service"]): r for r in doc["routes"]}
    # 1850 gpt-4o-mini requests over the export's three days (the last one empty: an idle day still counts),
    # split between the services the gateway log names
    mini = [r for key, r in routes.items() if key[:2] == ("openai", "gpt-4o-mini")]
    assert sum(r["requests_per_month"]["amount"] for r in mini) == pytest.approx(1850 / 3 * 30)
    assert all(r["tier"] == "T0_prior" for r in doc["routes"])  # three days of export: not enough for T1
    # Claude was found in code, and the only traffic for it is one log line: it gets a route, labeled
    support = [r for key, r in routes.items() if key[0] == "anthropic"]
    assert support
    assert doc["unmatched"]["traffic_without_detection"]  # gpt-4o and Azure traffic with no call site
    headline = run["headline"]
    assert headline["requests_per_month"]["unit"] == "requests/month"
    assert headline["spend_usd_per_month"]["method"] in ("measured", "derived")
    assert headline["peak_to_mean"]["unit"] == "ratio"


def test_a_project_with_no_traffic_is_profiled_honestly(platform):
    project_id = discovered(platform, [("openai", "gpt-4o", "services/api")])
    run = start(platform, project_id)
    assert run["status"] == "succeeded", run["error"]
    assert "requests_per_month" not in run["headline"]  # no invented volume
    doc = platform.get(f"/api/projects/{project_id}/fingerprints").json()
    assert doc["no_traffic"] is True
    (route,) = doc["routes"]
    assert route["requests_per_month"] is None and route["tier"] == "T0_prior"
    assert route["input_tokens"]["method"] == "prior" and route["archetype"]


class FakeAdminAPI:
    """OpenAI's usage (two pages) and costs endpoints, and Anthropic's: records every request."""

    def __init__(self):
        self.calls = []
        usage = json.loads((FIXTURES / "openai_usage_completions.json").read_text())
        self.pages = {
            ("/v1/organization/usage/completions", None): {**usage, "has_more": True, "next_page": "page_2"},
            ("/v1/organization/usage/completions", "page_2"): {"object": "page", "data": usage["data"][1:2],
                                                                "has_more": False, "next_page": None},
            ("/v1/organization/costs", None): json.loads((FIXTURES / "openai_costs.json").read_text()),
            ("/v1/organizations/usage_report/messages", None):
                json.loads((FIXTURES / "anthropic_usage_report.json").read_text()),
            ("/v1/organizations/cost_report", None): json.loads((FIXTURES / "anthropic_cost_report.json").read_text()),
        }

    def __call__(self, url, headers):
        parsed = urlparse(url)
        page = parse_qs(parsed.query).get("page", [None])[0]
        self.calls.append((parsed.netloc, parsed.path, page, headers))
        return json.dumps(self.pages[(parsed.path, page)]).encode()


def test_admin_api_pulls_are_stored_parsed_and_audited(platform, monkeypatch):
    fake = FakeAdminAPI()
    monkeypatch.setitem(profiling._config, "fetch", fake)
    project_id = discovered(platform, [("openai", "gpt-4o-mini", "services/checkout")])
    for kind, secret in (("openai_admin_key", "sk-admin-openai-XYZ"), ("anthropic_admin_key", "sk-ant-admin-XYZ")):
        response = platform.post("/api/credentials", json={"kind": kind, "name": kind, "secret": secret,
                                                           "scopes": ["usage:read"]})
        assert response.status_code == 201, response.text
    run = start(platform, project_id)
    assert run["status"] == "succeeded", run["error"]
    assert sum(1 for s in run["inputs"]["snapshot_ids"] if s.startswith("credential:")) == 2

    paths = [(host, path, page) for host, path, page, _ in fake.calls]
    assert ("api.openai.com", "/v1/organization/usage/completions", "page_2") in paths  # pagination followed
    assert ("api.anthropic.com", "/v1/organizations/cost_report", None) in paths
    openai_headers = next(h for host, _, _, h in fake.calls if host == "api.openai.com")
    anthropic_headers = next(h for host, _, _, h in fake.calls if host == "api.anthropic.com")
    assert openai_headers["Authorization"] == "Bearer sk-admin-openai-XYZ"
    assert anthropic_headers["x-api-key"] == "sk-ant-admin-XYZ" and anthropic_headers["anthropic-version"]
    assert all("XYZ" not in path for _, path, _ in paths)  # the key travels in a header only

    admin_artifacts = [a for a in run["artifacts"] if "/admin/" in a]
    assert len(admin_artifacts) == len(fake.calls) == 5
    store = platform.app_state.store
    assert json.loads(store.get(next(a for a in admin_artifacts if "openai-usage-2" in a)))["has_more"] is False

    doc = platform.get(f"/api/projects/{project_id}/fingerprints").json()
    routes = {(r["provider"], r["model"]): r for r in doc["routes"]}
    sonnet = routes[("anthropic", "claude-sonnet-4-5")]
    assert sonnet["input_tokens_per_month"]["amount"] == pytest.approx((820_000 + 410_000) / 2 * 30)
    assert sonnet["spend_usd_per_month"]["amount"] == pytest.approx((1.5 + 1.35) * 30)
    assert sonnet["requests_per_month"]["method"] == "derived"  # Anthropic's report counts no requests
    mini = routes[("openai", "gpt-4o-mini")]
    assert mini["requests_per_month"]["source"].startswith("admin:openai:")
    assert mini["detection_ids"]

    with platform.app_state.sessions() as s:
        uses = s.scalars(select(AuditLog).where(AuditLog.action == "credential.use")).all()
        assert len(uses) == 2 and all(u.detail["outcome"] == "ok" for u in uses)
        assert all("pull" in u.detail["purpose"] for u in uses)


def test_a_failing_admin_api_doesnt_fail_the_run(platform, monkeypatch):
    def down(url, headers):
        from orbis.traffic.admin import AdminAPIError
        raise AdminAPIError(f"{url.split('?')[0]} answered 401")
    monkeypatch.setitem(profiling._config, "fetch", down)
    project_id = discovered(platform, [("openai", "gpt-4o-mini", "services/checkout")])
    platform.post("/api/credentials", json={"kind": "openai_admin_key", "name": "k", "secret": "sk-bad"})
    run = start(platform, project_id)
    assert run["status"] == "succeeded", run["error"]
    doc = platform.get(f"/api/projects/{project_id}/fingerprints").json()
    (failed,) = [r for r in doc["sources"] if r["kind"] == "admin_api"]
    assert "401" in failed["error"] and "sk-bad" not in json.dumps(doc)


def test_the_executor_writes_values_with_provenance(platform):
    project_id = discovered(platform, [("openai", "gpt-4o-mini", "services/checkout")])
    upload(platform, project_id, "usage_export", "usage_daily.csv")
    run = start(platform, project_id)
    with platform.app_state.sessions() as s:
        stored = s.get(StageRun, uuid.UUID(run["id"]))
        value = stored.headline["requests_per_month"]
        assert value.confidence_tier is Tier.T0_PRIOR  # 3 days of export
        assert value.source.startswith("evidence:")
        # day 3 has no request count: scaled from days 1-2's requests per input token, and marked derived
        assert value.method is Method.DERIVED
        assert value.amount == pytest.approx(2100 / 2_700_000 * 4_050_000 / 3 * 30)
        tokens = stored.headline["input_tokens_per_month"]
        assert tokens.method is Method.MEASURED and tokens.amount == pytest.approx(4_050_000 / 3 * 30)


def test_two_admin_keys_onto_one_org_dont_collide_or_double_count(platform, monkeypatch):
    fake = FakeAdminAPI()
    monkeypatch.setitem(profiling._config, "fetch", fake)
    project_id = discovered(platform, [("openai", "gpt-4o-mini", "services/checkout")])
    for name, project in (("org-key", None), ("project-key", project_id)):  # an org-level key and a project's own
        body = {"kind": "openai_admin_key", "name": name, "secret": f"sk-admin-{name}", "project_id": project}
        assert platform.post("/api/credentials", json=body).status_code == 201
    run = start(platform, project_id)
    assert run["status"] == "succeeded", run["error"]
    assert sum(1 for s in run["inputs"]["snapshot_ids"] if s.startswith("credential:")) == 2
    pages = [a for a in run["artifacts"] if "/admin/" in a]
    assert len(pages) == len(set(pages)) == 3  # the second key's identical pages are skipped, not re-stored
    doc = platform.get(f"/api/projects/{project_id}/fingerprints").json()
    once = next(r for r in doc["routes"] if r["model"] == "gpt-4o-mini")

    monkeypatch.setitem(profiling._config, "fetch", FakeAdminAPI())
    single = discovered(platform, [("openai", "gpt-4o-mini", "services/checkout")])
    alone = start(platform, single)  # only the org key reaches this project: the same pull through one key
    assert sum(1 for s in alone["inputs"]["snapshot_ids"] if s.startswith("credential:")) == 1
    one_key = next(r for r in platform.get(f"/api/projects/{single}/fingerprints").json()["routes"]
                   if r["model"] == "gpt-4o-mini")
    assert alone["status"] == "succeeded"
    assert once["requests_per_month"]["amount"] == pytest.approx(one_key["requests_per_month"]["amount"])
