"""
Read-only Terraform connector.

Parses `.tf` files with tree-sitter's HCL grammar and Terraform state -- by default the local
`terraform.tfstate`, or a configured path or `s3://bucket/key`. It only reads:
it never runs the terraform binary (so never plan, apply or destroy), and an
S3 state object is read through the AWS connector's read-only client.

Every observation has entity_type `infrastructure` and attributes["kind"] of
"module", "resource" or "data_source", plus address, type, name, module_path,
provider, file and line, and an `entity_type_hint` for known AWS types (so
aws_instance is resolved as compute without waiting for AWS to see it).
References between blocks (aws_subnet.private -> aws_vpc.main) become
declared REFERENCES relationships. Local module sources ("./", "../") are
followed; registry and git modules are followed through the local
`.terraform/modules/modules.json` that `terraform init` writes, if present.

The root module is an observation too (external_id "root", kind
"root_module", named after its directory), and every block is CONTAINED by
the module it is written in: root CONTAINS module.eks CONTAINS
module.eks.aws_eks_cluster.this. With `repository_url`, a repository
observation carrying it as provider_id -- the identity the GitHub and repository
connectors give that repo -- CONTAINS the root.

From state, only `arn` and `id` (as `provider_id`) are copied -- never the
other attributes, which can hold secrets -- and `id` only when it has the
shape of a unique cloud ID (i-..., vpc-..., an SQS URL, a hosted zone ID, a
bucket name); many resources use a plain name as their id. An arn or id shared
by two resources in one state doesn't identify either, so it's dropped. Data
sources contribute only their arn. Each state instance is its own observation
(aws_instance.web[0], [1]) and inherits file, line and references from its
config block -- inside an indexed module instance, references point at that
same instance. An un-indexed instance has its block's address, so identity
resolution merges the two.

A block the parser can't make sense of is skipped and reported as a warning;
the rest of the file is still read.
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tree_sitter_language_pack import get_parser

from orbis.connect.connectors.base import Connector
from orbis.connect.models import (
    EntityType,
    Observation,
    RelationshipClass,
    RelationshipType,
)

# First segments of an HCL traversal that never name a resource, data source or module.
NON_RESOURCE_ROOTS = {"var", "local", "path", "terraform", "count", "each", "self"}

# Terraform resource/data types -> the entity type the AWS connector uses for them.
TF_ENTITY_TYPES = {
    **dict.fromkeys(("aws_instance", "aws_eks_node_group", "aws_lambda_function"), EntityType.COMPUTE),
    **dict.fromkeys((
        "aws_vpc", "aws_subnet", "aws_security_group", "aws_route_table", "aws_internet_gateway",
        "aws_nat_gateway", "aws_lb", "aws_alb", "aws_lb_target_group", "aws_alb_target_group",
        "aws_route53_zone", "aws_route53_record",
    ), EntityType.NETWORK),
    **dict.fromkeys(("aws_eks_cluster", "aws_ecr_repository", "aws_ecs_cluster", "aws_ecs_service"),
                    EntityType.CONTAINER),
    **dict.fromkeys(("aws_db_instance", "aws_rds_cluster", "aws_dynamodb_table"), EntityType.DATABASE),
    "aws_s3_bucket": EntityType.STORAGE,
    **dict.fromkeys(("aws_sqs_queue", "aws_sns_topic"), EntityType.MESSAGING),
    **dict.fromkeys(("aws_iam_role", "aws_iam_user", "aws_iam_instance_profile"), EntityType.IDENTITY),
}

# State ids that really identify one cloud resource.
_CLOUD_ID = re.compile(
    r"^(?:i|vpc|subnet|sg|rtb|igw|eigw|nat|eni|vol|snap|ami|eipalloc|tgw|tgw-attach|pcx|acl|vpce|lt|cgw|vgw|dopt)"
    r"-[0-9a-f]{8,17}$"
    r"|^https://sqs\.[a-z0-9-]+\.amazonaws\.com(?:\.cn)?/\d{12}/[\w.-]+$"
    r"|^Z[A-Z0-9]{5,32}$"
)
_GLOBALLY_NAMED = {"aws_s3_bucket"}  # bucket names are globally unique

ROOT = "root"  # the root module's external_id; no block address is a single segment
REPOSITORY = "repository"

_INDEX = re.compile(r"\[[^\]]*\]")
_STATE_PROVIDER = re.compile(r'provider\["(?:[^"]*/)?([^"/]+)"\](?:\.(\w+))?')


@dataclass
class _Block:
    kind: str  # "module" | "resource" | "data_source"
    address: str
    type: str | None
    name: str
    module_path: str
    provider: str | None
    file: str
    line: int
    references: dict[str, list[str]]  # target address -> ["file:line", ...]


@dataclass
class _StateInstance:
    kind: str  # "resource" | "data_source"
    address: str
    module_path: str
    type: str
    name: str
    provider: str | None
    arn: str | None
    id: str | None


class TerraformConnector(Connector):
    def __init__(self, root: str | Path, source: str = "terraform", state: str | Path | None = None,
                 state_region: str | None = None, session=None, state_profile: str | None = None,
                 repository_url: str | None = None, boundary: str | Path | None = None):
        # Use a distinct `source` per Terraform root: two roots can both
        # declare aws_vpc.main, and a shared source would merge them.
        self.root = Path(root)
        self.source = source
        self.state = state  # None = <root>/terraform.tfstate if present; a path; or "s3://bucket/key"
        self.state_region = state_region
        self.session = session  # boto3 session for S3 state; if None, state_profile or the default chain
        self.state_profile = state_profile
        self.repository_url = repository_url
        # local modules are followed only inside this directory (a fetched workspace), if given
        self.boundary = Path(boundary).resolve() if boundary else None

    def collect(self) -> list[Observation]:
        self._warnings: list[str] = []
        observed_at = datetime.now(UTC)
        blocks = _parse_module(self.root, self.root, "", (), _module_manifest(self.root), self._warnings,
                               self.boundary)
        known = {b.address for b in blocks}
        modules = {b.address for b in blocks if b.kind == "module"}

        observations = self._root_observations(observed_at)
        observations += [
            self._observation(
                observed_at, b.address, b.kind, b.type, b.name, b.module_path, b.provider, b.file, b.line,
                _contained(b.module_path, b.address, modules, f"{b.file}:{b.line}") + _relationships(b, known),
                {"kind": "config", "file": b.file, "line": b.line},
            )
            for b in blocks
        ]

        state, state_label = self._load_state()
        instances = _read_state(state, state_label) if state is not None else []
        configs = {(b.kind, b.module_path, b.type, b.name): b for b in blocks if b.kind != "module"}
        state_addresses = {i.address for i in instances}
        arn_counts = Counter(i.arn for i in instances if i.arn)
        id_counts = Counter(i.id for i in instances if i.id)
        for inst in instances:
            block = configs.get((inst.kind, _INDEX.sub("", inst.module_path), inst.type, inst.name))
            ids = {"arn": inst.arn if inst.arn and arn_counts[inst.arn] == 1 else None}
            if inst.kind == "resource" and inst.id and id_counts[inst.id] == 1 \
                    and (_CLOUD_ID.match(inst.id) or inst.type in _GLOBALLY_NAMED):
                ids["provider_id"] = inst.id
            relationships = _contained(inst.module_path, inst.address, modules, state_label)
            relationships += _relationships(block, known, inst.module_path, state_addresses) if block else []
            observations.append(self._observation(
                observed_at, inst.address, inst.kind, inst.type, inst.name, inst.module_path, inst.provider,
                block.file if block else None, block.line if block else None,
                relationships, {"kind": "state", "file": state_label}, **ids,
            ))
        return observations

    def _load_state(self) -> tuple[dict | None, str]:
        if self.state is None:
            path = self.root / "terraform.tfstate"
            return (json.loads(path.read_text()), "terraform.tfstate") if path.is_file() else (None, "")
        state = str(self.state)
        if state.startswith("s3://"):
            return json.loads(self._read_s3(state)), state
        path = Path(state)
        if not path.is_file():
            raise FileNotFoundError(f"terraform state not found: {path}")
        return json.loads(path.read_text()), path.name

    def _read_s3(self, uri: str) -> bytes:
        import boto3

        from orbis.connect.connectors.aws.collector import ReadOnlyClient
        from orbis.connect.connectors.aws.connector import register_credentials

        bucket, _, key = uri.removeprefix("s3://").partition("/")
        if not bucket or not key:
            raise ValueError(f"terraform state must look like s3://bucket/key, got {uri!r}")
        session = self.session or boto3.Session(profile_name=self.state_profile)
        register_credentials(session)
        s3 = ReadOnlyClient(session.client("s3", region_name=self.state_region))
        return s3.get_object(Bucket=bucket, Key=key)["Body"].read()

    def _root_observations(self, observed_at) -> list[Observation]:
        root = Observation(
            source=self.source, source_type="iac", observed_at=observed_at, external_id=ROOT,
            entity_type=EntityType.INFRASTRUCTURE, attributes={"kind": "root_module", "name": self.root.resolve().name},
            relationships=[], provenance={"kind": "config", "file": "."},
        )
        if not self.repository_url:
            return [root]
        repository = Observation(
            source=self.source, source_type="iac", observed_at=observed_at, external_id=REPOSITORY,
            entity_type=EntityType.SOURCE,
            attributes={"kind": "repository",
                        "name": self.repository_url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git"),
                        "provider_id": self.repository_url, "url": self.repository_url},
            relationships=[{"relationship_type": RelationshipType.CONTAINS, "target": ROOT,
                            "relationship_class": RelationshipClass.STRUCTURAL,
                            "evidence": ["terraform: root module in repository"]}],
            provenance={"kind": "config"},
        )
        return [repository, root]

    def _observation(self, observed_at, address, kind, type_, name, module_path, provider, file, line,
                     relationships, provenance, **ids) -> Observation:
        hint = TF_ENTITY_TYPES.get(type_) if kind != "module" else None
        attributes = {
            "kind": kind, "address": address, "type": type_, "name": name, "module_path": module_path,
            "provider": provider, "file": file, "line": line,
            "entity_type_hint": hint.value if hint else None, **ids,
        }
        return Observation(
            source=self.source,
            source_type="iac",
            observed_at=observed_at,
            external_id=address,
            entity_type=EntityType.INFRASTRUCTURE,
            attributes={k: v for k, v in attributes.items() if v is not None},
            relationships=relationships,
            provenance=provenance,
        )


_LOCAL_SOURCE = re.compile(r'(?m)^\s*source\s*=\s*"(\.\.?/[^"]*)"')


def find_roots(directory: str | Path) -> list[Path]:
    """The Terraform root modules under `directory`: every directory of .tf files that no other one uses as a
    local module (`source = "./..."`). Vendored and generated directories (.terraform, ...) are skipped."""
    from orbis.detect.files import list_files

    files = list_files(Path(directory))
    tf_dirs = {(files.root / p).parent for p in files.suffixed(".tf")}
    used = set()
    for rel in files.suffixed(".tf"):
        for source in _LOCAL_SOURCE.findall(files.text(rel)):
            used.add(((files.root / rel).parent / source).resolve())
    return sorted(tf_dirs - used)


class TerraformRoots(Connector):
    """Several Terraform roots read as one connector. Each keeps its own source
    (terraform:infra, terraform:infra/bootstrap, ...), so two roots that both
    declare aws_vpc.main stay two entities unless their state says otherwise."""

    def __init__(self, connectors: list[TerraformConnector]):
        self.connectors = connectors

    def collect(self) -> list[Observation]:
        self._warnings: list[str] = []
        observations: list[Observation] = []
        for connector in self.connectors:
            observations += connector.collect()
            self._warnings += [f"{connector.source}: {w}" for w in connector.warnings]
        return observations


def _contained(module_path: str, address: str, modules: set[str], evidence: str) -> list[dict[str, Any]]:
    """The module a block or instance is written in CONTAINS it; module.x[0]'s blocks are in module.x."""
    parent = _INDEX.sub("", module_path) or ROOT
    if parent != ROOT and parent not in modules:  # state for a module no longer in config
        return []
    return [{"from": parent, "relationship_type": RelationshipType.CONTAINS, "target": address,
             "relationship_class": RelationshipClass.STRUCTURAL, "evidence": [evidence]}]


def _relationships(block: _Block, known: set[str], instance_module: str | None = None,
                   state_addresses: frozenset[str] | set[str] = frozenset()) -> list[dict[str, Any]]:
    # Inside an indexed module instance (module.x[0]), a reference to a block in
    # the same module means that block's instance in module.x[0], if it exists.
    config_module = _INDEX.sub("", instance_module or "")
    out = []
    for target, evidence in sorted(block.references.items()):
        if target not in known or target == block.address:
            continue
        if instance_module and instance_module != config_module and target.startswith(f"{config_module}."):
            instance_target = instance_module + target[len(config_module):]
            if instance_target in state_addresses:
                target = instance_target
        out.append({
            "relationship_type": RelationshipType.REFERENCES,
            "target": target,
            "relationship_class": RelationshipClass.DECLARED,
            "evidence": evidence,
        })
    return out


# --- .tf parsing ------------------------------------------------------------------

_PARSER = None


def _parser():
    global _PARSER
    if _PARSER is None:
        _PARSER = get_parser("hcl")
    return _PARSER


def _join(*parts: str) -> str:
    return ".".join(p for p in parts if p)


def _text(node) -> str:
    return node.text.decode("utf-8")


def _child(node, node_type: str):
    return next((c for c in node.children if c.type == node_type), None)


def _module_manifest(root: Path) -> dict[str, Path]:
    """Module key ("net.subnets") -> local directory, from what `terraform init` downloaded."""
    path = root / ".terraform" / "modules" / "modules.json"
    if not path.is_file():
        return {}
    modules = json.loads(path.read_text()).get("Modules", [])
    return {m["Key"]: root / m["Dir"] for m in modules if m.get("Key") and m.get("Dir")}


def _module_key(address: str) -> str:
    # module.net.module.subnets -> net.subnets
    return ".".join(part for i, part in enumerate(address.split(".")) if i % 2 == 1)


def _parse_module(root: Path, directory: Path, module_path: str, seen: tuple[Path, ...],
                  manifest: dict[str, Path], warnings: list[str], boundary: Path | None = None) -> list[_Block]:
    directory = directory.resolve()
    seen = (*seen, directory)
    blocks: list[_Block] = []

    for path in sorted(directory.glob("*.tf")):
        rel = Path(os.path.relpath(path, root.resolve())).as_posix()
        tree = _parser().parse(path.read_bytes())
        body = _child(tree.root_node, "body")
        if body is None:
            if tree.root_node.has_error:
                warnings.append(f"{rel}: could not be parsed; skipped")
            continue

        for node in body.children:
            line = node.start_point[0] + 1
            if node.type == "ERROR" or (node.type == "block" and node.has_error):
                warnings.append(f"{rel}:{line}: could not parse this block; skipped")
                continue
            if node.type != "block":
                continue
            block_type = _text(node.children[0])
            labels = [_text(c).strip('"') for c in node.children[1:] if c.type in ("string_lit", "identifier")]
            block_body = _child(node, "body")
            attrs = _attributes(block_body)

            if block_type in ("resource", "data") and len(labels) == 2:
                rtype, name = labels
                kind = "resource" if block_type == "resource" else "data_source"
                local = f"{rtype}.{name}" if kind == "resource" else f"data.{rtype}.{name}"
                provider = attrs.get("provider") or rtype.split("_", 1)[0]
                blocks.append(_Block(kind, _join(module_path, local), rtype, name, module_path, provider, rel,
                                     line, _references(block_body, module_path, rel)))

            elif block_type == "module" and len(labels) == 1:
                name = labels[0]
                address = _join(module_path, f"module.{name}")
                blocks.append(_Block("module", address, None, name, module_path, None, rel, line,
                                     _references(block_body, module_path, rel)))
                source = attrs.get("source", "").strip('"')
                if source.startswith(("./", "../")):
                    child_dir = (directory / source).resolve()
                else:  # registry/git source: only readable if `terraform init` downloaded it
                    child_dir = manifest.get(_module_key(address))
                if child_dir is not None and boundary and not child_dir.resolve().is_relative_to(boundary):
                    warnings.append(f"{rel}:{line}: module.{name}'s source is outside the repository; not read")
                elif child_dir is not None and child_dir.is_dir() and child_dir.resolve() not in seen:
                    blocks += _parse_module(root, child_dir, address, seen, manifest, warnings, boundary)

    return blocks


def _attributes(body) -> dict[str, str]:
    """Top-level `name = expression` pairs of a block body, as raw source text."""
    if body is None:
        return {}
    out = {}
    for c in body.children:
        if c.type == "attribute":
            expr = _child(c, "expression")
            if expr is not None:
                out[_text(c.children[0])] = _text(expr)
    return out


def _references(body, module_path: str, file: str) -> dict[str, list[str]]:
    """Addresses this block body refers to, each with the file:line of every mention."""
    refs: dict[str, list[str]] = {}
    if body is None:
        return refs
    stack = [body]
    while stack:
        node = stack.pop()
        stack.extend(node.children)
        if node.type != "variable_expr":
            continue
        segments = [_text(node)]
        sibling = node.next_sibling
        while sibling is not None and sibling.type == "get_attr":
            segments.append(_text(sibling.children[-1]))
            sibling = sibling.next_sibling
        if len(segments) < 2 or segments[0] in NON_RESOURCE_ROOTS:
            continue
        if segments[0] == "data":
            if len(segments) < 3:
                continue
            local = f"data.{segments[1]}.{segments[2]}"
        elif segments[0] == "module":
            local = f"module.{segments[1]}"
        else:
            local = f"{segments[0]}.{segments[1]}"
        evidence = refs.setdefault(_join(module_path, local), [])
        mention = f"{file}:{node.start_point[0] + 1}"
        if mention not in evidence:
            evidence.append(mention)
    for evidence in refs.values():
        evidence.sort(key=lambda m: int(m.rsplit(":", 1)[1]))
    return refs


# --- state ------------------------------------------------------------------------

def _read_state(state: dict, label: str) -> list[_StateInstance]:
    if state.get("version") != 4:
        raise ValueError(f"{label}: unsupported state version {state.get('version')!r} (expected 4)")

    instances = []
    for res in state.get("resources", []):
        mode = res.get("mode")
        if mode not in ("managed", "data"):
            continue
        kind = "resource" if mode == "managed" else "data_source"
        module_path = res.get("module", "")
        provider = _state_provider(res.get("provider", ""))
        local = f"{res['type']}.{res['name']}" if kind == "resource" else f"data.{res['type']}.{res['name']}"
        for inst in res.get("instances", []):
            index = f"[{json.dumps(inst['index_key'])}]" if "index_key" in inst else ""
            attrs = inst.get("attributes") or {}
            instances.append(_StateInstance(
                kind=kind,
                address=_join(module_path, local + index),
                module_path=module_path,
                type=res["type"],
                name=res["name"],
                provider=provider,
                arn=attrs.get("arn") if isinstance(attrs.get("arn"), str) else None,
                id=attrs.get("id") if isinstance(attrs.get("id"), str) else None,
            ))
    return instances


def _state_provider(raw: str) -> str | None:
    # provider["registry.terraform.io/hashicorp/aws"].west -> "aws.west",
    # matching how the same provider is written in config.
    m = _STATE_PROVIDER.fullmatch(raw)
    if not m:
        return raw or None
    name, alias = m.groups()
    return f"{name}.{alias}" if alias else name
