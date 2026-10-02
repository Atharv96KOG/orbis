"""Tests for orbis.connect.connectors.terraform, against tests/fixtures/terraform."""
import io
import json
import os
import shutil
import subprocess
from pathlib import Path

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import Stubber
from connect_fixtures import make_obs

from orbis.connect import secrets
from orbis.connect.connectors.terraform import TerraformConnector
from orbis.connect.models import (
    EntityType,
    RelationshipClass,
    RelationshipType,
    entity_id,
)
from orbis.connect.pipeline import run_connect

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "terraform"
VPC_ARN = "arn:aws:ec2:us-east-1:111111111111:vpc/vpc-0a1b2c3d"


def line_of(rel_file: str, needle: str) -> int:
    lines = (FIXTURE / rel_file).read_text().splitlines()
    return next(i for i, line in enumerate(lines, 1) if needle in line)


@pytest.fixture(scope="module")
def observations():
    return TerraformConnector(FIXTURE).collect()


def config(observations, address):
    [o] = [o for o in observations if o.external_id == address and o.provenance["kind"] == "config"]
    return o


def state(observations, address):
    [o] = [o for o in observations if o.external_id == address and o.provenance["kind"] == "state"]
    return o


def references(obs):
    return {r["target"]: r for r in obs.relationships if r["relationship_type"] == RelationshipType.REFERENCES}


def container(obs):
    [parent] = [r["from"] for r in obs.relationships if r["relationship_type"] == RelationshipType.CONTAINS]
    return parent


# --- config -------------------------------------------------------------------

def test_emits_resource_with_address_type_name_module_provider_file_line(observations):
    o = config(observations, "aws_subnet.private")
    assert o.source == "terraform" and o.entity_type == EntityType.INFRASTRUCTURE
    assert o.attributes == {
        "kind": "resource", "address": "aws_subnet.private", "type": "aws_subnet", "name": "private",
        "module_path": "", "provider": "aws", "entity_type_hint": "network",
        "file": "main.tf", "line": line_of("main.tf", 'resource "aws_subnet" "private"'),
    }


def test_emits_modules_local_and_remote(observations):
    for address, name in (("module.queue", "queue"), ("module.dns", "dns")):
        o = config(observations, address)
        assert o.entity_type == EntityType.INFRASTRUCTURE
        assert o.attributes["kind"] == "module" and o.attributes["name"] == name
        assert o.attributes["line"] == line_of("main.tf", f'module "{name}"')


def test_follows_local_module_sources(observations):
    o = config(observations, "module.queue.aws_sqs_queue.jobs")
    assert o.attributes["module_path"] == "module.queue"
    assert o.attributes["file"] == "modules/queue/main.tf"
    assert o.attributes["line"] == line_of("modules/queue/main.tf", 'resource "aws_sqs_queue" "jobs"')


def test_explicit_provider_alias_is_kept(observations):
    assert config(observations, "aws_s3_bucket.logs").attributes["provider"] == "aws.west"
    assert state(observations, "aws_s3_bucket.logs").attributes["provider"] == "aws.west"


def test_resources_data_sources_and_modules_are_emitted(observations):
    assert {o.attributes["kind"] for o in observations} == {"resource", "data_source", "module", "root_module"}
    ami = config(observations, "data.aws_ami.ubuntu")
    assert (ami.attributes["kind"], ami.attributes["type"]) == ("data_source", "aws_ami")
    assert not any(o.external_id.startswith(("var.", "output.", "provider.")) for o in observations)


def test_the_root_module_contains_top_level_blocks_and_modules_contain_theirs(observations):
    [root] = [o for o in observations if o.external_id == "root"]
    assert root.attributes == {"kind": "root_module", "name": "terraform"}
    assert container(config(observations, "aws_subnet.private")) == "root"
    assert container(config(observations, "module.queue")) == "root"
    assert container(config(observations, "module.queue.aws_sqs_queue.jobs")) == "module.queue"
    assert container(state(observations, "aws_instance.web[0]")) == "root"
    contains = next(r for r in config(observations, "module.queue.aws_sqs_queue.jobs").relationships
                    if r["relationship_type"] == RelationshipType.CONTAINS)
    assert contains["target"] == "module.queue.aws_sqs_queue.jobs"
    assert contains["relationship_class"] == RelationshipClass.STRUCTURAL
    line = line_of("modules/queue/main.tf", 'resource "aws_sqs_queue" "jobs"')
    assert contains["evidence"] == [f"modules/queue/main.tf:{line}"]


def test_every_block_hangs_off_the_root_in_the_graph(observations):
    import networkx as nx
    graph = run_connect(observations).graph
    assert nx.is_weakly_connected(graph)


def test_repository_url_links_the_root_to_that_repository():
    url = "https://github.com/acme/infra"
    obs = TerraformConnector(FIXTURE, repository_url=url).collect()
    [repo] = [o for o in obs if o.external_id == "repository"]
    assert repo.entity_type == EntityType.SOURCE
    assert repo.attributes == {"kind": "repository", "name": "infra", "provider_id": url, "url": url}
    assert [(r["relationship_type"], r["target"]) for r in repo.relationships] == [(RelationshipType.CONTAINS, "root")]
    assert not any(o.external_id == "repository" for o in TerraformConnector(FIXTURE).collect())


# --- references -------------------------------------------------------------------

def test_reference_becomes_declared_references_relationship(observations):
    ref = references(config(observations, "aws_subnet.private"))["aws_vpc.main"]
    assert ref["relationship_type"] == RelationshipType.REFERENCES
    assert ref["relationship_class"] == RelationshipClass.DECLARED
    # mentioned twice (vpc_id, cidrsubnet(...)) -> one reference, both lines as evidence
    assert ref["evidence"] == [f"main.tf:{line_of('main.tf', 'vpc_id')}",
                               f"main.tf:{line_of('main.tf', 'cidrsubnet')}"]


def test_references_to_variables_and_meta_arguments_are_ignored(observations):
    # aws_instance.web mentions aws_subnet.private, data.aws_ami.ubuntu, var.instance_type and count.index
    assert set(references(config(observations, "aws_instance.web"))) == {"aws_subnet.private", "data.aws_ami.ubuntu"}


def test_references_from_modules_and_within_modules(observations):
    assert set(references(config(observations, "module.queue"))) == {"aws_subnet.private"}
    assert set(references(config(observations, "module.queue.aws_sqs_queue_policy.jobs"))) == \
        {"module.queue.aws_sqs_queue.jobs"}


# --- state ------------------------------------------------------------------------

def test_state_ids_and_arns_are_included(observations):
    o = state(observations, "aws_vpc.main")
    assert o.attributes["arn"] == VPC_ARN
    assert o.attributes["provider_id"] == "vpc-0a1b2c3d"


def test_counted_instances_are_separate_and_inherit_config(observations):
    for i in (0, 1):
        o = state(observations, f"aws_instance.web[{i}]")
        assert o.attributes["provider_id"] == f"i-0e1b2c3d{i}"
        assert o.attributes["line"] == line_of("main.tf", 'resource "aws_instance" "web"')
        assert set(references(o)) == {"aws_subnet.private", "data.aws_ami.ubuntu"}


def test_only_ids_are_copied_from_state(observations):
    o = state(observations, "aws_instance.web[0]")
    assert "fixture-secret-do-not-copy" not in json.dumps(o.attributes)
    assert "tags" not in o.attributes


def test_id_shared_by_two_resources_is_dropped(observations):
    # aws_sqs_queue_policy's id is its queue's URL: identifies neither
    queue = state(observations, "module.queue.aws_sqs_queue.jobs")
    policy = state(observations, "module.queue.aws_sqs_queue_policy.jobs")
    assert "provider_id" not in queue.attributes and "provider_id" not in policy.attributes
    assert queue.attributes["arn"] == "arn:aws:sqs:us-east-1:111111111111:jobs"


def test_data_sources_in_state_contribute_only_their_arn(observations):
    ami = state(observations, "data.aws_ami.ubuntu")
    assert ami.attributes["arn"] == "arn:aws:ec2:us-east-1::image/ami-0123"
    assert "provider_id" not in ami.attributes


def test_bucket_names_count_as_ids(observations):
    assert state(observations, "aws_s3_bucket.logs").attributes["provider_id"] == "acme-logs"


def write_state(path, *resources):
    path.write_text(json.dumps({"version": 4, "resources": list(resources)}))


def resource(rtype, name, attributes, module=None, index=None, mode="managed"):
    instance = {"attributes": attributes, **({"index_key": index} if index is not None else {})}
    return {"mode": mode, "type": rtype, "name": name, "provider": 'provider["registry.terraform.io/hashicorp/aws"]',
            "instances": [instance], **({"module": module} if module else {})}


def test_ids_that_are_names_are_not_used_as_identities(tmp_path):
    (tmp_path / "main.tf").write_text('resource "aws_eks_cluster" "prod" {}\nresource "aws_iam_role" "deploy" {}\n')
    write_state(tmp_path / "terraform.tfstate",
                resource("aws_eks_cluster", "prod", {"id": "prod", "arn": "arn:aws:eks:us-east-1:1:cluster/prod"}),
                resource("aws_iam_role", "deploy", {"id": "deploy"}))
    obs = {o.external_id: o for o in TerraformConnector(tmp_path).collect() if o.provenance["kind"] == "state"}
    assert "provider_id" not in obs["aws_eks_cluster.prod"].attributes  # "prod" is just a name
    assert obs["aws_eks_cluster.prod"].attributes["arn"] == "arn:aws:eks:us-east-1:1:cluster/prod"
    assert "provider_id" not in obs["aws_iam_role.deploy"].attributes


def test_config_only_without_state(tmp_path):
    shutil.copytree(FIXTURE, tmp_path / "tf", ignore=shutil.ignore_patterns("*.tfstate"))
    obs = TerraformConnector(tmp_path / "tf").collect()
    assert {o.provenance["kind"] for o in obs} == {"config"}
    assert not any("arn" in o.attributes for o in obs)


def test_unsupported_state_version_is_rejected(tmp_path):
    (tmp_path / "terraform.tfstate").write_text(json.dumps({"version": 3, "modules": []}))
    with pytest.raises(ValueError, match="unsupported state version"):
        TerraformConnector(tmp_path).collect()


# --- read-only --------------------------------------------------------------------

def test_never_runs_a_process_or_writes_a_file(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError(f"connector tried to run a process: {args}")

    for name in ("run", "Popen", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, forbidden)
    monkeypatch.setattr(os, "system", forbidden)

    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in FIXTURE.rglob("*") if p.is_file()}
    assert TerraformConnector(FIXTURE).collect()
    after = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in FIXTURE.rglob("*") if p.is_file()}
    assert before == after


# --- through the pipeline ---------------------------------------------------------

def test_pipeline_builds_valid_graph_from_terraform(observations):
    g = run_connect(observations).graph
    # the type hint makes these the same IDs the AWS connector's entities get
    subnet = entity_id(EntityType.NETWORK, "arn", "arn:aws:ec2:us-east-1:111111111111:subnet/subnet-0b2c3d4e")
    vpc = entity_id(EntityType.NETWORK, "arn", VPC_ARN)
    [edge] = g.get_edge_data(subnet, vpc).values()
    assert edge["relationship_type"] == RelationshipType.REFERENCES
    # config block and state instance share an address -> one entity, both views kept
    assert g.nodes[vpc]["properties"]["line"] == line_of("main.tf", 'resource "aws_vpc" "main"')
    assert g.nodes[vpc]["properties"]["provider_id"] == "vpc-0a1b2c3d"


def test_state_arn_matches_aws_entity(observations):
    aws_vpc = make_obs("aws", VPC_ARN, entity_type=EntityType.NETWORK, arn=VPC_ARN,
                       name="main-vpc", region="us-east-1", account="111111111111")
    g = run_connect([*observations, aws_vpc]).graph
    vpc = entity_id(EntityType.NETWORK, "arn", VPC_ARN)
    node = g.nodes[vpc]
    assert node["type"] == EntityType.NETWORK
    assert node["sources"] == ["aws", "terraform"]
    assert node["external_identities"] == {"aws": VPC_ARN, "terraform": "aws_vpc.main"}
    # Terraform's REFERENCES edge now lands on the merged AWS-backed entity
    subnet = entity_id(EntityType.NETWORK, "arn", "arn:aws:ec2:us-east-1:111111111111:subnet/subnet-0b2c3d4e")
    assert g.has_edge(subnet, vpc)


def test_canonical_id_is_the_same_with_or_without_aws(observations):
    aws_vpc = make_obs("aws", "vpc-0a1b2c3d", entity_type=EntityType.NETWORK, arn=VPC_ARN)
    alone = {d["external_identities"].get("terraform"): n for n, d in run_connect(observations).graph.nodes(data=True)}
    merged = {d["external_identities"].get("terraform"): n
              for n, d in run_connect([*observations, aws_vpc]).graph.nodes(data=True)}
    assert alone["aws_vpc.main"] == merged["aws_vpc.main"]


def test_a_terraform_instance_never_merges_with_a_different_aws_type(observations):
    # same ARN on an AWS entity of the wrong type: the hint (compute) makes them provably distinct
    arn = "arn:aws:ec2:us-east-1:111111111111:instance/i-0e1b2c3d0"
    wrong = make_obs("aws", "odd", entity_type=EntityType.NETWORK, arn=arn)
    g = run_connect([*observations, wrong]).graph
    owners = [d["external_identities"] for _, d in g.nodes(data=True) if d["properties"].get("arn") == arn]
    assert len(owners) == 2


# --- modules ----------------------------------------------------------------------

def test_downloaded_registry_modules_are_followed(tmp_path):
    (tmp_path / "main.tf").write_text('module "dns" {\n  source = "terraform-aws-modules/route53/aws"\n}\n')
    downloaded = tmp_path / ".terraform" / "modules" / "dns"
    downloaded.mkdir(parents=True)
    (downloaded / "main.tf").write_text('resource "aws_route53_zone" "this" {\n  name = "example.com"\n}\n')
    (tmp_path / ".terraform" / "modules" / "modules.json").write_text(json.dumps({"Modules": [
        {"Key": "", "Source": "", "Dir": "."},
        {"Key": "dns", "Source": "registry.terraform.io/terraform-aws-modules/route53/aws", "Dir": ".terraform/modules/dns"},
    ]}))
    obs = {o.external_id: o for o in TerraformConnector(tmp_path).collect()}
    zone = obs["module.dns.aws_route53_zone.this"]
    assert zone.attributes["file"] == ".terraform/modules/dns/main.tf"
    assert zone.attributes["module_path"] == "module.dns"


def test_references_inside_an_indexed_module_point_at_the_same_instance(tmp_path):
    (tmp_path / "main.tf").write_text('module "app" {\n  source = "./app"\n  count  = 2\n}\n')
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "main.tf").write_text(
        'resource "aws_security_group" "app" {}\n'
        'resource "aws_instance" "app" {\n  vpc_security_group_ids = [aws_security_group.app.id]\n}\n')
    write_state(tmp_path / "terraform.tfstate", *[
        resource(rtype, "app", {"id": f"{prefix}-0{i}aaaaaaa"}, module=f"module.app[{i}]")
        for i in (0, 1) for rtype, prefix in (("aws_security_group", "sg"), ("aws_instance", "i"))
    ])
    obs = {o.external_id: o for o in TerraformConnector(tmp_path).collect() if o.provenance["kind"] == "state"}
    for i in (0, 1):
        assert set(references(obs[f"module.app[{i}].aws_instance.app"])) == {f"module.app[{i}].aws_security_group.app"}


# --- robustness and remote state --------------------------------------------------

def test_a_block_that_cannot_be_parsed_is_skipped_with_a_warning(tmp_path):
    (tmp_path / "main.tf").write_text(
        'resource "aws_vpc" "good" {\n  cidr_block = "10.0.0.0/16"\n}\n\n'
        'resource "aws_subnet" "broken" {\n  vpc_id = = aws_vpc.good.id\n}\n')
    connector = TerraformConnector(tmp_path)
    obs = {o.external_id for o in connector.collect()}
    assert "aws_vpc.good" in obs and "aws_subnet.broken" not in obs
    assert connector.warnings == ["main.tf:5: could not parse this block; skipped"]


def test_reads_state_from_s3_read_only(tmp_path, monkeypatch):
    (tmp_path / "main.tf").write_text('resource "aws_vpc" "main" {}\n')
    body = json.dumps({"version": 4, "resources": [resource("aws_vpc", "main", {"id": "vpc-0a1b2c3d", "arn": VPC_ARN})]})
    session = boto3.Session(aws_access_key_id="AKIDTESTONLY", aws_secret_access_key="s3-state-secret-for-tests",
                            region_name="us-east-1")
    s3 = session.client("s3", region_name="us-east-1")
    stubber = Stubber(s3)
    stubber.add_response("get_object", {"Body": StreamingBody(io.BytesIO(body.encode()), len(body))},
                         {"Bucket": "tf-state", "Key": "prod/terraform.tfstate"})
    stubber.activate()
    monkeypatch.setattr(session, "client", lambda *args, **kwargs: s3)

    connector = TerraformConnector(tmp_path, state="s3://tf-state/prod/terraform.tfstate", session=session)
    obs = [o for o in connector.collect() if o.provenance["kind"] == "state"]
    stubber.assert_no_pending_responses()
    assert obs[0].attributes["arn"] == VPC_ARN
    assert obs[0].provenance["file"] == "s3://tf-state/prod/terraform.tfstate"
    assert "s3-state-secret-for-tests" in secrets.known()


def test_s3_state_is_read_with_the_configured_profile(tmp_path, monkeypatch):
    (tmp_path / "main.tf").write_text('resource "aws_vpc" "main" {}\n')
    body = json.dumps({"version": 4, "resources": [resource("aws_vpc", "main", {"id": "vpc-0a1b2c3d", "arn": VPC_ARN})]})
    session = boto3.Session(aws_access_key_id="AKIDTESTONLY", aws_secret_access_key="profile-secret-for-tests",
                            region_name="us-east-1")
    s3 = session.client("s3", region_name="us-east-1")
    stubber = Stubber(s3)
    stubber.add_response("get_object", {"Body": StreamingBody(io.BytesIO(body.encode()), len(body))},
                         {"Bucket": "tf-state", "Key": "prod/terraform.tfstate"})
    stubber.activate()
    monkeypatch.setattr(session, "client", lambda *args, **kwargs: s3)
    profiles = []
    monkeypatch.setattr(boto3, "Session", lambda **kwargs: profiles.append(kwargs.get("profile_name")) or session)

    TerraformConnector(tmp_path, state="s3://tf-state/prod/terraform.tfstate", state_profile="ops").collect()
    assert profiles == ["ops"]
    assert "profile-secret-for-tests" in secrets.known()


def test_a_configured_state_file_must_exist(tmp_path):
    with pytest.raises(FileNotFoundError):
        TerraformConnector(tmp_path, state=tmp_path / "missing.tfstate").collect()


# --- several roots --------------------------------------------------------------------

def test_several_roots_keep_separate_sources(tmp_path):
    from orbis.connect.connectors.terraform import TerraformRoots
    for name in ("infra", "infra/bootstrap"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
        (tmp_path / name / "main.tf").write_text('resource "aws_vpc" "main" {}\nresource "aws_subnet" "x" {}\n')
    roots = TerraformRoots([TerraformConnector(tmp_path / "infra", source="terraform:infra"),
                            TerraformConnector(tmp_path / "infra/bootstrap", source="terraform:infra/bootstrap")])
    obs = roots.collect()
    assert {o.source for o in obs} == {"terraform:infra", "terraform:infra/bootstrap"}
    # the same address in two roots is two entities, not one
    vpcs = [d for _, d in run_connect(obs).graph.nodes(data=True) if d["properties"].get("address") == "aws_vpc.main"]
    assert len(vpcs) == 2
