"""
The self-hosted engine layer: vLLM, SGLang, TGI and Triton deployed by the
repository.

  images     Dockerfile FROM, compose and Kubernetes `image:`, Helm
             `repository:` (IMAGE_ENGINES)
  commands   `vllm serve MODEL`, `python -m vllm.entrypoints.openai.api_server
             --model`, `python -m sglang.launch_server --model-path`,
             `text-generation-launcher --model-id`, `tritonserver`, in
             Dockerfiles, compose, Kubernetes, Helm and shell scripts

It also returns the names an engine is reachable by (compose service names,
Kubernetes workload and Service names), so a base URL such as http://llm:8000/v1
can be traced to the vLLM container behind it.
"""
from __future__ import annotations

import re
import shlex

import yaml

from orbis.detect.config import (
    YAML_SUFFIXES,
    _is_lockfile,
    get,
    scalar,
    walk,
    yaml_documents,
)
from orbis.detect.files import RepoFiles
from orbis.detect.model import Finding, Layer, Provider
from orbis.detect.services import Services

P = Provider
# image names that mark an inference-serving container
IMAGE_ENGINES = {
    "vllm/vllm-openai": "vllm",
    "lmsysorg/sglang": "sglang",
    "nvcr.io/nvidia/tritonserver": "triton",
    "nvcr.io/nvidia/tensorrt-llm": "tensorrt-llm",
    "huggingface/text-generation-inference": "tgi",
}
ENGINE_BY_NAME = {"vllm": P.VLLM, "sglang": P.SGLANG, "tgi": P.TGI, "triton": P.TRITON, "tensorrt-llm": P.TRITON}
COMMANDS = [  # (pattern over a command line, engine, the flag naming the model)
    (re.compile(r"\bvllm\s+serve\b"), P.VLLM, "--model"),
    (re.compile(r"vllm\.entrypoints\.(openai\.)?api_server"), P.VLLM, "--model"),
    (re.compile(r"sglang\.launch_server"), P.SGLANG, "--model-path"),
    (re.compile(r"\btext-generation-launcher\b"), P.TGI, "--model-id"),
    (re.compile(r"\btritonserver\b"), P.TRITON, None),
]
MODEL_ENV = {P.TGI: "MODEL_ID", P.VLLM: "MODEL", P.SGLANG: "MODEL_PATH"}
MODEL_FLAG = {P.VLLM: "--model", P.SGLANG: "--model-path", P.TGI: "--model-id"}


def detect_serving_engine(image: str | None) -> str | None:
    """The serving engine an image name marks ("vllm", "tgi", ...), if any."""
    return next((engine for marker, engine in IMAGE_ENGINES.items() if image and marker in image), None)


def _command_model(tokens: list[str], engine: Provider, flag: str | None) -> str | None:
    for i, token in enumerate(tokens):
        if flag and token == flag and i + 1 < len(tokens):
            return tokens[i + 1]
        if flag and token.startswith(flag + "="):
            return token.split("=", 1)[1]
    if engine is P.VLLM and "serve" in tokens:  # vllm serve MODEL
        after = tokens[tokens.index("serve") + 1:]
        if after and not after[0].startswith("-"):
            return after[0]
    return None


def _args_model(command: str, engine: Provider) -> str | None:
    """The model in an engine container's args, when its image's entrypoint is the engine itself."""
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        tokens = command.split()
    model = _command_model(tokens, engine, MODEL_FLAG.get(engine))
    return None if model and model.startswith("$") else model


def _match_command(command: str) -> tuple[Provider, str | None] | None:
    for pattern, engine, flag in COMMANDS:
        if pattern.search(command):
            try:
                tokens = shlex.split(command, posix=True)
            except ValueError:
                tokens = command.split()
            model = _command_model(tokens, engine, flag)
            return engine, None if model and model.startswith("$") else model
    return None


def scan_engines(files: RepoFiles, services: Services) -> tuple[list[Finding], dict[str, Provider]]:
    findings: list[Finding] = []
    hosts: dict[str, Provider] = {}

    def found(rel: str, line: int, engine: Provider, model: str | None, what: str, confidence: float) -> None:
        findings.append(Finding(Layer.ENGINE, rel, line, engine, model, services.of(rel), (what,), confidence))

    for rel in files.paths:
        name = rel.rsplit("/", 1)[-1]
        if name == "Dockerfile" or name.startswith("Dockerfile.") or name.endswith(".Dockerfile"):
            for i, line in enumerate(files.text(rel).splitlines(), 1):
                m = re.match(r"^\s*FROM\s+(?:--\S+\s+)?(\S+)", line, re.IGNORECASE)
                if m and (engine := detect_serving_engine(m.group(1))):
                    found(rel, i, ENGINE_BY_NAME[engine], None, f"engine: FROM {m.group(1)}", 0.9)
                elif re.match(r"^\s*(CMD|ENTRYPOINT)\b", line, re.IGNORECASE) and (hit := _match_command(
                        " ".join(re.findall(r'"([^"]*)"', line)) or line.split(None, 1)[-1])):
                    found(rel, i, hit[0], hit[1], f"engine: {line.strip()[:120]}", 0.8)
        elif name.endswith(".sh"):
            for i, line in enumerate(files.text(rel).splitlines(), 1):
                if not line.lstrip().startswith("#") and (hit := _match_command(line)):
                    found(rel, i, hit[0], hit[1], f"engine: {line.strip()[:120]}", 0.7)
        elif rel.endswith(YAML_SUFFIXES) and not _is_lockfile(rel):
            for document in yaml_documents(files.text(rel)):
                _yaml_engines(rel, document, found, hosts)
    return sorted(findings, key=lambda f: (f.file, f.line)), hosts


def _container_model(container: yaml.Node, engine: Provider) -> str | None:
    """The model an engine container is given through its env (TGI's MODEL_ID, say)."""
    wanted = MODEL_ENV.get(engine)
    env = get(container, "env") or get(container, "environment")
    for key, value in walk(env) if env is not None else ():
        if scalar(key) == wanted and isinstance(value, yaml.ScalarNode):
            return value.value
        if isinstance(value, yaml.MappingNode) and scalar(get(value, "name")) == wanted:
            return scalar(get(value, "value"))
    return None


def _command_text(node: yaml.Node | None) -> str:
    if isinstance(node, yaml.SequenceNode):
        return " ".join(shlex.quote(scalar(n) or "") for n in node.value)
    return scalar(node) or ""


def _yaml_engines(rel: str, document: yaml.Node, found, hosts: dict[str, Provider]) -> None:
    kind = scalar(get(document, "kind"))
    workload = scalar(get(get(document, "metadata"), "name"))
    compose_services = get(document, "services")
    # compose: services.<name>.image / command
    if isinstance(compose_services, yaml.MappingNode) and kind is None:
        for key, service in compose_services.value:
            image = get(service, "image")
            command = _command_text(get(service, "command")) + " " + _command_text(get(service, "entrypoint"))
            engine = ENGINE_BY_NAME.get(detect_serving_engine(scalar(image)) or "")
            hit = _match_command(command)
            engine = engine or (hit[0] if hit else None)
            if engine:
                model = (hit[1] if hit else None) or _args_model(command, engine) or _container_model(service, engine)
                node = image if image is not None and detect_serving_engine(scalar(image)) else key
                found(rel, node.start_mark.line + 1, engine, model,
                      f"engine: compose service {scalar(key)} ({scalar(image) or command.strip()[:80]})", 0.9)
                hosts[scalar(key)] = engine
        return
    # Kubernetes (and Helm templates): one finding per engine container, with the model it serves
    seen: set[int] = set()
    for _key, container in walk(document):
        image = get(container, "image")
        if not isinstance(container, yaml.MappingNode) or not isinstance(image, yaml.ScalarNode):
            continue
        command = _command_text(get(container, "command")) + " " + _command_text(get(container, "args"))
        hit = _match_command(command)
        engine = ENGINE_BY_NAME.get(detect_serving_engine(image.value) or "") or (hit[0] if hit else None)
        if engine:
            model = (hit[1] if hit else None) or _args_model(command, engine) or _container_model(container, engine)
            found(rel, image.start_mark.line + 1, engine, model, f"engine: image {image.value}", 0.9)
            seen.add(image.start_mark.line)
            if workload:
                hosts[workload] = engine
    # images outside a container: Helm values' image.repository, say
    for key, value in walk(document):
        if scalar(key) in ("image", "repository") and isinstance(value, yaml.ScalarNode) \
                and value.start_mark.line not in seen and (engine_name := detect_serving_engine(value.value)):
            found(rel, value.start_mark.line + 1, ENGINE_BY_NAME[engine_name], None, f"engine: image {value.value}", 0.8)
            if workload:
                hosts[workload] = ENGINE_BY_NAME[engine_name]
