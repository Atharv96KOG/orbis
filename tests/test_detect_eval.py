"""The detector eval on the labeled fixture repos (tests/fixtures/detect), and its scoring rules."""
import json
import shutil
from pathlib import Path

import pytest

from orbis.detect import eval as detect_eval
from orbis.detect.model import Finding, Layer, Provider
from orbis.detect.scan import ScanResult

needs_semgrep = pytest.mark.skipif(shutil.which("semgrep") is None, reason="semgrep isn't installed")
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "detect"


@pytest.fixture(scope="module")
def report():
    return detect_eval.evaluate(detect_eval.load_fixtures(FIXTURES))


def test_the_fixtures_cover_every_language_and_negative_cases():
    fixtures = detect_eval.load_fixtures(FIXTURES)
    assert len(fixtures) >= 10
    files = {label.file.rsplit(".", 1)[-1] for f in fixtures for label in f.call_sites}
    assert {"py", "ts", "go", "java"} <= files
    assert sum(f.negative for f in fixtures) >= 2
    assert all(not f.call_sites for f in fixtures if f.negative)


@needs_semgrep
def test_the_detectors_meet_the_plans_acceptance_bar(report):
    # IMPLEMENTATION_PLAN.md step 1: >= 95% call-site recall, >= 90% precision, >= 80% model resolution
    assert report.recall >= 0.95, report.text()
    assert report.precision >= 0.90, report.text()
    assert report.model_resolution >= 0.80, report.text()


@needs_semgrep
def test_self_hosted_and_llm_free_repos_are_not_flagged(report):
    clean, negatives = report.negatives
    assert clean == negatives >= 2, report.text()


@needs_semgrep
def test_the_report_names_its_ruleset_and_reads_as_text_and_json(report):
    assert report.ruleset_version.startswith("orbis-rules@1.0.0+")
    assert "Call-site recall" in report.text() and "Negatives clean" in report.text()
    data = json.loads(json.dumps(report.to_dict()))
    assert {r["name"] for r in data["repos"]} == {f.name for f in detect_eval.load_fixtures(FIXTURES)}


# --- scoring, on hand-made results ----------------------------------------------------

def finding(file, line, provider, model=None, layer=Layer.CALL_SITE):
    return Finding(layer, file, line, Provider(provider), model, "svc", ("test",), 0.9)


def result(*findings):
    return ScanResult(list(findings), "orbis-rules@test", "test", 1)


def test_scoring_matches_on_file_line_and_provider():
    fixture = detect_eval.Fixture("r", Path("."), "", False, [
        detect_eval.Label("a.py", 3, Provider.OPENAI, "gpt-4o"),
        detect_eval.Label("a.py", 9, Provider.ANTHROPIC, None),
    ])
    score = detect_eval.score(fixture, result(
        finding("a.py", 3, "openai", "gpt-4o-mini"),  # right place, wrong model
        finding("a.py", 9, "openai"),                  # right place, wrong provider: a miss and an extra
        finding("a.py", 20, "vllm"),                   # self-hosted: not scored
        finding("requirements.txt", 1, "openai", layer=Layer.DEPENDENCY),  # supporting evidence: not scored
    ))
    assert (score.labels, score.detections, score.matched) == (2, 2, 1)
    assert [m.line for m in score.missed] == [9] and [f.line for f in score.false_positives] == [9]
    assert (score.models_labeled, score.models_correct) == (1, 0)


def test_a_negative_repo_is_clean_only_without_frontier_call_sites():
    fixture = detect_eval.Fixture("n", Path("."), "", True, [])
    assert detect_eval.score(fixture, result(finding("a.py", 1, "vllm"))).clean
    assert not detect_eval.score(fixture, result(finding("a.py", 1, "openai"))).clean


def test_replayed_corrections_check_what_the_person_said():
    found = result(finding("a.py", 3, "openai", "gpt-4o"))
    case = lambda expected, detected=None, line=3: detect_eval.CorrectionCase(
        "c", Path("."), "a.py", line, "call_site", expected, detected)
    assert detect_eval.check_case(case({"provider": "openai", "model": "gpt-4o"}), found)[0]
    assert detect_eval.check_case(case({"provider": "openai", "model": None}), found)[0]  # model: don't care
    assert not detect_eval.check_case(case({"provider": "azure_openai", "model": "gpt-4o"}), found)[0]
    assert not detect_eval.check_case(case(None, {"provider": "openai"}), found)[0]  # rejected, still there
    assert detect_eval.check_case(case(None, {"provider": "openai"}, line=4), found)[0]
    assert not detect_eval.check_case(case({"provider": "anthropic"}, line=12), found)[0]  # still missed
