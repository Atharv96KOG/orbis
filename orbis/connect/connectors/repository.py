"""
Repository connector: what a set of checked-out repositories declare, read
statically. Nothing in them is executed, and Helm templates aren't rendered.

It reads a workspace whose top-level directories are the repositories (the
way Discovery fetches them), and reports:

  repository   source        one per repository; its URL is its identity, the same one the GitHub and
                             Terraform connectors give it
  component    application   a directory holding a build or package marker (Dockerfile, pyproject.toml,
                             package.json, go.mod, Chart.yaml, ...): the unit Discovery attributes code
                             findings to (orbis.detect.services)
  workload     application   a compose service, or a Kubernetes Deployment, StatefulSet, DaemonSet, Job
                             or CronJob
  image repo   container     an ECR repository a workload's image is pulled from

and these relationships, each citing the file and line that declares it:

  repository CONTAINS component, workload   structural
  workload RUNS component                   compose `build:` names the component's directory
  workload DEPENDS_ON workload              compose `depends_on`; or an env value that is a URL whose host is
                                            the other workload's name, or a Kubernetes Service selecting it
  workload DEPLOYED_FROM image repository   its image is an ECR URI, or a kustomization rewrites it to one

Nothing is linked on a resemblance of names: a URL host that names no
workload, or names several, links nothing. Terraform is the Terraform
connector's, one per root (terraform.find_roots finds them).

Every path is relative to the workspace, so it starts with the repository's
directory: the same paths Discovery's findings carry.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

import yaml

from orbis.connect.connectors.base import Connector
from orbis.connect.models import (
    EntityType,
    Observation,
    RelationshipClass,
    RelationshipType,
)
from orbis.detect.config import SECRET_NAME, YAML_SUFFIXES, get, scalar, yaml_documents
from orbis.detect.engines import detect_serving_engine
from orbis.detect.files import RepoFiles, list_files
from orbis.detect.services import MARKERS, Services

WORKLOAD_KINDS = {"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob"}
COMPOSE_FILE = re.compile(r"^(docker-)?compose(\.[\w-]+)?\.ya?ml$")
KUSTOMIZATIONS = {"kustomization.yaml", "kustomization.yml", "Kustomization"}
ECR_URI = re.compile(r"^(\d{12})\.dkr\.ecr\.([a-z0-9-]+)\.amazonaws\.com(\.cn)?/([a-z0-9][a-z0-9._/-]*)$")


@dataclass
class Workload:
    key: str  # external id
    name: str
    kind: str  # compose, Deployment, StatefulSet, ...
    repository: str
    file: str
    line: int
    end_line: int
    image: str | None = None
    image_line: int | None = None
    replicas: int | None = None
    gpu_count: int | None = None
    ports: list[int] = field(default_factory=list)
    labels: dict[str, str] = field(default_factory=dict)
    env: list[tuple[str, str, int]] = field(default_factory=list)  # (name, value, line)
    depends_on: list[tuple[str, int]] = field(default_factory=list)  # compose: (service, line)
    build: tuple[str, int] | None = None  # compose: (directory, line)


@dataclass
class KubeService:
    name: str
    selector: dict[str, str]
    file: str
    line: int


class RepositoryConnector(Connector):
    def __init__(self, workspace: str | Path, repositories: dict[str, str | None], source: str = "repository"):
        """`repositories`: each top-level directory of `workspace` to read, and its https URL (if known)."""
        self.workspace = Path(workspace).resolve()
        self.repositories = dict(repositories)
        self.source = source

    def collect(self) -> list[Observation]:
        self._warnings: list[str] = []
        observed_at = datetime.now(UTC)
        files = list_files(self.workspace)
        files.paths = [p for p in files.paths if p.split("/", 1)[0] in self.repositories]
        services = Services(files, self.workspace.name, roots=self.repositories)
        workloads, kube_services = self._workloads(files)
        overrides = self._image_overrides(files)

        out: list[Observation] = []
        contained: dict[str, list[dict[str, Any]]] = {name: [] for name in self.repositories}
        components = {}
        for directory in sorted(d for d in services.dirs if "/" in d):
            repo = directory.split("/", 1)[0]
            markers = sorted(p for p in files.paths if p.rsplit("/", 1)[0] == directory
                             and p.rsplit("/", 1)[-1] in MARKERS)
            if not markers:  # a directory of Terraform only: the Terraform connector's
                continue
            components[directory] = ext = f"component:{directory}"
            dockerfile = next((m for m in markers if m.endswith("/Dockerfile")), None)
            base_image = _base_image(files.text(dockerfile)) if dockerfile else None
            engine = detect_serving_engine(base_image)
            out.append(self._observation(observed_at, ext, EntityType.APPLICATION, {
                "name": directory, "kind": "component", "path": directory, "repository": repo,
                "markers": markers, "base_image": base_image, "serving_engine": engine,
                "is_inference_node": engine is not None or None}, []))
            contained[repo].append(_edge(RelationshipType.CONTAINS, ext, RelationshipClass.STRUCTURAL, markers[0]))

        by_name: dict[str, list[Workload]] = {}
        for w in workloads:
            by_name.setdefault(w.name, []).append(w)
        for s in kube_services:  # a Service is reachable by its name, and routes to the workloads it selects
            selected = [w for w in workloads if s.selector and w.kind != "compose"
                        and s.selector.items() <= w.labels.items()]
            if selected and s.name not in {w.name for w in selected}:
                by_name.setdefault(s.name, []).extend(selected)

        images: dict[str, dict[str, Any]] = {}
        for w in workloads:
            relationships = []
            for target, line in w.depends_on:
                peers = [p for p in by_name.get(target, []) if p.file == w.file]
                if len(peers) == 1:
                    relationships.append(_edge(RelationshipType.DEPENDS_ON, peers[0].key, RelationshipClass.DECLARED,
                                               f"{w.file}:{line} depends_on {target}"))
            for env_name, value, line in w.env:
                host = _url_host(value)
                peers = [p for p in by_name.get(host or "", []) if p is not w]
                if host and not SECRET_NAME.search(env_name) and len({p.key for p in peers}) == 1:
                    relationships.append(_edge(RelationshipType.DEPENDS_ON, peers[0].key, RelationshipClass.DECLARED,
                                               f"{w.file}:{line} {env_name} names host {host}"))
            if w.build:
                directory, line = w.build
                component = components.get(directory) or (
                    f"repository:{directory}" if directory in self.repositories else None)
                if component:
                    relationships.append(_edge(RelationshipType.RUNS, component, RelationshipClass.DECLARED,
                                               f"{w.file}:{line} build: {directory}"))
            relationships += _image_links(w, overrides, images)
            engine = detect_serving_engine(w.image)
            out.append(self._observation(observed_at, w.key, EntityType.APPLICATION, {
                "name": w.name, "kind": "workload", "workload_kind": w.kind, "repository": w.repository,
                "file": w.file, "line": w.line, "end_line": w.end_line, "image": w.image,
                "replicas": w.replicas, "gpu_count": w.gpu_count, "ports": w.ports or None,
                "serving_engine": engine, "is_inference_node": engine is not None or None}, relationships))
            contained[w.repository].append(_edge(RelationshipType.CONTAINS, w.key, RelationshipClass.STRUCTURAL,
                                                 f"{w.file}:{w.line}"))
        out += [self._observation(observed_at, arn, EntityType.CONTAINER, attributes, [])
                for arn, attributes in sorted(images.items())]

        for name, url in self.repositories.items():
            out.append(self._observation(observed_at, f"repository:{name}", EntityType.SOURCE, {
                "name": name, "kind": "repository", "path": name, "provider_id": url, "url": url}, contained[name]))
        return out

    # --- reading ----------------------------------------------------------------------

    def _workloads(self, files: RepoFiles) -> tuple[list[Workload], list[KubeService]]:
        workloads: list[Workload] = []
        kube_services: list[KubeService] = []
        for rel in files.paths:
            name = rel.rsplit("/", 1)[-1]
            if not rel.endswith(YAML_SUFFIXES) or "/templates/" in f"/{rel}":  # Helm templates aren't YAML yet
                continue
            text = files.text(rel)
            if "{{" in text:
                continue
            documents = yaml_documents(text)
            if not documents and text.strip():
                self._warnings.append(f"{rel}: not readable as YAML; skipped")
                continue
            if COMPOSE_FILE.match(name):
                for document in documents:
                    workloads += _compose(rel, document)
                continue
            for document in documents:
                kind = scalar(get(document, "kind"))
                if kind in WORKLOAD_KINDS:
                    workload = _kubernetes(rel, kind, document)
                    if workload:
                        workloads.append(workload)
                elif kind == "Service":
                    service_name = scalar(get(get(document, "metadata"), "name"))
                    selector = _string_map(get(get(document, "spec"), "selector"))
                    if service_name:
                        kube_services.append(KubeService(service_name, selector, rel, document.start_mark.line + 1))
        return workloads, kube_services

    def _image_overrides(self, files: RepoFiles) -> dict[str, list[tuple[str, str]]]:
        """Image name -> [(newName, evidence)], from every kustomization's `images:` list."""
        out: dict[str, list[tuple[str, str]]] = {}
        for rel in files.named(*KUSTOMIZATIONS):
            try:
                doc = yaml.safe_load(files.text(rel))
            except yaml.YAMLError:
                self._warnings.append(f"{rel}: not readable as YAML; skipped")
                continue
            for entry in (doc.get("images") or []) if isinstance(doc, dict) else []:
                if isinstance(entry, dict) and entry.get("name") and entry.get("newName"):
                    out.setdefault(str(entry["name"]), []).append(
                        (str(entry["newName"]), f"{rel}: images[{entry['name']}].newName"))
        return out

    def _observation(self, observed_at: datetime, external_id: str, entity_type: EntityType,
                     attributes: dict[str, Any], relationships: list[dict[str, Any]]) -> Observation:
        return Observation(source=self.source, source_type="static_analysis", observed_at=observed_at,
                           external_id=external_id, entity_type=entity_type,
                           attributes={k: v for k, v in attributes.items() if v is not None},
                           relationships=relationships, provenance={"workspace": self.workspace.name})


# --- compose and Kubernetes ---------------------------------------------------------------

def _compose(rel: str, document: yaml.Node) -> list[Workload]:
    repo, directory = rel.split("/", 1)[0], str(PurePosixPath(rel).parent)
    services = get(document, "services")
    if not isinstance(services, yaml.MappingNode):
        return []
    out = []
    for key, spec in services.value:
        name = scalar(key)
        if not name or not isinstance(spec, yaml.MappingNode):
            continue
        w = Workload(f"workload:{rel}#compose/{name}", name, "compose", repo, rel, key.start_mark.line + 1,
                     spec.end_mark.line + 1)
        image = get(spec, "image")
        w.image, w.image_line = scalar(image), image.start_mark.line + 1 if image is not None else None
        w.replicas = _int(scalar(get(get(spec, "deploy"), "replicas")))
        w.ports = [int(m.group(1)) for p in _sequence(get(spec, "ports"))
                   if (m := re.match(r"(?:[\d.]+:)?(\d+):", str(scalar(p) or "")))]
        w.env = _compose_env(get(spec, "environment"))
        depends = get(spec, "depends_on")
        if isinstance(depends, yaml.MappingNode):
            w.depends_on = [(scalar(k), k.start_mark.line + 1) for k, _ in depends.value if scalar(k)]
        else:
            w.depends_on = [(scalar(d), d.start_mark.line + 1) for d in _sequence(depends) if scalar(d)]
        build = get(spec, "build")
        context = scalar(build) if isinstance(build, yaml.ScalarNode) else scalar(get(build, "context"))
        if context is not None and build is not None:
            target = _normalize(f"{directory}/{context}")
            if target and target.split("/", 1)[0] == repo:
                w.build = (target, build.start_mark.line + 1)
        out.append(w)
    return out


def _kubernetes(rel: str, kind: str, document: yaml.Node) -> Workload | None:
    name = scalar(get(get(document, "metadata"), "name"))
    if not name:
        return None
    spec = get(document, "spec")
    pod = get(get(spec, "jobTemplate"), "spec") if kind == "CronJob" else spec
    template = get(pod, "template")
    w = Workload(f"workload:{rel}#{kind}/{name}", name, kind, rel.split("/", 1)[0], rel,
                 document.start_mark.line + 1, document.end_mark.line + 1)
    w.replicas = _int(scalar(get(spec, "replicas")))
    w.labels = _string_map(get(get(template, "metadata"), "labels"))
    containers = _sequence(get(get(template, "spec"), "containers"))
    for c in containers:
        image = get(c, "image")
        if w.image is None and scalar(image):
            w.image, w.image_line = scalar(image), image.start_mark.line + 1
        for env in _sequence(get(c, "env")):
            env_name, value = scalar(get(env, "name")), get(env, "value")
            if env_name and scalar(value) is not None:
                w.env.append((env_name, scalar(value), value.start_mark.line + 1))
        w.ports += [p for port in _sequence(get(c, "ports")) if (p := _int(scalar(get(port, "containerPort"))))]
        for key, value in getattr(get(get(c, "resources"), "limits"), "value", []):
            if "gpu" in (scalar(key) or "").lower() and (count := _int(scalar(value))):
                w.gpu_count = (w.gpu_count or 0) + count
    return w


def _compose_env(node: yaml.Node | None) -> list[tuple[str, str, int]]:
    if isinstance(node, yaml.MappingNode):
        return [(scalar(k), scalar(v), k.start_mark.line + 1) for k, v in node.value
                if scalar(k) and scalar(v) is not None]
    out = []
    for item in _sequence(node):
        name, sep, value = (scalar(item) or "").partition("=")
        if sep:
            out.append((name.strip(), value, item.start_mark.line + 1))
    return out


def _image_links(w: Workload, overrides: dict[str, list[tuple[str, str]]],
                 images: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """workload DEPLOYED_FROM each ECR repository its image is, or is rewritten to; records them in `images`."""
    if not w.image:
        return []
    name = _image_name(w.image)
    links = []
    for uri, evidence in [(name, f"{w.file}:{w.image_line} image"), *overrides.get(name, [])]:
        m = ECR_URI.match(_image_name(uri))
        if not m:
            continue
        account, region, china, repository = m.groups()
        arn = f"arn:{'aws-cn' if china else 'aws'}:ecr:{region}:{account}:repository/{repository}"
        images[arn] = {"kind": "image_repository", "name": repository, "uri": m.group(0), "arn": arn}
        links.append(_edge(RelationshipType.DEPLOYED_FROM, arn, RelationshipClass.DECLARED, evidence))
    return links


# --- small helpers ------------------------------------------------------------------------

def _edge(rtype: RelationshipType, target: str, rclass: RelationshipClass, evidence: str) -> dict[str, Any]:
    return {"relationship_type": rtype, "target": target, "relationship_class": rclass, "evidence": [evidence]}


def _base_image(dockerfile: str) -> str | None:
    """The final stage's FROM image (a later stage built FROM an earlier one resolves to that one's image)."""
    stages: dict[str, str] = {}
    image = None
    for m in re.finditer(r"(?im)^\s*FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?", dockerfile):
        image = stages.get(m.group(1).lower(), m.group(1))
        if m.group(2):
            stages[m.group(2).lower()] = image
    return image


def _url_host(value: str) -> str | None:
    """The first DNS label of a URL's host (http://llm:8000/v1 -> llm; http://llm.ns.svc -> llm)."""
    if "://" not in value:
        return None
    host = (urlparse(value.strip()).hostname or "").lower()
    if not host or re.fullmatch(r"[\d.]+", host):
        return None
    return host.split(".", 1)[0]


def _image_name(image: str) -> str:
    """registry/repo:tag@digest -> registry/repo (a registry port's colon is kept)."""
    head, _, tail = image.split("@", 1)[0].rpartition("/")
    return f"{head}/{tail.split(':', 1)[0]}" if head else tail.split(":", 1)[0]


def _normalize(path: str) -> str | None:
    parts: list[str] = []
    for part in PurePosixPath(path).parts:
        if part == "..":
            if not parts:
                return None
            parts.pop()
        elif part not in (".", ""):
            parts.append(part)
    return "/".join(parts) or None


def _sequence(node: yaml.Node | None) -> list[yaml.Node]:
    return list(node.value) if isinstance(node, yaml.SequenceNode) else []


def _string_map(node: yaml.Node | None) -> dict[str, str]:
    if not isinstance(node, yaml.MappingNode):
        return {}
    return {scalar(k): scalar(v) for k, v in node.value if scalar(k) and scalar(v) is not None}


def _int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None
