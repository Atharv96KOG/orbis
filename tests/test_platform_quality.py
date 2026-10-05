"""The quality check: an opt-in eval of a candidate model on the customer's own sample prompts, judged blind."""
import json

import pytest
from sqlalchemy import select
from test_platform_roi_shortlist import (  # noqa: F401
    platform,
    project_with_traffic,
    run_jobs,
    run_stage,
)

from orbis.platform import quality
from orbis.platform.models import AuditLog

SAMPLES = b"\n".join(json.dumps(s).encode() for s in [
    {"prompt": "Summarize: the order shipped late because of a warehouse fire."},
    {"messages": [{"role": "system", "content": "Be terse."}, {"role": "user", "content": "Refund policy?"}]},
    {"prompt": "Classify sentiment: 'great service'", "reference": "positive"},
    {"note": "a line with no prompt is skipped"},
] * 3)


class FakeOpenRouter:
    """Answers as each model; the judge prefers whichever answer `prefer` marks."""

    def __init__(self, prefer: str):
        self.prefer, self.calls = prefer, []

    def __call__(self, url, headers, body):
        req = json.loads(body)
        self.calls.append((req["model"], headers["Authorization"]))
        content = req["messages"][-1]["content"]
        if quality.RUBRIC in content:
            a = content.split("=== Answer A ===", 1)[1].split("=== Answer B ===", 1)[0]
            candidate_is_a = "CANDIDATE" in a
            pick = "tie" if self.prefer == "tie" else ("A" if (self.prefer == "CANDIDATE") == candidate_is_a else "B")
            reply = json.dumps({"winner": pick, "reason": "fine"})
        else:
            reply = f"CURRENT answer to {content[:20]}" if req["model"] == "openai/gpt-4.1" \
                else f"CANDIDATE answer to {content[:20]}"
        return json.dumps({"choices": [{"message": {"content": reply}}]}).encode()


def setup(platform, monkeypatch, prefer):  # noqa: F811
    fake = FakeOpenRouter(prefer)
    monkeypatch.setitem(quality._config, "fetch", fake)
    project_id = project_with_traffic(platform, "gpt-4.1", requests_per_day=100_000)
    r = platform.put(f"/api/projects/{project_id}/evidence/eval_samples", params={"name": "samples.jsonl"},
                     content=SAMPLES)
    assert r.status_code == 201, r.text
    assert platform.post("/api/credentials", json={"kind": "openrouter_api_key", "name": "or",
                                                   "secret": "sk-or-SECRET"}).status_code == 201
    return project_id, fake


def check(platform, project_id, **body):  # noqa: F811
    r = platform.post(f"/api/projects/{project_id}/quality-checks", json={"model": "gpt-oss-120b"} | body)
    assert r.status_code == 202, r.text
    run_jobs(platform)
    return platform.get(f"/api/projects/{project_id}/quality-checks").json()


def test_a_candidate_the_judge_always_prefers_scores_full_marks_whatever_the_order(platform, monkeypatch):  # noqa: F811
    project_id, fake = setup(platform, monkeypatch, prefer="CANDIDATE")
    started = platform.post(f"/api/projects/{project_id}/quality-checks", json={"model": "gpt-oss-120b"}).json()
    assert started["current"] == "openai/gpt-4.1"
    assert started["judge"] == "anthropic/claude-sonnet-4.5"  # neither OpenAI model judges its own side
    run_jobs(platform)
    result = platform.get(f"/api/projects/{project_id}/quality-checks").json()["results"]["gpt-oss-120b|gpt-4.1"]
    assert (result["n"], result["wins"], result["losses"], result["win_rate"]) == (9, 9, 0, 1.0)
    assert result["low"] < 1.0 and result["tier"] == "T0_prior"  # nine samples: read the interval
    models = {m for m, _ in fake.calls}
    assert models == {"openai/gpt-oss-120b", "openai/gpt-4.1", "anthropic/claude-sonnet-4.5"}
    assert all(auth == "Bearer sk-or-SECRET" for _, auth in fake.calls)
    # a sample with a reference doesn't re-ask the current model: 9 candidate + 6 current + 18 judge (both orders)
    assert len(fake.calls) == 33
    stored = platform.app_state.store.get(result["artifact"]).decode()
    assert "warehouse fire" not in stored and "CANDIDATE answer" not in stored  # verdicts only, never text
    assert all(s["consistent"] for s in json.loads(stored)["samples"])  # judged both ways, the same each time
    with platform.app_state.sessions() as s:
        uses = s.scalars(select(AuditLog).where(AuditLog.action == "credential.use")).all()
        assert any("quality check of gpt-oss-120b" in u.detail["purpose"] for u in uses)


def test_losses_and_ties_count_and_the_shortlist_shows_the_measurement(platform, monkeypatch):  # noqa: F811
    project_id, _ = setup(platform, monkeypatch, prefer="CURRENT")
    lost = check(platform, project_id)["results"]["gpt-oss-120b|gpt-4.1"]
    assert (lost["wins"], lost["losses"], lost["win_rate"]) == (0, 9, 0.0)
    monkeypatch.setitem(quality._config, "fetch", FakeOpenRouter("tie"))
    tied = check(platform, project_id)["results"]["gpt-oss-120b|gpt-4.1"]
    assert (tied["ties"], tied["win_rate"]) == (9, 0.5)
    run_stage(platform, project_id, "roi_assessed")
    run_stage(platform, project_id, "shortlisted", {"override_reason": "test"})
    groups = platform.get(f"/api/projects/{project_id}/shortlist").json()["shortlist"]["groups"]
    measured = [c for g in groups for c in g["candidates"] if c.get("quality_measured")]
    assert measured and all(c["model"] == "gpt-oss-120b" and c["quality_measured"]["win_rate"] == 0.5 for c in measured)


def test_the_check_refuses_without_consent_a_key_or_a_hosted_model(platform):  # noqa: F811
    project_id = project_with_traffic(platform, "gpt-4.1", requests_per_day=100_000)
    r = platform.post(f"/api/projects/{project_id}/quality-checks", json={"model": "gpt-oss-120b"})
    assert r.status_code == 422 and "share sample prompts first" in r.text
    platform.put(f"/api/projects/{project_id}/evidence/eval_samples", params={"name": "s.jsonl"}, content=SAMPLES)
    r = platform.post(f"/api/projects/{project_id}/quality-checks", json={"model": "gpt-oss-120b"})
    assert r.status_code == 422 and "OpenRouter key" in r.text
    r = platform.post(f"/api/projects/{project_id}/quality-checks", json={"model": "nope"})
    assert r.status_code == 422


def test_samples_parse_wilson_and_frontier_names():
    samples = quality.parse_samples(SAMPLES)
    assert len(samples) == 9 and samples[1]["messages"][0]["role"] == "system" and samples[2]["reference"] == "positive"
    with pytest.raises(quality.QualityCheckError, match="no usable samples"):
        quality.parse_samples(b'{"x": 1}')
    lo, hi = quality.wilson(0.5, 40)
    assert lo < 0.5 < hi and hi - lo < 0.32
    assert quality.frontier_openrouter_id("anthropic", "claude-sonnet-4-5-20250929") == "anthropic/claude-sonnet-4.5"
    assert quality.frontier_openrouter_id("azure_openai", "gpt-4o-mini-2024-07-18") == "openai/gpt-4o-mini"


def test_a_broken_reply_costs_one_sample_not_the_check(platform, monkeypatch):  # noqa: F811
    project_id, fake = setup(platform, monkeypatch, prefer="CANDIDATE")
    calls = {"n": 0}

    def flaky(url, headers, body):
        calls["n"] += 1
        if calls["n"] == 2:
            return b'{"choices": []}'  # no choices at all: an IndexError inside the run
        return fake(url, headers, body)

    monkeypatch.setitem(quality._config, "fetch", flaky)
    result = check(platform, project_id)["results"]["gpt-oss-120b|gpt-4.1"]
    assert result["n"] == 8 and result["failed"] == 1 and "IndexError" in result["failures"][0]


def test_a_result_shows_only_against_the_model_it_was_compared_with(platform, monkeypatch):  # noqa: F811
    project_id, _ = setup(platform, monkeypatch, prefer="CANDIDATE")
    r = platform.post(f"/api/projects/{project_id}/quality-checks", json={"model": "gpt-oss-120b",
                                                                         "frontier_model": "claude-sonnet-4-5"})
    assert r.status_code == 422 and "no traffic route" in r.text  # this project only runs gpt-4.1
    assert check(platform, project_id, frontier_model="gpt-4.1")["results"]["gpt-oss-120b|gpt-4.1"]["n"] == 9
    from orbis.platform.quality import result_key
    assert result_key("gpt-oss-120b", "claude-sonnet-4-5-20250929") == "gpt-oss-120b|claude-sonnet-4-5"


def test_a_judge_that_only_favours_position_a_produces_ties_not_wins(platform, monkeypatch):  # noqa: F811
    project_id, fake = setup(platform, monkeypatch, prefer="CANDIDATE")

    def position_biased(url, headers, body):
        req = json.loads(body)
        if quality.RUBRIC in req["messages"][-1]["content"]:  # always picks whatever is shown first
            return json.dumps({"choices": [{"message": {"content": '{"winner": "A", "reason": "first"}'}}]}).encode()
        return fake(url, headers, body)

    monkeypatch.setitem(quality._config, "fetch", position_biased)
    result = check(platform, project_id)["results"]["gpt-oss-120b|gpt-4.1"]
    assert (result["wins"], result["losses"], result["ties"]) == (0, 0, 9)  # the bias cancels out
    assert quality.neutral_judge("anthropic/claude-sonnet-4.5", "google/gemma-4-31b-it") == "openai/gpt-4.1"


class QuotingJudge(FakeOpenRouter):
    """A judge whose reason quotes the request, as real judges do."""

    def __call__(self, url, headers, body):
        req = json.loads(body)
        if quality.RUBRIC in req["messages"][-1]["content"]:
            self.calls.append((req["model"], headers["Authorization"]))
            quoted = req["messages"][-1]["content"].split("=== Request ===", 1)[1][:120]
            return json.dumps({"choices": [{"message": {"content": json.dumps(
                {"winner": "tie", "reason": f"A addresses: {quoted}"})}}]}).encode()
        return super().__call__(url, headers, body)


def test_a_judge_quoting_the_prompt_leaves_no_prompt_text_behind(platform, monkeypatch):  # noqa: F811
    project_id, _ = setup(platform, monkeypatch, prefer="tie")
    monkeypatch.setitem(quality._config, "fetch", QuotingJudge("tie"))
    result = check(platform, project_id)["results"]["gpt-oss-120b|gpt-4.1"]
    stored = platform.app_state.store.get(result["artifact"]).decode()
    assert "warehouse fire" not in stored and "warehouse fire" not in json.dumps(result)


def test_withdrawing_the_samples_stops_a_queued_check_before_anything_is_sent(platform, monkeypatch):  # noqa: F811
    project_id, fake = setup(platform, monkeypatch, prefer="CANDIDATE")
    assert platform.post(f"/api/projects/{project_id}/quality-checks", json={"model": "gpt-oss-120b"}).status_code == 202
    samples = [e for e in platform.get(f"/api/projects/{project_id}/evidence").json()["evidence"]
               if e["kind"] == "eval_samples"]
    assert platform.delete(f"/api/projects/{project_id}/evidence/{samples[0]['id']}").status_code == 204
    run_jobs(platform)
    result = platform.get(f"/api/projects/{project_id}/quality-checks").json()["results"]["gpt-oss-120b|gpt-4.1"]
    assert "withdrawn" in result["error"] and fake.calls == []


def test_a_failed_recheck_keeps_the_earlier_measurement(platform, monkeypatch):  # noqa: F811
    project_id, _ = setup(platform, monkeypatch, prefer="CANDIDATE")
    check(platform, project_id)

    def broken(url, headers, body):
        raise OSError("network down")
    monkeypatch.setitem(quality._config, "fetch", broken)
    result = check(platform, project_id)["results"]["gpt-oss-120b|gpt-4.1"]
    assert result["win_rate"] == 1.0 and "network down" in result["last_error"]


def test_a_judge_sharing_a_vendor_is_called_out(platform, monkeypatch):  # noqa: F811
    project_id, _ = setup(platform, monkeypatch, prefer="CANDIDATE")
    result = check(platform, project_id, judge_model="openai/gpt-4.1")["results"]["gpt-oss-120b|gpt-4.1"]
    assert result["judge_neutral"] is False and "self-preference" in result["note"]
