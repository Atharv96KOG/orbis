# Orbis: where the build stands, and what comes next

This is the handoff document. Read it top to bottom once. It covers:

- what runs today (every stage, from repository Discovery to Drift watch)
- how to run it
- what each stage does and why it was built that way
- what is known to be weak
- how Stages 5–9 should be built on top

`IMPLEMENTATION_PLAN.md` is the original design. Where this file disagrees with it, this file is newer.
`orbis/platform/README.md` is the operator's guide to the platform (configuration, deploy, API).

---

## 0b. Update: Discovery reads the customer's repositories (2026-10-26)

Orbis no longer depends on local checkouts, zipped sources, a per-demo start script or synthetic data. The flow is the
product's own: create a project, connect its repositories read-only, run Discovery, read the System Graph.

- **Repository sources** (`orbis/platform/sources.py`, migration 0009): several per project, each the Orbis GitHub App
  (read-only enforced), an access token for any HTTPS git host (sealed; refused where the host says it can write,
  otherwise marked unverified), or nothing for a public repository. Only `git ls-remote` and `git fetch` ever reach a
  remote. Zip upload is gone.
- **The Discovered run** pins `repo:<source>@<commit>` per repository, fetches each into a directory named after it,
  scans them all (each repository its own service boundary: every finding's path starts with it), and builds the
  **System Graph** from the same files (`orbis/platform/system_graph.py`): the repository connector
  (`orbis/connect/connectors/repository.py`, which replaces the twin: repositories, components, compose and Kubernetes
  workloads, declared edges with file:line) plus a Terraform connector per root module found
  (`terraform.find_roots`). The graph is the run's `graph.json`; the page and `GET /api/projects/<id>/graph` read it.
- **Evidence only.** Removed: Helm/Kubernetes settings hung on "the graph's one EKS cluster", services that "run" a code
  module because their names resemble each other, `depends_on` from a substring of an env value, and call sites falling
  back to an arbitrary repository. Each holder is now the entity whose file and line hold the finding.
- **`orbis-serve`** migrates and serves; it no longer takes `--config`, `--repo` or `--evidence`. `ORBIS_GRAPH_DIR`,
  `ORBIS_GRAPH_VIEW`, `ORBIS_GRAPH_HIDE_ROOTS` and `ORBIS_PROJECT` are gone (the page takes `?project=<id>`).
- **Removed as obsolete:** `demo/` (start.sh, the Aetherion and other synthetic data, sample repos; the one sample
  the tests use moved to `tests/fixtures/repositories`), the first prototype (`orbis/sim`, `orbis/decision`,
  `orbis/orchestrator`, `orbis/fingerprint/fit.py`, `orbis/twin`), the stub GPU-rental measurement and its
  `/registration/measure` route, Registered's `replay` mode (it read `tests/fixtures` from product code),
  `requirements.txt` (pyproject is the one list), and unused dependencies (optuna, simpy, dockerfile-parse). The
  archetype priors moved to `orbis/traffic/priors.py`.
- **UI:** a Repositories panel heads Discovery (connect, disconnect, read-only status), projects can be created and
  switched, Discovery runs from the page and the page reloads onto the new graph. Canary and Drift watch are shown.
  The narrated `#present` deck, the easter eggs, the "money leaking" ticker and the env-selected graph layouts are gone
  (Terraform infrastructure gets its view automatically). `explorer.js` is now `ui/js/*.js`, concatenated in order.
- **Known gaps:** Helm templates aren't rendered, so Helm-only workloads aren't in the graph; the detectors don't
  recognize calls made through an internal gateway client; OAuth is still a stub (run with `ORBIS_AUTH=local`).

## 0a. Update: Stages 5-8 are built

Stage 5 (Registered, a plan and a quote), Stage 6 (Simulated, Vidur), the constraints panel, **Stage 7 (Canary)** and
**Stage 8 (Drift watch)** now exist. The design, the thresholds and the honest limits of 7 and 8 are in
[`docs/CANARY_AND_DRIFT.md`](docs/CANARY_AND_DRIFT.md). In short:

- **Canary** emits the manifest (Orbis never deploys), grades Vidur's prediction against what the customer measured with
  whole-bucket hold-out and split conformal intervals, awards T2 in exactly one function (`orbis/canary/calibrate.py`,
  guarded by a test), and writes an IPMVP-style saving with a lower-bound floor. `python -m orbis.canary.replay` is the tool
  that produces real measurements from a rented GPU on the same trace Vidur simulated.
- **Drift watch** compares new traffic with the *stored* baseline using effect sizes against noise floors measured from the
  baseline itself, then re-runs the cheap simulator and alerts only when the decision would change. Material drift takes T2 back.

Still open from this work: quality on mirrored requests, live log tailing and admin-API re-pulls for the watch, model-release
watching, email delivery, and a real registration run (Stage 5 is still a plan) to give Stage 6 something measured to calibrate on.

---

## 0. Status

**Flag: GREEN for building Stages 5+ on this base. Not yet a production claim on real customer money**: see "Hardening still owed" in §5.

Stages 1–4 run end to end on live prices. A final review covered all four stages plus quality, platform and UI, and found 26 real defects. All 26 are fixed, and each has a regression test. 732 tests pass with Semgrep on PATH, and ruff is clean.

| Area | Verdict | Why |
|---|---|---|
| Stage 1 Scan | Solid | Detection eval: 100% on 13 fixture repos. Malformed evidence never fails a run. Prompt text and comments are never read as evidence |
| Stage 2 Fingerprint | Solid | Volumes deduped across sources and scaled over the export's true window. Too little data gives no number, never an invented one |
| Stage 3 Breakeven | Solid | The verdict can't contradict its interval. Unpriceable or negligible savings never open the gate |
| Stage 4 Shortlist and Lock | Solid | Candidate ids are unique per workload, so a lock signs exactly what was picked. Multi-GPU instances are found per config |
| Quality | Usable, with a caveat | The benchmark verdict is a proxy. The spot check stores verdicts only, honors withdrawn consent, and flags a non-neutral judge |
| Validation on real data | **Missing** | Every number so far is from fixtures and public prices. See Hardening item 1 |

**Fixed in the final review.**

- **Stage 1:**
  - Regional Vertex hosts (`us-central1-aiplatform...`) were missed.
  - Prompt wording or commented-out args became "definite" usage.
  - One pass over `tool_calls` was read as an agent.
  - A quadratic regex slowed large functions.
  - Malformed OTel, egress, aliases or allocation evidence crashed Discovered.
  - A non-Terraform `plan.json` crashed the scan.
  - Credentials embedded in a base URL were stored.
- **Stage 2:**
  - An export plus an admin pull was double counted.
  - Volume was scaled over active days only.
  - CSV buckets were capped at 1 day, so weekly rollups read as 7× too much.
  - Batch share was never measured for Anthropic.
  - Non-streamed LiteLLM calls were tagged as streaming.
  - Duplicate log uploads were double counted.
  - One request was extrapolated to a monthly volume.
  - Compact dates were read as epoch seconds.
  - Bad OTel numbers failed the run.
- **Stages 3–4:**
  - Candidate ids collided across workloads, so a lock could sign the wrong decision.
  - The cheapest 1-GPU instance hid the 8-GPU one, so TP>1 never fit and GCP/TPU couldn't place large models.
  - An all-NaN interval and a negligible saving both opened the gate.
  - Neocloud price volatility was applied to hyperscaler list prices.
- **Quality:**
  - The judge's free-text reason, which quotes prompts, was stored.
  - Withdrawing the sample prompts didn't stop a queued check.
  - Wrong OpenRouter ids for Claude 3.x, Gemini 2.0, Nova and Bedrock Llama.
  - "Neutral judge" was claimed even for a same-vendor judge.
  - A failed re-check hid an earlier measurement.
  - Benchmark links weren't limited to https.


---

## 1. Run it

```bash
python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]' semgrep
PATH=$PWD/.venv/bin:$PATH python -m pytest -q   # the full suite; without semgrep on PATH, some tests skip
.venv/bin/ruff check orbis tests
export ORBIS_CREDENTIAL_KEYS="$(python -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())")"
./orbis-serve                                   # http://127.0.0.1:8008
```

- **In the page:** create a project, connect its repositories (Phases → Discovery → Repositories), run Discovery. Then
  upload traffic evidence (usage exports, gateway logs) and run the phases after it.
- **Prices:** `python -m orbis.platform.pricing refresh` loads them from the network (the Breakeven gate needs them).
- **State:** lives in `orbis-data/`, which git ignores. Keep `ORBIS_CREDENTIAL_KEYS`: stored tokens open only with it.
- **Views:** Graph, List and Phases. Add `#view=phases` to the URL to open Phases directly.
- **Quality check:** the opt-in check needs an OpenRouter key. Paste it in the Shortlisted phase: it is stored encrypted, never logged. The check also needs `eval_samples` evidence, which is the customer's own sample prompts as JSONL.

---

## 2. Repository map

| Path | What | Status |
|---|---|---|
| `orbis/platform/` | FastAPI app and stage state machine. Also: SQLAlchemy models, Alembic migrations, job queue, provenance `Value`, credentials, evidence, price snapshots, one module per stage | **Live** |
| `orbis/detect/` | Stage 1 code scan: manifests, Semgrep ruleset, config/IaC, model resolution, self-hosted engines, usage detection (`usage.py`), Terraform JSON (`tfjson.py`) | **Live** |
| `orbis/runtime/` | Stage 1 runtime layer: OTel, DNS and egress logs parsed and reconciled against the code | **Live** |
| `orbis/traffic/` | Stage 2: gateway, usage-export, OTel GenAI and admin-API parsers; arrival fits; fingerprints | **Live** |
| `orbis/catalog/` | Prices (sources, seeds, reconciliation), GPUs, open models, benchmarks, LMArena prior, provider data terms | **Live** |
| `orbis/economics/` | Stages 3–4 math: throughput roofline, workload, TCO bills, Monte Carlo, breakeven, ILP allocation, shortlist, usage rules | **Live** |
| `orbis/connect/` | The System Graph library (repository, Terraform, AWS, GitHub connectors; identity and relationship resolution), the `orbis-connect` command, and the web UI (`connect/ui/`) | **Live** |
| `orbis/traffic/priors.py` | Published workload priors (Azure/Splitwise, BurstGPT, TraceLab) that fill T0 gaps in Stage 2 | **Live** |

Every stage module in `orbis/platform/` follows the same shape:

- a `@stages.preparer` that fixes the run's inputs (evidence ids, price snapshot ids, upstream runs)
- a `@stages.executor` that writes artifacts and headline `Value`s
- `register_routes` for its API

Stages 5–9 should copy this shape.

---

## 3. Rules every stage obeys (do not break these)

1. **No bare numbers.** Every stored headline is a provenance `Value`, which carries:
   - the amount and unit
   - its source and when it was retrieved
   - the method: measured, estimated, prior, extracted or derived
   - the tier: `T0_prior`, `T1_profiled` or `T2_calibrated`

   `derive()` gives a result the weakest tier and the oldest date of its inputs.
2. **Nothing says T2 yet.** No code path assigns `T2_calibrated`. Only a completed canary (Stage 7) with a held-out predicted-vs-measured comparison may assign it.
3. **Measure > estimate > prior.** Every gap filled by a prior is labeled `T0`. A route with no traffic has volume `None`: it never gets an invented number.
4. **Reproducible runs.** A run pins its inputs when it is created:
   - the commit SHA
   - `evidence:<id>` and `price:<id>` snapshot ids
   - upstream run ids
   - params
   - the code version (`orbis/platform/version.py`; a dirty checkout adds a hash of the source)

   Re-running a stage marks everything downstream stale. The UI still shows the stale result, with a banner.
5. **Gates are mechanical.**
   - Shortlisted is gated on ROI-assessed's verdict. While that verdict says "stay on the API" or lacks evidence, starting Shortlisted needs `params.override_reason`, and the run records it.
   - Locked needs `params.candidate_id` from the current shortlist.
6. **Read-only, never execute customer code.**
   - The GitHub App refuses tokens with more than read scope.
   - Scans run on a fresh clone with nothing executed.
   - Evidence is uploaded, never pulled with write credentials.
7. **Detection proposes, a human confirms.** Confirm and correct are both supported. Every correction is saved as a detector test case.
8. **Secrets.**
   - Credentials are encrypted at rest (`ORBIS_CREDENTIAL_KEYS`, rotation supported), and every use is audit-logged.
   - Quality checks store verdicts only, never prompt or response text.

---

## 4. Stages 1–4 as built

### Stage 1: Scan (Discovered)

**What it does.**

1. **Code layer.** It reads the repo and finds every frontier-API call site. The detectors:
   - dependency manifests
   - a versioned Semgrep ruleset
   - config and env
   - model-name resolution across files
   - self-hosted engines (vLLM, TGI and others)
   - Terraform plan/state JSON (destroyed resources skipped)
2. **Runtime layer** (`runtime.py`). It adds evidence uploaded from production:
   - OTel traces and service graphs
   - DNS logs (Route 53 Resolver, CoreDNS)
   - egress logs (Envoy, Squid)
   - a cost allocation
3. **Reconciliation.** It compares code and runtime per (service, provider) and reports:
   - "in code, no traffic" and "traffic, no code" as separate findings
   - frontier-calling services missing from the cost allocation
4. **Every edge labeled.** Each edge on the graph says which source it came from.

**Usage detection** (`orbis/detect/usage.py`). This is how each call is used: tool calling, agent loop, structured output, classification, retrieval, multi-turn, streaming/interactive, batch, vision, reasoning, embeddings.

- **Exact location.** The call is located in the syntax tree (tree-sitter for Python and JS/TS; a bracket-balanced window elsewhere).
- **Strength levels.** Each signal carries a strength:
  - *definite*: the call's own arguments or API
  - *strong*: the enclosing function
  - *likely*: the file or service
  - *measured*: from Stage 2 traffic (Batch API share, streamed share)
- **What may drive decisions.** Only measured, definite and strong signals may drive decisions (feature filters, latency targets). *Likely* signals only steer which benchmarks are read.
- **Prompt wording is never used.**
- **Where it shows:**
  - each call's "used as" label in the graph inspector and inference list
  - the Discovery card
  - Stage 2's "Used as" column
  - Stage 4's "How it's used" line

**Accuracy.** The detection eval scores 100% recall, precision and model resolution on 13 labeled fixture repos (3 negative).

**Caveats.**
- **Cross-file resolution is name-based.** It does not use SCIP, so dynamic dispatch can fool it.
- **Small fixture set.** It is far from the plan's 50 open-source repos. The eval number is on fixtures we wrote.
- **Usage detection is narrower outside Python and JS/TS.** Go, Java and others only get the bracket window.
- **No confirm UI on the Discovered phase panel yet.** The API exists.

### Stage 2: Traffic fingerprint (Profiled)

**What it does.**

1. **Parsing.** It parses three kinds of source:
   - gateway logs: LiteLLM, Helicone, Portkey, Langfuse
   - OpenAI and Anthropic usage and cost exports, or their admin APIs with a read-only admin key
   - OTel GenAI spans, across every generation of attribute names, without double counting across sources
2. **Arrival fits.** For each window with ≥50 requests, it fits exponential, gamma, Weibull and log-normal, and the best AIC wins. There is no Poisson assumption. Burstiness is reported as the inter-arrival CV and the peak-to-mean ratio.
3. **Fingerprints.** It writes one fingerprint per route (provider, model, service where the source says so). The fingerprint holds:
   - volume, arrival shape, token-size distributions and latency
   - usage signals
   - a computed tier with reasons

**Tier rules.**
- **Earning T1.** A property is T1 only with enough samples: ≥200 requests for sizes, ≥500 for rates, ≥3 fitted windows for arrival shape, and enough days for volume.
- **Otherwise T0.** Anything filled from an archetype prior is T0.
- **A route's tier** is its weakest property. So a route measured only from a daily usage export is still T0, because arrivals and sizes are priors. That is intended.

**Caveats.**
- **Live log tailing isn't built.** The admin-API pulls are wired, but a gateway or OTel source is an uploaded file.
- **Raw samples are not re-sampled.** Stage 8 will need stored baseline samples; the raw evidence files are kept and can serve as them.

### Stage 3: Breakeven gate (ROI-assessed)

This is the costing report of the current setup, and the answer to *when does a switch make sense*.

**Bills.** Each option has a full-TCO bill, which the UI expands line by line:
- GPUs for average traffic, spare capacity for peaks, headroom, the N+1 replica, unused GPUs in whole instances
- egress and monitoring
- engineering FTE and on-call
- for owned hardware: power × PUE, colocation and depreciation

**Throughput** comes from an analytical roofline (`orbis/economics/throughput.py`): MoE, KV cache, quantization and TP. Queueing uses a Kingman burst factor.

**Ranges.**
- **Monte Carlo.** 2000 seeded, paired draws over the uncertain inputs: prices and their volatility, real throughput vs the estimate, safe utilization, headroom, FTE, depreciation.
- **Reported as P10–P50–P90**, labeled *pre-registration*. It is a forecast, not a measurement.

**Verdict.** Per route: save, stay on the API, or inconclusive. Alongside it:
- the cheapest experiment that would settle an inconclusive verdict
- a "when to switch" table: the volume at which each option breaks even
- the calculator spread: how naive calculators get it wrong
- a sensitivity view: which assumption moves the answer

**Stay on the API is a real answer.** The gate blocks Stage 4 when it is the verdict.

**Prices.**
- **Sources:**
  - frontier: LiteLLM and OpenRouter
  - neoclouds: Shadeform, the Vast.ai marketplace (median reliable listing per device and GPU count, no key), and RunPod pods (live stock per pod size, no key; spot bids with `ORBIS_RUNPOD_API_KEY`)
  - `GET /api/prices/gpu-market`: where to rent a device, every source side by side, machines free to rent now first
  - `ORBIS_PRICE_REFRESH_HOURS`: a scheduled refresh of every source
  - marketplace GPUs (Vast.ai, RunPod Community Cloud) are flagged as individual hosts, never "your infrastructure", and left out under `no_marketplace_hosts`, `data_in_own_account`, required certifications or zero retention
  - `GET /api/projects/{id}/backup-plan`: up to three backup providers for the sized deployment's GPU, free to rent first, plus a SkyPilot service file that starts on the first with free machines
  - Kubernetes output: KEDA queue-length autoscaling (can scale to zero), Prometheus scrape annotations, GPU tolerations, and a Karpenter NodePool on AWS
  - hyperscalers: AWS and Azure retail, and GCP with `ORBIS_GCP_API_KEY`
  - per-provider endpoints: OpenRouter
  - dated seeds for serverless, TPU and purchase quotes
- **Reconciliation.** Each price is marked verified, single-source, conflict (never averaged) or contracted (the customer's own rate wins).
- **Assumptions.** Every assumption is visible and overridable (`PUT /assumptions`), and the lock records the effective set.

### Stage 4: Shortlist and Lock (Shortlisted, Locked)

These are the options: what to switch *to*, and committing to one.

**Candidate generation.**
1. **Workloads.** Routes are grouped by capability class (frontier, mid, small) into workloads.
2. **Candidate models.** Open models that are on par or better on objective benchmarks, cheapest to run first, at most 5. The models are tied to the frontier model they would replace.
3. **Ways to run them.** Each candidate is priced across:
   - managed per-token endpoints, including Bedrock, Vertex and Azure AI Foundry
   - rent: on-demand, autoscaled, spot, reserved 1y/3y
   - serverless
   - buy
   - hybrid
4. **Vendor-agnostic hardware.** NVIDIA, AMD, TPU, Trainium/Inferentia and Gaudi.
5. **Allocation.** A Mélange-style ILP (`scipy.optimize.milp`) allocates request-size buckets across GPU types.
6. **Narrowing.** The list is cut to at most 11 options plus "stay on the API":
   - the best per hyperscaler
   - the best per model
   - non-NVIDIA options vs the best dedicated

**Quality, per option.**
- **Primary: objective benchmarks.** Epoch AI's per-benchmark files (CC-BY) and the Berkeley Function-Calling Leaderboard (Apache-2.0). Each benchmark is tagged by capability, and the focus follows the workload: tool use for agents, long context only when p95 input ≥ 32k, and so on.
- **Verdicts:** better / on par / mixed / weaker / much weaker / not measured, by tolerance (±2 points or the stderr; the Epoch Capabilities Index needs overlapping CIs).
- **Citations** are in the Details panel.
- **Fallback:** the LMArena blind-preference prior.
- **Opt-in spot check** on the customer's own prompts via OpenRouter:
  - the judge is a neutral third vendor, never the same vendor as either model
  - each pair is judged in both orders to cancel position bias
  - results come with a Wilson interval
  - only verdicts are stored

**Data terms.** Data terms per provider (training, retention, zero-retention, certifications) were read by hand from 23 providers' pages, are dated and carry sources. They are checked against the customer's requirements:
- **Fails:** the option is dropped.
- **Unknown:** the option is flagged.

**Usage rules** (from Stage 1/2 signals that drive decisions):
- **Tool calling and response format.** Tool calling requires endpoints that list `tools`; a JSON response format requires endpoints that list `response_format`. When the source doesn't say, the option shows "unconfirmed".
- **Benchmark focus.** The usage picks which benchmarks the quality verdict reads.
- **Batch.** Batch work gets a relaxed SLO (30 s TTFT vs 200 ms) and Batch API pricing.

**Lock.**
- **The record.** An HMAC-SHA256 signed record of the decision, every upstream run, the commit, the effective assumptions, every price snapshot and the code version.
- **Key rotation** keeps old locks verifiable.
- **Pre-registration label.** The lock is labeled *pre-registration*. It is what Stage 7 will measure against.

**Caveats.**
- **Benchmarks are a proxy.** "On par on public benchmarks" is not "on par on this customer's traffic". The spot check exists for that, and an agent workload should not be locked without it.
- **Hand-maintained seeds.** The benchmark seed, the LMArena seed and the data-terms seed are dated snapshots refreshed by hand (`python -m orbis.catalog.benchmarks build`). There is no refresh job yet.
- **Gaps in live prices.** GCP needs a key, and AWS reserved prices aren't read live (seeded ratios).
- **Analytical throughput.** Roofline throughput is the only engine. It is uncalibrated until Stage 5, so every self-host number is T0. Managed per-token options don't depend on it.

### Known, accepted limitations (not bugs)

- **Hybrid utilization display.** On hybrid (base + burst) options, the base pool's reported utilization and idle dollars use the average-load share. A trough-sized base actually runs near 100%. The total cost is unaffected.
- **Usage detection is conservative.** An agent loop that calls a helper holding the model call is read as tool calling, not an agent. Languages without a parser get no loop detection.
- **A route's tier is its weakest property.** A route measured only by a daily usage export stays T0, because its arrival shape is a prior.


---

## 5. Stages 5–9: how to build them on this base

The strategy brief (registration, simulation ensemble, canary, drift, change assurance, trust tiers, IPMVP-style savings) is sound. Below is how each stage plugs into what exists, plus the places where the brief needs care. The figures in the brief come from papers and vendor material we have **not** reproduced. Verify each one against its source before it goes in a deck:

- Vidur's 1 CPU-hour vs ~42K GPU-hours
- LLMServingSim 2.0's 0.97%
- Revati's <5%
- the 2.9–45.5% Vidur evaluation
- Dooly's 5% TTFT
- "12th on an independent benchmark"

The Vidur one we are confident is in its abstract (LLaMA2-70B search).

### What Stage 4 hands to Stage 5

The signed lock (`GET /api/projects/<id>/lock`) is the contract. It carries:
- the model, its precision and serving provider or hardware (GPU type, count, TP, instance)
- the acquisition mode
- the workload it covers: routes, frontier model and capability class
- the effective assumptions, including the SLOs
- the pinned price snapshots
- the baseline: the locked-in API cost of those routes at the pinned prices, which is the IPMVP counterfactual

If the lock is a **managed endpoint**, there is no hardware to register. Stage 5 becomes a short latency/quality probe against the endpoint, and Stage 6 is skipped. Design the rail so that this path exists. It is the most common answer for small and mid workloads.

### Stage 5: Register once (Registered)

- **One run on real hardware** for the locked model × GPU × precision. It provisions in the customer's account or ours (an open decision), through SkyPilot.
- **Operator-level profiling** (Vidur's MLP and attention profilers, or the chosen engine's own), cached per (model, GPU, precision, engine version). Pre-warm the pairs we expect to quote.
- **A ground-truth benchmark.** vLLM serves a trace sampled from the Stage 2 fingerprint at 3–5 load points (`vllm bench serve` or GuideLLM). It records TTFT, TPOT, E2E, throughput and errors. These points are what calibrates Stage 6.
- **Profile the precision that was locked.** An FP16 profile does not transfer to FP8.
- **Cost:** quoted up front, with a hard budget cap that auto-terminates. Typically 1–3 GPU-hours.
- **New tables:** `registration_run` and `measurement`. A profile is evidence (`evidence:<id>`), so later runs pin it.
- **Exit criterion:** a measured point reproduces within the calibration tolerance on a second run.

### Stage 6: Simulate (Simulated)

- **Design as an ensemble behind one interface**: `predict(config, fingerprint) -> {ttft, tpot, throughput, cost} + supported: bool`. Each engine declares what it supports. An unsupported feature returns "unsupported", never a number.
  - **Broad search:** `orbis/economics/throughput.py`, the roofline we already ship, plus NVIDIA AIConfigurator as a public baseline.
  - **Discrete-event:** Vidur for dense, co-located FP16/BF16 only. LLMServingSim 2.0 when it is usable for MoE, P/D disaggregation and prefix caching.
  - **Finalist validation:** Revati or another real-code emulator.
- **Fix the claim now.** Until a second engine is integrated, the pitch must say *dense, co-located models*. Vidur does not model P/D disaggregation, MoE grouped GEMM, speculative decoding, prefix caching or quantization. Several shortlist candidates are MoE (gpt-oss, Gemma 4 A4B, Qwen3 A22B, DeepSeek), so this is not hypothetical: today they must route to REFUSED for anything beyond the roofline.
- **Search.** The space is small enough to enumerate, so skip Optuna for the sweep: replicas, TP/PP, max batched tokens, chunked prefill, quantization, scheduler, and traffic scenarios (today, 2×, peak day). Spend sophistication on choosing which finalists to canary (cost-aware BO).
- **Confidence.** Use split or Mondrian conformal on residuals from Stage 5 and 7 points, binned by regime: load fraction, model class, co-located vs disaggregated. Never pool one error figure. Seed it from `orbis/decision/confidence.py`.
- **Recommendation.** Pick the cheapest config whose **upper** bound meets the SLO.
- **Report decision accuracy:** did the predicted best land in the measured top-k, and did the SLA pass/fail call match. Report it alongside metric error.

### Trust architecture: add REFUSED

- **REFUSED is an answer status, not a tier.** Implement it alongside `Tier`: a refused answer carries no `Value`, so it cannot be one.
- **Triggers.** An answer is refused when any of these holds:
  - the engine doesn't support a feature the config needs
  - the fingerprint falls outside the calibration support (the envelope check in `orbis/decision/confidence.py`)
  - engines disagree on the SLA verdict (agreement on the decision, never an average)
  - the interval straddles the SLA threshold
- **Name the fix.** Every refusal names the cheapest experiment that resolves it. ROI-assessed already does this for inconclusive verdicts (`cheapest experiment`), so reuse that shape.
- **A public refusal log** as its own table.

### Stage 7: Canary and verify (Canaried)

- **Orbis emits the manifest** (vLLM Helm, KServe, or a LiteLLM router config). The customer applies it, so no production write access is needed.
- **Traffic modes:** shadow (mirroring) or a weighted canary, 1 → 5 → 25%.
- **Concurrent control.** Keep a frontier-API holdout during the canary. That holdout, not a before/after comparison, is the control, and it removes most seasonality arguments.
- **What it measures:** latency percentiles, errors, the real infra bill (cloud cost APIs, read-only), and quality on mirrored requests, judged the way `orbis/platform/quality.py` already judges (neutral judge, both orders, Wilson interval).
- **T2.** (predicted, measured) pairs join the calibration set. With enough held-out pairs (the plan says ≥20), the config earns **T2**: the only place that label can be earned.
- **Savings statement (IPMVP Option D style):**
  - **Baseline:** the lock's pre-registered baseline, volume-adjusted to measured tokens at the pinned API prices.
  - **Post:** the actual infra bill plus residual API spend.
  - **Floor:** keyed to the lower confidence bound.
  - **Calibration:** LBNL found standard methods underestimate savings uncertainty, so check our interval coverage before quoting a floor.

### Stage 8: Drift watch (Monitored)

- **Schedule.** A scheduled job (`@jobs.handler("drift_check")`) re-pulls Stage 2 sources and prices, and watches model releases.
- **Compare against stored baseline samples.** Use the pinned evidence files, not samples re-synthesized from fitted parameters.
- **Tests.**
  - Multivariate MMD or Wasserstein on the joint (input, output, inter-arrival) sample, plus ADWIN or Page-Hinkley on rate and burstiness.
  - Use effect sizes, not p-values: KS rejects trivially at large n.
  - Stage 2 has no drift test today. Its KS statistic only reports goodness of fit per window.
- **Decision-relative alerts.** Re-run the cheap simulator on the new fingerprint, and alert only if the recommendation, the SLA verdict or cost (by more than X%) would change.
- **Exchangeability.** Drift breaks conformal's exchangeability, so detected drift **invalidates T2** (downgrade with a reason).
- **Exogenous alerts too:** a price drop, new GPU availability, a better open model. The catalog and benchmarks refresh drives these.

### Stage 9: Change assurance (CI)

- **The surface.** A GitHub Action that runs the Stage 1 scanner on the PR diff and posts one comment.
- **Ship part of it earlier than the brief says.** API-side changes need only Stages 1–3, which already exist:
  - a model swap (gpt-4o-mini → gpt-4.1)
  - a new `tools=` that rules out the locked endpoint
  - a moved `max_tokens`
  - a new call site on a hot path

  A non-blocking cost comment on these is useful right after this base, at T0/T1.
- **Blocking waits for Stage 7**, because only calibrated predictions are worth blocking a merge on. The same applies to self-host serving-config changes (batch size, TP, replicas), which need Stage 6.

### Build order

| Milestone | Scope | Exit criterion |
|---|---|---|
| M4.5 | Hardening (below), REFUSED status, managed-endpoint path in the rail, Stage 9 non-blocking comment for API changes | Agent demo refuses an MoE self-host config beyond the roofline; PR comment on a fixture diff |
| M5 | Stage 5: SkyPilot registration, profiling cache, ground-truth benchmark | Two runs of one pair agree within tolerance |
| M6 | Stage 6: engine interface, roofline + Vidur (dense) + AIConfigurator baseline, regime-binned conformal | Held-out error and decision accuracy reported per registration |
| M7 | Stage 7: manifests, canary with holdout, T2, savings statement | One config reaches T2 on real canary data |
| M8 | Stage 8: scheduled drift, decision-relative alerts, T2 invalidation | Fires on a replayed shift, silent on noise |
| M9 | Stage 9 blocking mode | Blocks a fixture PR that triples cost; passes a neutral one |

### Hardening still owed on Stages 1–4 (do these first)

1. **Real data.** Run one real customer account's 30-day export (M2's exit criterion) and backtest current spend against their bill (M3's: ±5%). Today's numbers come from fixtures.
2. **Grow detection.** Grow the detection set toward 50 public repos, then add SCIP for cross-file clients.
3. **A refresh job** for prices, benchmarks, LMArena and data terms, with a staleness alarm. The data terms especially go stale silently.
4. **Live prices.** Read AWS reserved and GCP prices live.
5. **Platform basics.** OAuth (a stub today), an S3 object store (local only today), and Postgres in CI. The migrations are written for both databases but only exercised on SQLite in tests.
6. **A confirm/correct UI** on the Discovered panel.
7. **Retire the prototype** (`orbis/sim`, `orbis/decision`, `orbis/orchestrator`, `fingerprint/fit.py`) once Stage 6 has absorbed the conformal and refusal code.

### Open decisions for the product owner

- Registration in the customer's cloud account vs an Orbis account.
- Default ops FTE: today 0.5 FTE (range 0.25–1.0) for self-hosting, 0.05 for managed endpoints.
- Invoice: 15–20% of verified savings. The baseline definition must be agreed contractually before any change.
- Whether locking an agent workload should *require* the quality spot check.
