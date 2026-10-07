# LLM Serving — Stage 5/6, routing, flip points, use-case fit

This document describes everything added on the `llm-serving` branch: two new
pipeline stages (Registered, Simulated), three new shortlist-time analyses
(use-case fit, smart routing, decision flip points), expanded GPU/model
coverage, and the UI to drive all of it. It is written for engineers picking
up this code after the PR merges — what each piece does, why it exists, and
where the numbers come from.

Nothing in this feature set is a hardcoded percentage, threshold, or
candidate count. Every figure is either read from a priced/benchmark source,
derived from the customer's own measured traffic, or computed from a
statistical procedure (Wilson interval, lognormal integration, bisection
search) whose inputs are themselves measured or sourced. Where evidence is
missing, the feature says so explicitly rather than filling the gap with a
guess.

## Where this fits

The platform's stage rail is `Discovered → Profiled → ROI-assessed →
Shortlisted → Locked → Registered → Simulated → Canaried → Monitored`. Before
this work, the rail stopped being useful after Locked — picking a self-hosted
model told you nothing about what hardware to run it on or how it would
actually perform. Registered and Simulated close that gap:

- **Registered (Stage 5)** turns a self-hosted Lock into a concrete,
  user-editable GPU configuration (GPU model, tensor-parallel degree, batch
  size, precision), with a cost-ranked suggested starting point.
- **Simulated (Stage 6)** runs that configuration through a real discrete-event
  LLM-serving simulator (Microsoft Vidur) and reports real latency,
  throughput, and resource-utilization numbers — either for the one
  configuration, or across several candidates at once with a cost/SLO
  recommendation.

Both stages follow the existing stage-run contract: inputs (commit SHA,
upstream run ids) are recorded, a stale upstream run invalidates the stage,
and `current_run()` (not `shown_run()`) is what's served, so a project that
re-locks onto a different candidate never shows a plan computed against the
old one.

## Shortlisted additions (`orbis/economics/shortlist.py`)

Three things were added to every shortlist build, ahead of the stage work,
because Stage 5/6 and the Shortlisted view itself both need them:

### Use-case fit (`orbis/catalog/use_cases.py`)

Each shortlisted candidate (and the "stay on the API" baseline) gets a
`use_cases` field: which tasks (coding, long-context, tool-use, multilingual,
reasoning, vision, general chat) the model is strong or weak at, and the
workload's own inferred task mix (`task.use_cases`) with model suggestions
(`task.suggestions`) for each one. All of it is derived from the public
benchmark percentiles already loaded for quality comparison — there is no
separate leaderboard integration and no hand-authored "model X is good at Y"
table. The response always carries a caveat: this is benchmark-percentile
fit, not an eval run on the customer's own prompts.

### Smart routing (`orbis/economics/router.py`)

A cascade recommendation — "send the easy/cheap share of this workload's
traffic to a cheaper model, keep the rest on the current one" — with a module
docstring stating the design constraint directly: *"Nothing here is a fixed
number... every figure comes from the customer's measured traffic, the
benchmark evidence or a priced source."*

The share of traffic that's safe to route away is **not** a hardcoded
30/50/70 grid (an earlier draft had exactly that, and it was explicitly
rejected during development). Instead:

- `_supported_share()` computes a **Wilson score interval lower bound** on
  benchmark-parity evidence between the cheaper model and the current one —
  the fewer/weaker the parity benchmarks, the more conservative (lower) the
  recommended share, converging toward 0 with no evidence and toward 1 with
  strong, broad parity.
- The traffic volume behind that share is priced by **actually integrating
  the workload's fitted lognormal token-size distribution**, not by
  multiplying a flat mean — so a workload with high variance in request size
  gets a correspondingly different (and honest) routing economics number.
- Output is a full evidence dict: the share, the dollar impact, and exactly
  which benchmarks and traffic facts produced that share, so the UI (and a
  human) can see the "on which basis" answer directly rather than trusting a
  black-box percentage.

### Decision flip points (`orbis/economics/flips.py`)

Answers "at what traffic volume / API price does the cheapest option
change?" via **bisection search** (`_refine()`) against re-priced Monte Carlo
draws (`FLIP_DRAWS = 300` per re-pricing step) — not a closed-form formula,
because the cost functions being compared (API billing vs. self-hosted pools
with discrete GPU counts) aren't smooth. If no flip point exists in the
searched range, or the search can't converge, the response says so
(`{"available": False, "reason": ...}`) rather than returning a fabricated
number.

### `_traffic()` helper

A new `_traffic(w)` function packages the workload's fitted request-size
distributions (`family`, `params`, not just mean/p50/p95) plus its rate and
diurnal curve, specifically for Stage 5/6 to consume. This exists because of
a real bug found while building Stage 6 (see below): without `family`/
`params`, Vidur's input trace was built from a flat mean and looked
suspiciously uniform.

## Catalog additions (`orbis/catalog/`)

### GPUs (`gpus.py`)

Added `vidur_device` (which Vidur device key this GPU spec corresponds to,
`None` if Vidur has no profile for it) and a new spec:

```python
GpuSpec("A40-48GB", "nvidia", 48, 696, 149.7, None, 299, "pcie", 8, 0.30, 1.0,
        "NVIDIA A40 datasheet", vidur_device="a40")
```

plus `vidur_device="a100"`/`"h100"` on the existing A100/H100 specs and a
`"a40"` provider-name alias, so A40 is a fully first-class GPU option
everywhere the catalog is used, not just in Stage 5/6.

### Open models (`open_models.py`)

Added `vidur_profile: dict | None` to `OpenModel`, naming the Vidur model id
and which devices it's profiled for, per Vidur's own published device/model
coverage:

| Model | A100 | H100 | A40 |
|---|---|---|---|
| Llama-3-8B / 70B | ✅ | ❌ | ❌ |
| Llama-2-7b/70b, CodeLlama-34b, InternLM-20B, Qwen-72B | ✅ | ✅ | ✅ |

Two models were added to exercise this: `llama-3-8b` (A100 only) and
`llama-2-7b` (A100/H100/A40 — the one actually used for A40/H100 simulation
coverage). `candidates_for()` now always includes one Vidur-profiled model in
its result, labeled unrated, **never displacing an already-rated pick** — this
is what keeps a Vidur-simulatable option lockable on every shortlist, even
when it wouldn't otherwise rank. The two added models are honestly absent
from both current demo workloads' *visible, rated* candidates because their
4096-token context window is smaller than either demo workload's p95 input +
output size (4.6K–9.3K tokens) — that's correct behavior, not a bug: a model
that can't fit the workload's context shouldn't be recommended, only offered
for diagnostic/simulation purposes.

## Stage 5 — Registered (`orbis/platform/registration.py`)

Given a self-hosted Lock, builds an editable GPU plan:

- `gpu_options(model_id)` lists every GPU in the catalog with its VRAM,
  supported precisions, and whether Vidur can simulate it for this model —
  not filtered down to "the one the cost optimizer picked."
- `rank_configs()` / `recommend_config()` price every GPU/precision/
  tensor-parallel/replica-count combination that actually fits the model
  (`TP_STEPS = (1, 2, 4, 8)`) against the real catalog prices and the
  workload's traffic, and return the cheapest that meets capacity — this is
  the **suggested** starting point shown in the UI, never auto-applied.
- `custom_pool()` / `build_plan()` take a user-supplied config (`clean_config()`
  validates it, rejecting unknown GPU ids with a clear 422) and re-price it
  the same way, so "try a different GPU" and "the suggested config" go
  through identical cost math.
- `plan_for()` is what the stage executor calls; it reads the current Lock
  (never a stale one — see the `current_run()` fix below) and returns both
  the active plan and the suggested one side by side.

A managed-endpoint lock (no GPU to configure) is handled explicitly: Stage 5
still runs (a "probe" that confirms there's nothing to configure) rather than
erroring, and the API returns a clear `ValueError` message if a GPU config is
posted against one.

## Stage 6 — Simulated (`orbis/platform/simulation.py`)

### Vidur integration

[Microsoft Vidur](https://github.com/microsoft/vidur) (MIT license,
MLSys'24) is a CPU-only (after one-time real-GPU kernel profiling)
discrete-event LLM-serving simulator. It ships real timing profiles for
specific (model, GPU) pairs only and cannot model MoE architectures at all —
`eligible()` / `vidur_devices_for()` check this before offering a simulation,
so the UI never lets you simulate a combination Vidur has no evidence for.

`run_vidur()` invokes it as a subprocess with three CLI flags
(`--random_forrest_execution_time_predictor_config_prediction_max_prefill_chunk_size`,
`_max_batch_size`, `_max_tokens_per_request`) set from the trace's own p95
token sizes with a 2× safety margin — without these, Vidur's execution-time
predictor throws `KeyError` on any token count beyond its default 4096-token
prediction cache, which real (not synthetic-uniform) traffic routinely
exceeds.

`write_trace()` samples request sizes from the workload's **actual fitted
lognormal distribution** (via the `_traffic()` fields above), not a flat
mean — this is the fix for the bug where every "varied" request Vidur
simulated showed identical token counts.

### Results parsing

`parse_results()` reads Vidur's own output directory and returns the full
performance-results matrix:

- **TTFT** (time to first token)
- **TPOT** (time per output token)
- **E2E latency**
- **throughput** (parsed from Vidur's own `Simulation ended at: Xs` log line,
  combined with the trace's real request count — not estimated)
- **resource behavior** (GPU memory usage, MFU, busy-time percent — read
  directly from Vidur's own plot JSONs, which only report min/max, not mean;
  the parser reports exactly what Vidur reports rather than fabricating a
  mean)

`_against_slo()` checks these against the workload's SLO if one is set;
`_capacity_note()` flags under/over-provisioning.

### Single vs. compare mode

- `simulate()` (`mode="single"`) runs the one config from Stage 5 and returns
  its performance matrix, SLO check, and — since this was a specific ask
  during development — a comparison against the Stage 5 suggested config in
  the same response, so a single run doesn't require switching to compare
  mode just to see how it stacks up against the recommendation
  (`_vs_suggestion()`).
- `compare()` (`mode="compare"`) generates multiple hardware candidates, runs
  Vidur on each, and ranks them by a cost + SLO optimizer. The candidate count
  is a caller-supplied `limit` (`DEFAULT_COMPARE_CANDIDATES = 3`,
  `MAX_COMPARE_CANDIDATES = 20`) — not hardcoded to 3, so "compare top 10" is
  a normal request.

### Deriving from Stage 5, not from the raw Lock

`_from_registration()` / `_registered()` read Stage 5's actual saved (or
live-previewed) plan — including any custom GPU config the user chose —
rather than re-deriving hardware from the shortlist's original cost
optimizer. Before this fix, a custom GPU picked in Stage 5 had zero effect on
what Stage 6 simulated; this was a real bug, not a design choice, found and
fixed during development.

## Bug fixes found along the way

These were real, pre-existing (or newly introduced during this work)
correctness bugs, found and fixed while building the features above — listed
because they affect behavior outside the new stages too:

- **`orbis/economics/workload.py`**: `DEFAULT_INPUT`/`DEFAULT_OUTPUT` and
  `_sample()` checked for the distribution family `"lognorm"`, but the real
  fitter (`orbis/traffic/fit.py`) always outputs `"lognormal"`. This silently
  disabled the accurate/fast sampling path for every real customer workload,
  for all workloads, not just this feature. Fixed both the constants and the
  check.
- **Stage 5/6 serving stale plans**: both used `stages.shown_run()` (falls
  back to *any* past succeeded run) instead of `stages.current_run()` (the
  latest succeeded run that is also not stale). After a re-lock followed by
  failed attempts, this served an old plan from a completely different,
  long-gone lock. Fixed both to use `current_run()`.

## Frontend (`orbis/connect/ui/explorer.js`, `explorer.css`)

- GPU config form with a "use this" button for the suggested config, and a
  live re-estimate on edit.
- `pendingConfig` tracks which candidate/lock a chosen config or simulation
  mode applies to (`registered`/`for`, `simulated`/`simulatedFor`), so the
  header's generic "run again" button can't silently resend a stale config or
  fall back to single-mode after the user was looking at a compare result —
  both were real bugs during development, fixed the same way.
- Use-case pills on shortlist candidates, routing and flip-point panels with
  their full evidence tables (not just the headline number), and the full
  performance matrix plus comparison/recommendation view for simulation
  results.
- No GitHub link to Vidur (or any external project) is shown on the
  frontend — the attribution lives in this document and the module
  docstrings instead.

## Tests

New: `test_catalog_gpus_a40.py`, `test_catalog_use_cases.py`,
`test_economics_flips.py`, `test_economics_router.py`,
`test_platform_registration.py`, `test_platform_simulation.py`. Extended:
`test_catalog_quality_policy.py`, `test_economics.py`,
`test_platform_roi_shortlist.py`, `test_serve.py`.

Full suite: 748 passed (excluding four pre-existing tests that require
`boto3`, unrelated to this change). `ruff check .`: clean.
