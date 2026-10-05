"""
Terraform plan and state JSON: the infrastructure layer read from what
Terraform itself says is (or will be) deployed, rather than from HCL alone.

Reads `terraform show -json` output (a plan: planned_values, prior_state and
resource_changes; or a state: values), and the raw state file format
(terraform.tfstate, version 4). Never runs terraform.

Reports, as config findings:

  Azure OpenAI   azurerm_cognitive_account (kind OpenAI), azurerm_cognitive_deployment (deployment -> model;
                 the deployment map feeds call-site resolution, as for HCL)
  Bedrock        aws_bedrock* resources (the foundation model from its ARN or model id), and IAM policies granting
                 bedrock:Invoke* / Converse* (the model from a foundation-model ARN)
  Vertex AI      google_vertex_ai_* resources (low confidence: an endpoint may serve a self-deployed model)
  env vars       on Lambda functions, ECS task definitions, Kubernetes workloads, Cloud Run services and app
                 settings: provider API-key variables (the NAME only; a secret's value is never read), base URLs
                 (classified: a provider, or a self-hosted server) and *_MODEL variables naming a frontier model

The env vars also join the config layer's env index, so a call site whose
base URL or model comes from an env var Terraform sets resolves through it.

An API-key variable set beside a base URL that points the same SDK at a
self-hosted server (OPENAI_API_KEY=EMPTY with OPENAI_BASE_URL=http://vllm:8000)
serves that server, not the provider: it's reported as the self-hosted engine.

A finding's service is the workload the resource deploys (the Lambda's
function_name, the task definition's family, the Kubernetes workload's name)
when it has one, else the caller's default.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from typing import Any

from orbis.detect.config import (
    API_KEY_VARS,
    BASE_URL_VARS,
    ENV_NAME,
    MODEL_VAR,
    SECRET_NAME,
    EnvIndex,
    classify_url,
    model_provider,
)
from orbis.detect.files import RepoFiles, line_of
from orbis.detect.model import FRONTIER, Finding, Layer, Provider
from orbis.detect.services import Services

P = Provider
FOUNDATION_MODEL = re.compile(r"foundation-model/([\w.:-]+)")
BEDROCK_ACTION = re.compile(r"bedrock:(Invoke\w*|Converse\w*|\*)")
ENV_DICT_KEYS = ("variables", "app_settings", "environment_variables", "env_vars", "env", "environment")


def is_terraform_json_name(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1].lower()
    return name.endswith((".tfstate", ".tfstate.json", ".tfplan.json")) or name in ("plan.json", "tfplan.json")


def _module_resources(module: dict | None, out: dict[str, dict]) -> None:
    if not isinstance(module, dict):
        return
    for r in module.get("resources") or []:
        if isinstance(r, dict) and r.get("type"):
            out.setdefault(str(r.get("address") or f"{r['type']}.{r.get('name')}"),
                           {"type": r["type"], "name": r.get("name"), "values": r.get("values") or {}})
    for child in module.get("child_modules") or []:
        _module_resources(child, out)


def resources(doc: Any) -> list[tuple[str, str, dict]]:
    """(address, type, values) for every resource a plan or state JSON describes, planned values first."""
    out: dict[str, dict] = {}
    if not isinstance(doc, dict):
        return []
    _module_resources((doc.get("planned_values") or {}).get("root_module"), out)
    destroyed: set[str] = set()  # resources a plan removes: not deployed once it applies, so not findings
    for change in doc.get("resource_changes") or []:
        if isinstance(change, dict) and change.get("type"):
            actions = (change.get("change") or {}).get("actions") or []
            if "delete" in actions and "create" not in actions:
                destroyed.add(str(change.get("address")))
                continue
            after = ((change.get("change") or {}).get("after")) or {}
            out.setdefault(str(change.get("address")), {"type": change["type"], "values": after})
    _module_resources(((doc.get("prior_state") or {}).get("values") or {}).get("root_module"), out)
    _module_resources((doc.get("values") or {}).get("root_module"), out)
    for r in doc.get("resources") or []:  # raw state (version 4)
        if not isinstance(r, dict) or not r.get("type"):
            continue
        prefix = f"{r['module']}." if r.get("module") else ""
        data = "data." if r.get("mode") == "data" else ""
        for i, instance in enumerate(r.get("instances") or []):
            key = instance.get("index_key", i if len(r.get("instances") or []) > 1 else None)
            suffix = f"[{json.dumps(key)}]" if key is not None else ""
            out.setdefault(f"{prefix}{data}{r['type']}.{r.get('name')}{suffix}",
                           {"type": r["type"], "values": instance.get("attributes") or {}})
    return [(address, r["type"], r["values"] if isinstance(r["values"], dict) else {}) for address, r in out.items()
            if address not in destroyed]


def _first(values: dict, *keys: str) -> Any:
    for k in keys:
        v = values.get(k)
        if isinstance(v, list) and v and isinstance(v[0], dict):
            v = v[0]
        if v not in (None, "", [], {}):
            return v
    return None


def _workload(rtype: str, values: dict) -> str | None:
    if rtype == "aws_lambda_function":
        return values.get("function_name")
    if rtype == "aws_ecs_task_definition":
        return values.get("family")
    if rtype.startswith("kubernetes_"):
        meta = _first(values, "metadata")
        return meta.get("name") if isinstance(meta, dict) else None
    if rtype.startswith(("google_cloud_run", "azurerm_linux_web_app", "azurerm_windows_web_app", "azurerm_container_app",
                         "azurerm_function_app", "azurerm_linux_function_app")):
        return values.get("name")
    return None


def _env_pairs(value: Any, depth: int = 0) -> Iterator[tuple[str, str | None]]:
    """(name, value) for env-like assignments anywhere in a resource's values; a secret's value is None."""
    if depth > 12:
        return
    if isinstance(value, str) and value.lstrip().startswith(("[", "{")) and '"name"' in value:  # ECS container JSON
        try:
            yield from _env_pairs(json.loads(value), depth + 1)
        except ValueError:
            pass
        return
    if isinstance(value, list):
        for item in value:
            yield from _env_pairs(item, depth + 1)
        return
    if not isinstance(value, dict):
        return
    name = value.get("name")
    if isinstance(name, str) and ENV_NAME.match(name) and ("value" in value or "valueFrom" in value
                                                          or "value_from" in value):
        v = value.get("value")
        yield name, None if SECRET_NAME.search(name) or not isinstance(v, str) else v
    for k, v in value.items():
        if k in ENV_DICT_KEYS and isinstance(v, dict):
            for env_name, env_value in v.items():
                if isinstance(env_name, str) and ENV_NAME.match(env_name):
                    yield env_name, None if SECRET_NAME.search(env_name) or not isinstance(env_value, str) \
                        else env_value
        yield from _env_pairs(v, depth + 1)


def _env_findings(pairs: list[tuple[str, str | None]], rel: str, line: int, service: str, where: str,
                  engine_hosts: dict[str, Provider] | None) -> list[Finding]:
    out = []
    redirected: dict[Provider, Provider] = {}  # an SDK pointed elsewhere by a base URL beside its key
    for name, value in pairs:
        if name in BASE_URL_VARS and value:
            provider = classify_url(value, engine_hosts) or BASE_URL_VARS[name]
            if provider not in FRONTIER:
                redirected[BASE_URL_VARS[name]] = provider
            out.append(Finding(Layer.CONFIG, rel, line, provider, None, service,
                               (f"terraform json: {where} sets {name}={_redact(value)}",), 0.8))
    for name, value in pairs:
        if name in API_KEY_VARS:
            provider, confidence = API_KEY_VARS[name]
            target = redirected.get(provider, provider)
            why = f"terraform json: {where} sets {name}"
            if target is not provider:
                why += f" beside a base URL pointing at {target.value}"
            out.append(Finding(Layer.CONFIG, rel, line, target, None, service, (why,), confidence))
        elif MODEL_VAR.search(name) and value and (provider := model_provider(value)):
            out.append(Finding(Layer.CONFIG, rel, line, provider, value, service,
                               (f"terraform json: {where} sets {name}={value}",), 0.6))
    return out


def _redact(url: str) -> str:
    """A base URL without credentials or query: https://user:key@host/v1?k=... -> https://host/v1."""
    return re.sub(r"^([a-z][a-z0-9+.-]*://)[^/@]*@", r"\1", str(url), flags=re.IGNORECASE).split("?", 1)[0]


def findings_from_document(doc: Any, rel: str, default_service: str, *, text: str = "",
                           engine_hosts: dict[str, Provider] | None = None,
                           service_of: Callable[[str | None], str] | None = None,
                           env: EnvIndex | None = None) -> tuple[list[Finding], dict[str, str]]:
    """(findings, Azure deployment name -> model) from one plan or state JSON document. Env vars it sets are added
    to `env`, if given."""
    findings: list[Finding] = []
    deployments: dict[str, str] = {}

    def line_for(address: str, rtype: str) -> int:
        for needle in (f'"address": "{address}"', f'"address":"{address}"', f'"type": "{rtype}"', f'"type":"{rtype}"'):
            at = text.find(needle)
            if at >= 0:
                return line_of(text, at)
        return 1

    for address, rtype, values in resources(doc):
        workload = _workload(rtype, values)
        service = (service_of(workload) if service_of else workload) or default_service
        line = line_for(address, rtype)
        dumped = json.dumps(values)
        if rtype == "azurerm_cognitive_account" and str(values.get("kind", "")).lower() == "openai":
            findings.append(Finding(Layer.CONFIG, rel, line, P.AZURE_OPENAI, None, service,
                                    (f"terraform json: {address} (kind OpenAI)",), 0.9))
        elif rtype == "azurerm_cognitive_deployment":
            model_block = _first(values, "model")
            model = model_block.get("name") if isinstance(model_block, dict) else None
            name = values.get("name")
            if model and name:
                deployments[str(name)] = str(model)
            findings.append(Finding(Layer.CONFIG, rel, line, P.AZURE_OPENAI, model, service,
                                    (f"terraform json: {address} deploys {model or 'a model'}"
                                     + (f" as {name!r}" if name else ""),), 0.9))
        elif rtype.startswith("aws_bedrock"):
            arn = FOUNDATION_MODEL.search(dumped)
            model = arn.group(1) if arn else _first(values, "foundation_model", "model_id", "base_model_identifier")
            findings.append(Finding(Layer.CONFIG, rel, line, P.BEDROCK, str(model) if model else None, service,
                                    (f"terraform json: {address}",), 0.8))
        elif rtype.startswith("google_vertex_ai_"):
            findings.append(Finding(Layer.CONFIG, rel, line, P.GOOGLE, None, service,
                                    (f"terraform json: {address} (Vertex AI; may serve a self-deployed model)",), 0.4))
        elif (action := BEDROCK_ACTION.search(dumped)) and ("iam" in rtype or "policy" in rtype):
            arn = FOUNDATION_MODEL.search(dumped)
            findings.append(Finding(Layer.CONFIG, rel, line, P.BEDROCK, arn.group(1) if arn else None, service,
                                    (f"terraform json: {address} allows bedrock:{action.group(1)}",), 0.7))
        pairs = list(_env_pairs(values))
        if pairs:
            findings += _env_findings(pairs, rel, line, service, address, engine_hosts)
            for name, value in pairs if env is not None else ():
                env.add(name, value, rel, line, service)
    return findings, deployments


def scan_terraform_json(files: RepoFiles, services: Services, engine_hosts: dict[str, Provider] | None = None,
                        env: EnvIndex | None = None) -> tuple[list[Finding], dict[str, str]]:
    """Every Terraform plan/state JSON file in the checkout: (findings, Azure deployments). Env vars join `env`."""
    findings: list[Finding] = []
    deployments: dict[str, str] = {}
    for rel in files.paths:
        if not is_terraform_json_name(rel):
            continue
        text = files.text(rel)
        try:
            doc = json.loads(text)
        except ValueError:
            continue
        try:
            found, deployed = findings_from_document(doc, rel, services.of(rel), text=text,
                                                     engine_hosts=engine_hosts, env=env)
        except (AttributeError, TypeError, KeyError, ValueError):
            continue  # a plan.json that isn't Terraform's: not evidence of anything
        findings += found
        deployments.update(deployed)
    return findings, deployments
