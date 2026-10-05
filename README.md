# Orbis MVP

> **Start with [`NEXT_STEPS.md`](NEXT_STEPS.md)**: the current build (the platform, Stages 1–4), how to run it
> (`demo/platform/start.sh`), what's known to be weak, and the plan for Stages 5–9. The rest of this file describes
> the first prototype (`demo/run_demo.py`).

A working, end-to-end slice of Orbis: submit a repo, get a twin, get a
workload fingerprint, get a configuration recommendation with an honest
confidence level -- including the refusal case, which is the single most
important behavior in the whole product.

## Run it

```bash
pip install -r requirements.txt
python3 demo/run_demo.py
```

This will:
1. Build a twin from `demo/sample_repo` (a small FastAPI service that
   looks up an order in Postgres, then calls a vLLM-served Llama-3-70B
   backend -- a realistic RAG-style support-agent app).
2. Print the dependency graph it found, including the `depends_on` edge
   from the API to the inference service (derived from the `LLM_ENDPOINT`
   env var literally naming the target service in the k8s manifest).
3. Synthesize a workload fingerprint (this repo has no traffic history
   yet, so it's archetype-matched and explicitly labeled `T0_prior`).
4. Run a real Optuna multi-objective search over GPU type/count,
   quantization, and batch size, and recommend the cheapest config that
   meets the latency SLO.
5. Ask a second, deliberately out-of-scope question (a 405B model on the
   same fleet) and show Orbis **refuse to answer**, with the specific
   experiment that would resolve it.
6. Write `demo/orbis_report.html` -- a static, shareable report of all of
   the above.

Run the tests: `python3 -m pytest tests/ -v` (9 tests, all real assertions
against the actual pipeline, not smoke tests).

## What's real here, and what's a documented stand-in

Being direct about this matters more than it costs -- see `ORBIS_PLAN.md`
Area 4 for why "confidence, honestly labeled" is the whole point of the
product.

| Component | Status |
|---|---|
| `twin/repo_scan.py` | **Real.** Hashes and classifies every file in a repo. |
| `twin/ts_extract.py` | **Real.** Actual tree-sitter parsing (Python) -- finds classes, methods, imports, and call sites, including resolving `client.chat.completions.create()` down to the `create` callee name. |
| `twin/iac_parse.py` | **Real.** Parses real Dockerfiles, docker-compose, and Kubernetes manifests. Detects vLLM/SGLang/Triton/TGI/TensorRT-LLM base images automatically. |
| `twin/graph.py` | **Real.** Fuses static code structure + declared IaC config into one graph, including the env-var-reference cross-link (`LLM_ENDPOINT=http://inference-svc:8000` &rarr; a `depends_on` edge) -- this is the single highest-value edge in the whole graph. |
| `fingerprint/fit.py` | **Real.** Actual scipy distribution fitting (KS-test model selection among Exponential/Gamma/Weibull for arrivals; log-normal for token sizes). |
| `fingerprint/archetypes.py` | **Real fitting, documented priors.** The archetype parameters (median tokens, CV) are taken from the published trace papers cited in `ORBIS_PLAN.md` Area 1B (Azure/Splitwise, BurstGPT, TraceLab) -- they are not measurements of this demo repo, and are labeled as such everywhere they're used. |
| `sim/queueing.py` | **Real.** Actual M/M/c (Erlang C) and M/G/1 (Pollaczek-Khinchine) formulas. |
| `sim/llm_serving.py` | **Documented analytical stand-in, not real Vidur.** This sandbox has no GPU, so Vidur (which requires a real hardware profiling pass) cannot run here. This module implements the same *direction* of every real effect -- prefill is compute-bound, decode is memory-bound, quantization trades speed for quality per the cited Red Hat/IST Austria study -- using a roofline-style calculation. **Every value it returns is tagged `confidence='LOW_analytical_stub'`** specifically so the confidence layer won't let it pass as calibrated. See the module docstring for exactly what to replace with a real Vidur call. |
| `decision/search.py` | **Real.** Actual Optuna NSGA-II multi-objective search, with real hard-pruning on VRAM feasibility (tested in `tests/test_orbis.py`). |
| `decision/confidence.py` | **Real.** Direct implementation of split conformal prediction (same algorithm MAPIE implements for a pre-fit estimator) plus the support-envelope refusal check. This is not a mock -- the refusal in the demo is the code actually deciding it doesn't have grounds to answer. |
| `orchestrator/explain.py` | **Template, not an LLM call.** No LLM API credentials are wired into this sandbox. This renders the exact same structured data an LLM prompt would receive; swapping in a real model call changes this one function, not the pipeline. |
| `orchestrator/report.py` | **Real.** Generates the static HTML report from the actual run data. |

## Architecture

```
repo ──► twin/repo_scan.py ──► twin/ts_extract.py ─┐
      └► twin/iac_parse.py ─────────────────────────┤
                                                     ▼
                                            twin/graph.py (the twin)
                                                     │
                    fingerprint/archetypes.py ───────┤
                    fingerprint/fit.py               │
                                                     ▼
                          decision/search.py (Optuna, over sim/llm_serving.py)
                                                     │
                                                     ▼
                          decision/confidence.py (conformal + envelope refusal)
                                                     │
                                                     ▼
                 orchestrator/pipeline.py ──► orchestrator/explain.py / report.py
```

Every arrow is a real function call in this repo. Nothing is wired up as
a mock that merely *looks* connected.

See `NEXT_STEPS.md` for the prioritized list of what to build next.

## Orbis connect

`./orbis-connect` builds a read-only graph of your infrastructure from AWS,
Terraform and GitHub. See [`orbis/connect/README.md`](orbis/connect/README.md)
for configuration, required permissions, and how to add a connector.
