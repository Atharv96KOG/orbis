"""
Stage 2 of the repo-to-twin pipeline: infrastructure-as-code parsing.

Recovers DECLARED topology and resource configuration from Dockerfiles,
docker-compose, and Kubernetes manifests. This is what tells the twin
"this service runs on a GPU, wants 2 replicas, and depends_on that one" --
information that static code analysis alone cannot recover, and that (for
a brand-new system) may be the *only* signal available before any traffic
exists.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from dockerfile_parse import DockerfileParser


@dataclass
class ServiceConfig:
    name: str
    source: str  # 'dockerfile' | 'compose' | 'k8s'
    image: str | None = None
    base_image: str | None = None
    replicas: int | None = None
    cpu_limit: str | None = None
    memory_limit: str | None = None
    gpu_count: int | None = None
    ports: list[int] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    depends_on: list[str] = field(default_factory=list)
    command: str | None = None


# Base images that signal an inference-serving container -- this is one of
# the cheapest, highest-value signals in the whole pipeline: if we see one
# of these, we know to route the node through the LLM-serving simulator
# rather than a generic queueing model.
INFERENCE_IMAGE_MARKERS = {
    "vllm/vllm-openai": "vllm",
    "lmsysorg/sglang": "sglang",
    "nvcr.io/nvidia/tritonserver": "triton",
    "nvcr.io/nvidia/tensorrt-llm": "tensorrt-llm",
    "huggingface/text-generation-inference": "tgi",
}


def detect_serving_engine(image: str | None) -> str | None:
    if not image:
        return None
    for marker, engine in INFERENCE_IMAGE_MARKERS.items():
        if marker in image:
            return engine
    return None


def parse_dockerfile(path: Path) -> ServiceConfig:
    dfp = DockerfileParser(path=str(path.parent), fileobj=None)
    dfp.dockerfile_path = str(path)
    ports: list[int] = []
    for struct in dfp.structure:
        if struct["instruction"] == "EXPOSE":
            for tok in struct["value"].split():
                if tok.isdigit():
                    ports.append(int(tok))

    return ServiceConfig(
        name=path.parent.name or "app",
        source="dockerfile",
        base_image=dfp.baseimage,
        command=dfp.cmd,
        ports=ports,
    )


def parse_compose(path: Path) -> list[ServiceConfig]:
    data = yaml.safe_load(path.read_text()) or {}
    services = data.get("services", {}) or {}
    out: list[ServiceConfig] = []
    for name, spec in services.items():
        spec = spec or {}
        deploy = spec.get("deploy", {}) or {}
        resources = deploy.get("resources", {}) or {}
        limits = resources.get("limits", {}) or {}

        ports = []
        for p in spec.get("ports", []) or []:
            m = re.match(r"(\d+):", str(p))
            if m:
                ports.append(int(m.group(1)))

        env = spec.get("environment", {}) or {}
        if isinstance(env, list):
            env = dict(e.split("=", 1) for e in env if "=" in e)

        out.append(ServiceConfig(
            name=name,
            source="compose",
            image=spec.get("image"),
            replicas=deploy.get("replicas"),
            cpu_limit=limits.get("cpus"),
            memory_limit=limits.get("memory"),
            ports=ports,
            env={str(k): str(v) for k, v in env.items()},
            depends_on=list(spec.get("depends_on", []) or []),
            command=str(spec.get("command")) if spec.get("command") else None,
        ))
    return out


def parse_k8s_manifest(path: Path) -> list[ServiceConfig]:
    """A manifest file may contain multiple '---'-separated documents."""
    out: list[ServiceConfig] = []
    text = path.read_text()
    for doc in yaml.safe_load_all(text):
        if not doc or not isinstance(doc, dict):
            continue
        kind = doc.get("kind")
        if kind not in ("Deployment", "StatefulSet", "DaemonSet"):
            continue

        meta = doc.get("metadata", {}) or {}
        spec = doc.get("spec", {}) or {}
        replicas = spec.get("replicas")
        pod_spec = (spec.get("template", {}) or {}).get("spec", {}) or {}
        containers = pod_spec.get("containers", []) or []
        if not containers:
            continue
        c = containers[0]  # primary container

        resources = c.get("resources", {}) or {}
        limits = resources.get("limits", {}) or {}
        gpu_count = None
        for k, v in limits.items():
            if "gpu" in k.lower():
                try:
                    gpu_count = int(v)
                except (TypeError, ValueError):
                    pass

        env = {}
        for e in c.get("env", []) or []:
            if "value" in e:
                env[e["name"]] = str(e["value"])

        ports = [p.get("containerPort") for p in c.get("ports", []) or [] if p.get("containerPort")]

        out.append(ServiceConfig(
            name=meta.get("name", "unnamed"),
            source="k8s",
            image=c.get("image"),
            replicas=replicas,
            cpu_limit=limits.get("cpu"),
            memory_limit=limits.get("memory"),
            gpu_count=gpu_count,
            ports=ports,
            env=env,
            command=" ".join(c.get("command", [])) if c.get("command") else None,
        ))
    return out


def parse_iac_file(inv_file) -> list[ServiceConfig]:
    """Dispatch on the classification from repo_scan.py."""
    path = inv_file.path
    if inv_file.language == "dockerfile":
        return [parse_dockerfile(path)]
    if inv_file.language == "compose":
        return parse_compose(path)
    if inv_file.kind == "k8s":
        return parse_k8s_manifest(path)
    return []


if __name__ == "__main__":
    import sys

    from orbis.twin.repo_scan import scan_repo

    inv = scan_repo(sys.argv[1] if len(sys.argv) > 1 else ".")
    for f in inv.by_kind("iac") + inv.by_kind("k8s"):
        configs = parse_iac_file(f)
        for c in configs:
            engine = detect_serving_engine(c.image or c.base_image)
            print(f"[{c.source}] {c.name}: image={c.image or c.base_image} "
                  f"replicas={c.replicas} gpu={c.gpu_count} engine={engine} ports={c.ports}")
