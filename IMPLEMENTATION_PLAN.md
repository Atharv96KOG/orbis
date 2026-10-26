# Orbis — Product MVP Implementation Plan

Status of each milestone is tracked in `NEXT_STEPS.md`. This file is the
design; that file is the progress log.

## Cross-cutting principles (apply to every step)

1. **Every number carries provenance.** No bare floats in the domain model:
   `Value{amount, unit, source, retrieved_at, method, confidence_tier}`. The
   UI can always answer "where did this come from?" in one click. LLMs may
   *extract* numbers from documents; they never *originate* one, and every
   extracted number must be cross-checked against an independent source.
2. **Measure > estimate > prior, always labeled.** If the customer's own
   bill or logs can answer it, use them. Published priors only fill gaps,
   tagged T0.
3. **Detection proposes, a human confirms.** Automatic findings (API calls,
   models, traffic sources) are shown with evidence (file:line, matched
   rule) and the customer confirms or corrects before anything downstream
   depends on them. Corrections are logged and become detector test cases.
4. **Each stage gates the next.** A project is a persisted state machine:
   `Discovered → Profiled → ROI-assessed → Shortlisted → Locked → Registered
   → Simulated → Canaried → Monitored`. No stage runs without its
   predecessor's artifacts. Re-running a stage marks everything downstream
   stale.
5. **Every stage has a ground-truth eval.** A labeled test set and a
   published accuracy number per stage (acceptance criteria below).

---

## Phase 0 — Platform foundation

- **Backend:** FastAPI + SQLAlchemy 2 + Alembic. SQLite for local dev,
  Postgres in deployment (same models, `ORBIS_DATABASE_URL`). A DB-backed
  job queue with a worker (in-process thread for local dev, separate
  `python -m orbis.worker` process in deployment) for scans, simulations,
  drift checks. Object store abstraction (local filesystem now, S3/MinIO
  later) for raw traces, System Graphs, profiling CSVs, sim outputs.
- **Core tables:** `org, user, project, stage_run, job, job_event,
  credential, audit_log` now; `detection, traffic_source, price_observation,
  lock, registration_run, measurement, calibration, canary, drift_check,
  alert` are added by the milestone that first needs them.
- **Auth + secrets:** OAuth (GitHub/Google) for login; customer credentials
  (provider admin keys, cloud roles) encrypted at rest, read-only scopes
  only, every use audit-logged.
- **Frontend:** a real app — project list, project page with the stage
  rail, one view per stage showing evidence, confidence tier, and what
  unlocks the next stage.
- **Reproducibility:** every stage run stores its exact inputs (repo
  content hash / commit SHA, upstream stage-run ids, pricing snapshot ids,
  code version) so any report can be regenerated.

---

## Step 1 — Repo access → system map + frontier-API detection

**Access.** GitHub App (and GitLab/Bitbucket equivalents) with read-only
`contents` + `metadata`. Zip upload as fallback. Scan in an isolated
sandbox on a fresh clone; never execute customer code.

**Detection — layered, each layer independent evidence:**

| Layer | What it catches | Tool |
|---|---|---|
| Dependency manifests | `openai`, `anthropic`, `google-genai`, `boto3` (Bedrock), `langchain-*`, `llama-index`, `litellm`, `@ai-sdk/*` | manifest parsers |
| Call-site patterns | SDK calls, `ChatOpenAI(...)`, `bedrock.invoke_model`, raw HTTP to `api.openai.com` | **Semgrep** rules (multi-language, testable, versioned ruleset); tree-sitter kept for structure |
| Precise resolution | which `client` is actually OpenAI, across wrappers | **SCIP** indexers (`scip-python`, `scip-typescript`) |
| Config / IaC | API-key env vars, `*_BASE_URL`, Azure OpenAI / Bedrock in Terraform, Helm values, k8s env | `iac_parse.py` + Terraform (`python-hcl2`) + Helm (`helm template`) |
| Model extraction | `model="gpt-4o"` or its constant/env source | data-flow walk from the resolved call site |
| Self-hosted engines | vLLM/SGLang/TGI/Triton images + `--model` args | existing detector; replaces the hardcoded 70B |

**Output:** `Detection{file, line, provider, model|unresolved, service,
evidence[], confidence}`, grouped by service in the UI; customer confirms,
corrects, or adds. Unresolved models are filled from a catalog
(provider × model, sourced from step 3's price data) — the catalog is a
correction tool, not the primary input.

**Acceptance:** ~50 labeled open-source repos (Python, TS, Go, Java;
direct SDK, LangChain, LiteLLM, raw HTTP) with ≥95% call-site recall, ≥90%
precision, ≥80% model resolution, run in CI. Negative cases (self-hosted
repo must not flag) kept.

---

## Step 2 — Traffic fingerprint from real usage

**Source hierarchy (best first):**

1. **Provider usage & cost APIs** — OpenAI Admin API (usage by model /
   project / API key, 1m/1h/1d buckets; costs), Anthropic Admin API (usage
   and cost reports), Azure Monitor / CloudWatch for Azure OpenAI and
   Bedrock. Read-only admin key, zero code change, 30+ days of history and
   the customer's *actual* spend. Gives volume and seasonality; not
   per-request shape.
2. **Existing per-request telemetry** — LiteLLM, Portkey, Helicone,
   Langfuse, or OpenTelemetry GenAI semantic conventions; vLLM Prometheus
   `/metrics` for already-self-hosted engines.
3. **Orbis capture point** if neither exists — an OTel snippet or a
   LiteLLM gateway (one-line `base_url` change) with a metadata-only
   logger. Default: no prompt/response content.
4. **Questionnaire / catalog** — a T0 prior blended with the published
   archetypes in `archetypes.py`.

**Fusion:** volume and seasonality from (1); distribution shape from (2)/(3);
each fingerprint property records which source it came from, and the tier
is computed from that, not asserted. One fingerprint **per detected call
site / route**, not per repo.

**Prompt content** (needed only for step 4's quality eval): separate
opt-in, PII-redacted with Presidio, encrypted, retention-limited.

**Acceptance:** parsers tested against real provider exports (malformed
rows, timezones, schema versions), versioned. Minimum sample sizes before
a fingerprint statistic can be labeled real; fit-quality statistics
always shown.

---

## Step 3 — "Would self-hosting save money?"

**Measure current spend, don't estimate it.** The Costs APIs from step 2
return what the customer actually pays, including negotiated discounts,
caching discounts, and batch pricing. List prices are only for cold start
and what-ifs.

**API pricing, multi-source with reconciliation:**

| Source | Role |
|---|---|
| Customer's invoices / Costs API | ground truth for current spend |
| Official provider pricing pages | primary list price; scraped on schedule, stored as dated, hashed snapshots; an LLM only *extracts* into a strict schema |
| LiteLLM `model_prices_and_context_window.json` | independent second source |
| OpenRouter `/models` API | third structured source |

A price is "verified" only when the official page and ≥1 independent source
agree within tolerance; disagreement goes to a human review queue, never
averaged away. Model input vs output, cached input, batch, long-context
tiers, and reasoning tokens explicitly.

**Self-host TCO, not just GPU-hours:** capacity sized for peak + headroom
(peak/mean from the fingerprint), N+1 redundancy, realistic utilization
ceiling, egress/storage, **engineering/ops cost as an explicit editable
assumption**, and the quality caveat (savings hold *if* an open model
passes step 4).

**Output:** a range, every input provenance-tagged, a T0/T1 label, and a
sensitivity view (which assumption flips the answer, e.g. break-even
volume). **This is the gate:** if self-hosting doesn't pay, the project
stops here with an honest "no."

**Acceptance:** current-spend estimate within ±5% of the real invoice on
backtest accounts before anything is labeled T1.

---

## Step 4 — Shortlist → lock a model and hardware

**4a. Model choice.** Candidate open models matched to the detected
frontier model's capability class and context length. Quality eval on the
customer's own sampled prompts: candidate vs the frontier model's actual
responses, LLM-as-judge with a fixed rubric plus objective metrics where
the task permits (exact-match, JSON-schema validity, classification
agreement). Win/tie/loss with confidence intervals. Run on hosted
open-model APIs (Together/Fireworks/Bedrock) — no GPUs needed yet. The
customer sets the quality floor.

**4b. Hardware × acquisition, from live catalogs:**

| Option | Sources |
|---|---|
| Rent (hyperscaler) | AWS Price List API, Azure Retail Prices API, GCP Cloud Billing Catalog API — on-demand, spot, 1/3-yr commit |
| Rent (neocloud) | Lambda, RunPod, Vast.ai, CoreWeave; SkyPilot catalog as cross-check / bootstrap |
| Pay-per-use | hosted open-model APIs (per token) and serverless GPU (Modal, RunPod Serverless) |
| Cross-platform mix | base load reserved/bought, peaks on serverless/spot, from the fingerprint's diurnal curve |
| Buy | dated vendor/reseller quotes with source; plus power, colo, depreciation, resale; labeled "quote-based, dated" |

**Feasibility filters before ranking:** VRAM for weights + KV cache at the
fingerprint's context lengths, valid TP degrees, regional availability and
quota, budget ceiling, required regions/compliance.

**Output:** a shortlist of 3–8 (model, hardware, acquisition, provider)
candidates with cost range, latency estimate (analytical, T0), and quality
score. The customer **locks one** — a persisted, signed decision record
that scopes steps 5–7.

**Acceptance:** every shortlisted price ≤7 days old or flagged stale;
quality eval reproducible (same prompts, same judge, judge version
recorded).

---

## Step 5 — Registration run (the one hardware touch)

- **Provisioning:** SkyPilot — one job spec across AWS/GCP/Azure/Lambda/
  RunPod/Kubernetes, in the customer's cloud account (their bill, their
  data) or an Orbis sandbox account.
- **Two halves:**
  1. **Vidur profiling** — Vidur's own operator profilers (MLP + attention)
     for the locked model on the locked GPU, producing profiling data for
     *their* hardware/model (removes the A100/H100-only and
     Llama-2-substitution limits).
  2. **Ground-truth benchmark** — vLLM serving the model, replaying a trace
     sampled from the customer's fingerprint at 3–5 load points
     (`vllm bench serve` with a custom dataset, or GuideLLM). Records TTFT,
     TPOT, E2E, throughput, error rate.
- **Quantization:** profile the precision actually locked; do not assume an
  FP16 profile transfers to FP8/INT8.
- **Cost:** ~1–3 GPU-hours, quoted up front, with a hard budget cap that
  auto-terminates.

---

## Step 6 — Simulate thousands of configs, each with its own confidence

1. **Calibrate first:** run Vidur at the exact benchmarked points, compare
   to measured; residuals feed `build_calibration_from_backtest()`.
2. **Sweep the neighborhood of the lock:** replicas, TP/PP splits, batch
   size / max batched tokens, scheduler (vLLM/Sarathi/Orca in Vidur),
   chunked-prefill size, traffic scenarios (today, 2× growth, peak day) —
   Vidur-Search or the existing Optuna search on a parallel worker pool.
3. **Per-config confidence by distance from what was measured:** same
   GPU/model within the measured load range → T1 with conformal intervals;
   outside that range → widened and flagged extrapolated; unprofiled GPU or
   precision → refused with "register this one too." The envelope is built
   from what was actually measured.
4. **Output:** ranked table; recommendation is the cheapest config meeting
   the SLO at its **upper confidence bound**, not its point estimate.

**Acceptance:** held-out benchmark error reported per registration; no
tier upgrade above a threshold (e.g. >15% p95 MAPE).

---

## Step 7 — Canary → predicted vs measured → confidence + invoice

- **Deploy:** Orbis emits the manifest (vLLM Helm chart / KServe / their
  platform); the customer applies it — no prod write access needed.
- **Traffic modes:** shadow (Envoy/Istio mirroring or a LiteLLM callback;
  zero user impact) and weighted canary (1→5→25% via Istio/Envoy or LiteLLM
  router weights, with Argo Rollouts / Flagger automated analysis and
  rollback).
- **Measure:** TTFT/TPOT/E2E p50/p95/p99, error rate, actual infra cost
  from the cloud bill, and quality on mirrored requests with step 4's
  rubric.
- **Confidence:** (predicted, measured) pairs join the calibration set;
  with ≥20 pairs the config becomes **T2_calibrated** — the only place that
  label can be earned.
- **Invoice — savings M&V** (IPMVP-style): baseline = actual pre-migration
  spend from the Costs API, volume-adjusted; post = actual infra bill +
  residual API spend; verified savings shown line by line; invoice is a
  contractual share of verified savings. Billing via Stripe.

---

## Step 8 — Ongoing drift watch

- Scheduled worker pulls fresh usage (step 2 sources), re-pulls prices
  (step 3), and watches model releases.
- Compares against **stored baseline samples** (not re-synthesized from
  fitted parameters).
- Effect-size statistics, not just p-values (KS rejects trivially at large
  n): KS plus Wasserstein/PSI for token distributions, change-point
  detection on request rate, peak/mean and model-mix shift.
- **Decision-relevant drift:** statistical drift triggers a re-simulation
  on the new fingerprint; alert only if the recommendation changes, the
  SLO is at risk, or cost moves >X%.
- Also alert on exogenous change: price drops, new GPU availability, a
  better open model.
- Delivery: in-app, email, Slack/webhook; each alert links to its evidence
  and a one-click re-decide from the right stage.

---

## Build order

| Milestone | Scope | Exit criterion |
|---|---|---|
| **M0** | Platform: DB, migrations, job queue, provenance `Value`, stage state machine, encrypted credentials, audit log, app shell | Projects persist; every stored headline number has provenance |
| **M1** | Step 1: GitHub App, Semgrep ruleset, SCIP, model extraction, confirm UI | Hits targets on the 50-repo ground-truth set |
| **M2** | Step 2: OpenAI/Anthropic usage connectors, OTel/LiteLLM ingest, per-route fingerprints | Real 30-day fingerprint from a real account |
| **M3** | Step 3: pricing collectors + reconciliation, TCO model, go/no-go gate | Current-spend backtest within ±5% |
| **M4** | Step 4: quality eval, hardware catalogs, feasibility, lock | Shortlist + signed lock |
| **M5** | Steps 5–6: SkyPilot registration, Vidur profiling + calibration, sweep, per-config confidence | Reported held-out error |
| **M6** | Step 7: shadow/canary integration, T2 upgrade, savings statement | One config reaches T2 on real canary data |
| **M7** | Step 8: scheduler, decision-relevant drift alerts | Fires on a replayed shift, silent on noise |

M1–M3 are the free, zero-hardware part of the pitch and are sellable on
their own. M5 is the hardest engineering; pre-warm Vidur predictor caches
and budget real GPU time for development.

**Open decisions for the product owner:** registration in the customer's
cloud account vs an Orbis account; the default ops-FTE assumption; the
invoice model (share of savings vs flat fee); the judge model for quality
evals.
