"""
orbis-connect: run the configured connectors, build and validate the graph,
and write it out.

  orbis-connect --config orbis-connect.yaml [--connector aws|terraform|github|twin|all]
                [--output DIR] [--incremental] [--verbose] [--dry-run]

Writes, under the output directory:
  observations/{aws,terraform,github,twin}.json
  graph/{system_graph,entities,relationships}.json
  graph/explorer.html  -- open it in a browser: the graph, offline, in one file
  reports/summary.{json,txt}, reports/diff.json

Each connector is reported as SUCCESS, WARNING (ran, but reported a problem
it worked around -- e.g. access denied for one AWS service -- collected
nothing, left relationships unresolved, or was reused from a previous run) or
ERROR (it failed or exceeded its timeout_seconds). If any connector errored,
the graph is still built from the rest but marked incomplete. If the graph
fails validation, no graph files are written. Files a run doesn't produce
are removed, so nothing from a previous run is mistaken for current output.

--incremental reuses the previous run's observations for every enabled
connector this run doesn't execute, so `--connector aws --incremental`
refreshes AWS and rebuilds the full graph. reports/diff.json compares the new
graph with the one previously in the output directory: entities and
relationships added, removed and changed (first_seen/last_seen ignored).

Credentials never come from the config -- AWS uses the standard credential
chain, GitHub uses GITHUB_TOKEN -- and validation rejects a config that holds
any. Every log line and output file is passed through a redactor for the
credential environment variables, every credential a connector registered
while running (orbis.connect.secrets: keys from ~/.aws/credentials, assumed
roles), and token-shaped strings. --verbose enables debug logging for Orbis
only: botocore's debug logs include signed request headers, so they stay at
WARNING.

Exit codes: 0 every connector SUCCESS/WARNING and the graph valid,
            1 a connector errored or the graph is invalid,
            2 bad config or usage.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import threading
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any

import networkx as nx
import yaml

from orbis.connect import secrets
from orbis.connect.connectors.base import Connector
from orbis.connect.explorer import explorer_payload, render_explorer
from orbis.connect.models import Observation
from orbis.connect.pipeline import ConnectResult, run_connect
from orbis.connect.validate import GraphValidationError

CONNECTOR_NAMES = ("aws", "terraform", "github", "twin")
DEFAULT_OUTPUT = "orbis-output"
DEFAULT_TIMEOUT_SECONDS = 1800

SCHEMA: dict[str, dict[str, type]] = {
    "aws": {"enabled": bool, "regions": list, "accounts": dict, "timeout_seconds": int},
    "terraform": {"enabled": bool, "root": str, "roots": list, "source": str, "state": str, "state_region": str,
                  "state_profile": str, "repository_url": str, "timeout_seconds": int},
    "github": {"enabled": bool, "owner": str, "repositories": list, "include_codeowners": bool, "api_url": str,
               "timeout_seconds": int},
    "twin": {"enabled": bool, "root": str, "repository_url": str, "timeout_seconds": int},
}
REQUIRED = {"github": ("owner",), "twin": ("root",)}  # terraform needs root or roots: checked below
ACCOUNTS_SCHEMA: dict[str, type] = {"role_name": str, "ids": list, "organization": bool}
ROOT_SCHEMA: dict[str, type] = {"root": str, "state": str, "state_region": str, "state_profile": str}
STATE_KEYS = ("state", "state_region", "state_profile")
HTTPS_KEYS = {("github", "api_url"), ("twin", "repository_url"), ("terraform", "repository_url")}

SECRET_ENV_VARS = ("GITHUB_TOKEN", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
CREDENTIAL_KEY = re.compile(r"token|secret|passw|access_key|credential|private_key|api_key", re.IGNORECASE)
CREDENTIAL_VALUE = re.compile(
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|(?:AKIA|ASIA)[A-Z0-9]{16}"
)

SUCCESS, WARNING, ERROR = "SUCCESS", "WARNING", "ERROR"
GRAPH_FILES = ("graph/system_graph.json", "graph/entities.json", "graph/relationships.json")
EXPLORER = "graph/explorer.html"
UNTRACKED_FIELDS = ("first_seen", "last_seen")  # change every run; not a change in the graph

log = logging.getLogger("orbis.connect")


# --- config -------------------------------------------------------------------------

class ConfigError(ValueError):
    pass


def load_config(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text())
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e.strerror}") from None
    except yaml.YAMLError as e:
        raise ConfigError(f"{path} is not valid YAML: {str(e).splitlines()[0]}") from None
    errors = validate_config(raw)
    if errors:
        raise ConfigError("\n".join(errors))
    return raw


def validate_config(raw: Any) -> list[str]:
    if not isinstance(raw, dict):
        return ["config must be a mapping"]
    errors = [f"{p}: credentials must not be in the config (use the environment)" for p in _credentials(raw)]

    errors += [f"{k}: unknown key" for k in raw if k not in ("output", "connectors")]
    if "output" in raw and not isinstance(raw["output"], str):
        errors.append("output: must be a string")

    connectors = raw.get("connectors")
    if not isinstance(connectors, dict) or not connectors:
        return errors + [f"connectors: required, a mapping of {'/'.join(CONNECTOR_NAMES)} sections"]
    for name, section in connectors.items():
        if name not in SCHEMA:
            errors.append(f"connectors.{name}: unknown connector (expected one of {', '.join(CONNECTOR_NAMES)})")
            continue
        if not isinstance(section, dict):
            errors.append(f"connectors.{name}: must be a mapping")
            continue
        errors += _validate_keys(f"connectors.{name}", section, SCHEMA[name])
        for key, value in section.items():
            if (name, key) in HTTPS_KEYS and isinstance(value, str) and not value.startswith("https://"):
                errors.append(f"connectors.{name}.{key}: must be an https:// URL")
            if key == "timeout_seconds" and isinstance(value, int) and not isinstance(value, bool) and value <= 0:
                errors.append(f"connectors.{name}.timeout_seconds: must be positive")
        if name == "aws" and isinstance(section.get("accounts"), dict):
            errors += _validate_accounts(section["accounts"])
        if name == "terraform" and isinstance(section.get("roots"), list):
            errors += _validate_roots(section["roots"])
        if section.get("enabled", True):
            errors += [f"connectors.{name}.{k}: required" for k in REQUIRED.get(name, ()) if k not in section]
        if name == "terraform" and section.get("enabled", True):
            if "root" in section and "roots" in section:
                errors.append("connectors.terraform: use root or roots, not both")
            elif "root" not in section and "roots" not in section:
                errors.append("connectors.terraform.root: required (or roots, for several)")
            if "roots" in section and any(k in section for k in STATE_KEYS):
                errors.append("connectors.terraform.state: only with a single root; with roots, set state on each root")
    return errors


def _validate_keys(path: str, section: dict, schema: dict[str, type]) -> list[str]:
    errors = []
    for key, value in section.items():
        expected = schema.get(key)
        if expected is None:
            if not CREDENTIAL_KEY.search(str(key)):  # already reported as a credential
                errors.append(f"{path}.{key}: unknown key")
        elif not isinstance(value, expected) or (expected is int and isinstance(value, bool)):
            errors.append(f"{path}.{key}: must be a {expected.__name__}")
        elif expected is list and key != "roots" and not all(isinstance(v, str) for v in value):  # roots: below
            errors.append(f"{path}.{key}: must be a list of strings")
    return errors


def _validate_accounts(accounts: dict) -> list[str]:
    path = "connectors.aws.accounts"
    errors = _validate_keys(path, accounts, ACCOUNTS_SCHEMA)
    ids = accounts.get("ids", [])
    if isinstance(ids, list):
        errors += [f"{path}.ids: {i!r} is not a 12-digit account ID" for i in ids
                   if isinstance(i, str) and not re.fullmatch(r"\d{12}", i)]
    if not accounts.get("ids") and not accounts.get("organization"):
        errors.append(f"{path}: needs ids, organization: true, or both")
    if "role_name" not in accounts:
        errors.append(f"{path}.role_name: required (the role assumed in each account)")
    return errors


def _validate_roots(roots: list) -> list[str]:
    errors = []
    for i, entry in enumerate(roots):
        path = f"connectors.terraform.roots[{i}]"
        if isinstance(entry, dict):
            errors += _validate_keys(path, entry, ROOT_SCHEMA)
            if "root" not in entry:
                errors.append(f"{path}.root: required")
        elif not isinstance(entry, str):
            errors.append(f"{path}: must be a path, or a mapping of root and optional {', '.join(STATE_KEYS)}")
    return errors


def _credentials(value: Any, path: str = "") -> list[str]:
    """Paths of keys or values that look like credentials. Values are never echoed."""
    found = []
    if isinstance(value, dict):
        for k, v in value.items():
            p = f"{path}.{k}" if path else str(k)
            found += [p] if CREDENTIAL_KEY.search(str(k)) else _credentials(v, p)
    elif isinstance(value, list):
        for i, v in enumerate(value):
            found += _credentials(v, f"{path}[{i}]")
    elif isinstance(value, str) and CREDENTIAL_VALUE.search(value):
        found.append(path)
    return found


def enabled_connectors(config: dict[str, Any]) -> list[str]:
    return [n for n in CONNECTOR_NAMES if n in config["connectors"] and config["connectors"][n].get("enabled", True)]


def selected_connectors(config: dict[str, Any], choice: str) -> list[str]:
    enabled = enabled_connectors(config)
    if choice == "all":
        if not enabled:
            raise ConfigError("no connectors are enabled")
        return enabled
    if choice not in enabled:
        raise ConfigError(f"connector {choice!r} is not configured and enabled")
    return [choice]


# --- connectors ---------------------------------------------------------------------

def _aws(section: dict, base: Path) -> Connector:
    from orbis.connect.connectors.aws.connector import AwsConnector
    accounts = section.get("accounts", {})
    return AwsConnector(regions=section.get("regions"), accounts=accounts.get("ids"),
                        organization=accounts.get("organization", False), role_name=accounts.get("role_name"))


def _root_entries(section: dict) -> list[dict]:
    """Each of roots as a mapping: a bare path is {"root": path}."""
    return [r if isinstance(r, dict) else {"root": r} for r in section["roots"]]


def _terraform_roots(section: dict, base: Path) -> list[tuple[Path, str, dict]]:
    """(root, source, entry) for each configured root, named from their common parent: infra, infra/bootstrap, ..."""
    entries = _root_entries(section)
    roots = [(base / e["root"]).resolve() for e in entries]
    for root in roots:
        if not root.is_dir():
            raise FileNotFoundError(f"terraform root not found: {root}")
    common = Path(os.path.commonpath(roots)) if roots else base
    base_source = section.get("source", "terraform")
    named = []
    for root, entry in zip(roots, entries, strict=True):
        rel = root.relative_to(common).as_posix()
        label = common.name if rel == "." else f"{common.name}/{rel}" if common.name else rel
        named.append((root, f"{base_source}:{label}", entry))
    return named


def _terraform(section: dict, base: Path) -> Connector:
    from orbis.connect.connectors.terraform import TerraformConnector, TerraformRoots

    def connector(root: Path, source: str, entry: dict) -> TerraformConnector:
        state = entry.get("state")
        if state and not state.startswith("s3://"):
            state = (base / state).resolve()
        return TerraformConnector(root, source=source, state=state, state_region=entry.get("state_region"),
                                  state_profile=entry.get("state_profile"),
                                  repository_url=section.get("repository_url"))

    if "roots" in section:
        return TerraformRoots([connector(*named) for named in _terraform_roots(section, base)])
    root = (base / section["root"]).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"terraform root not found: {root}")
    return connector(root, section.get("source", "terraform"), section)


def _github(section: dict, base: Path) -> Connector:
    from orbis.connect.connectors.github import API_URL, GitHubConnector
    return GitHubConnector(section["owner"], include_codeowners=section.get("include_codeowners", False),
                           api_url=section.get("api_url", API_URL), repositories=section.get("repositories"))


def _twin(section: dict, base: Path) -> Connector:
    from orbis.connect.connectors.twin import TwinConnector
    root = (base / section["root"]).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"twin root not found: {root}")
    return TwinConnector(root, repository_url=section.get("repository_url"))


FACTORIES = {"aws": _aws, "terraform": _terraform, "github": _github, "twin": _twin}


@dataclass
class ConnectorResult:
    name: str
    status: str
    observations: list[Observation] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    duration_seconds: float = 0.0
    reused: bool = False


def run_connector(name: str, section: dict, base: Path) -> ConnectorResult:
    log.info("%s: collecting", name)
    timeout = section.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    start = time.monotonic()
    outcome: dict[str, Any] = {}

    def work():
        try:
            connector = FACTORIES[name](section, base)
            outcome["observations"] = connector.collect()
            outcome["warnings"] = connector.warnings
        except Exception as e:  # noqa: BLE001 -- one connector failing must not stop the others
            outcome["error"] = e

    # A daemon thread, so a connector stuck past its timeout can't keep the process alive.
    thread = threading.Thread(target=work, name=f"orbis-connect-{name}", daemon=True)
    thread.start()
    thread.join(timeout)

    if thread.is_alive():
        result = ConnectorResult(name, ERROR, error=f"timed out after {timeout}s")
        log.error("%s: ERROR %s", name, result.error)
    elif "error" in outcome:
        e = outcome["error"]
        result = ConnectorResult(name, ERROR, error=f"{type(e).__name__}: {e}")
        log.error("%s: ERROR %s", name, result.error)
        log.debug("%s: traceback", name, exc_info=(type(e), e, e.__traceback__))
    else:
        result = ConnectorResult(name, SUCCESS, outcome["observations"], list(outcome["warnings"]))
        if not result.observations:
            result.warnings.append("collected no observations")
        if result.warnings:
            result.status = WARNING
    result.duration_seconds = round(time.monotonic() - start, 3)
    return result


def load_observations(path: Path) -> list[Observation]:
    return [
        Observation(**{**o, "observed_at": datetime.fromisoformat(o["observed_at"])})
        for o in json.loads(path.read_text())
    ]


# --- redaction & logging ------------------------------------------------------------

class Redactor:
    """Scrubs credential env vars, credentials connectors registered, and token-shaped strings."""

    def __init__(self, env: dict[str, str] | None = None):
        env = os.environ if env is None else env
        self._env_values = {env[v] for v in SECRET_ENV_VARS if len(env.get(v) or "") >= 8}

    def __call__(self, text: str) -> str:
        # read the registry on every call: connectors register credentials as they obtain them
        for value in sorted(self._env_values | set(secrets.known()), key=len, reverse=True):
            text = text.replace(value, "[REDACTED]")
        return CREDENTIAL_VALUE.sub("[REDACTED]", text)


class _RedactingFilter(logging.Filter):
    """Redacts the record itself, so every handler -- not just ours -- gets the clean text."""

    def __init__(self, redact: Redactor):
        super().__init__()
        self._redact = redact

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg, record.args = self._redact(record.getMessage()), ()
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = self._redact(record.exc_text)
        return True


class _RedactingFormatter(logging.Formatter):
    def __init__(self, redact: Redactor):
        super().__init__("%(levelname)s %(name)s: %(message)s")
        self._redact = redact

    def format(self, record: logging.LogRecord) -> str:
        return self._redact(super().format(record))


def _install_logging(verbose: bool, redact: Redactor) -> tuple[logging.Handler, logging.Filter]:
    # Our records are redacted at the source; the root handler's formatter
    # also redacts whatever third-party loggers emit.
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_RedactingFormatter(redact))
    logging.getLogger().addHandler(handler)
    redacting = _RedactingFilter(redact)
    log.addFilter(redacting)
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    for noisy in ("botocore", "boto3", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return handler, redacting


# --- output -------------------------------------------------------------------------

def _default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


class Writer:
    def __init__(self, root: Path, redact: Redactor):
        self.root, self.redact, self.written = root, redact, []

    def dumps(self, data: Any) -> str:
        return self.redact(json.dumps(data, indent=2, default=_default) + "\n")

    def json(self, rel: str, data: Any) -> None:
        self.text(rel, self.dumps(data))

    def text(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.redact(text))
        self.written.append(path)
        log.debug("wrote %s", path)

    def read(self, rel: str) -> Any:
        path = self.root / rel
        return json.loads(path.read_text()) if path.is_file() else None

    def remove(self, rel: str) -> None:
        path = self.root / rel
        if path.exists():
            path.unlink()
            log.debug("removed stale %s", path)


def diff_graphs(previous: dict | None, entities: list[dict], relationships: list[dict]) -> dict[str, Any]:
    """What changed since the graph previously in the output directory. All inputs as JSON-ready dicts."""
    if previous is None:
        return {"previous_generated_at": None, "entities": None, "relationships": None}

    def compare(old: list[dict], new: list[dict], label) -> dict[str, list]:
        strip = lambda items: {i["id"]: {k: v for k, v in i.items() if k not in UNTRACKED_FIELDS} for i in items}
        before, after = strip(old), strip(new)
        changed = sorted(k for k in before.keys() & after.keys() if before[k] != after[k])
        return {
            "added": [label(after[k]) for k in sorted(after.keys() - before.keys())],
            "removed": [label(before[k]) for k in sorted(before.keys() - after.keys())],
            "changed": [{**label(after[k]), "fields": sorted(f for f in after[k] if before[k].get(f) != after[k][f])}
                        for k in changed],
        }

    return {
        "previous_generated_at": previous["generated_at"],
        "entities": compare(previous["entities"], entities,
                            lambda e: {"id": e["id"], "name": e["name"], "type": e["type"]}),
        "relationships": compare(previous["relationships"], relationships, lambda r: {
            "id": r["id"], "relationship_type": r["relationship_type"],
            "source_entity": r["source_entity"], "target_entity": r["target_entity"], "source": r["source"]}),
    }


def summarize(results: list[ConnectorResult], graph: ConnectResult | None, graph_errors: list[str],
              generated_at: str, diff: dict[str, Any] | None) -> dict[str, Any]:
    failed = [r.name for r in results if r.status == ERROR]
    status = "INVALID" if graph is None else "INCOMPLETE" if failed else "COMPLETE"
    g = graph.graph if graph else nx.MultiDiGraph()
    changes = None
    if diff and diff["entities"] is not None:
        changes = {kind: {k: len(v) for k, v in diff[kind].items()} for kind in ("entities", "relationships")}
    return {
        "generated_at": generated_at,
        "status": status,
        "complete": status == "COMPLETE",
        "failed_connectors": failed,
        "connectors": [
            {"name": r.name, "status": r.status, "observations": len(r.observations), "reused": r.reused,
             "warnings": r.warnings, "error": r.error, "duration_seconds": r.duration_seconds}
            for r in results
        ],
        "graph": {
            "valid": graph is not None,
            "errors": graph_errors,
            "entities": g.number_of_nodes(),
            "relationships": g.number_of_edges(),
            "entities_by_type": dict(sorted(Counter(str(d["type"]) for _, d in g.nodes(data=True)).items())),
            "relationships_by_type": dict(sorted(
                Counter(str(d["relationship_type"]) for _, _, d in g.edges(data=True)).items())),
        },
        "changes_since_previous_run": changes,
        "candidate_matches": [asdict(c) for c in graph.candidates] if graph else [],
        "unresolved_references": [
            {"source": u.observation.source, "external_id": u.observation.external_id, "reference": u.reference}
            for u in graph.unresolved
        ] if graph else [],
    }


def summary_text(summary: dict[str, Any]) -> str:
    lines = [f"Orbis connect summary -- {summary['generated_at']}", f"Graph: {summary['status']}"]
    if summary["failed_connectors"]:
        lines.append(f"  incomplete: {', '.join(summary['failed_connectors'])} failed")
    lines.append("")
    for c in summary["connectors"]:
        detail = c["error"] or "; ".join([f"{c['observations']} observations", *c["warnings"]])
        lines.append(f"  {c['name']:<10} {c['status']:<8} {detail}")
    g = summary["graph"]
    lines += ["", f"Entities: {g['entities']}  Relationships: {g['relationships']}"]
    lines += [f"  error: {e}" for e in g["errors"]]
    changes = summary["changes_since_previous_run"]
    if changes is None:
        lines.append("Changes since previous run: none to compare (first run in this output directory)")
    else:
        lines.append("Changes since previous run: " + "; ".join(
            f"{kind} +{c['added']} -{c['removed']} ~{c['changed']}" for kind, c in changes.items()))
    lines += [f"Candidate matches (kept separate, review): {len(summary['candidate_matches'])}",
              f"Unresolved references: {len(summary['unresolved_references'])}"]
    return "\n".join(lines) + "\n"


# --- main ---------------------------------------------------------------------------

def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="orbis-connect",
        description="Collect infrastructure observations, resolve them into one graph, validate and write it.",
        epilog="Credentials come from the environment only: the AWS credential chain and GITHUB_TOKEN.",
    )
    parser.add_argument("--config", required=True, type=Path, help="path to the YAML config")
    parser.add_argument("--connector", choices=[*CONNECTOR_NAMES, "all"], default="all",
                        help="which connector to run (default: all enabled in the config)")
    parser.add_argument("--output", type=Path,
                        help=f"output directory (default: the config's `output`, else ./{DEFAULT_OUTPUT})")
    parser.add_argument("--incremental", action="store_true",
                        help="reuse the previous run's observations for enabled connectors not run this time")
    parser.add_argument("--verbose", action="store_true", help="debug logging")
    parser.add_argument("--dry-run", action="store_true",
                        help="validate the config and show what would run; call no APIs, write nothing")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    redact = Redactor()
    handler, redacting = _install_logging(args.verbose, redact)
    try:
        return _run(args, redact)
    finally:
        logging.getLogger().removeHandler(handler)
        log.removeFilter(redacting)


def _run(args: argparse.Namespace, redact: Redactor) -> int:
    try:
        config = load_config(args.config)
        names = selected_connectors(config, args.connector)
    except ConfigError as e:
        log.error("invalid config %s:\n%s", args.config, e)
        return 2

    base = args.config.resolve().parent
    output = args.output or (base / config["output"] if "output" in config else Path(DEFAULT_OUTPUT))
    writer = Writer(output, redact)

    if args.dry_run:
        print(redact(_plan(config, names, base, output, args.incremental)))
        return 0

    results = [run_connector(n, config["connectors"][n], base) for n in names]
    if args.incremental:
        results += _reuse(output, [n for n in enabled_connectors(config) if n not in names])
    observations = [o for r in results for o in r.observations]

    graph: ConnectResult | None = None
    graph_errors: list[str] = []
    try:
        graph = run_connect(observations)
    except GraphValidationError as e:
        graph_errors = e.errors
        log.error("graph failed validation: %d errors", len(e.errors))

    if graph is not None:
        sources = {r.name: {o.source for o in r.observations} for r in results}
        for r in results:
            n = sum(1 for u in graph.unresolved if u.observation.source in sources[r.name])
            if n and r.status == SUCCESS:
                r.status = WARNING
            if n:
                r.warnings.append(f"{n} unresolved references")

    for r in results:
        if r.status != ERROR:
            log.info("%s: %s (%d observations)", r.name, r.status, len(r.observations))

    generated_at = datetime.now(UTC).isoformat()
    entities = relationships = None
    diff = None
    if graph is not None:
        entities = json.loads(writer.dumps([d for _, d in graph.graph.nodes(data=True)]))
        relationships = json.loads(writer.dumps([d for _, _, d in graph.graph.edges(data=True)]))
        diff = diff_graphs(_previous_graph(writer), entities, relationships)
    summary = summarize(results, graph, graph_errors, generated_at, diff)
    write_outputs(writer, results, graph, summary, diff, entities, relationships)
    print(redact(summary_text(summary)), end="")
    log.info("graph %s; output in %s", summary["status"], output)
    return 0 if summary["status"] == "COMPLETE" else 1


def _reuse(output: Path, names: list[str]) -> list[ConnectorResult]:
    results = []
    for name in names:
        path = output / "observations" / f"{name}.json"
        if not path.is_file():
            log.warning("%s: --incremental, but no previous observations to reuse in %s", name, path)
            continue
        observations = load_observations(path)
        observed = max((o.observed_at for o in observations), default=None)
        results.append(ConnectorResult(name, WARNING, observations, reused=True, warnings=[
            f"not run; reused {len(observations)} observations from the previous run"
            + (f" (observed {observed.isoformat()})" if observed else "")]))
        log.info("%s: reused %d observations from %s", name, len(observations), path)
    return results


def _previous_graph(writer: Writer) -> dict | None:
    system, entities, relationships = (writer.read(rel) for rel in GRAPH_FILES)
    if system is None or entities is None or relationships is None:
        return None
    return {"generated_at": system.get("generated_at"), "entities": entities, "relationships": relationships}


def write_outputs(w: Writer, results: list[ConnectorResult], graph: ConnectResult | None,
                  summary: dict[str, Any], diff: dict[str, Any] | None,
                  entities: list[dict] | None = None, relationships: list[dict] | None = None) -> None:
    by_name = {r.name: r for r in results}
    for name in CONNECTOR_NAMES:
        r = by_name.get(name)
        if r is not None and r.status != ERROR:
            w.json(f"observations/{name}.json", [asdict(o) for o in r.observations])
        else:
            w.remove(f"observations/{name}.json")

    if graph is not None:
        g = graph.graph
        w.json("graph/system_graph.json", {
            "generated_at": summary["generated_at"],
            "complete": summary["complete"],
            "failed_connectors": summary["failed_connectors"],
            # endpoints under their own names, so they don't overwrite a relationship's `source`
            "graph": nx.node_link_data(g, edges="edges", source="source_entity", target="target_entity"),
        })
        w.json("graph/entities.json", [d for _, d in g.nodes(data=True)])
        w.json("graph/relationships.json", [d for _, _, d in g.edges(data=True)])
        w.json("reports/diff.json", diff)
        w.text(EXPLORER, render_explorer(explorer_payload(summary, entities, relationships)))
    else:
        for rel in (*GRAPH_FILES, "reports/diff.json", EXPLORER):
            w.remove(rel)

    w.json("reports/summary.json", summary)
    w.text("reports/summary.txt", summary_text(summary))


def _plan(config: dict[str, Any], names: list[str], base: Path, output: Path, incremental: bool) -> str:
    lines = ["Config OK. Dry run: no APIs called, nothing written.", "Would run:"]
    for name in names:
        section = config["connectors"][name]
        timeout = section.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
        if name == "aws":
            regions = ", ".join(section["regions"]) if "regions" in section else "every enabled region"
            accounts = section.get("accounts")
            scope = "the credentials' own account"
            if accounts:
                parts = ([f"{len(accounts.get('ids', []))} listed"] if accounts.get("ids") else []) + \
                        (["every ACTIVE account in the organization"] if accounts.get("organization") else [])
                scope = f"{' + '.join(parts)} via role {accounts['role_name']}"
            lines.append(f"  aws        accounts: {scope}; regions: {regions}; "
                         f"credentials: standard AWS credential chain; timeout {timeout}s")
        elif name == "terraform":
            repository = section.get("repository_url", "not linked")
            for entry in _root_entries(section) if "roots" in section else [section]:
                root = (base / entry["root"]).resolve()
                state = entry.get("state") or (
                    "terraform.tfstate" if (root / "terraform.tfstate").is_file() else "none (config only)")
                if "state_profile" in entry:
                    state += f" (AWS profile {entry['state_profile']})"
                lines.append(f"  terraform  root: {root} ({'exists' if root.is_dir() else 'NOT FOUND'}); "
                             f"state: {state}; repository: {repository}; timeout {timeout}s")
        elif name == "github":
            token = "set" if os.environ.get("GITHUB_TOKEN") else "NOT SET"
            repos = ", ".join(section["repositories"]) if section.get("repositories") else "every repo"
            lines.append(f"  github     owner: {section['owner']}; repos: {repos}; api: {section.get('api_url', 'github.com')}; "
                         f"codeowners: {section.get('include_codeowners', False)}; GITHUB_TOKEN: {token}; "
                         f"timeout {timeout}s")
        elif name == "twin":
            root = (base / section["root"]).resolve()
            lines.append(f"  twin       root: {root} ({'exists' if root.is_dir() else 'NOT FOUND'}); "
                         f"repository: {section.get('repository_url', 'not linked')}; timeout {timeout}s")
    if incremental:
        reused = [n for n in enabled_connectors(config) if n not in names]
        lines.append(f"Would reuse previous observations for: {', '.join(reused) or 'nothing'}")
    lines.append(f"Would write to: {output}")
    return "\n".join(lines)


if __name__ == "__main__":
    sys.exit(main())
