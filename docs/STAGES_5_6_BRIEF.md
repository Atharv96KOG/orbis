# Stages 5 and 6: the brief

**Audience:** the coding agent finishing Stage 5 (Registered) and Stage 6 (Simulated). This document says:

- what the whole pipeline does
- what changed in the design after Stages 1–4 were built
- exactly what Stage 5 and Stage 6 must do
- how the existing work on branch `llm-serving` maps to that

Read it fully before writing code. Where this brief and the `llm-serving` branch disagree, this brief wins. Where this brief and the code on `main` disagree about Stages 1–4, the code wins; tell the user.

Also read `NEXT_STEPS.md`, sections 3 and 4: the rules every stage obeys, and how Stages 1–4 are built.

---

## 1. The product in one paragraph

Orbis turns a company's AI inference bill into a verified decision:

1. It reads how the company uses frontier model APIs, from the code and the traffic.
2. It prices every other way to run the same work.
3. It says honestly whether a switch pays.
4. It helps the company lock one option.
5. It measures that option on real hardware once, and simulates how best to run it.
6. It proves the saving on live traffic and keeps the answer true over time.

Every number carries its source and a confidence tier. When there is no basis for an answer, the product refuses, and names the cheapest experiment that would give one.

## 2. The pipeline

| # | Stage (enum) | Question it answers | Main input | Main output | Status on `main` |
|---|---|---|---|---|---|
| 1 | Scan (`discovered`) | What AI do we call, from where, and how is it used? | repo, IaC, runtime logs | call sites with usage labels; code vs traffic | built |
| 2 | Fingerprint (`profiled`) | What does the traffic look like? | usage exports, gateway logs, OTel | one `RouteFingerprint` per route | built |
| 3 | Breakeven (`roi_assessed`) | What does it cost today, and does switching pay? | fingerprints, prices, assumptions | per-route verdict, interval, when to switch; gate | built |
| 4 | Shortlist and Lock (`shortlisted`, `locked`) | What should we switch to? | the same | ≤11 options per workload; HMAC-signed lock | built |
| **5** | **Register (`registered`)** | **How does the locked model actually perform on the locked GPU, under our traffic?** | the lock, the fingerprint's request sample | **measured performance profile (T1)** | partial: a plan only, on `llm-serving` |
| **6** | **Simulate (`simulated`)** | **What's the cheapest way to run it that meets every requirement?** | the lock, the requirements, the fingerprint, Stage 5's profile | **the chosen configuration with a calibrated range, or a refusal** | partial: one Vidur run, on `llm-serving` |
| 7 | Canary (`canaried`) | Does it hold on live traffic? | Stage 6's choice | predicted vs measured; T2; savings statement | not started |
| 8 | Drift watch (`monitored`) | Is the answer still true? | fresh traffic and prices | alerts only when the decision changes | not started |
| 9 | Change check (CI) | Does this PR change cost or latency? | a PR diff | a PR comment, later a blocking check | not started |

**Confidence tiers** (`orbis.platform.provenance.Tier`):
- **T0 (prior/estimate):** everything in Stages 3–4.
- **T1 (profiled):** measured traffic plus measured hardware. Stages 5–6 earn it.
- **T2 (calibrated):** only a completed Stage 7 canary may assign it. Nothing in Stages 5–6 may ever say T2.

**Where the money is:**
- Stages 1–3 are free and touch no hardware.
- Stage 5 is billed as quoted GPU-hours with a hard cap.
- Stage 7 bills a share of verified savings.
- Stages 8–9 are recurring.

## 3. What is new in the design (decided after Stages 1–4)

### 3.1 Requirements are confirmed at Lock, per workload

Stage 6 minimizes cost **subject to the customer's requirements**. Those requirements must be agreed **before** the lock, because they decide which model and GPU win: a tight latency target can rule out a GPU. Stage 5 also needs them, to know which load levels to test and what counts as passing.

| Requirement | Default, and where it comes from |
|---|---|
| Time to first token (TTFT) target, and the percentile it holds at (p95) | **No worse than today**: the route's measured `latency_ttft_ms` from the fingerprint. Otherwise `Assumptions.slo_ttft_ms` (2,000 ms). Batch work: 30,000 ms (`orbis.economics.usage.apply`). |
| Time per output token (TPOT) target | `Assumptions.slo_tpot_ms` (60 ms) |
| Peak load to support | measured `peak_rps` × `Assumptions.headroom` (1.3) |
| Growth to plan for | 1× (the customer can set 2×, 3×, …) |
| Availability | N+1 (`Assumptions.min_replicas` = 2) |
| Precisions allowed | `Assumptions.precisions` (bf16, fp8) |
| Budget, regions | `max_budget_usd_per_month`, `allowed_regions` |

**What to build:**
- **A requirements step inside Lock.** It is pre-filled from the table above, one set per workload. The customer confirms or edits, and only then can they lock.
- **Recorded in the lock.** Store the confirmed requirements in the signed lock record as `record.requirements[<workload>]`.
- **Changing them after the lock** means re-locking. The shortlist re-runs if the change could change the winner.
- **Stage 6 may add what-if scenarios** (today, peak day, growth) but never changes the requirements themselves.

### 3.2 The fingerprint's minimum, and a request sample

A fingerprint (`orbis.traffic.types.RouteFingerprint`) is a statistical description of one route's traffic: how much arrives, how it arrives, how big each request is, and how fast it is served today.

**Must have to simulate** (Stage 5 refuses without them):
- request rate: mean and peak
- input size distribution: p50, p95, p99
- output size distribution
- burstiness: the inter-arrival CV and the fitted family per window. **Never assume Poisson.**
- interactive vs batch, and streamed or not

**Should have:**
- daily and weekly shape
- cached or repeated-prefix share
- current latency

**Add now, in Stage 2: a request sample.**
- **What:** up to 10,000 real requests per route, each `(ts, input_tokens, output_tokens, cached_input_tokens, streamed)`.
- **How:** a uniform reservoir sample. Store it as an artifact of the Profiled run (`request_sample.<route>.jsonl`) and reference it from the fingerprint (`sample_key`, `sample_n`).
- **Who uses it:**
  - Stage 5 replays it on the GPU.
  - Stage 6's simulators replay it, which keeps the joint input/output relation that separate distributions lose.
  - Stage 8 compares new traffic against it.
- **Privacy:** token counts and timestamps only, never content.

### 3.3 REFUSED is an answer status, not a tier

A refused answer carries no `Value`. Model it as a status beside the tier. Every refusal carries:
- `reason`: one of the four triggers in 5.6
- `cheapest_experiment`: what to do next, and roughly what it costs

ROI-assessed already does this for inconclusive verdicts (`cheapest_experiment`); reuse that shape.

### 3.4 Two paths through Stages 5–6

| Locked option | Stage 5 | Stage 6 |
|---|---|---|
| **Self-hosted** (rent, reserve, spot, serverless, buy, hybrid) | Registration run on real hardware | Configuration search |
| **Managed endpoint** (per-token) | A short probe of the endpoint: latency at the load levels, plus the quality spot check if it hasn't run | Skipped, and the rail says why. Per-token pricing has nothing to configure. |

The managed-endpoint path is the most common answer for small and mid workloads, so the rail must handle it as a normal path, not an error.

### 3.5 Stage 5 needs measured traffic first

If the route's sizes or arrivals are still T0, because there was only a usage export and no per-request logs, Stage 5 refuses with: "add at least 7 days of gateway logs or traces for <route>". Spending GPU-hours replaying a guessed workload measures the guess.

---

## 4. The Stage 4 → Stage 5 contract (what exists today)

`GET /api/projects/<id>/lock` returns `{lock: {record, signature, key_id, verified, …}}`. Verify it with `orbis.platform.shortlist.verify`, and refuse to proceed if `verified` is false.

`record` holds:

- **`decision`:** the locked candidate.
  - `kind`: `self_host` or `managed_endpoint`.
  - `model`, `provider`, `acquisition`, `cost_usd_per_month` (P10/P50/P90 plus replicas), `bill`, `prices`.
  - `hardware[*]`: `gpu`, `tp`, `precision`, `provider`, `instance_type`, `gpus_per_instance`, `region`, `acquisition`, `autoscale`, `load_share`, and `serving`. `serving` is the roofline `ServingEstimate`: batch, max_batch, ttft_ms, tpot_ms, requests_per_s, kv and weights memory.
  - `workload`: the name of the workload it covers.
- **`upstream_run_ids`:** the run ids of Stages 1–4.
- **`assumptions`:** the effective assumptions.
- **`price_snapshot_ids`.**
- **`commit_sha`, `code_version`, `pre_registration: true`.**
- **To add (3.1):** `requirements`, and the workload's `routes`.
- **To add (Stage 7 needs it):** `baseline`. That is the stay-on-API cost of exactly those routes at the pinned prices, priced per route at each model's own rate, as Stage 4 now does. This is the counterfactual the savings invoice is measured against.

The `serving` estimate in each hardware entry is Stage 4's **T0 prediction**. Stage 5 measures it, and Stage 7 judges it. Keep it unchanged.

---

## 5. Stage 5: Register

### 5.1 Purpose

Stage 4's self-hosted numbers come from an analytical roofline (`orbis.economics.throughput.estimate`). Their ranges are wide: ±20–25% on a GPU commitment in the demo. The width comes mostly from not knowing how fast this model really runs on this GPU, under this traffic.

Stage 5 removes that uncertainty with one bounded measurement. It is the only hardware touch before deployment, and it turns T0 into T1.

### 5.2 Preconditions (preparer: `@stages.preparer(Stage.REGISTERED)`)

Refuse with `stages.StageNotReady` and a clear message unless all of these hold:

1. **The lock verifies** (`shortlist.verify`).
2. **The lock has `requirements`** for its workload (3.1).
3. **Traffic is measured:** every route in the workload has measured size and arrival statistics plus a request sample (3.5).
4. **The pair is supported:** the locked model and GPU pass the support table (5.5).
5. **There's a budget:** a cap from `params.budget_usd`, defaulting to the quote.
6. **Credentials** for the target account exist, read-only except for the provisioning they need. Who owns the account (customer or Orbis) is an open decision; support both behind one interface.

Pin the inputs in `snapshot_ids`: the request sample's key, the lock id and the price snapshot. A run must be reproducible.

### 5.3 What the run does (executor: `@stages.executor(Stage.REGISTERED)`)

1. **Quote.** GPU-hours = provisioning + model load + load points × duration per point. Multiply by the locked offer's price. Show the quote before starting, and record it.
2. **Provision** exactly the locked hardware (GPU type, count = `tp`, region if pinned) through a backend interface. SkyPilot is the intended real backend: one job spec across AWS, GCP, Azure, Lambda, RunPod and Kubernetes.
3. **Serve** the locked model at the locked precision with vLLM. Record the engine and version.
4. **Replay the request sample** at **3–5 load levels**, derived from the requirements, not from fixed quantiles:
   - 25%, 50%, 75% and 100% of the required peak (measured peak × headroom × growth)
   - plus one level above it, to find where it breaks
   - Use `vllm bench serve` with a custom dataset, or GuideLLM.
   - Keep the sample's real inter-arrival pattern, time-scaled to each level. **Not Poisson.**
5. **Record at each level:**
   - TTFT, TPOT and end-to-end time at p50, p95 and p99
   - requests/s and output tokens/s actually sustained
   - error and timeout rate
   - GPU memory and KV-cache use
   - the batch sizes actually reached
6. **Enforce the budget.** A hard cap auto-terminates the instance. Always tear down: on success, on failure and on timeout. A leaked GPU is the worst bug this stage can have.
7. **Optional:** operator-level profiling (Vidur's MLP and attention profilers) so the simulator can reuse it. Cache profiles by `(model, gpu, precision, engine version)` and pre-warm the pairs we expect to quote.

### 5.4 Outputs

- **`registration.json` artifact:**
  - the plan and quote
  - backend, instance and engine details
  - per load level, the measured metrics, each a provenance `Value` with `Method.MEASURED` and `Tier.T1_PROFILED`
  - Stage 4's T0 prediction for the same points, next to each measurement
  - pass or fail against the requirements at each level
  - the actual GPU-hours and cost
- **The measurements stored as evidence** (`EvidenceKind.REGISTRATION`, new), so Stage 6 and later runs pin them.
- **New tables:**
  - `registration_run`: backend, instance, timings, cost, teardown confirmation
  - `measurement`: one row per load level per metric
  - Add them in a new Alembic migration (`0006_…`), following the conventions in `orbis/platform/migrations/versions/0001_*`.
- **Headline values:**
  - measured max sustainable requests/s within the requirements
  - measured p95 TTFT at the required peak
  - the cost of the run
- **When the locked hardware can't meet the requirements** at the required peak: a REFUSED result naming the binding requirement and the fixes (relax the target, allow fp8, more GPUs per replica, or return to Stage 4).

### 5.5 Support table

A single source of truth: which `(model architecture, GPU, precision, engine)` combinations each backend and simulator can handle.

**Stage 5 itself** can measure anything vLLM serves on that GPU. The limits are the simulator's, in Stage 6. Never substitute a different model or GPU's profile; refuse instead.

### 5.6 Modes

| Mode | When | What it does |
|---|---|---|
| `plan` | No credentials or budget yet. This is the `llm-serving` behaviour today. | Quote, load levels and expected results (T0), clearly labeled "not measured". Never marks the stage complete as a measurement. |
| `run` | Credentials and budget present | Everything in 5.3 |
| `replay` | Tests and demos | Reads a recorded measurement file (`tests/fixtures/registration/*.json`) as if it came from hardware, through the same code path, labeled as a fixture |

Only `run` (and `replay` in tests) may produce T1 values.

### 5.7 API and UI

- **`GET /api/projects/<id>/registration`:** the plan, or the result with freshness (`stages.stale_note`).
- **`POST …/stages/registered/runs`** with `params: {mode, budget_usd, backend}`.
- **Phase 5 view:**
  - the locked option and requirements
  - the quote with a start button
  - progress
  - a table of measured vs predicted at each level, with pass or fail
  - the refusal panel when the hardware falls short

### 5.8 Acceptance

- **Agreement:** two `run`s of the same pair agree within the calibration tolerance (target: p95 TTFT within 10%).
- **No leaked hardware:** a test kills the run mid-way and asserts teardown happened.
- **The preconditions hold:** a lock without requirements, a T0-only route, or an unverified lock is refused, each with its own message.

---

## 6. From Stage 5 to Stage 6

Stage 6 receives:
- **the lock:** model, GPU type, acquisition, requirements and baseline
- **the request sample**
- **Stage 5's measurements** on that exact model, GPU and precision

The model and GPU type are now fixed. Stage 6 answers the next question: **how exactly to run it**, and **what meeting the requirements costs**.

---

## 7. Stage 6: Simulate

### 7.1 Purpose

The same model on the same GPU type can be deployed in thousands of ways, and their costs differ a lot. Testing them on hardware would take weeks and many GPU-hours.

Stage 6 searches them on CPU with simulators calibrated against Stage 5's measurements. It returns **the cheapest configuration that meets every requirement at the pessimistic end of its range**, with a stated error, or refuses.

### 7.2 Inputs, fixed versus searched

| Fixed (from the lock) | Searched |
|---|---|
| model, GPU type, acquisition mode, requirements | replicas, plus autoscaling or fixed |
| | GPUs per replica (TP; PP when it applies) |
| | precision, within the allowed set |
| | max sequences per batch, max batched tokens, chunked prefill size |
| | scheduler and engine settings |
| | P/D disaggregation and prefix caching, **only if an engine in the ensemble supports them** |

**Traffic scenarios** (all must pass):
- today (the request sample)
- peak day
- growth × the required factor

### 7.3 The engine interface (an ensemble, not one simulator)

```python
class Engine(Protocol):
    name: str
    def supports(self, config: Config) -> Support: ...          # yes, or no with the missing feature
    def predict(self, config: Config, trace: Trace) -> Prediction | Unsupported: ...  # latency percentiles, throughput
```

| Engine | Role | Supports |
|---|---|---|
| Roofline (`orbis.economics.throughput`) | Fast broad sweep over every configuration | Everything, at low accuracy |
| Vidur | Discrete-event check of finalists | Dense, co-located models only, on its profiled GPUs; no MoE, no P/D disaggregation, no quantization |
| (later) LLMServingSim 2.0, Revati, NVIDIA AIConfigurator | MoE, P/D disaggregation, real-code finalist checks, a public baseline | as each declares |

An engine that doesn't support a configuration returns `Unsupported`. **It never returns a number for something it can't model.** Many shortlist models are MoE (gpt-oss, Gemma 4 A4B, Qwen3 A22B, DeepSeek), so this rule decides a lot of answers.

### 7.4 The method

1. **Calibrate.** Run each engine at Stage 5's measured points and record its error per metric. Split the error by regime: load fraction (under 70%, 70–85%, over 85% of capacity), and co-located vs disaggregated. Error roughly doubles near saturation, so never pool one error figure. Start from the split conformal code in `orbis/decision/confidence.py` (prototype).
2. **Sweep.** Run the roofline over the whole space (it's small enough to enumerate; no Optuna needed). Drop configurations that fail the requirements even at their optimistic bound.
3. **Shortlist** the cheapest 3–5 survivors.
4. **Check the finalists** on every engine that supports them, replaying the request sample per scenario. Each prediction gets a calibrated interval.
5. **Select** the cheapest configuration whose **upper** latency bound meets every requirement in every scenario, and whose capacity covers the required peak with N+1.
6. **Report:**
   - the winner and runners-up
   - the cost vs latency trade-off curve ("$X more a month buys Y ms")
   - per-configuration confidence
   - each engine's verdict

### 7.5 Refusal triggers (any one refuses)

1. **Unsupported:** the configuration needs a feature no engine in the ensemble supports.
2. **Out of support:** the fingerprint is outside the calibration data (the envelope check in `orbis/decision/confidence.py`).
3. **Engines disagree:** they disagree on pass or fail for a requirement. Compare decisions, never averages.
4. **Straddles:** the calibrated interval crosses a requirement.

Each refusal names the cheapest resolving experiment: usually a short canary of the top candidate, or registering one more precision or GPU count.

### 7.6 Outputs

- **`simulation.json` artifact:**
  - the search space
  - the calibration report: error by engine and regime
  - each finalist with per-scenario predictions and intervals
  - the selection and its reason
  - the trade-off curve
  - any refusals
- **Headline:** the chosen configuration's monthly cost (P10–P90) and p95 TTFT at the required peak, `Method.ESTIMATED`, `Tier.T1_PROFILED`.
- **The chosen configuration in a form Stage 7 can deploy:** vLLM engine arguments, replica count, autoscaling bounds.
- **Decision accuracy**, once Stage 7 exists: did the predicted best land in the measured top-k, and did the pass/fail call match? Report it next to the metric error.

### 7.7 API and UI

- **`GET /api/projects/<id>/simulation`.**
- **Phase 6 view:**
  - Stage 4's T0 range beside Stage 6's calibrated range, which is the visible value of Stages 5–6
  - the winning configuration
  - the trade-off curve
  - the finalists table, showing each engine's verdict
  - the refusal panel

### 7.8 Acceptance

- **Held-out error:** p95 latency within 15% on configurations measured in Stage 5 but held out of calibration.
- **Decision accuracy:** the predicted cheapest passing configuration is in the measured top 2.
- **MoE is refused:** a mixture-of-experts lock with only the roofline and Vidur available is refused, not simulated.
- **No Poisson anywhere:** the arrival process always comes from the request sample.

---

## 8. Aligning the `llm-serving` branch

`llm-serving` (commit `2c31897`) branches from `main` at `04d8cb5`. What to do with each part:

| Part | Verdict | What to do |
|---|---|---|
| `registration.py`: plan from the lock (model, hardware, cost, latency vs SLO, load levels, quote) | **Keep** as `plan` mode (5.6) | Load levels from the requirements (5.3), not hourly-curve quartiles. Read requirements from the lock. Add `run` and `replay` modes, the preconditions (5.2), measurement storage (5.4) and teardown. |
| `registration.py`: `rank_configs`, `recommend_config`, `custom_pool`, GPU-per-replica choices | **Move to Stage 6** | Choosing a configuration is Stage 6's job. Stage 5 measures the locked one. |
| `registration.py`: managed endpoint as a probe | **Keep** | It matches 3.4. |
| `simulation.py`: Vidur subprocess runner, result parsing, exact-pair `eligible()`, refusing MoE and unprofiled pairs | **Keep**, as the Vidur engine behind the interface in 7.3 | Its refusal discipline is right. |
| `simulation.py`: `--interval_generator_config_type poisson` | **Change** | Replay the request sample's real arrivals. Poisson breaks a core rule. |
| `simulation.py`: trace from fitted log-normal samples (200 requests) | **Change** | Use the Stage 2 request sample (3.2). It keeps the real input/output relation. |
| `simulation.py`: one run at the locked configuration, using Vidur's bundled profiles | **Change** | Calibrate against Stage 5's measurements of the customer's own run (7.4). Bundled profiles may seed a profile, but the error must be measured on our points. |
| `simulation.py`: `compare` across other models and GPUs | **Remove from Stage 6** | Comparing models and GPUs is Stage 4's job and is already settled by the lock. If useful, propose it as a Stage 4 feature. |
| `open_models.py` / `shortlist.py`: always adding a Vidur-profiled model (`llama-3-8b` unrated, `llama-2-7b`) to every shortlist | **Remove** | The shortlist must never offer customers an outdated or unrated model to suit the simulator. Exercise Stage 6 with a test fixture lock or the demo instead. Keep the `vidur_profile` field on catalog models; it's useful. |
| `router.py` (cascade routing), `flips.py` (flip points), `use_cases.py` | **Keep, as a separate Stage 4 PR** | Not Stages 5–6. The router splits by input size as a stand-in for difficulty, so label it as a heuristic. Make sure each still matches the per-route stay-on-API baseline (Stage 4 now prices each route at its own model's rate). |
| `gpus.py` (A40 and others), `settings.py` (`ORBIS_VIDUR_DIR`, `ORBIS_VIDUR_PYTHON`) | **Keep** | |
| `docs/LLM_SERVING.md` (reverted) | Superseded by this brief | |

---

## 9. Rules that must not break

- **Provenance on every number:** each stored headline is a `Value` with a source, method and tier. Measured means measured; estimated means estimated.
- **Never assign T2.** Only Stage 7 may.
- **No invented numbers:**
  - Missing data gives `None` and a reason, or a refusal.
  - Never assume Poisson arrivals.
  - Never put a similar model's or GPU's profile in place of the real one.
- **Reproducible runs:** a run pins what it reads (lock id, request sample key, evidence ids, price snapshots) in `snapshot_ids`. Re-running a stage marks later stages stale (`orbis.platform.stages`).
- **Cost safety:** a quote before any spend, a hard budget cap, guaranteed teardown, and every provisioning action audit-logged.
- **Secrets:** cloud credentials go through `orbis.platform.credentials` (encrypted, audit-logged, redacted from job errors). Never log them.
- **Customer code:** never executed. Customer prompt content is never stored; the request sample holds token counts only.
- **Module shape:** follow the existing stage module pattern (preparer, executor, `register_routes`) and add the module to `PHASE_MODULES` in `orbis/platform/app.py`. Route modules must not use `from __future__ import annotations` (FastAPI resolves dependency aliases from live annotations).
- **Tests and lint:** every behaviour gets a test, written in the style of `tests/test_platform_*.py`. Run `PATH=$PWD/.venv/bin:$PATH python -m pytest -q` (all tests pass with Semgrep on PATH) and `.venv/bin/ruff check orbis tests` before handing back.

## 10. Build order

1. **Stage 2:** the request sample (3.2), plus the fingerprint fields `sample_key` and `sample_n`.
2. **Stage 4:** the requirements step at Lock (3.1), plus `requirements`, `routes` and `baseline` in the lock record.
3. **Stage 5:** `plan` mode aligned (section 8), then `replay` mode with fixtures and tests, then `run` mode with SkyPilot, the budget cap and teardown.
4. **Stage 6:** the engine interface; the roofline engine; Vidur as an engine (Poisson removed); calibration and conformal intervals; the selection rule; refusals; the Phase 6 view.
5. **Clean-up:** remove the forced Vidur models from the shortlist, and split `router`, `flips` and `use_cases` into their own Stage 4 PR.

## 11. Open decisions (ask the user; don't assume)

- Registration in the customer's cloud account, or an Orbis account.
- Whether locking an agent workload should require the quality spot check first.
- Default growth factor, and whether p95 or p99 is the default latency percentile.
- The budget cap's default (the quote, or the quote plus a margin).
