"""Stages 3 and 4 end to end through the platform: ROI-assessed (the breakeven gate), Shortlisted (gated on its
verdict, overridable with a reason) and Locked (a signed decision record that stops verifying once edited)."""
import csv
import io
import uuid
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from platform_fixtures import KEY
from sqlalchemy import select
from test_platform_pricing import CONFIG, fake_fetch

from orbis.detect.model import Layer
from orbis.platform import jobs, pricing, stages
from orbis.platform.app import create_app
from orbis.platform.db import Base, make_engine
from orbis.platform.models import (
    DecisionLock,
    Detection,
    DetectionStatus,
    Project,
    Stage,
)
from orbis.platform.settings import Settings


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
        with app.state.sessions() as s:  # the price catalogs, from recorded responses (no network)
            pricing.refresh(s, app.state.store, fetch=fake_fetch(), config=CONFIG)
            s.commit()
        yield client


def run_jobs(client) -> None:
    worker = jobs.Worker(client.app_state.sessions, store=client.app_state.store, worker_id="test")
    while worker.run_one():
        pass


def usage_csv(model: str, requests_per_day: int, days: int = 30, inp: int = 1500, out: int = 300) -> bytes:
    """A dashboard-style daily usage export."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["date", "model", "requests", "input_tokens", "output_tokens"])
    start = date(2026, 9, 1)
    for i in range(days):
        w.writerow([(start + timedelta(days=i)).isoformat(), model, requests_per_day, requests_per_day * inp,
                    requests_per_day * out])
    return buf.getvalue().encode()


def project_with_traffic(client, model: str, requests_per_day: int) -> str:
    project_id = client.post("/api/projects", json={"name": f"p-{uuid.uuid4().hex[:6]}"}).json()["id"]
    with client.app_state.sessions() as s:
        project = s.get(Project, uuid.UUID(project_id))
        run = stages.start_run(s, project, Stage.DISCOVERED, inline=True)
        stages.mark_running(run)
        s.add(Detection(id=uuid.uuid4(), project_id=project.id, stage_run_id=run.id, layer=Layer.CALL_SITE,
                        file="services/support/llm.py", line=12, provider="openai", model=model,
                        service="services/support", evidence=["test"], confidence=0.9, detector_version="1.0.0",
                        status=DetectionStatus.PROPOSED))
        stages.complete_run(s, run)
        s.commit()
    r = client.put(f"/api/projects/{project_id}/evidence/usage_export", params={"name": "usage.csv"},
                   content=usage_csv(model, requests_per_day))
    assert r.status_code == 201, r.text
    assert run_stage(client, project_id, "profiled")["status"] == "succeeded"
    return project_id


def run_stage(client, project_id, stage, params=None, expect=202):
    r = client.post(f"/api/projects/{project_id}/stages/{stage}/runs", json={"params": params or {}})
    assert r.status_code == expect, r.text
    if expect != 202:
        return r.json()
    run_jobs(client)
    return client.get(f"/api/projects/{project_id}/runs", params={"stage": stage}).json()["runs"][0]


def test_a_large_workload_opens_the_gate_and_a_candidate_is_locked_and_signed(platform):
    project_id = project_with_traffic(platform, "gpt-4o", requests_per_day=400_000)
    run = run_stage(platform, project_id, "roi_assessed")
    assert run["status"] == "succeeded", run["error"]
    assert any(s.startswith("price:") for s in run["inputs"]["snapshot_ids"])
    roi = platform.get(f"/api/projects/{project_id}/roi").json()["roi"]
    assert roi["pre_registration"] is True and roi["gate"]["open"]
    assert roi["verdict"] == "evaluate_alternatives", roi["reason"]
    (route,) = roi["routes"]
    assert route["savings_usd_per_month"]["p10"] > 0
    assert route["breakeven_tokens_per_day"]["p50"] and route["calculator_spread"]
    assert any("quality floor" in c for c in route["caveats"])
    assert run["headline"]["saving_usd_per_month_p50"]["confidence_tier"] == "T0_prior"
    assert run["headline"]["api_spend_usd_per_month"]["unit"] == "USD/month"

    rail = {s["stage"]: s for s in platform.get(f"/api/projects/{project_id}").json()["rail"]}
    assert rail["shortlisted"]["status"] == "ready" and rail["shortlisted"]["available"]
    shortlist_run = run_stage(platform, project_id, "shortlisted")
    assert shortlist_run["status"] == "succeeded", shortlist_run["error"]
    doc = platform.get(f"/api/projects/{project_id}/shortlist").json()["shortlist"]
    (group,) = doc["groups"]
    kinds = [c["kind"] for c in group["candidates"]]
    assert kinds[0] == "frontier_api" and "self_host" in kinds and 3 <= len(kinds) <= 12
    for c in group["candidates"]:
        for price in c["prices"]:
            assert price["source"] and price["snapshot_id"] and "stale" in price

    # Locking needs a candidate on the current shortlist
    refused = run_stage(platform, project_id, "locked", {"candidate_id": "nope"}, expect=409)
    assert "isn't a candidate" in refused["detail"]
    pick = next(c for c in group["candidates"] if c["kind"] == "self_host")
    locked = run_stage(platform, project_id, "locked", {"candidate_id": pick["id"], "note": "go"})
    assert locked["status"] == "succeeded", locked["error"]
    view = platform.get(f"/api/projects/{project_id}/lock").json()["lock"]
    assert view["verified"] is True and view["candidate_id"] == pick["id"]
    assert view["record"]["decision"]["id"] == pick["id"]
    assert view["record"]["shortlist_run_id"] == shortlist_run["id"]
    assert view["record"]["price_snapshot_ids"] == sorted(shortlist_run["inputs"]["snapshot_ids"])

    with platform.app_state.sessions() as s:  # an edited record no longer verifies
        lock = s.scalars(select(DecisionLock)).one()
        lock.record = lock.record | {"note": "edited"}
        s.commit()
    assert platform.get(f"/api/projects/{project_id}/lock").json()["lock"]["verified"] is False


def test_a_small_workload_is_told_to_stay_and_the_gate_holds_unless_overridden(platform):
    project_id = project_with_traffic(platform, "gpt-4o-mini", requests_per_day=200)
    run = run_stage(platform, project_id, "roi_assessed")
    assert run["status"] == "succeeded", run["error"]
    roi = platform.get(f"/api/projects/{project_id}/roi").json()["roi"]
    assert roi["verdict"] == "stay_on_api", roi["reason"]
    assert not roi["gate"]["open"]

    rail = {s["stage"]: s for s in platform.get(f"/api/projects/{project_id}").json()["rail"]}
    assert rail["shortlisted"]["status"] == "gated" and rail["shortlisted"]["override"] == "override_reason"
    refused = run_stage(platform, project_id, "shortlisted", expect=409)
    assert "stay on the API" in refused["detail"] and "override_reason" in refused["detail"]
    overridden = run_stage(platform, project_id, "shortlisted", {"override_reason": "board asked for options"})
    assert overridden["status"] == "succeeded", overridden["error"]
    assert overridden["inputs"]["params"]["override_reason"] == "board asked for options"
    doc = platform.get(f"/api/projects/{project_id}/shortlist").json()["shortlist"]
    assert doc["gate"] == {"roi_verdict": "stay_on_api", "roi_run_id": run["id"],
                           "override_reason": "board asked for options"}


def test_no_traffic_means_insufficient_evidence(platform):
    project_id = platform.post("/api/projects", json={"name": "quiet"}).json()["id"]
    with platform.app_state.sessions() as s:
        project = s.get(Project, uuid.UUID(project_id))
        run = stages.start_run(s, project, Stage.DISCOVERED, inline=True)
        stages.mark_running(run)
        s.add(Detection(id=uuid.uuid4(), project_id=project.id, stage_run_id=run.id, layer=Layer.CALL_SITE,
                        file="app.py", line=3, provider="openai", model="gpt-4o", service="app", evidence=["t"],
                        confidence=0.9, detector_version="1.0.0", status=DetectionStatus.PROPOSED))
        stages.complete_run(s, run)
        s.commit()
    assert run_stage(platform, project_id, "profiled")["status"] == "succeeded"
    run_stage(platform, project_id, "roi_assessed")
    roi = platform.get(f"/api/projects/{project_id}/roi").json()["roi"]
    assert roi["verdict"] == "insufficient_evidence"
    assert roi["routes"][0]["cheapest_experiment"]


def test_assumptions_round_trip_and_drive_the_assessment(platform):
    project_id = project_with_traffic(platform, "gpt-4o", requests_per_day=400_000)
    bad = platform.put(f"/api/projects/{project_id}/assumptions", json={"opsfte": 1})
    assert bad.status_code == 422 and "unknown assumptions" in bad.text
    ok = platform.put(f"/api/projects/{project_id}/assumptions",
                      json={"ops_fte": 2.0, "allowed_providers": ["aws", "azure"]})
    assert ok.status_code == 200, ok.text
    got = platform.get(f"/api/projects/{project_id}/assumptions").json()["assumptions"]
    assert got["ops_fte"]["mode"] == 2.0 and got["allowed_providers"] == ["aws", "azure"]
    run_stage(platform, project_id, "roi_assessed")
    roi = platform.get(f"/api/projects/{project_id}/roi").json()["roi"]
    assert roi["assumptions"]["ops_fte"]["mode"] == 2.0
    for alt in roi["routes"][0]["alternatives"]:
        for pool in alt.get("pools", []):
            assert pool["provider"] in ("aws", "azure")


def test_saving_an_earlier_set_of_assumptions_again_takes_effect(platform):
    project_id = platform.post("/api/projects", json={"name": "aba"}).json()["id"]
    for value in (0.4, 0.9, 0.4):
        assert platform.put(f"/api/projects/{project_id}/assumptions", json={"ops_fte": value}).status_code == 200
        got = platform.get(f"/api/projects/{project_id}/assumptions").json()["assumptions"]
        assert got["ops_fte"]["mode"] == value


def test_a_lock_still_verifies_after_the_credential_keys_rotate(platform, monkeypatch):
    from platform_fixtures import OTHER_KEY

    from orbis.platform import shortlist as stage4
    project_id = project_with_traffic(platform, "gpt-4o", requests_per_day=400_000)
    run_stage(platform, project_id, "roi_assessed")
    run_stage(platform, project_id, "shortlisted")
    group = platform.get(f"/api/projects/{project_id}/shortlist").json()["shortlist"]["groups"][0]
    pick = next(c for c in group["candidates"] if c["kind"] != "frontier_api")
    assert run_stage(platform, project_id, "locked", {"candidate_id": pick["id"]})["status"] == "succeeded"
    monkeypatch.setitem(stage4._config, "credential_keys", (OTHER_KEY, KEY))  # a new key first, the old kept
    assert platform.get(f"/api/projects/{project_id}/lock").json()["lock"]["verified"] is True
    monkeypatch.setitem(stage4._config, "credential_keys", (OTHER_KEY,))  # the signing key dropped entirely
    assert platform.get(f"/api/projects/{project_id}/lock").json()["lock"]["verified"] is False


def test_each_price_kind_loads_the_same_from_one_pass(platform):
    from orbis.catalog.types import SnapshotKind
    with platform.app_state.sessions() as s:
        ids = pricing.pin(s, platform.app_state.store, list(SnapshotKind))
        every = pricing.load_all(s, platform.app_state.store, ids)
        for kind in SnapshotKind:
            assert every[kind] == pricing.load(s, platform.app_state.store, ids, kind) and every[kind]


def test_a_route_without_traffic_doesnt_blank_its_class_on_the_shortlist():
    from test_economics import route

    from orbis.platform.shortlist import workloads
    groups = workloads([route(requests_per_month=5e7), route(model="gpt-4.1", volume=False)])
    assert [len(v) for v in groups.values()] == [1] and groups["frontier"][0].model == "gpt-4o"


def test_stale_results_are_still_shown_with_a_warning(platform):
    project_id = project_with_traffic(platform, "gpt-4o", requests_per_day=400_000)
    run_stage(platform, project_id, "roi_assessed")
    run_stage(platform, project_id, "shortlisted")
    assert platform.get(f"/api/projects/{project_id}/shortlist").json()["freshness"]["stale"] is False
    run_stage(platform, project_id, "roi_assessed")  # an upstream re-run stales the shortlist
    view = platform.get(f"/api/projects/{project_id}/shortlist").json()
    assert view["shortlist"]["groups"] and view["freshness"]["stale"] is True
    assert "ROI-assessed re-ran" in view["freshness"]["reason"]
    rail = {s["stage"]: s for s in platform.get(f"/api/projects/{project_id}").json()["rail"]}
    assert rail["locked"]["can_start"] is False  # a stale shortlist can't be locked from


def test_registration_follows_the_lock_and_lets_a_gpu_configuration_be_tried(platform):
    """Stage 5, end to end: it picks up the self-hosted lock automatically, lists real GPU options (including
    A100/H100), and re-estimates a configuration the person chose without starting a run."""
    project_id = project_with_traffic(platform, "gpt-4o", requests_per_day=400_000)
    run_stage(platform, project_id, "roi_assessed")
    run_stage(platform, project_id, "shortlisted")
    group = platform.get(f"/api/projects/{project_id}/shortlist").json()["shortlist"]["groups"][0]
    pick = next(c for c in group["candidates"] if c["kind"] == "self_host")
    run_stage(platform, project_id, "locked", {"candidate_id": pick["id"]})

    reg = run_stage(platform, project_id, "registered")
    assert reg["status"] == "succeeded", reg["error"]
    doc = platform.get(f"/api/projects/{project_id}/registration").json()
    plan = doc["plan"]
    assert plan["path"] == "hardware" and plan["selected"]["model"] == pick["model"]
    assert plan["locked_hardware"][0]["gpu"] == pick["hardware"][0]["gpu"]
    ids = {o["id"] for o in plan["gpu_options"]}
    assert {"A100-80GB", "H100-SXM-80GB", "L40S-48GB"} <= ids          # every known accelerator, not only the locked one
    assert all("vram_gb" in o and "precisions" in o for o in plan["gpu_options"])

    # trying a different GPU, without starting a run
    est = platform.post(f"/api/projects/{project_id}/registration/estimate",
                        json={"config": {"gpu": "H100-SXM-80GB", "precision": "fp8"}}).json()
    tried = est["plan"]
    assert tried["configured_by"] == "you" and tried["hardware"][0]["gpu"] == "H100-SXM-80GB"
    assert tried["locked_hardware"][0]["gpu"] == plan["locked_hardware"][0]["gpu"]  # what was locked still shown

    bad = platform.post(f"/api/projects/{project_id}/registration/estimate",
                        json={"config": {"gpu": "not-a-gpu", "precision": "fp8"}})
    assert bad.status_code == 422 and "gpu must be one of" in bad.json()["detail"]


def test_simulated_sizes_the_lock_without_a_simulator_and_vidur_stays_opt_in(platform):
    """Stage 6 end to end at the API level: the deployment (replicas, settings, launch commands, cost) needs no
    simulator; asking for a Vidur run explicitly is still refused honestly when Vidur isn't configured."""
    project_id = project_with_traffic(platform, "gpt-4o", requests_per_day=400_000)
    run_stage(platform, project_id, "roi_assessed")
    run_stage(platform, project_id, "shortlisted")
    group = platform.get(f"/api/projects/{project_id}/shortlist").json()["shortlist"]["groups"][0]
    pick = next(c for c in group["candidates"] if c["kind"] == "self_host")
    run_stage(platform, project_id, "locked", {"candidate_id": pick["id"]})
    run_stage(platform, project_id, "registered")

    preview = platform.get(f"/api/projects/{project_id}/simulation").json()
    assert preview["preview"] is True and preview["result"]["mode"] == "deploy"

    run = run_stage(platform, project_id, "simulated")
    assert run["status"] == "succeeded", run.get("error")
    result = platform.get(f"/api/projects/{project_id}/simulation").json()["result"]
    assert result["available"] and result["tier"] == "T0_prior"
    if not result["refused"]:
        dep = result["deployment"]
        assert dep["safe_replicas"] >= 2 and "vllm serve" in dep["launch"]["vllm"]
        assert {"--tensor-parallel-size", "--max-num-seqs"} <= {f["flag"] for f in dep["flags"]}
        assert result["cross_check"]["available"] is False

    run_stage(platform, project_id, "simulated", {"mode": "single"})  # an explicit simulator run: honest when it can't
    single = platform.get(f"/api/projects/{project_id}/simulation").json()["result"]
    assert single["available"] is False and single["reason"]


def test_registration_never_shows_an_old_locks_plan_after_a_new_lock_fails(platform):
    """A succeeded Registered run from an earlier, self-hosted lock must never be served once the project has moved
    on to a different lock -- even if every run against the new lock has failed."""
    project_id = project_with_traffic(platform, "gpt-4o", requests_per_day=400_000)
    run_stage(platform, project_id, "roi_assessed")
    run_stage(platform, project_id, "shortlisted")
    group = platform.get(f"/api/projects/{project_id}/shortlist").json()["shortlist"]["groups"][0]
    self_hosted = next(c for c in group["candidates"] if c["kind"] == "self_host")
    endpoint = next(c for c in group["candidates"] if c["kind"] == "managed_endpoint")

    run_stage(platform, project_id, "locked", {"candidate_id": self_hosted["id"]})
    old = run_stage(platform, project_id, "registered")
    assert old["status"] == "succeeded"
    assert platform.get(f"/api/projects/{project_id}/registration").json()["plan"]["path"] == "hardware"

    run_stage(platform, project_id, "locked", {"candidate_id": endpoint["id"]})
    # a bare run succeeds (the probe path); never shows the old hardware plan either
    probe = run_stage(platform, project_id, "registered")
    assert probe["status"] == "succeeded"
    doc = platform.get(f"/api/projects/{project_id}/registration").json()
    assert doc["plan"]["path"] == "managed_endpoint"

    # a leftover GPU config from the old self-hosted lock (exactly the client bug: a stale `pendingConfig`) fails
    stale_config = {"gpu": "A100-80GB", "precision": "bf16"}
    failed = run_stage(platform, project_id, "registered", {"config": stale_config})
    assert failed["status"] == "failed" and "managed endpoint" in failed["error"]

    # the earlier successful probe run is still current (succeeded, not stale) and is what's shown -- never the
    # failed run's error, and never the old self-hosted hardware plan from before this lock
    doc = platform.get(f"/api/projects/{project_id}/registration").json()
    assert doc["plan"]["path"] == "managed_endpoint" and doc["run_id"] == probe["id"]


def test_a_simulator_profile_never_earns_a_model_a_place_on_the_shortlist(platform):
    """A customer's shortlist holds models on quality and cost only. llama-3-8b has a real Vidur profile but no
    quality data and is long superseded: it must not appear just because a simulator could run it."""
    project_id = project_with_traffic(platform, "gpt-4o", requests_per_day=400_000)
    run_stage(platform, project_id, "roi_assessed")
    shortlist_run = run_stage(platform, project_id, "shortlisted")
    assert shortlist_run["status"] == "succeeded", shortlist_run["error"]
    groups = platform.get(f"/api/projects/{project_id}/shortlist").json()["shortlist"]["groups"]
    models = {c["model"] for g in groups for c in g["candidates"]}
    assert not models & {"llama-3-8b", "llama-2-7b"}


def _with_llama_3_8b(monkeypatch):
    """Offer llama-3-8b on the shortlist for a test that needs a Vidur-profiled lock (never in production)."""
    from orbis.catalog.open_models import MODELS
    from orbis.economics import shortlist as economics_shortlist
    real = economics_shortlist.candidates_for

    def with_it(*args, **kwargs):
        cls, models, why = real(*args, **kwargs)
        return cls, models[:2] + [MODELS["llama-3-8b"]], why
    monkeypatch.setattr(economics_shortlist, "candidates_for", with_it)


def test_simulated_follows_what_was_actually_registered_not_the_original_lock(platform, monkeypatch):
    """Registering a different GPU configuration in Stage 5 (A100, Vidur-ready) must change Stage 6's eligibility --
    it must never keep checking the GPU the shortlist originally allocated at lock time."""
    from orbis.platform import simulation
    monkeypatch.setitem(simulation._config, "vidur_dir", "/fake")
    monkeypatch.setitem(simulation._config, "vidur_python", "/fake/python")
    _with_llama_3_8b(monkeypatch)
    project_id = project_with_traffic(platform, "gpt-4o", requests_per_day=400_000)
    run_stage(platform, project_id, "roi_assessed")
    run_stage(platform, project_id, "shortlisted")
    group = platform.get(f"/api/projects/{project_id}/shortlist").json()["shortlist"]["groups"][0]
    pick = next(c for c in group["candidates"] if c["model"] == "llama-3-8b")
    run_stage(platform, project_id, "locked", {"candidate_id": pick["id"]})
    run_stage(platform, project_id, "registered")  # whatever GPU the shortlist's ILP picked (cost-optimal, not A100)

    before = platform.get(f"/api/projects/{project_id}/simulation").json()["result"]
    assert before["cross_check"]["available"] is False

    reg = run_stage(platform, project_id, "registered", {"config": {"gpu": "A100-80GB", "precision": "bf16"}})
    assert reg["status"] == "succeeded", reg["error"]
    plan = platform.get(f"/api/projects/{project_id}/registration").json()["plan"]
    assert plan["hardware"][0]["gpu"] == "A100-80GB"

    after = platform.get(f"/api/projects/{project_id}/simulation").json()["result"]["cross_check"]
    assert after["available"] is True and "a100" in after["reason"]


def test_lock_records_prefilled_requirements_routes_and_baseline_by_default(platform):
    """3.1 of the Stage 5/6 brief: a lock made without its own requirements gets the shortlist's prefilled
    defaults for that workload, plus the workload's routes and its stay-on-API baseline -- Stage 5/6's contract
    with Stage 4."""
    project_id = project_with_traffic(platform, "gpt-4o", requests_per_day=400_000)
    run_stage(platform, project_id, "roi_assessed")
    run_stage(platform, project_id, "shortlisted")
    doc = platform.get(f"/api/projects/{project_id}/shortlist").json()["shortlist"]
    (group,) = doc["groups"]
    assert "performance_requirements" in group
    req = group["performance_requirements"]
    assert req["ttft_ms"] > 0 and req["tpot_ms"] > 0 and req["min_replicas"] >= 1
    assert req["growth"] == 1.0 and isinstance(req["precisions"], list)

    pick = next(c for c in group["candidates"] if c["kind"] == "self_host")
    locked = run_stage(platform, project_id, "locked", {"candidate_id": pick["id"]})
    assert locked["status"] == "succeeded", locked["error"]
    record = platform.get(f"/api/projects/{project_id}/lock").json()["lock"]["record"]
    assert record["requirements"] == req
    assert record["routes"] and record["routes"][0]["provider"] == "openai"
    assert record["baseline"]["kind"] == "frontier_api"


def test_lock_accepts_the_customers_own_confirmed_or_edited_requirements(platform):
    project_id = project_with_traffic(platform, "gpt-4o", requests_per_day=400_000)
    run_stage(platform, project_id, "roi_assessed")
    run_stage(platform, project_id, "shortlisted")
    group = platform.get(f"/api/projects/{project_id}/shortlist").json()["shortlist"]["groups"][0]
    pick = next(c for c in group["candidates"] if c["kind"] == "self_host")
    edited = {"ttft_ms": 500.0, "ttft_percentile": "p95", "tpot_ms": 20.0, "growth": 2.0, "min_replicas": 3}
    locked = run_stage(platform, project_id, "locked", {"candidate_id": pick["id"], "requirements": edited})
    assert locked["status"] == "succeeded", locked["error"]
    record = platform.get(f"/api/projects/{project_id}/lock").json()["lock"]["record"]
    assert record["requirements"] == edited

    bad = run_stage(platform, project_id, "locked", {"candidate_id": pick["id"], "requirements": "not-an-object"},
                    expect=409)
    assert "must be an object" in bad["detail"]


def test_registration_replay_refuses_a_route_with_no_request_sample(platform):
    """5.2/3.5's precondition, at the API level: the demo project here only has a usage export (no gateway logs
    or traces), so its route has measured volume but no per-request sample -- replay mode must refuse rather than
    measure a guessed workload, naming the route that's missing one."""
    project_id = project_with_traffic(platform, "gpt-4o", requests_per_day=400_000)
    run_stage(platform, project_id, "roi_assessed")
    run_stage(platform, project_id, "shortlisted")
    group = platform.get(f"/api/projects/{project_id}/shortlist").json()["shortlist"]["groups"][0]
    assert group["performance_requirements"]["ttft_ms"] > 0  # the lock will have requirements to record
    pick = next(c for c in group["candidates"] if c["kind"] == "self_host")
    run_stage(platform, project_id, "locked", {"candidate_id": pick["id"]})

    refused = run_stage(platform, project_id, "registered", {"mode": "replay", "replay_fixture": "x.json"},
                        expect=409)
    assert "gateway logs or traces" in refused["detail"] and "openai/gpt-4o" in refused["detail"]


def test_registration_measure_runs_the_stub_provider_and_caches_it(platform):
    """Stage 5's real-hardware touch (orbis.platform.measurement), at the API level: with no real provider
    configured, it answers from the stub -- spends nothing, never claims T1 -- and the same (model, GPU, TP,
    precision) is measured only once."""
    project_id = project_with_traffic(platform, "gpt-4o", requests_per_day=400_000)
    run_stage(platform, project_id, "roi_assessed")
    run_stage(platform, project_id, "shortlisted")
    group = platform.get(f"/api/projects/{project_id}/shortlist").json()["shortlist"]["groups"][0]
    pick = next(c for c in group["candidates"] if c["kind"] == "self_host")
    run_stage(platform, project_id, "locked", {"candidate_id": pick["id"]})
    run_stage(platform, project_id, "registered")

    first = platform.post(f"/api/projects/{project_id}/registration/measure", json={}).json()
    profile = first["measured_profile"]
    assert profile["stub"] is True and profile["tier"] == "T0_prior" and profile["cost_usd"] == 0.0
    assert len(profile["points"]) == 4

    again = platform.post(f"/api/projects/{project_id}/registration/measure", json={}).json()
    assert again["measured_profile"]["measured_at"] == profile["measured_at"]  # cached, not re-measured

    bad = platform.post(f"/api/projects/{project_id}/registration/measure",
                        json={"config": {"gpu": "not-a-gpu", "precision": "fp8"}})
    assert bad.status_code == 422
