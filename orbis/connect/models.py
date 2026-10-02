"""
Core data models for Orbis connect.

An Observation is one raw fact a connector reports about one resource. An
Entity is the canonical, resolved thing those observations describe, and a
Relationship is a typed edge between two Entities.

Canonical IDs are deterministic hashes (see `entity_id` / `relationship_id`):
the same inputs always yield the same ID, across runs and machines, and a raw
AWS ARN / Terraform address / GitHub ID never appears as an ID itself. Raw
source IDs live in `Observation.external_id` and `Entity.external_identities`.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any


class EntityType(StrEnum):
    CLOUD = "cloud"
    NETWORK = "network"
    COMPUTE = "compute"
    CONTAINER = "container"
    DATABASE = "database"
    STORAGE = "storage"
    MESSAGING = "messaging"
    APPLICATION = "application"
    SOURCE = "source"
    IDENTITY = "identity"
    INFRASTRUCTURE = "infrastructure"


class RelationshipType(StrEnum):
    CONTAINS = "CONTAINS"
    MEMBER_OF = "MEMBER_OF"
    RUNS = "RUNS"
    HOSTS = "HOSTS"
    DEPENDS_ON = "DEPENDS_ON"
    CALLS = "CALLS"
    CONNECTS_TO = "CONNECTS_TO"
    ROUTES_TO = "ROUTES_TO"
    STORES_IN = "STORES_IN"
    PRODUCES = "PRODUCES"
    CONSUMES = "CONSUMES"
    EXPOSES = "EXPOSES"
    DEPLOYED_TO = "DEPLOYED_TO"
    MANAGED_BY = "MANAGED_BY"
    OWNED_BY = "OWNED_BY"
    DEFINED_BY = "DEFINED_BY"
    DEPLOYED_FROM = "DEPLOYED_FROM"
    REFERENCES = "REFERENCES"
    ASSOCIATED_WITH = "ASSOCIATED_WITH"


class RelationshipClass(StrEnum):
    STRUCTURAL = "structural"
    DECLARED = "declared"
    OBSERVED = "observed"


def _hash(*parts: str) -> str:
    # JSON-encode the parts so ("a|b", "c") and ("a", "b|c") can't collide.
    return hashlib.sha256(json.dumps(list(parts)).encode("utf-8")).hexdigest()


def entity_id(entity_type: EntityType | str, *key_parts: str) -> str:
    """Canonical entity ID: a SHA-256 over the entity type and its identifying key."""
    if not key_parts:
        raise ValueError("entity_id needs at least one key part")
    return _hash("entity", EntityType(entity_type), *key_parts)


def relationship_id(
    source_entity: str,
    relationship_type: RelationshipType | str,
    target_entity: str,
    source: str,
) -> str:
    """Canonical relationship ID: a SHA-256 over (source entity, type, target entity, reporting source).

    The reporting source is part of the key so the same edge declared by
    Terraform and observed in AWS stays two Relationships, each with its own
    class, confidence and evidence, instead of one with a lossy merged `source`.
    """
    return _hash("relationship", source_entity, RelationshipType(relationship_type), target_entity, source)


@dataclass
class Observation:
    source: str
    source_type: str
    observed_at: datetime
    external_id: str
    entity_type: EntityType
    attributes: dict[str, Any]
    relationships: list[dict[str, Any]]
    provenance: dict[str, Any]

    def __post_init__(self):
        self.entity_type = EntityType(self.entity_type)


@dataclass
class Entity:
    id: str
    type: EntityType
    name: str
    provider: str | None
    location: str | None
    properties: dict[str, Any]
    external_identities: dict[str, str]  # source -> raw external ID
    sources: list[str]
    confidence: float
    first_seen: datetime
    last_seen: datetime

    def __post_init__(self):
        self.type = EntityType(self.type)


@dataclass
class Relationship:
    id: str
    source_entity: str
    relationship_type: RelationshipType
    target_entity: str
    relationship_class: RelationshipClass
    confidence: float
    source: str
    evidence: list[str]
    first_seen: datetime
    last_seen: datetime

    def __post_init__(self):
        self.relationship_type = RelationshipType(self.relationship_type)
        self.relationship_class = RelationshipClass(self.relationship_class)
