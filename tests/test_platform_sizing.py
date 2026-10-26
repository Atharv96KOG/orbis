"""Stages 5 and 6 end to end: the measurement's value, plan and kit; uploaded results calibrating the deployment."""
import json

from test_platform_roi_shortlist import (  # noqa: F401
    platform,
    project_with_traffic,
    run_jobs,
    run_stage,
)


def locked_self_host(platform):  # noqa: F811
    project_id = project_with_traffic(platform, "gpt-4o", requests_per_day=400_000)
    run_stage(platform, project_id, "roi_assessed")
    run_stage(platform, project_id, "shortlisted")
    group = platform.get(f"/api/projects/{project_id}/shortlist").json()["shortlist"]["groups"][0]
    pick = next(c for c in group["candidates"] if c["kind"] == "self_host" and c["acquisition"] != "serverless")
    run_stage(platform, project_id, "locked", {"candidate_id": pick["id"]})
    return project_id


def test_registration_prices_the_measurement_and_writes_the_kit(platform):  # noqa: F811
    project_id = locked_self_host(platform)
    assert run_stage(platform, project_id, "registered")["status"] == "succeeded"
    m = platform.get(f"/api/projects/{project_id}/registration").json()["plan"]["measurement"]
    assert m["available"] and not m["measured"] and m["tier"] == "T0_prior"
    assert not m["refused"], m.get("reason")
    assert 1 <= len(m["tests"]) <= 3 and m["kit"]["gpu_hours"] > 0
    assert all("vllm bench serve" in r for step in m["kit"]["steps"] for r in step["load_runs"])
    v = m["value_of_measuring"]
    assert v["safe_cost_after"] <= v["safe_cost_now"]


def test_uploaded_results_calibrate_stage_5_and_make_stage_6_measured(platform):  # noqa: F811
    project_id = locked_self_host(platform)
    run_stage(platform, project_id, "registered")
    m = platform.get(f"/api/projects/{project_id}/registration").json()["plan"]["measurement"]
    assert not m["refused"], m.get("reason")
    test = m["tests"][0]
    req = m["requirements"]
    cap = test["predicted"]["requests_per_s"]
    results = [{"orbis_setting": test["key"], "orbis_load": str(f), "request_rate": cap * f,
                "request_throughput": cap * f * 0.98, "p95_ttft_ms": req["ttft_ms"] * 0.3 * f,
                "p95_tpot_ms": req["tpot_ms"] * 0.6 * f, "completed": 300, "num_prompts": 300}
               for f in (0.5, 0.75, 1.0)]
    body = "\n".join(json.dumps(r) for r in results).encode()
    r = platform.put(f"/api/projects/{project_id}/evidence/registration_results", params={"name": "orbis-benchmark.jsonl"},
                     content=body)
    assert r.status_code == 201, r.text
    assert run_stage(platform, project_id, "registered")["status"] == "succeeded"
    plan = platform.get(f"/api/projects/{project_id}/registration").json()["plan"]
    assert plan["measured"] and plan["tier"] == "T1_profiled"
    cal = plan["measurement"]["calibration"]
    assert cal["setting"] == test["key"] and cal["efficiency"] > 0
    assert all(level["meets"] for level in plan["measurement"]["levels"])

    run = run_stage(platform, project_id, "simulated")
    assert run["status"] == "succeeded", run.get("error")
    result = platform.get(f"/api/projects/{project_id}/simulation").json()["result"]
    assert result["tier"] == "T1_profiled" and result["calibration"]["setting"] == test["key"]
    assert result["value_of_measuring"] is None and "canary" in result["confidence"]["next_step"]


def test_a_managed_endpoint_lock_has_nothing_to_size(platform):  # noqa: F811
    project_id = project_with_traffic(platform, "gpt-4o", requests_per_day=400_000)
    run_stage(platform, project_id, "roi_assessed")
    run_stage(platform, project_id, "shortlisted")
    group = platform.get(f"/api/projects/{project_id}/shortlist").json()["shortlist"]["groups"][0]
    pick = next(c for c in group["candidates"] if c["kind"] == "managed_endpoint")
    run_stage(platform, project_id, "locked", {"candidate_id": pick["id"]})
    run_stage(platform, project_id, "registered")
    plan = platform.get(f"/api/projects/{project_id}/registration").json()["plan"]
    assert plan["path"] == "managed_endpoint" and "measurement" not in plan
    run_stage(platform, project_id, "simulated")
    result = platform.get(f"/api/projects/{project_id}/simulation").json()["result"]
    assert result["available"] is False and "managed endpoint" in result["reason"]
