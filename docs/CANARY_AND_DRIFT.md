# Stage 7 (Canary) and Stage 8 (Drift watch): how they work

Built against `IMPLEMENTATION_PLAN.md` steps 7 and 8 and `NEXT_STEPS.md` §5. Every number below that is a threshold is a
constant in the code and is returned in the API result, so a result always says what it was judged by.

## The two ideas

**A canary is the first time a prediction meets reality.** Stage 6 predicts. Stage 7 runs the recommended configuration on
real traffic and grades the prediction against what was measured. It is the *only* place a configuration can earn the
calibrated tier (T2), and the only place a saving becomes billable. Orbis never deploys anything (it has no write access to
production): it emits a manifest, the customer applies it, and the customer hands back what they measured.

**Drift watch is decision monitoring, not observability.** Most statistically significant drift doesn't matter. Stage 8
re-runs the cheap simulator on the new traffic and speaks only when the *recommendation, the SLO, the capacity, the cost or a
constraint would change*, or when prices open a real saving. It never shows a CPU graph.

## Stage 7: Canary

### The two beats (one stage, run twice)

1. **Run it with no measurements.** It writes `canary.json` with `status: awaiting_measurements` and the manifest:
   - the `vllm serve` command and Helm values for exactly what Stage 5 registered (model, GPUs per replica, precision, batch
     cap, replicas), so what runs is what was predicted
   - a LiteLLM router config per rollout step (1%, 5%, 25%), with the frontier model kept as the **holdout** the whole time
   - notes, e.g. that a non-16-bit precision is the least trustworthy prediction to grade
2. **The customer applies it, runs shadow or weighted traffic, and uploads two evidence files** (same upload box as every
   other evidence), then runs the stage again:

| Evidence kind | Format | Notes |
|---|---|---|
| `canary_requests` | JSONL (or a JSON array), one row per request: `ts`, `arm` (`canary` or `holdout`), `input_tokens`, `output_tokens`, `e2e_ms`, `ttft_ms`, `status`, `weight_pct`, `fallback` | `tpot_ms` is derived from e2e, TTFT and the output length when absent. Aliases for `arm` are accepted. Bad rows are counted by reason, never crash the run. |
| `canary_bill` | JSON `{"periods": [{"start", "end", "infra_usd", "api_usd?"}]}`, or FOCUS rows (`ChargePeriodStart`, `ChargePeriodEnd`, `EffectiveCost`) | `infra_usd` is FOCUS `EffectiveCost`: amortized cost after discounts and commitments. A day per period is best. |

### Producing real measurements: `orbis.canary.replay`

For the goal of comparing Vidur against a real GPU on the *same* inputs:

```bash
python -m orbis.canary.replay --trace <a Vidur run's request_metrics.csv> \
    --base-url http://GPU_HOST:8000 --model <name> --out canary_requests.jsonl --weight-pct 5
```

It replays a trace against any OpenAI-compatible server (vLLM) **at the trace's own arrival times**, with prompts of exactly the
trace's prefill length (token ids, so no tokenizer is needed) and a forced decode length (`min_tokens = max_tokens`,
`ignore_eos`), streamed, so TTFT and end-to-end are the client's own timings. Given a Vidur run's `request_metrics.csv` it uses
the very gaps and token counts Vidur simulated. Plain CSVs (`arrival_s, num_prefill_tokens, num_decode_tokens`) and token
counts with `--rate` (Poisson, `--seed`) work too. Failures become `status: error` rows. Standard library only, so it runs on the
GPU box as it is.

### Making the traffic: `orbis.canary.make_trace`

A canary needs traffic that steps through several distinct load levels and stays on each long enough to give windows:

```bash
python -m orbis.canary.make_trace --rates 1,2,3,4 --minutes-per-level 55 --window-s 300 --out trace.csv
```

It writes the CSV the replay tool reads (a warm-up window at the lowest rate, then each level in whole windows, Poisson arrivals)
and tells you **before you pay for a GPU** whether the plan can earn T2: distinct levels, requests per window, and at least 20
held-out windows. It prints the `--drop-first` (warm-up requests are sent, never graded) and `--align-s` (start on a window boundary
so no window straddles two loads) to replay with. See [CANARY_AWS_RUNBOOK.md](CANARY_AWS_RUNBOOK.md) for the whole procedure on EC2.

### What the second run does

1. **Reads** both files, windows the canary arm into 15-minute windows (`window_s` is a run parameter), and drops windows with
   fewer than 50 successful requests (their percentiles would be noise). Errors are counted in an error rate, not averaged into
   latency. Fallback requests (sent to the API instead) are not the canary's.
2. **Buckets the windows by load** (`measure.bucket_windows`): sorted by load, a new level starts where the next load is clearly
   more than noise above the last (the larger of 5% and 3 standard deviations of a window's own Poisson noise, about 1/sqrt of its
   request count), so one rate's ordinary spread stays one level; at most 4 buckets; a continuous load is split into quantiles.
3. **Predicts at the load that was actually seen.** Vidur is re-run once per bucket (1000 requests) at the deployed replica
   count, on a trace sampled from that bucket's *measured* request sizes. Every window then becomes one pair: (predicted,
   measured) for TTFT, TPOT and end-to-end at p50 and p90.
4. **Grades** (`orbis/canary/calibrate.py`):
   - alternate buckets, by load, are held out **whole**; near-identical neighbouring windows can't leak from calibration into
     validation, and the held-out buckets span the load range (including the high-load regime where Vidur's error is known to grow)
   - split conformal on the calibration buckets' relative residuals gives a 90% interval, with the finite-sample correction
   - the held-out measurements are then checked against it
   - error is reported per load bucket, **never pooled**
5. **Decides the tier.** `calibrate.earn_tier` is the only function that can return T2. For every constrained metric (TTFT p90
   and TPOT p90, when the customer has limits on them) **all three** must hold:
   - at least 20 held-out pairs
   - held-out coverage not significantly below 90% (one-sided exact binomial test, alpha 0.05)
   - held-out error (MAPE) at most 15%

   Otherwise it is T1 and `reasons` lists every unmet condition. No pairs at all is T0. A test scans the source and fails if
   anything else can assign T2.
6. **Rollout calls.** Per weight step: errors against the concurrent holdout (one-sided Fisher exact), and p90 against the
   customer's latency limits, giving `go` or `hold` with reasons. Orbis never widens anything itself.
7. **Savings** (`orbis/canary/savings.py`), IPMVP Option D, following the six clauses of the M&V plan:
   - baseline = the tokens the canary arm served, priced at the frontier rates **pinned in the lock** (so growth isn't a saving)
   - post = the real bill + the API cost of fallbacks + the lock's ops estimate
   - saving per bill period, line by line; the holdout checks the pinned rates against the provider's own bill when it is given
   - **floor** = a one-sided 95% lower bound on the mean daily saving across periods, only with 7 or more periods; below that it
     is `null` with the reason, never a guess. It is measured at the canary's share of traffic and is **not** extrapolated to a
     full cutover (that would be a prediction, not a verification). A small canary on an always-on GPU is honestly negative.
8. **Constraints** the customer set are checked against the measured p90s and the real monthly bill.

### Provenance

Every headline is a `Value`: measured numbers are `Method.MEASURED`, tier T1; the predicted p90s carry the earned tier (T2 only
if earned); the saving is `Method.DERIVED`, T1. **The gate's cost**: with two constrained metrics at a 5% level the gate rejects
genuinely well-calibrated data about 13% of the time (measured over 200 seeded trials). That is the safe direction: the remedy
is more canary traffic.

### Limits, stated in every result

- Vidur must be set up and must model the registered model and GPU. A managed endpoint, or a model without a Vidur profile,
  gets measurements, rollout calls and savings but nothing to grade, so no T2.
- Vidur's prediction is at each bucket's mean rate with Poisson arrivals; bursts inside a window aren't modelled.
- Quality on mirrored requests is not judged here.

## Stage 8: Drift watch

### Setting it up

Running **Monitored** creates one `monitor` per project, baselined on the Profiled run, and runs the first check. Parameters:
`interval_hours` (default 24) and `cost_alert_pct` (default 10: the plan's "cost moves more than X%", yours to change). After
that a `drift_check` job runs every interval **and re-queues itself**; exactly one is ever waiting. A check that fails is recorded
and the schedule goes on (monitoring that stops silently is worse). Running Monitored again re-baselines without giving T2 back.

### What a check does

1. **Baseline** = the *stored* evidence files the Profiled run pinned, parsed again (never samples re-synthesised from fitted
   parameters), narrowed to the routes the lock covers.
2. **New traffic** = evidence uploaded since, after the baseline's last request, the most recent 14 days of it.
3. **Compares** (`orbis/drift/stats.py`), with effect sizes against noise floors, not p-values:

| Signal | Statistic | Can trigger |
|---|---|---|
| Request sizes together | multivariate MMD (RBF, log space, median-heuristic bandwidth) on (input, output) | yes |
| Input length, output length | 1-D Wasserstein in baseline standard deviations, PSI alongside | says *what* moved |
| Request rate | Page-Hinkley on the daily request-count series | yes |
| Burstiness | log ratio of the p99 hour to the mean hour | yes |

   Every floor is **measured from the baseline itself**: the same statistic between random halves of the baseline (size signals,
   at the new sample's size, worst of 50) or between bootstrap resamples of baseline days (rate and burstiness, worst of 200, and
   including the uncertainty of the baseline's own mean and spread). A signal is material only when it beats the worst the
   baseline did to itself, so a resample of the same traffic stays silent and the threshold follows how noisy *this* customer's
   traffic is. The joint statistic catches an input/output correlation shift that each marginal misses. Against a usage export only
   the request rate is assessable, and the result says so. With too little data, a signal is "not assessable" with the reason.
4. **Decision-relative** (`orbis/platform/drift_decision.py`): the cheap simulator (the same roofline Stage 5 uses, under the same
   constraints) runs on the baseline and on the new traffic, **both measured the same way** (the registered plan sets the scale;
   the samples say what changed). It asks: would the **suggested configuration change**? Does the deployed one still **meet the
   latency limits and carry the new peak** (or has it stopped being able to serve the requests at all, e.g. a context window
   exceeded)? Does the **cost** it needs move more than the threshold? Is a **constraint** newly broken?
5. **Outward**: the registered configuration re-priced on the newest GPU price snapshots (a price drop or rise), and a *cheaper
   option* only if the market opened it since the lock; a gap that was already there when you decided is not news.
6. **Alerts**: a traffic alert needs a material shift **and** a decision change. Prices alert on their own. An alert is raised
   when its finding starts, not every check while it persists; it re-raises only after it clears and returns. Each carries its
   evidence and the stage to run again (**one-click re-decide**).
7. **T2 invalidation**: a conformal interval assumes the traffic it was calibrated on, and drift breaks that. If the traffic moved
   materially and a canary had earned T2, the monitor takes it back with the reason (`T1` shown, with the reason, in both phases),
   until a new canary re-earns it. This needs no decision change: exchangeability is gone either way.

### Delivery

In-app alerts with acknowledge, and an optional webhook (`ORBIS_ALERT_WEBHOOK_URL`) that every new alert is POSTed to as JSON
with a Slack-compatible `text` field. A webhook that is down is recorded on the alert and never fails the check.

### Limits

New traffic is evidence the customer uploads (live tailing and admin-API re-pulls aren't wired). Model releases aren't watched
(there is no feed). Email isn't built.

## API

| | |
|---|---|
| `GET /api/projects/{id}/canary` | the current run's result, uploaded evidence, the tier now (earned and invalidation), and the thresholds |
| `POST …/stages/canaried/runs` | `params.window_s` optional |
| `PUT /api/projects/{id}/evidence/canary_requests` / `canary_bill` | the uploads |
| `GET /api/projects/{id}/monitoring` | the monitor, the latest full check, the history, alerts, the tier now |
| `PUT …/monitoring` | `enabled`, `interval_hours`, `cost_alert_pct` |
| `POST …/monitoring/check` | check now |
| `POST …/monitoring/alerts/{id}/ack` | acknowledge |
| `POST …/stages/monitored/runs` | `params.interval_hours`, `params.cost_alert_pct` |

New tables: `monitor`, `drift_check`, `alert` (migration 0007). New evidence kinds: migration 0006.

## Where things are

```
orbis/canary/      measure.py (parse, windows, buckets, rollout)   bill.py   savings.py   calibrate.py (the only T2)
                   manifest.py   replay.py (the GPU-box tool)
orbis/drift/       samples.py   stats.py
orbis/platform/    canary.py   monitoring.py   drift_decision.py   (and settings.py: the webhook)
demo/platform/canary/make_samples.py     SYNTHETIC sample files for trying both stages
```

## Related fix made on the way

`orbis/platform/simulation.py` seeded Vidur's trace with Python's `hash()`, which differs in every process, so the same
configuration replayed different traces on different runs. It now uses a stable hash, and `_run_one` takes the number of requests.
