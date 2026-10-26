"""
The System Graph: what a Discovered run found in the project's repositories,
as one graph. It's built from the fetched files and nothing else:

  - the repository connector: repositories, components, workloads, and the
    edges their files declare (orbis.connect.connectors.repository)
  - the Terraform connector, once per Terraform root module found in a
    repository (terraform.find_roots); it reads configuration and any state
    file committed beside it, never a remote backend

orbis.connect resolves identities and relationships and validates the result.
A connector that fails is reported in the graph's summary, and the graph is
built from the others (marked incomplete), so one unreadable root never costs
the whole map. The run stores it as its graph.json artifact:

  {"summary": ..., "entities": [...], "relationships": [...]}

The page and GET /api/projects/{id}/graph read the current Discovered run's
graph, with the run's model calls laid over it (orbis.platform.inference).
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from orbis.connect.connectors.repository import RepositoryConnector
from orbis.connect.connectors.terraform import TerraformConnector, find_roots
from orbis.connect.pipeline import (
    ConnectorResult,
    collect,
    json_default,
    run_connect,
    summarize,
)
from orbis.connect.validate import GraphValidationError
from orbis.platform import stages
from orbis.platform.models import Project, Stage, StageRun
from orbis.platform.objectstore import ObjectStore

GRAPH = "graph.json"
TIMEOUT_SECONDS = 900


def build(workspace: Path, repositories: dict[str, str | None]) -> dict[str, Any]:
    """The graph of a workspace whose top-level directories are `repositories` (name -> https URL)."""
    workspace = workspace.resolve()
    results: list[ConnectorResult] = [
        collect("repository", lambda: RepositoryConnector(workspace, repositories), TIMEOUT_SECONDS)]
    for name, url in repositories.items():
        for root in find_roots(workspace / name):
            label = root.relative_to(workspace).as_posix()
            source = f"terraform:{label}"
            results.append(collect(source, lambda root=root, source=source, url=url, name=name: TerraformConnector(
                root, source=source, repository_url=url, boundary=workspace / name), TIMEOUT_SECONDS))

    graph, errors = None, []
    try:
        graph = run_connect([o for r in results for o in r.observations])
    except GraphValidationError as e:
        errors = e.errors
    summary = summarize(results, graph, errors, datetime.now(UTC).isoformat(), None)
    entities = [d for _, d in graph.graph.nodes(data=True)] if graph else []
    relationships = [d for _, _, d in graph.graph.edges(data=True)] if graph else []
    return json.loads(json.dumps({"summary": summary, "entities": entities, "relationships": relationships},
                                 default=json_default))


def headline_counts(graph: dict[str, Any]) -> dict[str, int]:
    kinds = [e.get("properties", {}).get("kind") for e in graph["entities"]]
    return {"entities": len(graph["entities"]), "relationships": len(graph["relationships"]),
            "repositories": kinds.count("repository"), "workloads": kinds.count("workload"),
            "terraform_roots": kinds.count("root_module")}


def graph_of(session: Session, store: ObjectStore, project: Project,
             run: StageRun | None = None) -> tuple[StageRun | None, dict[str, Any] | None]:
    """(the Discovered run, its graph): the current run's, or `run`'s. None for a run that kept no graph."""
    run = run or stages.current_run(session, project.id, Stage.DISCOVERED)
    if run is None:
        return None, None
    key = next((k for k in run.artifacts if k.endswith("/" + GRAPH)), None)
    if key is None or not store.exists(key):
        return run, None
    return run, json.loads(store.get(key))
