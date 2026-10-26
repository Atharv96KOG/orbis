"""
Observations -> identity resolution -> relationship resolution -> validated graph, and the plumbing around it
that orbis-connect and Discovery share: running a connector with a timeout, summarizing a run, and JSON.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

import networkx as nx

from orbis.connect.connectors.base import Connector
from orbis.connect.graph import build_graph
from orbis.connect.identity import CandidateMatch, resolve_identities
from orbis.connect.models import Observation
from orbis.connect.relationships import UnresolvedReference, resolve_relationships

log = logging.getLogger("orbis.connect")

SUCCESS, WARNING, ERROR = "SUCCESS", "WARNING", "ERROR"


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


@dataclass
class ConnectorResult:
    name: str
    status: str
    observations: list[Observation] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    duration_seconds: float = 0.0
    reused: bool = False


def collect(name: str, make: Callable[[], Connector], timeout: float) -> ConnectorResult:
    """Make and run one connector, in a daemon thread, for at most `timeout` seconds. Whatever goes wrong is the
    result's error: one connector failing must not stop the others."""
    log.info("%s: collecting", name)
    start = time.monotonic()
    outcome: dict[str, Any] = {}

    def work():
        try:
            connector = make()
            outcome["observations"] = connector.collect()
            outcome["warnings"] = connector.warnings
        except Exception as e:  # noqa: BLE001 -- one connector failing must not stop the others
            outcome["error"] = e

    # A daemon thread, so a connector stuck past its timeout can't keep the process alive.
    thread = threading.Thread(target=work, name=f"orbis-connect-{name}", daemon=True)
    thread.start()
    thread.join(timeout)

    if thread.is_alive():
        result = ConnectorResult(name, ERROR, error=f"timed out after {timeout}s")
        log.error("%s: ERROR %s", name, result.error)
    elif "error" in outcome:
        e = outcome["error"]
        result = ConnectorResult(name, ERROR, error=f"{type(e).__name__}: {e}")
        log.error("%s: ERROR %s", name, result.error)
        log.debug("%s: traceback", name, exc_info=(type(e), e, e.__traceback__))
    else:
        result = ConnectorResult(name, SUCCESS, outcome["observations"], list(outcome["warnings"]))
        if not result.observations:
            result.warnings.append("collected no observations")
        if result.warnings:
            result.status = WARNING
    result.duration_seconds = round(time.monotonic() - start, 3)
    return result


def summarize(results: list[ConnectorResult], graph: ConnectResult | None, graph_errors: list[str],
              generated_at: str, diff: dict[str, Any] | None) -> dict[str, Any]:
    failed = [r.name for r in results if r.status == ERROR]
    status = "INVALID" if graph is None else "INCOMPLETE" if failed else "COMPLETE"
    g = graph.graph if graph else nx.MultiDiGraph()
    changes = None
    if diff and diff["entities"] is not None:
        changes = {kind: {k: len(v) for k, v in diff[kind].items()} for kind in ("entities", "relationships")}
    return {
        "generated_at": generated_at,
        "status": status,
        "complete": status == "COMPLETE",
        "failed_connectors": failed,
        "connectors": [
            {"name": r.name, "status": r.status, "observations": len(r.observations), "reused": r.reused,
             "warnings": r.warnings, "error": r.error, "duration_seconds": r.duration_seconds}
            for r in results
        ],
        "graph": {
            "valid": graph is not None,
            "errors": graph_errors,
            "entities": g.number_of_nodes(),
            "relationships": g.number_of_edges(),
            "entities_by_type": dict(sorted(Counter(str(d["type"]) for _, d in g.nodes(data=True)).items())),
            "relationships_by_type": dict(sorted(
                Counter(str(d["relationship_type"]) for _, _, d in g.edges(data=True)).items())),
        },
        "changes_since_previous_run": changes,
        "candidate_matches": [asdict(c) for c in graph.candidates] if graph else [],
        "unresolved_references": [
            {"source": u.observation.source, "external_id": u.observation.external_id, "reference": u.reference}
            for u in graph.unresolved
        ] if graph else [],
    }


def json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


