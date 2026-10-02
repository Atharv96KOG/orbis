"""
Twin connector: brings the existing repo-to-twin graph (orbis/twin) into Orbis connect.

Runs `orbis.twin.graph.build_twin` on a local checkout -- the same static
analysis the twin pipeline uses: tree-sitter code structure plus the
Dockerfile, compose and Kubernetes config it declares. It only reads files;
nothing is executed.

  services declared in IaC   application   service DEPENDS_ON service  (declared, from env-var refs / depends_on)
  code modules               source        service RUNS module          (declared, heuristic name match: 0.6)
  the repository             source        repository CONTAINS service / module
  ECR image repositories     container     service DEPLOYED_FROM repository   (declared)

A service's image is linked when it is an ECR URI, or when a kustomization's
`images:` list rewrites it to one (name: chat -> newName: 1234...dkr.ecr...).
The image repository carries the ARN that URI maps to, so it is the same
entity the AWS connector and Terraform state see.

With `repository_url` (e.g. https://github.com/acme/web) the repository
observation carries it as provider_id -- the same strong identity the GitHub
connector gives that repo -- so the twin's services and code hang off the
GitHub repo entity. The twin's own high/medium confidence labels map to 1.0
and 0.6.
"""
from __future__ import annotations

import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from orbis.connect.connectors.base import Connector
from orbis.connect.models import (
    EntityType,
    Observation,
    RelationshipClass,
    RelationshipType,
)

CONFIDENCE = {"high": 1.0, "medium": 0.6, "low": 0.3}
EDGE_TYPES = {"depends_on": RelationshipType.DEPENDS_ON, "runs_code": RelationshipType.RUNS}
SERVICE_ATTRIBUTES = ("image", "replicas", "gpu_count", "cpu_limit", "memory_limit", "serving_engine",
                      "is_inference_node", "ports")
MODULE_ATTRIBUTES = ("language", "role_hint", "n_definitions", "n_calls", "sha256")
REPOSITORY = "repository"
KUSTOMIZATIONS = {"kustomization.yaml", "kustomization.yml", "Kustomization"}
ECR_URI = re.compile(r"^(\d{12})\.dkr\.ecr\.([a-z0-9-]+)\.amazonaws\.com(\.cn)?/([a-z0-9][a-z0-9._/-]*)$")


class TwinConnector(Connector):
    def __init__(self, root: str | Path, repository_url: str | None = None, source: str = "twin"):
        self.root = Path(root)
        self.repository_url = repository_url
        self.source = source

    def collect(self) -> list[Observation]:
        from orbis.twin.graph import (
            build_twin,  # tree-sitter stack; only needed when this connector runs
        )

        self._warnings: list[str] = []
        observed_at = datetime.now(UTC)
        g = build_twin(self.root)
        overrides = self._image_overrides()
        images: dict[str, dict[str, Any]] = {}  # arn -> attributes
        ids = {node: _external_id(node, data) for node, data in g.nodes(data=True)}

        relationships: dict[str, list[dict[str, Any]]] = {ext: [] for ext in ids.values()}
        for u, v, data in g.edges(data=True):
            rtype = EDGE_TYPES.get(data.get("kind"))
            if rtype is None:
                continue
            relationships[ids[u]].append({
                "relationship_type": rtype,
                "target": ids[v],
                "relationship_class": RelationshipClass.DECLARED,
                "confidence": CONFIDENCE.get(data.get("confidence"), 0.6),
                "evidence": [f"twin:{data.get('kind')} ({data.get('source')})"],
            })

        observations = []
        for node, data in g.nodes(data=True):
            ext = ids[node]
            if data.get("kind") == "code_module":
                entity_type, attributes = EntityType.SOURCE, {k: data.get(k) for k in MODULE_ATTRIBUTES}
                attributes |= {"name": node, "path": node, "kind": "code_module"}
            else:  # a declared service, or one only referenced by another service's config
                entity_type, attributes = EntityType.APPLICATION, {k: data.get(k) for k in SERVICE_ATTRIBUTES}
                attributes |= {"name": node.removeprefix("service::"), "kind": "service",
                               "declared_in": data.get("source"), "declared": "kind" in data}
                relationships[ext] += _image_links(data.get("image"), overrides, images)
            observations.append(self._observation(observed_at, ext, entity_type, attributes, relationships[ext]))

        observations += [self._observation(observed_at, arn, EntityType.CONTAINER, attributes, [])
                         for arn, attributes in sorted(images.items())]

        repo_name = (self.repository_url or "").rstrip("/").rsplit("/", 1)[-1] or self.root.resolve().name
        observations.append(self._observation(observed_at, REPOSITORY, EntityType.SOURCE, {
            "name": repo_name, "kind": "repository", "provider_id": self.repository_url, "url": self.repository_url,
        }, [{"relationship_type": RelationshipType.CONTAINS, "target": ext,
             "relationship_class": RelationshipClass.STRUCTURAL, "evidence": ["twin: file in repository"]}
            for ext in sorted(ids.values())]))
        return observations

    def _image_overrides(self) -> dict[str, list[tuple[str, str]]]:
        """Image name -> [(newName, evidence)], from every kustomization's `images:` list."""
        from orbis.twin.repo_scan import SKIP_DIRS

        root = self.root.resolve()
        out: dict[str, list[tuple[str, str]]] = {}
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for filename in sorted(KUSTOMIZATIONS.intersection(filenames)):
                path = Path(dirpath) / filename
                rel = path.relative_to(root).as_posix()
                try:
                    doc = yaml.safe_load(path.read_text())
                except (OSError, yaml.YAMLError):
                    self._warnings.append(f"{rel}: could not be read as YAML; skipped")
                    continue
                for entry in (doc.get("images") or []) if isinstance(doc, dict) else []:
                    if isinstance(entry, dict) and entry.get("name") and entry.get("newName"):
                        out.setdefault(str(entry["name"]), []).append(
                            (str(entry["newName"]), f"{rel}: images[{entry['name']}].newName"))
        return out

    def _observation(self, observed_at: datetime, external_id: str, entity_type: EntityType,
                     attributes: dict[str, Any], relationships: list[dict[str, Any]]) -> Observation:
        return Observation(
            source=self.source,
            source_type="static_analysis",
            observed_at=observed_at,
            external_id=external_id,
            entity_type=entity_type,
            attributes={k: v for k, v in attributes.items() if v is not None},
            relationships=relationships,
            provenance={"root": self.root.resolve().name},
        )


def _image_links(image: str | None, overrides: dict[str, list[tuple[str, str]]],
                 images: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """service DEPLOYED_FROM each ECR repository its image is, or is rewritten to; records them in `images`."""
    if not image:
        return []
    name = _image_name(image)
    links = []
    for uri, evidence in [(name, "twin: service image"), *overrides.get(name, [])]:
        m = ECR_URI.match(_image_name(uri))
        if not m:
            continue
        account, region, china, repository = m.groups()
        arn = f"arn:{'aws-cn' if china else 'aws'}:ecr:{region}:{account}:repository/{repository}"
        images[arn] = {"kind": "image_repository", "name": repository, "uri": m.group(0), "arn": arn}
        links.append({"relationship_type": RelationshipType.DEPLOYED_FROM, "target": arn,
                      "relationship_class": RelationshipClass.DECLARED, "evidence": [evidence]})
    return links


def _image_name(image: str) -> str:
    """registry/repo:tag@digest -> registry/repo (a registry port's colon is kept)."""
    head, _, tail = image.split("@", 1)[0].rpartition("/")
    return f"{head}/{tail.split(':', 1)[0]}" if head else tail.split(":", 1)[0]


def _external_id(node: str, data: dict) -> str:
    return f"module:{node}" if data.get("kind") == "code_module" else f"service:{node.removeprefix('service::')}"
