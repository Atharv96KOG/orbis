"""
The dependency layer: SDKs a manifest declares. Manifests are parsed as data
(TOML, JSON, XML-ish text), never run: setup.py is read with a regex, not
executed.

A dependency is weak evidence on its own (an SDK can be installed and never
called), so these findings carry modest confidence. boto3 says almost nothing,
since it covers all of AWS, so Bedrock needs a call site to show it.
"""
from __future__ import annotations

import json
import re
import tomllib

from orbis.detect.files import RepoFiles
from orbis.detect.model import Finding, Layer, Provider
from orbis.detect.services import Services

P = Provider

PYTHON: dict[str, tuple[Provider, float]] = {
    "openai": (P.OPENAI, 0.6), "anthropic": (P.ANTHROPIC, 0.6),
    "google-genai": (P.GOOGLE, 0.6), "google-generativeai": (P.GOOGLE, 0.6),
    "google-cloud-aiplatform": (P.GOOGLE, 0.4), "vertexai": (P.GOOGLE, 0.5),
    "boto3": (P.BEDROCK, 0.2), "aioboto3": (P.BEDROCK, 0.2),
    "langchain-openai": (P.OPENAI, 0.6), "langchain-anthropic": (P.ANTHROPIC, 0.6), "langchain-aws": (P.BEDROCK, 0.5),
    "langchain-google-genai": (P.GOOGLE, 0.6), "langchain-google-vertexai": (P.GOOGLE, 0.6),
    "langchain": (P.UNKNOWN, 0.3), "langchain-core": (P.UNKNOWN, 0.3), "langchain-community": (P.UNKNOWN, 0.3),
    "llama-index": (P.UNKNOWN, 0.3), "llama-index-core": (P.UNKNOWN, 0.3),
    "llama-index-llms-openai": (P.OPENAI, 0.6), "llama-index-llms-anthropic": (P.ANTHROPIC, 0.6),
    "llama-index-llms-bedrock": (P.BEDROCK, 0.6), "llama-index-llms-bedrock-converse": (P.BEDROCK, 0.6),
    "llama-index-llms-gemini": (P.GOOGLE, 0.6), "llama-index-llms-google-genai": (P.GOOGLE, 0.6),
    "llama-index-llms-azure-openai": (P.AZURE_OPENAI, 0.6),
    "litellm": (P.UNKNOWN, 0.4),
    "vllm": (P.VLLM, 0.6), "sglang": (P.SGLANG, 0.6), "tritonclient": (P.TRITON, 0.5), "text-generation": (P.TGI, 0.5),
}
JAVASCRIPT: dict[str, tuple[Provider, float]] = {
    "openai": (P.OPENAI, 0.6), "@anthropic-ai/sdk": (P.ANTHROPIC, 0.6),
    "@google/genai": (P.GOOGLE, 0.6), "@google/generative-ai": (P.GOOGLE, 0.6),
    "@aws-sdk/client-bedrock-runtime": (P.BEDROCK, 0.6),
    "@ai-sdk/openai": (P.OPENAI, 0.6), "@ai-sdk/anthropic": (P.ANTHROPIC, 0.6), "@ai-sdk/google": (P.GOOGLE, 0.6),
    "@ai-sdk/google-vertex": (P.GOOGLE, 0.6), "@ai-sdk/amazon-bedrock": (P.BEDROCK, 0.6),
    "@ai-sdk/azure": (P.AZURE_OPENAI, 0.6), "ai": (P.UNKNOWN, 0.3),
    "@langchain/openai": (P.OPENAI, 0.6), "@langchain/anthropic": (P.ANTHROPIC, 0.6), "@langchain/aws": (P.BEDROCK, 0.5),
    "@langchain/google-genai": (P.GOOGLE, 0.6), "@langchain/google-vertexai": (P.GOOGLE, 0.6),
    "langchain": (P.UNKNOWN, 0.3), "llamaindex": (P.UNKNOWN, 0.3),
}
GO: dict[str, tuple[Provider, float]] = {  # module path prefixes (major-version suffixes like /v2 included)
    "github.com/openai/openai-go": (P.OPENAI, 0.6), "github.com/sashabaranov/go-openai": (P.OPENAI, 0.6),
    "github.com/anthropics/anthropic-sdk-go": (P.ANTHROPIC, 0.6),
    "google.golang.org/genai": (P.GOOGLE, 0.6), "github.com/google/generative-ai-go": (P.GOOGLE, 0.6),
    "github.com/aws/aws-sdk-go-v2/service/bedrockruntime": (P.BEDROCK, 0.6),
}
JAVA: dict[str, tuple[Provider, float]] = {
    "com.openai:openai-java": (P.OPENAI, 0.6), "com.anthropic:anthropic-java": (P.ANTHROPIC, 0.6),
    "com.google.genai:google-genai": (P.GOOGLE, 0.6), "software.amazon.awssdk:bedrockruntime": (P.BEDROCK, 0.6),
    "com.azure:azure-ai-openai": (P.AZURE_OPENAI, 0.6),
    "dev.langchain4j:langchain4j-open-ai": (P.OPENAI, 0.6), "dev.langchain4j:langchain4j-anthropic": (P.ANTHROPIC, 0.6),
}

_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _line(text: str, needle: str, default: int = 1) -> int:
    pattern = re.compile(rf"(?<![\w.@/-]){re.escape(needle)}(?![\w-])", re.IGNORECASE)
    for i, line in enumerate(text.splitlines(), 1):
        if pattern.search(line):
            return i
    return default


def dependency_findings(files: RepoFiles, services: Services) -> list[Finding]:
    found: dict[tuple[str, str], Finding] = {}

    def add(rel: str, line: int, package: str, table: dict[str, tuple[Provider, float]], key: str) -> None:
        provider, confidence = table[key]
        found.setdefault((rel, key), Finding(
            Layer.DEPENDENCY, rel, line, provider, None, services.of(rel),
            (f"dependency: {package} declared in {rel.rsplit('/', 1)[-1]}",), confidence))

    for rel in files.paths:
        name = rel.rsplit("/", 1)[-1]
        if (name.startswith("requirements") and name.endswith((".txt", ".in"))) or rel.startswith("requirements/"):
            for i, line in enumerate(files.text(rel).splitlines(), 1):
                line = line.split("#", 1)[0].strip()
                m = _REQ_NAME.match(line)
                if m and not line.startswith("-") and _normalize(m.group(1)) in PYTHON:
                    add(rel, i, m.group(1), PYTHON, _normalize(m.group(1)))
        elif name in ("pyproject.toml", "Pipfile"):
            for package in _toml_dependencies(files.text(rel), name):
                if _normalize(package) in PYTHON:
                    add(rel, _line(files.text(rel), package), package, PYTHON, _normalize(package))
        elif name == "setup.py":  # quoted requirement strings; the file is never run
            text = files.text(rel)
            if "install_requires" in text or "extras_require" in text:
                for m in re.finditer(r"""["']([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*(?:[<>=!~;][^"']*)?["']""", text):
                    if _normalize(m.group(1)) in PYTHON:
                        add(rel, text.count("\n", 0, m.start(1)) + 1, m.group(1), PYTHON, _normalize(m.group(1)))
        elif name == "setup.cfg":  # the indented lines under install_requires =
            listing = False
            for i, line in enumerate(files.text(rel).splitlines(), 1):
                if re.match(r"^\s*install_requires\s*=", line):
                    listing = True
                elif listing and line[:1].isspace() and (m := _REQ_NAME.match(line)):
                    if _normalize(m.group(1)) in PYTHON:
                        add(rel, i, m.group(1), PYTHON, _normalize(m.group(1)))
                elif line.strip():
                    listing = False
        elif name == "package.json":
            text = files.text(rel)
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                continue
            for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
                for package in (data.get(section) or {}) if isinstance(data, dict) else {}:
                    if package in JAVASCRIPT:
                        add(rel, _line(text, f'"{package}"'), package, JAVASCRIPT, package)
        elif name == "go.mod":
            for i, line in enumerate(files.text(rel).splitlines(), 1):
                m = re.match(r"^\s*(?:require\s+)?([\w.\-/]+)\s+v\d", line)
                key = next((k for k in GO if m and (m.group(1) == k or m.group(1).startswith(k + "/"))), None)
                if key:
                    add(rel, i, m.group(1), GO, key)
        elif name == "pom.xml":
            text = files.text(rel)
            for m in re.finditer(r"<groupId>\s*([\w.-]+)\s*</groupId>\s*<artifactId>\s*([\w.-]+)\s*</artifactId>", text):
                key = f"{m.group(1)}:{m.group(2)}"
                if key in JAVA:
                    add(rel, text.count("\n", 0, m.start(2)) + 1, key, JAVA, key)
        elif name in ("build.gradle", "build.gradle.kts"):
            text = files.text(rel)
            for m in re.finditer(r"""["']([\w.-]+):([\w.-]+)(?::[^"']*)?["']""", text):
                key = f"{m.group(1)}:{m.group(2)}"
                if key in JAVA:
                    add(rel, text.count("\n", 0, m.start()) + 1, key, JAVA, key)
    return sorted(found.values(), key=lambda f: (f.file, f.line))


def _toml_dependencies(text: str, name: str) -> list[str]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return []
    specs: list[str] = []
    if name == "Pipfile":
        return [*data.get("packages", {}), *data.get("dev-packages", {})]
    project = data.get("project", {})
    specs += project.get("dependencies", [])
    for group in project.get("optional-dependencies", {}).values():
        specs += group
    for group in data.get("dependency-groups", {}).values():
        specs += [s for s in group if isinstance(s, str)]
    poetry = data.get("tool", {}).get("poetry", {})
    names = [*poetry.get("dependencies", {}), *poetry.get("dev-dependencies", {})]
    for group in poetry.get("group", {}).values():
        names += list(group.get("dependencies", {}))
    names += [m.group(1) for s in specs if isinstance(s, str) and (m := _REQ_NAME.match(s))]
    return [n for n in names if n.lower() != "python"]
