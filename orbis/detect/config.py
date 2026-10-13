"""
The config and IaC layer.

It indexes every environment variable the repository sets: .env files,
Dockerfile ENV/ARG, compose, Kubernetes, Helm values, workflow env, and
Terraform. Call-site resolution reads the index (a model or base URL that
comes from an env var), and the layer reports, as config findings:

  API-key variables   OPENAI_API_KEY, ANTHROPIC_API_KEY, GEMINI_API_KEY, ...
                      (the name only: the value of a key, token, secret or
                      password is never read into a finding or the index)
  base URLs           OPENAI_BASE_URL and friends, classified: a provider's
                      endpoint, or a self-hosted server
  model settings      *_MODEL / *_DEPLOYMENT variables holding a frontier
                      model's name
  Azure OpenAI        azurerm_cognitive_account (kind OpenAI) and
                      azurerm_cognitive_deployment (deployment -> model)
  Bedrock             aws_bedrock* resources, and IAM statements granting
                      bedrock:Invoke* (the model from a foundation-model ARN)

Helm charts are read statically (values and templates), never rendered.
"""
from __future__ import annotations

import ipaddress
import re
from collections import defaultdict
from dataclasses import dataclass, field
from urllib.parse import urlparse

import yaml

from orbis.detect.files import RepoFiles
from orbis.detect.model import Finding, Layer, Provider
from orbis.detect.services import Services

P = Provider
ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{2,}$")
SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", re.IGNORECASE)

API_KEY_VARS = {
    "OPENAI_API_KEY": (P.OPENAI, 0.6), "ANTHROPIC_API_KEY": (P.ANTHROPIC, 0.6),
    "GEMINI_API_KEY": (P.GOOGLE, 0.6), "GOOGLE_GENAI_API_KEY": (P.GOOGLE, 0.6), "GOOGLE_API_KEY": (P.GOOGLE, 0.3),
    "AZURE_OPENAI_API_KEY": (P.AZURE_OPENAI, 0.6), "AZURE_OPENAI_KEY": (P.AZURE_OPENAI, 0.6),
    "AWS_BEARER_TOKEN_BEDROCK": (P.BEDROCK, 0.6),
}
BASE_URL_VARS = {"OPENAI_BASE_URL": P.OPENAI, "OPENAI_API_BASE": P.OPENAI, "ANTHROPIC_BASE_URL": P.ANTHROPIC,
                 "AZURE_OPENAI_ENDPOINT": P.AZURE_OPENAI}
MODEL_VAR = re.compile(r"(^|_)(MODEL|MODEL_NAME|MODEL_ID|DEPLOYMENT|DEPLOYMENT_NAME)(_|$)")

PROVIDER_HOSTS = [
    (re.compile(r"(^|\.)api\.openai\.com$"), P.OPENAI),
    (re.compile(r"\.openai\.azure\.com$|\.cognitiveservices\.azure\.com$"), P.AZURE_OPENAI),
    (re.compile(r"(^|\.)api\.anthropic\.com$"), P.ANTHROPIC),
    (re.compile(r"(^|\.)generativelanguage\.googleapis\.com$|(^|[.-])aiplatform\.googleapis\.com$"), P.GOOGLE),  # {region}-aiplatform: regional Vertex
    (re.compile(r"^bedrock-runtime(-fips)?\.[a-z0-9-]+\.amazonaws\.com(\.cn)?$"), P.BEDROCK),
]
ENGINE_WORDS = [("vllm", P.VLLM), ("sglang", P.SGLANG), ("text-generation", P.TGI), ("tgi", P.TGI),
                ("triton", P.TRITON)]
INTERNAL_SUFFIXES = (".local", ".internal", ".svc", ".cluster.local", ".lan", ".localdomain")


def model_provider(model: str) -> Provider | None:
    """The frontier provider a model name belongs to, if it names one."""
    m = model.lower()
    if re.match(r"^(gpt-|o[1-9]\b|o[1-9]-|chatgpt-|text-embedding-|davinci|dall-e|whisper|tts-)", m):
        return P.OPENAI
    if m.startswith("claude-"):
        return P.ANTHROPIC
    if m.startswith(("gemini-", "text-embedding-00", "gemini/")):
        return P.GOOGLE
    if re.match(r"^((us|eu|apac|global)\.)?(anthropic|amazon|meta|mistral|cohere|ai21|deepseek|writer)\.[\w.:-]+$", m):
        return P.BEDROCK
    return None


def classify_url(url: str, engine_hosts: dict[str, Provider] | None = None) -> Provider | None:
    """Which provider (or self-hosted engine) a base URL points at. None if it isn't a URL."""
    parsed = urlparse(url if "://" in url else f"//{url}")
    host = (parsed.hostname or "").lower()
    if not host:
        return None
    for pattern, provider in PROVIDER_HOSTS:
        if pattern.search(host):
            return provider
    first = host.split(".", 1)[0]
    if engine_hosts and first in engine_hosts:
        return engine_hosts[first]
    for word, engine in ENGINE_WORDS:
        if word in host:
            return engine
    if _internal(host):
        return P.SELF_HOSTED
    return P.UNKNOWN  # a public host that isn't a provider: a gateway or another vendor


def _internal(host: str) -> bool:
    if host == "localhost" or "." not in host or host.endswith(INTERNAL_SUFFIXES):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_private or address.is_loopback


# --- the env index -------------------------------------------------------------------

@dataclass(frozen=True)
class EnvValue:
    value: str | None  # None for a secret's value, which is never kept
    file: str
    line: int
    service: str


@dataclass
class EnvIndex:
    values: dict[str, list[EnvValue]] = field(default_factory=lambda: defaultdict(list))

    def add(self, name: str, value: str | None, file: str, line: int, service: str) -> None:
        if SECRET_NAME.search(name):
            value = None
        elif value is not None:
            value = _interpolated_default(value.strip().strip("\"'"))
        self.values[name].append(EnvValue(value, file, line, service))

    def lookup(self, name: str, service: str) -> EnvValue | None:
        """The value `name` gets in `service`, else the one value the repository gives it, else None."""
        candidates = [v for v in self.values.get(name, []) if v.value]
        here = [v for v in candidates if v.service == service]
        for group in (here, candidates):
            if len({v.value for v in group}) == 1:
                return group[0]
        return None


def _interpolated_default(value: str) -> str | None:
    """`${VAR:-default}` -> default; `${VAR}` and other templating -> None."""
    m = re.fullmatch(r"\$\{\w+:?-([^}]*)\}", value)
    if m:
        return m.group(1) or None
    if "${" in value or "{{" in value or value.startswith("$"):
        return None
    return value


# --- YAML with line numbers -----------------------------------------------------------

def yaml_documents(text: str) -> list[yaml.Node]:
    try:
        return [d for d in yaml.compose_all(text, Loader=yaml.SafeLoader) if d is not None]
    except yaml.YAMLError:
        return []


def scalar(node: yaml.Node | None) -> str | None:
    return node.value if isinstance(node, yaml.ScalarNode) else None


def get(node: yaml.Node | None, key: str) -> yaml.Node | None:
    if isinstance(node, yaml.MappingNode):
        for k, v in node.value:
            if scalar(k) == key:
                return v
    return None


def walk(node: yaml.Node):
    """Every (key, value) pair of every mapping, depth first."""
    if isinstance(node, yaml.MappingNode):
        for k, v in node.value:
            yield k, v
            yield from walk(v)
    elif isinstance(node, yaml.SequenceNode):
        for item in node.value:
            yield None, item
            yield from walk(item)


def yaml_env(node: yaml.Node):
    """(name, value, line) for env-like assignments in a YAML document."""
    for key, value in walk(node):
        name = scalar(key)
        if name and ENV_NAME.match(name) and isinstance(value, yaml.ScalarNode):
            yield name, value.value, key.start_mark.line + 1
        if isinstance(value, yaml.MappingNode):  # - name: X / value: Y
            env_name, env_value = scalar(get(value, "name")), get(value, "value")
            if env_name and ENV_NAME.match(env_name) and isinstance(env_value, yaml.ScalarNode):
                yield env_name, env_value.value, value.start_mark.line + 1
        if key is None and isinstance(value, yaml.ScalarNode) and "=" in value.value:  # - X=Y
            env_name, _, env_value = value.value.partition("=")
            if ENV_NAME.match(env_name.strip()):
                yield env_name.strip(), env_value, value.start_mark.line + 1


YAML_SUFFIXES = (".yaml", ".yml")


def _is_lockfile(rel: str) -> bool:
    return "lock" in rel.rsplit("/", 1)[-1].lower()


def env_index(files: RepoFiles, services: Services) -> EnvIndex:
    index = EnvIndex()
    for rel in files.paths:
        name = rel.rsplit("/", 1)[-1]
        service = services.of(rel)
        if name.startswith(".env") or name.endswith(".env"):
            for i, line in enumerate(files.text(rel).splitlines(), 1):
                m = re.match(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]{2,})\s*=\s*(.*?)\s*(?:#.*)?$", line)
                if m:
                    index.add(m.group(1), m.group(2), rel, i, service)
        elif name == "Dockerfile" or name.endswith(".Dockerfile") or name.startswith("Dockerfile."):
            for i, line in enumerate(files.text(rel).splitlines(), 1):
                m = re.match(r"^\s*(ENV|ARG)\s+(.+)$", line, re.IGNORECASE)
                if not m:
                    continue
                pairs = re.findall(r"([A-Z][A-Z0-9_]{2,})=(\"[^\"]*\"|'[^']*'|\S*)", m.group(2))
                if not pairs and (single := re.match(r"([A-Z][A-Z0-9_]{2,})\s+(.+)", m.group(2))):
                    pairs = [(single.group(1), single.group(2))]
                for env_name, value in pairs:
                    index.add(env_name, value, rel, i, service)
        elif rel.endswith(YAML_SUFFIXES) and not _is_lockfile(rel):
            for document in yaml_documents(files.text(rel)):
                for env_name, value, line in yaml_env(document):
                    index.add(env_name, value, rel, line, service)
        elif rel.endswith(".tf"):
            text = files.text(rel)
            for m in re.finditer(r'(?m)^\s*"?([A-Z][A-Z0-9_]{2,})"?\s*=\s*"([^"]*)"', text):
                index.add(m.group(1), m.group(2), rel, text.count("\n", 0, m.start(1)) + 1, service)
            for m in re.finditer(r'name\s*=\s*"([A-Z][A-Z0-9_]{2,})"\s*,?\s*value\s*=\s*"([^"]*)"', text):
                index.add(m.group(1), m.group(2), rel, text.count("\n", 0, m.start(1)) + 1, service)
    return index


# --- config findings ------------------------------------------------------------------

@dataclass
class ConfigScan:
    findings: list[Finding]
    env: EnvIndex
    azure_deployments: dict[str, str]  # deployment name -> model


def scan_config(files: RepoFiles, services: Services, engine_hosts: dict[str, Provider]) -> ConfigScan:
    env = env_index(files, services)
    findings: list[Finding] = []
    for name, values in sorted(env.values.items()):
        for v in values:
            if name in API_KEY_VARS:
                provider, confidence = API_KEY_VARS[name]
                findings.append(Finding(Layer.CONFIG, v.file, v.line, provider, None, v.service,
                                        (f"config: {name} is set in {v.file.rsplit('/', 1)[-1]}",), confidence))
            elif name in BASE_URL_VARS and v.value:
                provider = classify_url(v.value, engine_hosts) or BASE_URL_VARS[name]
                findings.append(Finding(Layer.CONFIG, v.file, v.line, provider, None, v.service,
                                        (f"config: {name}={v.value}",), 0.8))
            elif MODEL_VAR.search(name) and v.value and (provider := model_provider(v.value)):
                findings.append(Finding(Layer.CONFIG, v.file, v.line, provider, v.value, v.service,
                                        (f"config: {name}={v.value}",), 0.6))
    deployments: dict[str, str] = {}
    for rel in files.suffixed(".tf"):
        findings += _terraform(rel, files.text(rel), services.of(rel), deployments)
    return ConfigScan(sorted(findings, key=lambda f: (f.file, f.line)), env, deployments)


def tf_blocks(text: str):
    """(type, name, body, line) for each resource/data block of a Terraform file."""
    for m in re.finditer(r'(?m)^\s*(resource|data)\s+"([\w-]+)"\s+"([\w-]+)"\s*\{', text):
        depth, i = 1, m.end()
        while i < len(text) and depth:
            if text[i] == '"':
                i = text.find('"', i + 1) + 1 or len(text)
                continue
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            i += 1
        yield m.group(2), m.group(3), text[m.end():i - 1], text.count("\n", 0, m.start(2)) + 1


def _terraform(rel: str, text: str, service: str, deployments: dict[str, str]) -> list[Finding]:
    out = []
    for rtype, rname, body, line in tf_blocks(text):
        where = f"{rtype}.{rname}"
        if rtype == "azurerm_cognitive_account" and re.search(r'kind\s*=\s*"OpenAI"', body):
            out.append(Finding(Layer.CONFIG, rel, line, P.AZURE_OPENAI, None, service,
                               (f"terraform: {where} (kind OpenAI)",), 0.9))
        elif rtype == "azurerm_cognitive_deployment":
            model = re.search(r'model\s*\{[^}]*?\bname\s*=\s*"([^"]+)"', body, re.DOTALL)
            outer = re.sub(r"\w+\s*\{[^{}]*\}", "", body)  # drop nested blocks, keep top-level attributes
            name = re.search(r'\bname\s*=\s*"([^"]+)"', outer)
            if model and name:
                deployments[name.group(1)] = model.group(1)
            what = f"terraform: {where} deploys {model.group(1) if model else 'a model'}"
            what += f" as {name.group(1)!r}" if name else ""
            out.append(Finding(Layer.CONFIG, rel, line, P.AZURE_OPENAI, model.group(1) if model else None, service,
                               (what,), 0.9))
        elif rtype.startswith(("aws_bedrock", "aws_bedrockagent")):
            model = re.search(r'foundation-model/([\w.:-]+)|foundation_model\s*=\s*"([^"]+)"', body)
            out.append(Finding(Layer.CONFIG, rel, line, P.BEDROCK, next((g for g in model.groups() if g), None)
                               if model else None, service, (f"terraform: {where}",), 0.8))
    for m in re.finditer(r'"bedrock:(Invoke\w*|Converse\w*|\*)"', text):
        statement = text[text.rfind("{", 0, m.start()) + 1:text.find("}", m.end()) % (len(text) + 1)]
        if re.search(r'"?effect"?\s*[=:]\s*"Deny"', statement, re.IGNORECASE):
            continue  # a Deny (a budget's hard stop) says the opposite of "this uses Bedrock"
        start = text.count("\n", 0, m.start()) + 1
        nearby = text[m.start():m.start() + 1500]
        model = re.search(r"foundation-model/([\w.:-]+)", nearby)
        out.append(Finding(Layer.CONFIG, rel, start, P.BEDROCK, model.group(1) if model else None, service,
                           (f"terraform: IAM allows bedrock:{m.group(1)}",), 0.7))
    return out
