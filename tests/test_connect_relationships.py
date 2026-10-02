"""Tests for orbis.connect.relationships -- mapping observed edges onto canonical IDs."""
from connect_fixtures import (
    SUBNET_ARN,
    T0,
    T1,
    WEB_ARN,
    aws_subnet,
    aws_web,
    make_obs,
    member_of,
    tf_subnet,
    tf_web,
)

from orbis.connect.identity import resolve_identities
from orbis.connect.models import (
    EntityType,
    RelationshipClass,
    RelationshipType,
    entity_id,
)
from orbis.connect.relationships import resolve_relationships

WEB_ID = entity_id(EntityType.COMPUTE, "arn", WEB_ARN)
SUBNET_ID = entity_id(EntityType.NETWORK, "arn", SUBNET_ARN)


def _resolve(observations):
    return resolve_relationships(observations, resolve_identities(observations).index)


def test_relationship_maps_onto_canonical_ids():
    rels, unresolved = _resolve([
        aws_web(relationships=[member_of(SUBNET_ARN, "structural")]),
        aws_subnet(),
    ])
    [rel] = rels
    assert (rel.source_entity, rel.relationship_type, rel.target_entity) == \
        (WEB_ID, RelationshipType.MEMBER_OF, SUBNET_ID)
    assert rel.relationship_class == RelationshipClass.STRUCTURAL
    assert rel.source == "aws"
    assert rel.evidence == [f"aws:{WEB_ARN}"]
    assert unresolved == []


def test_relationship_targets_resolve_through_merged_entities():
    # Terraform names the subnet by its own address; it still lands on the
    # canonical subnet entity that AWS also contributed to.
    rels, _ = _resolve([
        aws_web(), aws_subnet(),
        tf_web(relationships=[member_of("aws_subnet.main", "declared")]),
        tf_subnet(),
    ])
    [rel] = rels
    assert (rel.source_entity, rel.target_entity) == (WEB_ID, SUBNET_ID)


def test_each_source_keeps_its_own_assertion_of_an_edge():
    rels, _ = _resolve([
        aws_web(relationships=[member_of(SUBNET_ARN, "structural")]),
        aws_subnet(),
        tf_web(relationships=[member_of("aws_subnet.main", "declared")]),
        tf_subnet(),
    ])
    assert len(rels) == 2
    assert {(r.source, r.relationship_class) for r in rels} == {
        ("aws", RelationshipClass.STRUCTURAL), ("terraform", RelationshipClass.DECLARED),
    }
    assert all((r.source_entity, r.target_entity) == (WEB_ID, SUBNET_ID) for r in rels)


def test_repeated_assertion_from_one_source_is_one_relationship():
    rels, _ = _resolve([
        aws_web(observed_at=T0, relationships=[member_of(SUBNET_ARN, "structural", confidence=0.7)]),
        aws_web(observed_at=T1, relationships=[member_of(SUBNET_ARN, "structural", confidence=0.9,
                                                          evidence=["describe-instances"])]),
        aws_subnet(),
    ])
    [rel] = rels
    assert rel.first_seen == T0 and rel.last_seen == T1
    assert rel.confidence == 0.9
    assert rel.evidence == [f"aws:{WEB_ARN}", "describe-instances"]


def test_unknown_target_is_reported_not_dropped_or_dangling():
    ref = member_of("arn:aws:ec2:us-east-1:111111111111:subnet/subnet-missing", "structural")
    rels, unresolved = _resolve([aws_web(relationships=[ref])])
    assert rels == []
    [u] = unresolved
    assert u.observation.external_id == WEB_ARN and u.reference == ref


def test_relationship_can_name_its_source():
    # the subnet's observation proves "VPC CONTAINS subnet"
    vpc = make_obs("aws", "vpc-1", entity_type=EntityType.NETWORK)
    subnet = make_obs("aws", "subnet-1", entity_type=EntityType.NETWORK, relationships=[
        {"from": "vpc-1", "relationship_type": "CONTAINS", "target": "subnet-1", "relationship_class": "structural"},
    ])
    [rel], unresolved = _resolve([vpc, subnet])
    assert rel.source_entity == entity_id(EntityType.NETWORK, "aws", "vpc-1")
    assert rel.target_entity == entity_id(EntityType.NETWORK, "aws", "subnet-1")
    assert rel.evidence == ["aws:subnet-1"] and unresolved == []


def test_unknown_named_source_is_reported_not_dangling():
    subnet = make_obs("aws", "subnet-1", entity_type=EntityType.NETWORK, relationships=[
        {"from": "vpc-missing", "relationship_type": "CONTAINS", "target": "subnet-1", "relationship_class": "structural"},
    ])
    rels, unresolved = _resolve([subnet])
    assert rels == [] and len(unresolved) == 1


def test_a_relationship_can_target_another_sources_entity():
    vpc = make_obs("aws", "vpc-1", entity_type=EntityType.NETWORK)
    doc = make_obs("docs", "runbook", entity_type=EntityType.SOURCE, relationships=[
        {"relationship_type": "REFERENCES", "target": "vpc-1", "target_source": "aws",
         "relationship_class": "declared"},
    ])
    [rel], unresolved = _resolve([vpc, doc])
    assert rel.target_entity == entity_id(EntityType.NETWORK, "aws", "vpc-1")
    assert rel.source == "docs" and unresolved == []


def test_a_reference_by_arn_resolves_to_the_entity_another_source_saw():
    # AWS couldn't describe the subnet (denied); Terraform state saw it under the same ARN
    rels, unresolved = _resolve([aws_web(relationships=[member_of(SUBNET_ARN, "structural")]), tf_subnet()])
    [rel] = rels
    assert (rel.source_entity, rel.target_entity, rel.source) == (WEB_ID, SUBNET_ID, "aws")
    assert unresolved == []


def test_a_reference_by_provider_id_resolves_too():
    tf_vpc = make_obs("terraform", "aws_vpc.main", entity_type=EntityType.NETWORK, provider_id="vpc-0a1b2c3d")
    subnet = make_obs("aws", "subnet-0b2c3d4e", entity_type=EntityType.NETWORK, relationships=[
        {"from": "vpc-0a1b2c3d", "relationship_type": "CONTAINS", "target": "subnet-0b2c3d4e",
         "relationship_class": "structural"},
    ])
    [rel], unresolved = _resolve([tf_vpc, subnet])
    assert rel.source_entity == entity_id(EntityType.NETWORK, "provider_id", "vpc-0a1b2c3d")
    assert unresolved == []


def test_an_id_two_entities_share_resolves_to_neither():
    # same provider_id, but the two can't merge (different types): the reference stays unresolved
    a = make_obs("terraform", "aws_vpc.a", entity_type=EntityType.NETWORK, provider_id="shared-1")
    b = make_obs("other", "bucket", entity_type=EntityType.STORAGE, provider_id="shared-1")
    ref = make_obs("aws", "x", entity_type=EntityType.NETWORK, relationships=[member_of("shared-1", "structural")])
    rels, unresolved = _resolve([a, b, ref])
    assert rels == [] and len(unresolved) == 1
