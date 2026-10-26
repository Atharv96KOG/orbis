"""
scan(root): every detection layer over one checkout, as Findings grouped by service.

The layers run independently and in order:
  1. dependencies
  2. engines, which also say which hosts serve them
  3. config and IaC: the env index and the Azure deployments, from HCL and from
     Terraform plan/state JSON
  4. Semgrep, then resolution of each match, which reads the layers before it
Nothing is executed and nothing leaves the machine.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

from orbis.detect import config, engines, manifests, semgrep, tfjson
from orbis.detect.files import list_files
from orbis.detect.model import FRONTIER, Finding, Provider
from orbis.detect.resolve import Resolver
from orbis.detect.services import Services
from orbis.detect.usage import UsageAnalyzer

LAYER_ORDER = {"call_site": 0, "config": 1, "dependency": 2, "engine": 3}
BOTO3 = ("dependency: boto3", "dependency: aioboto3")


@dataclass
class ScanResult:
    findings: list[Finding]
    ruleset_version: str
    semgrep_version: str
    files_scanned: int
    warnings: list[str] = field(default_factory=list)

    def by_service(self) -> dict[str, list[Finding]]:
        grouped: dict[str, list[Finding]] = defaultdict(list)
        for f in self.findings:
            grouped[f.service].append(f)
        return dict(sorted(grouped.items()))

    def to_dict(self) -> dict:
        return {"ruleset_version": self.ruleset_version, "semgrep_version": self.semgrep_version,
                "files_scanned": self.files_scanned, "warnings": self.warnings,
                "services": [{"service": s, "findings": [f.to_dict() for f in fs]} for s, fs in self.by_service().items()]}


def _reconcile(supporting: list[Finding], calls: list[Finding]) -> list[Finding]:
    """Dependency and config findings, read in the light of the service's call sites.

    - When every call site in a service goes to one self-hosted target, an OpenAI SDK dependency or an
      OPENAI_API_KEY there serves that target, not OpenAI.
    - boto3 covers all of AWS: it stays a Bedrock finding only if the service shows Bedrock elsewhere.
    """
    by_service: dict[str, set] = defaultdict(set)
    for c in calls:
        by_service[c.service].add(c.provider)
    bedrock_services = {f.service for f in [*supporting, *calls]
                        if f.provider is Provider.BEDROCK and not f.evidence[0].startswith(BOTO3)}
    out = []
    for f in supporting:
        targets = by_service.get(f.service, set())
        if f.evidence[0].startswith(BOTO3) and f.service not in bedrock_services:
            continue
        if f.frontier and len(targets) == 1 and (target := next(iter(targets))) not in FRONTIER:
            f = replace(f, provider=target, evidence=(*f.evidence, f"every call site in {f.service} goes to {target.value}"))
        out.append(f)
    return out


def scan(root: str | Path, *, repo_name: str | None = None, semgrep_binary: str = "semgrep",
         repositories: Iterable[str] = ()) -> ScanResult:
    """Scan a checkout, or a workspace whose top-level directories are the named `repositories`."""
    root = Path(root).resolve()
    files = list_files(root)
    services = Services(files, repo_name or root.name, roots=repositories)
    dependencies = manifests.dependency_findings(files, services)
    engine_findings, engine_hosts = engines.scan_engines(files, services)
    configured = config.scan_config(files, services, engine_hosts)
    tf_findings, tf_deployments = tfjson.scan_terraform_json(files, services, engine_hosts, configured.env)
    configured.findings += tf_findings
    configured.azure_deployments.update({k: v for k, v in tf_deployments.items()
                                         if k not in configured.azure_deployments})
    matches, warnings = semgrep.run(files, semgrep_binary)
    resolver = Resolver(files, services, configured.env, engine_hosts, configured.azure_deployments, dependencies)
    calls = resolver.call_sites(matches)
    usage = UsageAnalyzer(files, services.of)  # how each call is used, read from the code around it
    calls = [replace(c, usage=tuple(usage.signals(c.file, c.line))) for c in calls]

    supporting = _reconcile([*configured.findings, *dependencies], calls)
    best: dict[tuple, Finding] = {}
    for f in [*calls, *supporting, *engine_findings]:
        key = (f.layer, f.file, f.line, f.provider)
        if key not in best or f.confidence > best[key].confidence:
            best[key] = f
    findings = sorted(best.values(), key=lambda f: (f.service, LAYER_ORDER[f.layer], f.file, f.line))
    return ScanResult(findings, semgrep.ruleset_version(), semgrep.semgrep_version(semgrep_binary), len(files.paths),
                      warnings)
