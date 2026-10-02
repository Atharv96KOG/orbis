"""
End-to-end: AWS, Terraform and GitHub describe overlapping resources
(tests/fixtures/e2e); the CLI must merge them into one graph, and do it the
same way every time.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from connect_e2e import run

from orbis.connect.models import EntityType, entity_id

E2E = Path(__file__).resolve().parent / "connect_e2e.py"
ACCOUNT, REGION = "111111111111", "us-east-1"
INSTANCE_ARN = f"arn:aws:ec2:{REGION}:{ACCOUNT}:instance/i-0e1b2c3d0"
CLUSTER_ARN = f"arn:aws:eks:{REGION}:{ACCOUNT}:cluster/prod"


@pytest.fixture(scope="module")
def output(tmp_path_factory):
    out = tmp_path_factory.mktemp("e2e")
    assert run(out) == 0
    return out


def read(out, rel):
    return json.loads((out / rel).read_text())


@pytest.fixture(scope="module")
def entities(output):
    return {e["id"]: e for e in read(output, "graph/entities.json")}


def test_graph_is_complete_with_every_reference_resolved(output):
    summary = read(output, "reports/summary.json")
    assert summary["status"] == "COMPLETE"
    assert [c["status"] for c in summary["connectors"]] == ["SUCCESS"] * 3
    assert summary["unresolved_references"] == []


def test_terraform_instance_and_aws_instance_are_one_entity(entities):
    instance = entities[entity_id(EntityType.COMPUTE, "arn", INSTANCE_ARN)]
    assert instance["external_identities"] == {"aws": "i-0e1b2c3d0", "terraform": "aws_instance.web"}
    assert instance["sources"] == ["aws", "terraform"]
    assert instance["type"] == "compute"  # the specific AWS type wins over Terraform's generic one
    # both views are kept: AWS runtime detail and Terraform's declaration site
    assert instance["properties"]["instance_type"] == "t3.micro"
    assert (instance["properties"]["file"], instance["properties"]["line"]) == ("main.tf", 14)
    others = [e for e in entities.values() if "i-0e1b2c3d0" in json.dumps(e["external_identities"])]
    assert len(others) == 1  # no duplicate left behind


def test_cluster_merges_across_all_three_sources(entities):
    cluster = entities[entity_id(EntityType.CONTAINER, "arn", CLUSTER_ARN)]
    assert cluster["sources"] == ["aws", "github", "terraform"]
    assert cluster["external_identities"]["terraform"] == "aws_eks_cluster.prod"


def test_aws_only_resources_stay_separate(entities):
    batch = [e for e in entities.values() if e["external_identities"] == {"aws": "i-0batch"}]
    assert len(batch) == 1


def test_relationships_from_every_source_land_on_merged_entities(output):
    instance = entity_id(EntityType.COMPUTE, "arn", INSTANCE_ARN)
    subnet = entity_id(EntityType.NETWORK, "arn", f"arn:aws:ec2:{REGION}:{ACCOUNT}:subnet/subnet-0b2c3d4e")
    cluster = entity_id(EntityType.CONTAINER, "arn", CLUSTER_ARN)
    edges = {(r["source_entity"], r["relationship_type"], r["target_entity"], r["source"])
             for r in read(output, "graph/relationships.json")}
    assert (subnet, "CONTAINS", instance, "aws") in edges          # AWS structural
    assert (instance, "REFERENCES", subnet, "terraform") in edges  # Terraform declared
    workflow = entity_id(EntityType.SOURCE, "github", "workflow:401")
    assert (workflow, "DEPLOYED_TO", cluster, "github") in edges   # GitHub declared


def test_no_secrets_in_output(output):
    for path in output.rglob("*"):
        if path.is_file():
            text = path.read_text()
            assert "e2e-secret-do-not-copy" not in text and "e2e-fake-github-token" not in text


def test_two_runs_produce_identical_output(tmp_path):
    # separate processes with different hash seeds, so set/dict ordering can't hide nondeterminism
    outputs = []
    for seed in ("1", "2"):
        out = tmp_path / f"run{seed}"
        env = {**os.environ, "PYTHONHASHSEED": seed}
        subprocess.run([sys.executable, str(E2E), str(out)], env=env, check=True, capture_output=True)
        outputs.append({p.relative_to(out).as_posix(): p.read_bytes() for p in sorted(out.rglob("*")) if p.is_file()})
    assert len(outputs[0]) == 10
    assert outputs[0] == outputs[1]
