"""
Graph building: assemble resolved entities and relationships into a graph.

Uses a networkx MultiDiGraph, like `orbis/twin/graph.py`: nodes are keyed by
canonical entity ID, edges by relationship ID (so the same edge from two
sources stays two parallel edges). Validation runs first, because networkx
would otherwise silently collapse duplicate node IDs and invent nodes for
dangling edge endpoints.
"""
from __future__ import annotations

from dataclasses import asdict

import networkx as nx

from orbis.connect.models import Entity, Relationship
from orbis.connect.validate import validate


def build_graph(entities: list[Entity], relationships: list[Relationship]) -> nx.MultiDiGraph:
    validate(entities, relationships)
    g = nx.MultiDiGraph()
    for e in entities:
        g.add_node(e.id, **asdict(e))
    for r in relationships:
        g.add_edge(r.source_entity, r.target_entity, key=r.id, **asdict(r))
    return g
