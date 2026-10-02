"""Observations -> identity resolution -> relationship resolution -> validated graph."""
from __future__ import annotations

from dataclasses import dataclass

import networkx as nx

from orbis.connect.graph import build_graph
from orbis.connect.identity import CandidateMatch, resolve_identities
from orbis.connect.models import Observation
from orbis.connect.relationships import UnresolvedReference, resolve_relationships


@dataclass
class ConnectResult:
    graph: nx.MultiDiGraph
    candidates: list[CandidateMatch]
    unresolved: list[UnresolvedReference]


def run_connect(observations: list[Observation]) -> ConnectResult:
    identity = resolve_identities(observations)
    relationships, unresolved = resolve_relationships(observations, identity.index)
    graph = build_graph(identity.entities, relationships)
    return ConnectResult(graph=graph, candidates=identity.candidates, unresolved=unresolved)
