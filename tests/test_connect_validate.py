"""Tests for orbis.connect.validate -- dangling relationships, duplicate IDs, invalid types."""
import pytest
from connect_fixtures import T0

from orbis.connect.models import (
    Entity,
    EntityType,
    Relationship,
    entity_id,
    relationship_id,
)
from orbis.connect.validate import GraphValidationError, validate

A = entity_id(EntityType.COMPUTE, "fixture", "a")
B = entity_id(EntityType.NETWORK, "fixture", "b")
MISSING = entity_id(EntityType.NETWORK, "fixture", "missing")


def make_entity(eid, entity_type=EntityType.COMPUTE) -> Entity:
    return Entity(id=eid, type=entity_type, name=eid[:8], provider=None, location=None,
                  properties={}, external_identities={"fixture": eid[:8]}, sources=["fixture"],
                  confidence=1.0, first_seen=T0, last_seen=T0)


def make_rel(src, tgt, rtype="MEMBER_OF", rclass="structural") -> Relationship:
    return Relationship(id=relationship_id(src, rtype, tgt, "fixture"), source_entity=src,
                        relationship_type=rtype, target_entity=tgt, relationship_class=rclass,
                        confidence=1.0, source="fixture", evidence=[], first_seen=T0, last_seen=T0)


def errors_for(entities, relationships) -> list[str]:
    with pytest.raises(GraphValidationError) as exc:
        validate(entities, relationships)
    return exc.value.errors


def test_valid_graph_passes():
    validate([make_entity(A), make_entity(B, EntityType.NETWORK)], [make_rel(A, B)])


def test_rejects_dangling_target():
    [err] = errors_for([make_entity(A)], [make_rel(A, MISSING)])
    assert "dangling" in err and MISSING in err


def test_rejects_dangling_source():
    [err] = errors_for([make_entity(B, EntityType.NETWORK)], [make_rel(MISSING, B)])
    assert "dangling" in err and MISSING in err


def test_rejects_duplicate_entity_ids():
    [err] = errors_for([make_entity(A), make_entity(A)], [])
    assert "duplicate entity id" in err


def test_rejects_duplicate_relationship_ids():
    rel = make_rel(A, B)
    [err] = errors_for([make_entity(A), make_entity(B, EntityType.NETWORK)], [rel, rel])
    assert "duplicate relationship id" in err


def test_rejects_invalid_entity_type():
    entity = make_entity(A)
    entity.type = "spaceship"  # bypasses the constructor's enum check
    [err] = errors_for([entity], [])
    assert "invalid type" in err


@pytest.mark.parametrize("field, value", [
    ("relationship_type", "LIKES"),
    ("relationship_class", "inferred"),
])
def test_rejects_invalid_relationship_types(field, value):
    rel = make_rel(A, B)
    setattr(rel, field, value)
    [err] = errors_for([make_entity(A), make_entity(B, EntityType.NETWORK)], [rel])
    assert f"invalid {field}" in err


def test_invalid_types_are_rejected_at_construction_too():
    with pytest.raises(ValueError):
        make_rel(A, B, rclass="inferred")
    with pytest.raises(ValueError):
        make_entity(A, entity_type="spaceship")


def test_reports_every_problem_at_once():
    errors = errors_for([make_entity(A), make_entity(A)], [make_rel(A, MISSING)])
    assert len(errors) == 2
