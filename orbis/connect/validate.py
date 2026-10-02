"""Validation: reject graphs with dangling relationships, duplicate IDs, or invalid types."""
from __future__ import annotations

from enum import Enum

from orbis.connect.models import (
    Entity,
    EntityType,
    Relationship,
    RelationshipClass,
    RelationshipType,
)


class GraphValidationError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def _is_valid(enum_cls: type[Enum], value: object) -> bool:
    try:
        enum_cls(value)
    except ValueError:
        return False
    return True


def validate(entities: list[Entity], relationships: list[Relationship]) -> None:
    """Raise GraphValidationError listing every problem found; return None if the graph is valid."""
    errors: list[str] = []

    entity_ids: set[str] = set()
    for e in entities:
        if e.id in entity_ids:
            errors.append(f"duplicate entity id {e.id}")
        entity_ids.add(e.id)
        if not _is_valid(EntityType, e.type):
            errors.append(f"entity {e.id}: invalid type {e.type!r}")

    relationship_ids: set[str] = set()
    for r in relationships:
        if r.id in relationship_ids:
            errors.append(f"duplicate relationship id {r.id}")
        relationship_ids.add(r.id)
        if not _is_valid(RelationshipType, r.relationship_type):
            errors.append(f"relationship {r.id}: invalid relationship_type {r.relationship_type!r}")
        if not _is_valid(RelationshipClass, r.relationship_class):
            errors.append(f"relationship {r.id}: invalid relationship_class {r.relationship_class!r}")
        for end in (r.source_entity, r.target_entity):
            if end not in entity_ids:
                errors.append(f"relationship {r.id}: dangling reference to {end}")

    if errors:
        raise GraphValidationError(errors)
