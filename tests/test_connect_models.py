"""Tests for orbis.connect.models -- canonical ID determinism."""
import re
import subprocess
import sys
from pathlib import Path

import pytest

from orbis.connect.models import (
    EntityType,
    RelationshipType,
    entity_id,
    relationship_id,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
ARN = "arn:aws:ec2:us-east-1:123456789012:instance/i-0abc123"


def test_entity_id_is_stable_across_calls():
    assert entity_id(EntityType.COMPUTE, "aws", ARN) == entity_id(EntityType.COMPUTE, "aws", ARN)


def test_entity_id_is_stable_across_processes():
    # Guards against anything process-seeded (e.g. Python's hash()) sneaking in.
    code = (
        "from orbis.connect.models import entity_id;"
        f"print(entity_id('compute', 'aws', {ARN!r}))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO_ROOT,
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert out == entity_id(EntityType.COMPUTE, "aws", ARN)


def test_entity_id_is_a_hash_not_the_raw_id():
    eid = entity_id(EntityType.COMPUTE, "aws", ARN)
    assert SHA256_HEX.match(eid)
    assert "i-0abc123" not in eid


def test_entity_id_accepts_enum_or_string_type():
    assert entity_id("compute", "aws", ARN) == entity_id(EntityType.COMPUTE, "aws", ARN)


def test_entity_id_rejects_unknown_type():
    with pytest.raises(ValueError):
        entity_id("spaceship", "aws", ARN)


def test_entity_id_requires_a_key():
    with pytest.raises(ValueError):
        entity_id(EntityType.COMPUTE)


@pytest.mark.parametrize("a, b", [
    ((EntityType.COMPUTE, "aws", ARN), (EntityType.CONTAINER, "aws", ARN)),
    ((EntityType.COMPUTE, "aws", "x"), (EntityType.COMPUTE, "aws", "y")),
    ((EntityType.COMPUTE, "a|b", "c"), (EntityType.COMPUTE, "a", "b|c")),
    ((EntityType.COMPUTE, "a", "b"), (EntityType.COMPUTE, "b", "a")),
])
def test_entity_id_differs_for_different_inputs(a, b):
    assert entity_id(*a) != entity_id(*b)


def test_relationship_id_is_deterministic():
    src = entity_id(EntityType.APPLICATION, "support-api")
    dst = entity_id(EntityType.APPLICATION, "inference-svc")
    rid = relationship_id(src, RelationshipType.DEPENDS_ON, dst, "k8s")
    assert rid == relationship_id(src, "DEPENDS_ON", dst, "k8s")
    assert SHA256_HEX.match(rid)


def test_relationship_id_depends_on_direction_type_and_source():
    src = entity_id(EntityType.APPLICATION, "support-api")
    dst = entity_id(EntityType.APPLICATION, "inference-svc")
    rid = relationship_id(src, RelationshipType.DEPENDS_ON, dst, "k8s")
    assert rid != relationship_id(dst, RelationshipType.DEPENDS_ON, src, "k8s")
    assert rid != relationship_id(src, RelationshipType.CALLS, dst, "k8s")
    assert rid != relationship_id(src, RelationshipType.DEPENDS_ON, dst, "terraform")


def test_entity_and_relationship_ids_do_not_collide():
    assert entity_id(EntityType.COMPUTE, "x") != relationship_id("x", "CALLS", "y", "z")
