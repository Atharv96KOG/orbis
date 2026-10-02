"""
Relationship resolution: map the relationships observations report onto
canonical entity IDs.

Each entry in `Observation.relationships` is a dict:

  relationship_type   a RelationshipType
  target              the target's external_id, within the same source
  from                optional: the source's external_id, within the same
                      source; default is the observation itself (lets an API
                      that proves "VPC CONTAINS subnet" while describing the
                      subnet say so from the subnet's observation)
  target_source       optional: look `target` up in another connector's
  from_source         observations (e.g. "aws") instead of this one's
  relationship_class  a RelationshipClass
  confidence          optional, default 1.0
  evidence            optional list of strings

A reference that isn't an external_id of the source it's looked up in, but is
exactly the arn or provider_id of one entity, resolves to that entity -- the
one identity resolution would have merged it with. So AWS's "subnet-0b2c3d4e
CONTAINS i-..." still lands when DescribeSubnets was denied but Terraform state
saw subnet-0b2c3d4e. A value two entities share resolves to neither.

The asserting observation (`source:external_id`) is always the first piece of
evidence. The same edge reported again by the same source merges into one
Relationship; another source asserting it gets its own (see
`models.relationship_id`). A source or target that doesn't resolve to a known
entity is returned as unresolved -- never dropped silently, never emitted
dangling.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from orbis.connect.models import (
    Observation,
    Relationship,
    RelationshipType,
    relationship_id,
)


@dataclass
class UnresolvedReference:
    observation: Observation
    reference: dict[str, Any]


def resolve_relationships(
    observations: list[Observation],
    index: dict[tuple[str, str], str],
) -> tuple[list[Relationship], list[UnresolvedReference]]:
    resolved: dict[str, Relationship] = {}
    unresolved: list[UnresolvedReference] = []
    strong = _strong_ids(observations, index)

    def lookup(source: str, external_id: str) -> str | None:
        return index.get((source, external_id)) or strong.get(external_id)

    for o in sorted(observations, key=lambda o: (o.observed_at, o.source, o.external_id)):
        own_entity = index[(o.source, o.external_id)]
        for ref in o.relationships:
            source_entity = lookup(ref.get("from_source", o.source), ref["from"]) if "from" in ref else own_entity
            target_entity = lookup(ref.get("target_source", o.source), ref["target"])
            if source_entity is None or target_entity is None:
                unresolved.append(UnresolvedReference(o, ref))
                continue

            rtype = RelationshipType(ref["relationship_type"])
            rid = relationship_id(source_entity, rtype, target_entity, o.source)
            evidence = [f"{o.source}:{o.external_id}", *ref.get("evidence", ())]
            confidence = ref.get("confidence", 1.0)

            existing = resolved.get(rid)
            if existing is None:
                resolved[rid] = Relationship(
                    id=rid,
                    source_entity=source_entity,
                    relationship_type=rtype,
                    target_entity=target_entity,
                    relationship_class=ref["relationship_class"],
                    confidence=confidence,
                    source=o.source,
                    evidence=evidence,
                    first_seen=o.observed_at,
                    last_seen=o.observed_at,
                )
            else:
                existing.confidence = max(existing.confidence, confidence)
                existing.evidence += [e for e in evidence if e not in existing.evidence]
                existing.last_seen = max(existing.last_seen, o.observed_at)

    return sorted(resolved.values(), key=lambda r: r.id), unresolved


def _strong_ids(observations: list[Observation], index: dict[tuple[str, str], str]) -> dict[str, str]:
    """arn / provider_id value -> the one entity that has it."""
    owners: dict[str, set[str]] = {}
    for o in observations:
        for key in ("arn", "provider_id"):
            value = o.attributes.get(key)
            if isinstance(value, str) and value:
                owners.setdefault(value, set()).add(index[(o.source, o.external_id)])
    return {value: next(iter(entities)) for value, entities in owners.items() if len(entities) == 1}
