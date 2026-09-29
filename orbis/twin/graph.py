"""
Stages 5-7 of the repo-to-twin pipeline: fusing static structure + declared
IaC config into one graph, and persisting it.

MVP note (documented per NEXT_STEPS.md): the plan recommends LadybugDB
(the maintained Kuzu fork) for production. For the MVP we use networkx --
in-memory, zero-setup, fully sufficient for a demo-sized repo, and the
node/edge schema below is designed to translate directly into a property
graph DB's Cypher schema later without a redesign. Swapping the backend
is a persistence-layer change, not a data-model change.

Node kinds: 'service' | 'code_module' | 'datastore' | 'external'
Edge kinds: 'depends_on' (declared, from IaC) | 'calls' (inferred, from code)
Every node/edge carries `source` and `confidence` per the plan's provenance
requirement (Area 2G): declared config is HIGH confidence; a name-based
code call edge is MEDIUM (tree-sitter can't resolve dynamic dispatch).
"""
from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import networkx as nx

from orbis.twin.iac_parse import ServiceConfig, detect_serving_engine, parse_iac_file
from orbis.twin.repo_scan import RepoInventory, scan_repo
from orbis.twin.ts_extract import FileStructure, extract_file

# Calls to these names are almost always the LLM inference boundary --
# this is what lets the twin route a node to the LLM-serving simulator
# rather than a generic queueing model, and what seeds the workload
# fingerprint's "this is an inference workload" prior.
LLM_CALL_MARKERS = {
    "create", "completions", "chat", "generate", "invoke", "stream",
}

DB_CALL_MARKERS = {"query", "execute", "find", "insert", "save", "commit"}


def build_twin(repo_root: str | Path) -> nx.MultiDiGraph:
    inv: RepoInventory = scan_repo(repo_root)
    g = nx.MultiDiGraph()

    # --- structure layer: one node per code module, with its extracted
    # definitions/calls attached as attributes -----------------------------
    file_structures: dict[str, FileStructure] = {}
    for f in inv.by_kind("code"):
        fs = extract_file(f.path, f.rel_path, f.language)
        if fs is None:
            continue
        file_structures[f.rel_path] = fs

        has_llm_call = any(c.callee_name in LLM_CALL_MARKERS for c in fs.calls)
        has_db_call = any(c.callee_name in DB_CALL_MARKERS for c in fs.calls)

        g.add_node(
            f.rel_path,
            kind="code_module",
            language=fs.language,
            n_definitions=len(fs.definitions),
            n_calls=len(fs.calls),
            role_hint=("llm_client" if has_llm_call else
                       "datastore_client" if has_db_call else "generic"),
            source="static",
            confidence="high",  # file content itself is ground truth
            sha256=next((sf.sha256 for sf in inv.files if sf.rel_path == f.rel_path), None),
        )

    # --- behavior/declared-config layer: one node per IaC-declared service
    service_nodes: dict[str, ServiceConfig] = {}
    for f in inv.by_kind("iac") + inv.by_kind("k8s"):
        for cfg in parse_iac_file(f):
            engine = detect_serving_engine(cfg.image or cfg.base_image)
            key = f"service::{cfg.name}"
            service_nodes[key] = cfg
            g.add_node(
                key,
                kind="service",
                image=cfg.image or cfg.base_image,
                replicas=cfg.replicas,
                gpu_count=cfg.gpu_count,
                cpu_limit=cfg.cpu_limit,
                memory_limit=cfg.memory_limit,
                serving_engine=engine,
                is_inference_node=engine is not None,
                ports=cfg.ports,
                source=cfg.source,
                confidence="high",  # declared config, not inferred
            )
            for dep in cfg.depends_on:
                dep_key = f"service::{dep}"
                g.add_edge(key, dep_key, kind="depends_on", source="iac", confidence="high")

    # --- cross-link service -> service via env vars that name another
    # service (e.g. LLM_ENDPOINT=http://inference-svc:8000). This is the
    # single highest-value edge in the graph for the inference use case:
    # it is what tells the twin "the API depends on the inference backend"
    # without requiring precise cross-repo call resolution. -----------------
    for skey, cfg in service_nodes.items():
        for env_val in cfg.env.values():
            for other_key, other_cfg in service_nodes.items():
                if other_key == skey:
                    continue
                if other_cfg.name and other_cfg.name in env_val:
                    g.add_edge(skey, other_key, kind="depends_on",
                               source="iac_env_ref", confidence="high")

    # --- cross-link code <-> declared service, by simple name matching ----
    # (the plan's documented approach: env-var names / entrypoint module
    # names / working-dir conventions link a Dockerfile to its code. This
    # is heuristic and MEDIUM confidence by design -- it is the piece most
    # worth upgrading with SCIP-level precision in phase 2.)
    for mod_path, fs in file_structures.items():
        mod_stem = Path(mod_path).stem
        for skey, cfg in service_nodes.items():
            svc_stem = (cfg.command or cfg.name or "").lower()
            if mod_stem.lower() in svc_stem or cfg.name.lower() in mod_path.lower():
                g.add_edge(skey, mod_path, kind="runs_code", source="heuristic", confidence="medium")

    return g


def summarize(g: nx.MultiDiGraph) -> str:
    lines = [f"Twin graph: {g.number_of_nodes()} nodes, {g.number_of_edges()} edges"]
    for kind in ("service", "code_module"):
        nodes = [n for n, d in g.nodes(data=True) if d.get("kind") == kind]
        lines.append(f"  {kind}: {len(nodes)}")
    inference_nodes = [n for n, d in g.nodes(data=True) if d.get("is_inference_node")]
    if inference_nodes:
        lines.append(f"  inference-serving nodes detected: {inference_nodes}")
    llm_client_nodes = [n for n, d in g.nodes(data=True) if d.get("role_hint") == "llm_client"]
    if llm_client_nodes:
        lines.append(f"  LLM-client code modules: {llm_client_nodes}")
    return "\n".join(lines)


def to_json(g: nx.MultiDiGraph) -> str:
    data = nx.node_link_data(g, edges="edges")
    return json.dumps(data, indent=2, default=str)


if __name__ == "__main__":
    import sys
    root = sys.argv[1] if len(sys.argv) > 1 else "."
    g = build_twin(root)
    print(summarize(g))
    print()
    print("--- edges ---")
    for u, v, d in g.edges(data=True):
        print(f"  {u}  --[{d['kind']}]-->  {v}   (confidence={d['confidence']})")
