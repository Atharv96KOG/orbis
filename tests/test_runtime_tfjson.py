"""Tests for orbis.detect.tfjson: frontier usage read from Terraform plan and state JSON."""
import json
import shutil
from pathlib import Path

import pytest

from orbis.detect import tfjson
from orbis.detect.config import EnvIndex
from orbis.detect.model import FRONTIER, Layer, Provider
from orbis.detect.scan import scan

HERE = Path(__file__).resolve().parent
PLAN = HERE / "fixtures" / "runtime" / "terraform_plan.json"
SELFHOSTED = HERE / "fixtures" / "detect" / "selfhosted-vllm-terraform" / "repo"
needs_semgrep = pytest.mark.skipif(shutil.which("semgrep") is None, reason="semgrep isn't installed")


def plan_findings():
    text = PLAN.read_text()
    return tfjson.findings_from_document(json.loads(text), "plan.json", "infra", text=text)


def test_a_plan_names_every_frontier_resource_and_workload():
    findings, deployments = plan_findings()
    got = [(f.line, f.provider, f.model, f.service) for f in findings]
    assert got == [
        (7, Provider.AZURE_OPENAI, None, "infra"),
        (9, Provider.AZURE_OPENAI, "gpt-4o", "infra"),
        (11, Provider.ANTHROPIC, None, "summarizer"),                # the Lambda's function_name is the service
        (11, Provider.ANTHROPIC, "claude-sonnet-4-5", "summarizer"),
        (17, Provider.BEDROCK, "anthropic.claude-3-5-sonnet-20240620-v1:0", "infra"),  # IAM in a child module
        (20, Provider.OPENAI, None, "ranker"),                       # ECS container JSON: base URL ...
        (20, Provider.OPENAI, None, "ranker"),                       # ... and a secret's name from valueFrom
        (23, Provider.GOOGLE, None, "infra"),
        (30, Provider.BEDROCK, "anthropic.claude-3-haiku-20240307-v1:0", "infra"),  # from resource_changes
    ]
    assert all(f.layer is Layer.CONFIG and f.evidence[0].startswith("terraform json: ") for f in findings)
    assert deployments == {"chat-prod": "gpt-4o"}
    assert findings[7].confidence < 0.5  # a Vertex endpoint may serve a self-deployed model


def test_a_secret_value_is_never_read():
    findings, _ = plan_findings()
    env = EnvIndex()
    text = PLAN.read_text()
    tfjson.findings_from_document(json.loads(text), "plan.json", "infra", text=text, env=env)
    assert "sk-ant-live" not in json.dumps([f.to_dict() for f in findings])
    assert [v.value for v in env.values["ANTHROPIC_API_KEY"]] == [None]
    assert env.values["SUMMARY_MODEL"][0].value == "claude-sonnet-4-5"


def test_raw_state_and_a_key_beside_a_self_hosted_base_url():
    text = (SELFHOSTED / "infra" / "terraform.tfstate").read_text()
    findings, _ = tfjson.findings_from_document(json.loads(text), "infra/terraform.tfstate", "chat", text=text)
    assert {f.provider for f in findings} == {Provider.VLLM}  # OPENAI_API_KEY=EMPTY serves the vLLM URL beside it
    assert any("beside a base URL pointing at vllm" in f.evidence[0] for f in findings)
    assert {r[0] for r in tfjson.resources(json.loads(text))} == {"kubernetes_deployment.chat",
                                                                   "kubernetes_deployment.vllm"}


@pytest.mark.parametrize("doc", [None, [], {"values": None}, {"resources": [{"type": "x", "instances": None}]},
                                 {"planned_values": {"root_module": {"resources": ["junk"]}}}])
def test_odd_documents_yield_nothing(doc):
    assert tfjson.findings_from_document(doc, "x.json", "infra") == ([], {})


@pytest.mark.parametrize("name, yes", [("infra/terraform.tfstate", True), ("prod.tfplan.json", True),
                                       ("plan.json", True), ("x.tfstate.json", True), ("package.json", False)])
def test_which_files_are_terraform_json(name, yes):
    assert tfjson.is_terraform_json_name(name) is yes


@needs_semgrep
def test_state_env_resolves_a_call_site_to_the_self_hosted_server(tmp_path):
    findings = scan(SELFHOSTED, repo_name="chat").findings
    assert not [f for f in findings if f.provider in FRONTIER]  # fires on nothing: every target is vLLM
    [call] = [f for f in findings if f.layer is Layer.CALL_SITE]
    assert (call.provider, call.model) == (Provider.VLLM, "meta-llama/Llama-3.1-8B-Instruct")
    assert any("infra/terraform.tfstate" in e for e in call.evidence)


@needs_semgrep
def test_a_plan_in_the_repo_is_scanned(tmp_path):
    shutil.copy(PLAN, tmp_path / "plan.json")
    (tmp_path / "main.tf").write_text('resource "null_resource" "x" {}\n')
    findings = scan(tmp_path, repo_name="infra").findings
    assert {(f.provider, f.model) for f in findings if f.file == "plan.json" and f.model} >= {
        (Provider.AZURE_OPENAI, "gpt-4o"), (Provider.BEDROCK, "anthropic.claude-3-haiku-20240307-v1:0")}


def test_a_resource_the_plan_destroys_isnt_reported():
    doc = {"format_version": "1.2", "resource_changes": [
        {"address": "aws_bedrock_provisioned_model_throughput.old", "type": "aws_bedrock_provisioned_model_throughput",
         "change": {"actions": ["delete"], "before": {"model_arn": "arn:aws:bedrock:us-east-1::foundation-model/"
                                                     "anthropic.claude-3-5-sonnet-20240620-v1:0"}, "after": None}},
        {"address": "aws_bedrock_provisioned_model_throughput.new", "type": "aws_bedrock_provisioned_model_throughput",
         "change": {"actions": ["delete", "create"], "after": {"model_arn": "arn:aws:bedrock:us-east-1::foundation-"
                                                                           "model/anthropic.claude-sonnet-4-5"}}}],
        "prior_state": {"values": {"root_module": {"resources": [
            {"address": "aws_bedrock_provisioned_model_throughput.old", "type": "aws_bedrock_provisioned_model_throughput",
             "name": "old", "values": {"model_arn": "x"}}]}}}}
    addresses = [a for a, _, _ in tfjson.resources(doc)]
    assert addresses == ["aws_bedrock_provisioned_model_throughput.new"]  # a replacement stays; a deletion goes
