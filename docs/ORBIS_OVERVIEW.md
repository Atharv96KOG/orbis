# Orbis: the complete picture

*Test the decision. Not just the code.*

This document is for anyone who needs the whole context of Orbis: what it is, why it exists, who it is for, how it makes a
decision, and what each of its phases does. It starts from the problem and ends at the architecture. Nothing here assumes
you've read another Orbis document; the others are listed at the end for depth.

**Contents**

1. [What Orbis is](#1-what-orbis-is)
2. [Why it exists: the problem](#2-why-it-exists-the-problem)
3. [The idea](#3-the-idea)
4. [Market, customer and competition](#4-market-customer-and-competition)
5. [How Orbis works at a glance](#5-how-orbis-works-at-a-glance)
6. [The rules Orbis never breaks](#6-the-rules-orbis-never-breaks)
7. [Trust: how Orbis says how sure it is](#7-trust-how-orbis-says-how-sure-it-is)
8. [The nine phases in detail](#8-the-nine-phases-in-detail)
9. [Constraints: the limits you set](#9-constraints-the-limits-you-set)
10. [The simulation engines](#10-the-simulation-engines)
11. [Pricing and verified savings](#11-pricing-and-verified-savings)
12. [Why it is hard to copy](#12-why-it-is-hard-to-copy)
13. [The platform underneath](#13-the-platform-underneath)
14. [The wider vision](#14-the-wider-vision)
15. [Glossary](#15-glossary)
16. [Where things live, and further reading](#16-where-things-live-and-further-reading)

---

## 1. What Orbis is

**Orbis is the verified economic decision layer for AI inference.**

A company running AI features has to answer a chain of expensive questions: *Should we keep paying a frontier API (OpenAI,
Anthropic, Google), or run an open model ourselves? If we self-host, on which GPUs, bought, rented by the hour, or serverless?
How many, at what precision, with what settings? And once we've chosen, did we actually save what we thought?*

Orbis answers those questions from the customer's own data (their code, their logs, their bill), says **how sure it is** about
every answer (including saying "we don't know" and naming the cheapest experiment that would settle it), and then **measures
the saving against the customer's real bill**. That measurement is also how Orbis is paid.

In one sentence for each audience:

- **For a buyer:** "Tell us what you spend and how you use it, and we'll tell you honestly whether to change, what to change to,
  and then prove what it saved."
- **For an engineer:** a nine-phase pipeline (scan, fingerprint, breakeven, shortlist, register, simulate, canary, drift watch,
  change gate) where every number carries its source, every answer carries an evidence tier, and nothing is ever applied to
  production by Orbis itself.
- **For an investor:** a decision-and-verification layer that sits above free infrastructure tools, monetised as a share of
  *verified* savings, and made defensible by a growing dataset of predicted-versus-measured outcomes that competitors cannot
  download.

The tagline, *"Test the decision. Not just the code,"* has a literal form: the last phase is a check on infrastructure changes that
blocks a pull request whose predicted cost or latency impact crosses a threshold, the way a CI test blocks a merge that fails.

---

## 2. Why it exists: the problem

Four things are true at once for a company with real inference spend:

1. **The decision is large and nobody has measured it.** Inference bills grow quickly and the person who owns the infrastructure
   budget has been asked why. The engineer who suspects they are overpaying has no time to prove it.
2. **The tools that answer it disagree wildly.** Free web calculators for "API versus self-host" differ by **more than 10x on the
   same workload**: daily-token estimates for one workload range from a few million to 264 million depending on assumptions. None
   has a verified track record.
3. **Configuration is a solved, free problem; the economic decision is not.** NVIDIA gives away AIConfigurator inside Dynamo: it
   recommends tensor parallelism, batching and prefill/decode splits in about 30 seconds. Competing on "we find a better
   configuration" means competing with a free tool from the company that makes the GPUs. What nobody sells is the layer above it:
   *should you be on this hardware, or on an API, at all?*
4. **Savings claims are rarely verified.** Vendors publish self-reported savings percentages; some have been caught out on
   independent benchmarks. A CFO has no reason to believe a number the vendor computed against its own model.

There is also a fifth, quieter problem: **accuracy figures for simulators are mostly self-reported**, and a simulator can be right
on average and still pick a configuration that breaks the latency target in production. A tool that hides that is not safe to
base a spend decision on.

---

## 3. The idea

### 3.1 A decision layer, not an execution layer

Orbis does **not** replace vLLM, SGLang, TensorRT-LLM, NVIDIA Dynamo, SageMaker, Kubernetes or the GPUs. Those *execute* a
configuration. **Orbis decides which configuration should be run, and what the consequences of changing it are.**

```
        ORBIS  (the decision and the proof)
   ----------------------------------------------
   "run this, on that, because: ... confidence: ..."
        |
        v   a human approves, the customer applies
   vLLM / SGLang / TensorRT-LLM / Dynamo / an API / a managed endpoint
        |
        v
   GPUs, clouds, providers
```

### 3.2 Three things nobody sells together

1. **The economic decision.** Frontier API or self-host? And if self-host: bought, rented hourly, or serverless per-second? Decided
   from the customer's own measured traffic, not from a calculator's assumptions.
2. **An honest confidence level on every answer,** including a **refusal** when the evidence doesn't support an answer. A refusal
   names the cheapest experiment that would resolve it.
3. **Verified savings measured against the customer's own bill,** not against Orbis's model. That measurement is the billing basis,
   so Orbis's revenue is downstream of its accuracy.

### 3.3 Simulators are evidence, not the product

Orbis uses simulators (Microsoft's Vidur, LLMServingSim, NVIDIA's AIConfigurator, and others) as **interchangeable evidence
sources** behind one interface. That turns NVIDIA from a competitor into a free component Orbis benchmarks against, and it means
Orbis survives the next simulator release instead of being made obsolete by it. The simulators produce physics (how fast a
configuration runs); Orbis produces the decision.

### 3.3.1 What the LLM does and does not do

An LLM, where used, only parses a request into a structured scenario, calls deterministic tools, and explains the result. **It never
produces a performance or cost number.** Every figure comes from a deterministic computation, a measurement, or a sourced price.

### 3.4 The loop that never closes

```
   REAL SYSTEM -> UNDERSTAND (code, runtime, traffic, bill)
        ^                |
        |                v
   re-decide when   DECIDE (breakeven, shortlist, simulate under your constraints)
   traffic moves         |
        |                v
   DRIFT WATCH <----  PROVE (canary: predicted vs measured; verified saving)
```

Traffic changes, prices change, models improve. Orbis keeps watching the traffic fingerprint and re-decides when (and only when)
the answer would change. That is the recurring relationship, and it is decision monitoring, **not** a Datadog replacement.

---

## 4. Market, customer and competition

### 4.1 Who buys it

The target is a company spending enough on inference that the decision matters, but without a dedicated inference-optimisation team.
Below roughly **$20k a month** the savings don't cover the engineering effort to change; above roughly **$2M a month** the company
has hired people to do this in-house.

| | |
|---|---|
| Company profile | Series B to D, or a mid-market enterprise team; **$20k-$500k a month** on inference or frontier APIs |
| Economic buyer | VP Engineering, CTO or Head of Platform: owns the infrastructure budget and has been asked why it is growing |
| Technical champion | the staff or principal engineer who already suspects they over-pay but has no time to prove it |
| Blocker | the person who will ask "how do you know?", usually the same staff engineer; the confidence tiers and the verified-savings method exist for them |
| Economic co-signer | FinOps or the CFO, once savings are verified |
| First hook | a free scan that finds frontier-API calls nobody had inventoried, with a priced breakeven attached |

Typical roles who *use* it: ML platform engineers, SREs, infrastructure engineers, cloud architects.

### 4.2 Qualifying signals for a design partner

Production traffic; a meaningful GPU or API bill; a clear latency or throughput objective; a serving stack Orbis can read; telemetry
or logs from which a traffic fingerprint can be built; and a specific infrastructure decision they are currently struggling with.
A company with no traffic yet can still be served from a workload archetype, but the answer is labelled a prior, never a measurement.

### 4.3 The two doors

Both doors run **the same engine, with the same traffic fingerprint and the same confidence tiers**: one pipeline, two entry points.

- **Door A: on a frontier API, wondering about self-hosting.** The cheapest way in: no infrastructure to inspect, just logs and a
  usage export. The question they ask is Phase 3's. Most will be told *stay on the API*, and that honest answer is what earns the
  next conversation.
- **Door B: already self-hosting, unsure the setup is right.** Higher intent and contract value, and the full engine applies. These
  customers usually have idle GPU capacity they can't see.

### 4.4 The competitive landscape

| Alternative | What it does | How Orbis differs |
|---|---|---|
| NVIDIA AIConfigurator / Dynamo profiling | Free configuration finder (TP, batching, P/D splits) in about 30 s | Orbis benchmarks against it publicly and adds the decision above it. NVIDIA's tooling will never recommend AMD, TPU, Trainium or "stay on the API". |
| Free web calculators | Quick API-vs-self-host numbers | They disagree by more than 10x; none is measured against a bill. Orbis shows that spread, then its own interval, then the measured outcome. |
| Cloud-cost tools (CAST AI, Sedai, nOps and similar) | Read-only cloud cost and savings; savings-share pricing | Same read-only onboarding norm and a similar pricing model, but they optimise cloud spend generally. Orbis builds the graph specifically to price an *inference decision*, and verifies against a pre-agreed counterfactual. |
| Simulators (Vidur, LLMServingSim, Revati) | Predict how a configuration performs | Inputs to Orbis, not rivals. Orbis adds workload fingerprinting, search, constraints, confidence, canary and billing. |
| Router and gateway vendors with self-reported savings | Claim a percentage saved | Orbis publishes its own coverage numbers, its refusal log and its failure modes, and bills on the *lower bound* of verified savings. |

### 4.5 Structural advantages

- **Neutrality.** Orbis has no hardware to sell, which is what makes a recommendation to leave a vendor credible.
- **The honesty brand.** Published coverage numbers, a public refusal log, billing on the lower bound. A vendor whose revenue is a
  percentage of *claimed* savings cannot adopt this without admitting what its current numbers are worth.

### 4.6 What Orbis is not

- Not an inference server, and not an autoscaler (it never resizes capacity inside a request path).
- Not a migration tool: it recommends and verifies; the customer applies.
- Not a generic observability or AIOps platform: it answers "what should we change?", not merely "what happened?".
- Not a generic distributed-system simulator: it only quantifies what has validated physics behind it, and refuses the rest.
- Not an LLM performance oracle: the LLM never computes a latency or a cost.

---

## 5. How Orbis works at a glance

Nine phases. **Phases 1-4 are free and need read-only access only.** Billing starts at Phase 7, on measured outcomes only, and the
loop from Phase 8 back to Phase 2 is the recurring revenue.

```
  FREE, READ-ONLY                                   HARDWARE / REAL TRAFFIC          RECURRING
  ------------------------------------------      --------------------------      --------------------------
  1 Scan -> 2 Fingerprint -> 3 Breakeven -> 4 Shortlist+Lock
                                                    |
                                  5 Register -> 6 Simulate -> 7 Canary & verify  <-- billing starts here
                                                                  |
                                       9 Change gate <- 8 Drift watch   (loops back to 2 when traffic moves)
```

| # | Phase | One-line job |
|---|---|---|
| 1 | **Scan** | Find every place the company calls a frontier model, and what surrounds it |
| 2 | **Traffic fingerprint** | Describe how it is really used: volume, token sizes, arrival shape, from the company's own logs |
| 3 | **Breakeven gate** | Is self-hosting worth considering at all? An interval, with an honest "stay on the API" when not |
| 4 | **Shortlist and lock** | Narrow every model, GPU and way of paying to a few candidates; lock one as a signed decision |
| 5 | **Register once** | The one hardware touch: profile the locked model on the locked hardware, benchmark it on real replayed traffic |
| 6 | **Simulate** | Evaluate configurations on CPU, each with its own confidence, under the customer's constraints |
| 7 | **Canary and verify** | Run the winner on a slice of real traffic, grade the prediction against what happened, earn the confidence tier, verify the saving |
| 8 | **Drift watch** | Watch the traffic and the market; speak only when the decision would change |
| 9 | **Change assurance** | A CI check that blocks an infrastructure change whose predicted cost or latency impact crosses a threshold |

The nine states are enforced as a **state machine**: a stage can start only when every stage before it has a current result, and
re-running a stage marks everything downstream stale. The UI shows them as a rail of phases.

---

## 6. The rules Orbis never breaks

These apply to every phase and are enforced in code, not left to convention.

1. **No bare numbers.** Every stored figure is a *provenance value*: `{amount, unit, source, retrieved_at, method, confidence tier}`.
   Method is one of *measured, estimated, prior, extracted, derived*. A derived number takes the weakest tier and the oldest date of
   its inputs. The UI can answer "where did this come from?" for any number in one click.
2. **Measure beats estimate beats prior,** and each is always labelled. If the customer's own bill or logs can answer, those are used;
   a published default fills only a gap and is tagged T0.
3. **Detection proposes, a human confirms.** Findings are shown with their evidence (file and line, matched rule); the customer
   confirms or corrects before anything downstream depends on them. Corrections become detector test cases.
4. **Each stage gates the next,** and gates are mechanical. For example the shortlist refuses to start while the breakeven verdict is
   "stay on the API", unless a reason is given and recorded.
5. **Reproducible runs.** A run records its inputs when it is created: the commit, the evidence files, the price snapshots, the
   upstream runs, its parameters and the code version. Any report can be regenerated.
6. **Read-only, and never execute customer code.** Repository access is read-only; scans run on a fresh clone with nothing executed;
   cloud access is read-only; evidence is uploaded, not pulled with write credentials. Orbis **never changes production**: it emits a
   manifest and a human applies it.
7. **Human approval before any infrastructure change.**
8. **The calibrated tier (T2) is earned in exactly one place:** a completed canary. No other path can assign it.
9. **Never calibrate against simulator output.** Calibration is always prediction versus an *external* measurement; a simulator
   checking itself proves nothing.
10. **Secrets are encrypted at rest** (with key rotation), every use is audit-logged, and quality checks store verdicts only, never
    prompts or responses.

---

## 7. Trust: how Orbis says how sure it is

The product's differentiator is that it says how sure it is, and sometimes says it does not know. That is mechanical, not rhetorical.

### 7.1 The tiers

| Tier | Meaning | What earns it |
|---|---|---|
| **T0 prior** | No observed traffic, or an estimate from a published archetype or a formula, with wide bounds | The default for a cold start, and for any figure filled from a prior |
| **T1 profiled** | Real captured traffic and/or a real hardware profile, but no measured outcome of the prediction yet | A traffic log, a registration run, or a measurement |
| **T2 calibrated** | The prediction has been checked against measurement for this workload | A completed canary. Nothing else |
| **REFUSED** | There are no grounds to answer | See below |

REFUSED is an *answer status*, not a tier: a refused answer carries no number at all.

### 7.2 What triggers a refusal

1. The configuration needs a feature the engine does not support (mixture-of-experts or speculative decoding on Vidur, for example).
2. The traffic fingerprint falls outside the support of the calibration data.
3. Engines in the ensemble disagree on whether a configuration meets the SLA.
4. The confidence interval straddles the SLA threshold, so the answer flips depending on where reality lands.
5. **Every candidate breaks a constraint the customer set** (see section 9).

**Every refusal names the cheapest experiment that would resolve it** ("run a two-hour canary on one H200"; "raise the budget to at
least $X a month"), rather than stopping at "unknown".

### 7.3 The evidence Orbis publishes

- **Empirical coverage per tier:** "our 90% intervals contained the measured value in X% of N canaries", whatever X is.
- **Error broken out** by load fraction, model class and co-located versus disaggregated serving, never one pooled figure (error
  roughly doubles between 85% and 95% of capacity, so a pooled number hides the regime where decisions are made).
- **Decision accuracy** alongside metric error: did the predicted best land in the true top-k, and did the SLA pass/fail call match?
  A simulator can be accurate on average and still pick a configuration that fails its SLA.
- **The refusal log:** every case declined, with the reason.

### 7.4 How a confidence interval is made

Orbis uses **split conformal prediction** on simulator residuals measured against *real* outcomes, binned by regime. It is
distribution-free and carries a finite-sample coverage guarantee **under exchangeability**, meaning the traffic stays like the
traffic it was calibrated on. Drift breaks exchangeability, which is exactly why the drift watch (Phase 8) takes a calibrated tier
back when it detects material change.

Validation always holds out **whole cells** (for example a whole load level, or a whole GPU x model x workload shape), never random
samples, so near-identical neighbours can't leak between calibration and validation.

---

## 8. The nine phases in detail

Each phase below says what it is, why it earns its place, what it needs, how it works, and what you get.

### Phase 1. Scan  *(stage: Discovered)*

**What it is.** Read-only access to the repository, infrastructure-as-code and (optionally) runtime evidence produces one dependency
graph with every service that calls a frontier model API flagged automatically.

**Why it earns its place.** It is the acquisition motion. The moment that sells is *"you have four services calling OpenAI and two
of them are not in your cost allocation."* Read-only onboarding is also the industry norm for cost tools, so anything heavier loses
deals at the security review.

**Access.** The customer connects the system's repositories, read-only: through the Orbis GitHub App (which Orbis refuses if it
can write, and which yields a one-hour, one-repository token per use), with an access token for any HTTPS git host (stored
encrypted; refused where the host says it can write), or with nothing for a public repository. Each run pins every repository's
head commit, fetches exactly those commits into a private workspace, and never runs anything it fetched.

**The System Graph.** From the same files, Orbis maps the system: the repositories; components (directories with a build or package
marker); compose services and Kubernetes workloads, with the dependencies their files declare (`depends_on`, an env URL naming
another workload or a Service selecting it, the code a service is built from); container images; and every Terraform root module
found, with its blocks and references. Every edge cites the file and line it rests on, and nothing is linked on a resemblance of
names: a URL host that matches no workload, or several, links nothing. The model calls below are laid over it, each attached to the
component, workload, Terraform block or repository whose files hold it.

**How it finds the calls.** Three independent evidence layers, merged, every edge labelled with its source:

- **Code layer.** Dependency manifests (`openai`, `anthropic`, `google-genai`, LangChain, LiteLLM and so on); a versioned
  **Semgrep** ruleset for SDK call sites and raw HTTP to provider hosts; configuration and environment (API-key variables,
  `*_BASE_URL`); model-name resolution across files (including a constant or an env var that holds the model); self-hosted engines
  (vLLM, SGLang, TGI, Triton, with their images and `--model` arguments); Terraform plan or state JSON (resources being destroyed
  are skipped). Prompt wording and commented-out code are never read as evidence.
- **Runtime layer.** Evidence the customer uploads from production: OpenTelemetry traces and service-graph metrics, DNS logs (Route 53
  Resolver, CoreDNS), egress logs (Envoy, Squid), and a cost allocation.
- **Reconciliation.** Code and runtime are compared per (service, provider). *"In code but no traffic"* and *"traffic but no code"*
  are reported as **separate findings**, and neither is treated as a bug. Frontier-calling services that are missing from the cost
  allocation are called out.

**Usage detection.** For each call site it works out *how* the model is used: tool calling, agent loop, structured output,
classification, retrieval, multi-turn, streaming or interactive, batch, vision, reasoning, embeddings. Each signal has a strength:
**definite** (the call's own arguments), **strong** (the enclosing function), **likely** (the file or service), **measured** (from
Phase 2 traffic, e.g. the Batch-API share). Only measured, definite and strong signals may drive decisions such as feature filters
or latency targets; *likely* signals only steer which benchmarks are read.

**What you get.** A graph and a list of detections with `file:line`, provider, model (or "unresolved"), service and the evidence
for each. The person confirms, corrects or adds. It must fire on a frontier-API repository and stay silent on a self-hosted one;
that is tested both ways on labelled repositories.

### Phase 2. Traffic fingerprint  *(stage: Profiled)*

**What it is.** The real request volume, token counts, latency and arrival shape of each call site, read from telemetry the system
already emits. **No new instrumentation.**

**Why it earns its place.** Every number downstream is computed from it. It is also the honest answer to "where do your inputs come
from?": they come from the customer's own logs, not Orbis's assumptions.

**Sources, best first.**

1. Provider usage and cost APIs (OpenAI and Anthropic admin APIs with a read-only key; 30+ days of history and the customer's
   *actual* spend, including negotiated and caching discounts). Gives volume and seasonality, not per-request shape.
2. Existing per-request telemetry: gateway logs (LiteLLM, Helicone, Portkey, Langfuse), OpenTelemetry GenAI spans, dashboard
   exports (CSV or JSON).
3. A questionnaire or workload archetype (coding, conversation, API/batch, coding-agent) when nothing else exists, **always labelled a
   prior and never presented as measured reality.**

**How it works.**

- Parsers are tolerant: malformed rows, mixed timezones and schema drift are counted by reason and reported, never fatal. They read
  several generations of OpenTelemetry GenAI attribute names (the conventions are still evolving and old names silently under-count).
- Duplicate evidence is not double-counted; volume is scaled over the export's true window.
- **Arrival shape is fitted, not assumed.** Production LLM traffic is often burstier than Poisson (coefficient of variation above
  1), and the best-fitting family differs by workload, so Orbis fits exponential, gamma, Weibull and log-normal per time window and
  picks by goodness of fit (AIC). A single Poisson rate would under-provision and quietly invalidate every latency prediction.
  Burstiness is reported as the inter-arrival CV and the peak-to-mean ratio.
- Token sizes get empirical percentiles plus a log-normal fit.
- **Minimum samples before a statistic counts as measured:** 200 requests for a size distribution, 500 requests and one day for a
  rate, three fitted windows for an arrival shape, seven days for a monthly volume. Below that the property is reported but labelled
  T0 (a prior), and a route with no measured traffic gets **no volume**, never an invented one.
- One fingerprint **per route** (provider, model, service where the source says), not per repository. A route's tier is its weakest
  property.

**What you get.** A fingerprint per route with its volume, arrival shape, token distributions, latency, usage signals and a computed
tier *with the reasons*.

### Phase 3. Breakeven gate  *(stage: ROI-assessed)*

**What it is.** Given the fingerprint, is self-hosting worth considering at all? The answer is an **interval, not a point**, clearly
labelled as a pre-registration forecast, not a measurement.

**Why it earns its place.** It is the first real proof point, it costs nothing to produce, and it **gates everything after it**:
nobody sees hardware options until the traffic says hardware is worth discussing. The honest output is frequently **"stay on the
API"**, and the logic is tested to produce it.

**How it works.**

- **Current spend is measured, not estimated:** from the provider's own cost report when available, otherwise tokens times a
  reconciled price.
- **Prices are reconciled across sources.** Official provider pages, LiteLLM's price map and OpenRouter are compared; a price is
  **verified** only when sources agree, a **conflict** is surfaced and never averaged away, a **single-source** price is flagged, and a
  **contracted** price from the customer's own rates always wins. Snapshots are dated, hashed and age-checked.
- **A full total-cost-of-ownership bill per option, not just GPU-hours:** GPUs for average traffic, spare capacity for peaks and
  headroom, an N+1 replica, unused GPUs in whole instances, egress, monitoring, **engineering time and on-call as explicit editable
  assumptions**, and for owned hardware power x PUE, colocation and depreciation. Costs a buyer would raise in a dispute go in from
  the start.
- **Throughput from an analytical roofline** (memory-bandwidth-bound decode, compute-bound prefill, MoE active parameters, KV cache,
  quantization, tensor-parallel scaling), with a burst correction for queueing.
- **A Monte Carlo over the uncertain inputs** (2000 seeded, paired draws over prices and their volatility, real throughput against the
  estimate, safe utilisation, headroom, FTE count, depreciation) producing P10-P50-P90.
- **Every assumption is visible and overridable,** and the lock later records exactly which set applied.

**What you get.** Per route a verdict (*save*, *stay on the API*, or *inconclusive*) and alongside it: the cheapest experiment that
would settle an inconclusive verdict, a "when to switch" table (the volume at which each option breaks even), the **calculator
spread** (how far naive calculators land from each other and from Orbis's interval), and a sensitivity view of which assumption flips
the answer.

### Phase 4. Shortlist, then lock  *(stages: Shortlisted, Locked)*

**What it is.** Every cloud, every accelerator and three ways of paying (buy, rent, pay per use), narrowed to a handful of candidates
beside "stay on the API". Then one is **locked** as a signed decision record. Still free, still zero GPU-hours.

**Why it earns its place.** It is the question with real money attached and no incumbent. Buy versus rent versus serverless is decided
by utilisation, and utilisation comes out of the fingerprint rather than a guess.

**How it works.**

- **Candidate models.** Open models whose objective benchmark results are on par or better than the frontier model they would replace,
  and whose context window fits the workload's p95 request, cheapest-to-run first.
- **Ways to run each.** Managed per-token endpoints (including Bedrock, Vertex and Azure AI Foundry, and open-weight hosts such as
  Together, Fireworks, Baseten and Modal), rent (on-demand, autoscaled, spot, reserved one- and three-year), serverless, buy, and
  hybrid (base load on reserved or owned, bursts on serverless or spot, shaped by the diurnal curve).
- **Vendor-agnostic hardware:** NVIDIA, AMD, TPU, Trainium and Inferentia, Gaudi. Pricing comes from live sources (hyperscaler price
  APIs, neocloud marketplaces) plus dated seeds for what has no API; rent economics are a *distribution*, not a point, because GPU
  rental prices swing.
- **Allocation is an optimisation, not a search:** an integer linear program (in the style of Berkeley's Melange) assigns request-size
  buckets across GPU types. The list is then cut to the best per hyperscaler, per model, and non-NVIDIA alternatives.
- **Quality, per option, from objective evidence first.** Per-benchmark public results (Epoch AI, the Berkeley Function-Calling
  Leaderboard) tagged by capability, with the *focus following the workload* (tool use for agents; long-context only when p95 input is
  large). Verdicts: better / on par / mixed / weaker / much weaker / not measured, each with citations. A public blind-preference
  prior (LMArena) is the fallback.
- **An opt-in spot check on the customer's own prompts:** each prompt goes to the candidate and to the model it would replace; a
  judge from a **neutral third vendor** (never the same vendor as either side) compares the answers blind, **in both orders** to cancel
  position bias, and only verdicts that hold either way count. Results come with a Wilson interval; **only verdicts are stored,
  never prompt or response text,** and withdrawing the sample prompts stops a queued check.
- **Data terms are checked against the customer's requirements:** training on prompts, retention, zero-retention availability,
  certifications (SOC 2, HIPAA and so on), read from each provider's own documents, dated and cited. An option that **fails** is
  dropped; one whose terms are **unknown** is flagged, not hidden.
- **Usage rules.** Tool calling requires endpoints that list tool support; a JSON response format requires endpoints that support it;
  batch work gets a relaxed latency target and Batch-API pricing.
- **Use-case fit, smart routing and flip points** accompany every shortlist: which tasks each model is strong or weak at (derived
  from the same benchmark percentiles); a routing recommendation that sends the safe share of easy traffic to a cheaper model, where
  the share is a **Wilson lower bound** on benchmark parity, not a fixed percentage; and the traffic volume or API price at which the
  cheapest option would change (found by bisection against re-priced draws, never a closed-form guess).

**The lock.** A persisted record signed with HMAC-SHA256 (key rotation keeps old locks verifiable). It contains the decision, every
upstream run, the commit, the effective assumptions, every price snapshot, the code version, and the **baseline**: the locked-in API
cost of the covered routes at the pinned prices, which becomes the counterfactual for savings verification. It is labelled
*pre-registration*. If the lock is a **managed endpoint** there is no hardware to register, and Phase 5 becomes a short
latency-and-quality probe while Phase 6 is skipped. That path is common for small and mid workloads.

### Phase 5. Register once  *(stage: Registered)*

**What it is.** The one moment real GPUs are touched before deployment: the locked model on the locked hardware, profiled and
benchmarked against a replay of the customer's own traffic, under a hard budget cap.

**Why it earns its place.** It converts a generic prior into a calibrated model of *this customer's model on this hardware*. The
economics are the heart of the pitch: roughly one CPU-hour to search hundreds of configurations afterwards, versus tens of thousands
of GPU-hours to explore them by deploying (Vidur's own paper's comparison, quoted with its conditions).

**What it lays out.** Reading the signed lock (and checking its signature), Registration produces a plan with every setting the run will
use and what it will cost:

- **The model:** what was locked, its parameters (and active parameters for a mixture of experts), context, licence, provider.
- **The hardware, per pool:** GPU, GPUs per replica (tensor parallel), precision, instance, region, price per GPU-hour, the serving
  settings (batch size, the most the memory allows, KV-cache and weight memory, tokens per second), replicas at peak and the most GPUs
  that implies.
- **An editable GPU configuration.** The person can change the GPU, GPUs per replica, precision, batch size, a GPU cap or their own
  negotiated price, and the serving speed, GPUs needed, latency and cost are **re-estimated live**. Orbis also shows a cost-ranked
  **suggested** configuration and a list of every GPU with whether the simulator has a real profile for it; **a suggestion is never
  applied for you**.
- **Cost and latency:** monthly cost with its range, TTFT and TPOT against the SLOs, an end-to-end estimate.
- **The constraint check:** the plan is judged against the customer's constraints (section 9), with a verdict per limit.
- **The benchmark plan.** Load points are the **quartiles of the customer's own hourly load curve** up to its peak, each at the
  per-replica rate it implies, with at least 200 requests per point (the count that makes a size distribution count). The GPU-hours and
  quote follow from these. A hard budget cap auto-terminates the run.

**Measuring, as built.** Orbis rents no hardware itself. The plan carries the benchmark kit (what to run, at which load points, what
it should cost); the customer runs it on the locked GPU and uploads the results (`registration_results`), and the next run marks the
load points measured and calibrates Phase 6 from them. The design of a fully automated run follows.

**The real run.** (1) **Operator-level profiling** (the simulator's MLP and attention profilers for this model on this GPU, **at the
precision actually locked**: an FP16 profile does not transfer to FP8), cached per (model, GPU, precision, engine version) so no one
pays a first-run delay twice; (2) a **ground-truth benchmark** with vLLM serving the model while a trace sampled from the fingerprint
is replayed at three to five load points, recording TTFT, TPOT, end-to-end, throughput and errors. Typically 1-3 GPU-hours, quoted up
front. The exit condition is that a measured point reproduces within tolerance on a second run. Those measured points are what
calibrates Phase 6.

**A managed endpoint** has no hardware: Registration becomes a **probe** of the endpoint (same load points, per-token cost).

### Phase 6. Simulate  *(stage: Simulated)*

**What it is.** Many configurations (batching, parallelism, replicas, precision, disaggregated prefill/decode where supported)
evaluated on CPU, each tagged with its confidence, under the customer's constraints.

**Why it earns its place.** It is what makes the search tractable. It is also the most replaceable part of the product, which is why it
is deliberately pluggable (section 10).

**How it works.**

- **Honest eligibility.** A simulator ships real profiles for a short fixed list of (model, GPU) pairs. A locked model or GPU that is
  not an exact match is **refused with the reason** and with the models it *can* simulate, rather than simulated against someone else's
  profile ("a guess wearing a measurement's clothes"). Mixture-of-experts models that Vidur cannot model go to the roofline only, or
  to an engine that supports them.
- **A trace sampled from the customer's own measured request-size distribution** (never a simulator's bundled example traces), at the
  workload's measured rate, replayed through the simulator as a subprocess. Its output is parsed into percentiles for TTFT, TPOT and
  end-to-end, plus resource behaviour (peak GPU memory, MFU, busy time). Nothing is invented that the simulator did not produce.
- **Single mode** simulates the one registered configuration, checks it against the SLOs at its simulated p90, reports whether queueing
  shows it under-provisioned, and says whether it is the Stage 5 suggested configuration or a different choice.
- **Compare mode** takes up to 20 hardware candidates (distinct GPUs first, so "top N" means N real alternatives), runs each through
  the simulator, judges every one against **all** of the customer's constraints on the simulator's own p90, and **recommends the best
  by the customer's objective among those that hold**. If none holds, nothing is recommended: the answer is a refusal that names the
  nearest candidate and what would make it pass.
- **Search.** The space is small enough to enumerate (replicas, TP/PP, max batched tokens, chunked prefill, quantization, scheduler,
  traffic scenarios such as today, 2x growth and peak day), so the sophistication goes into choosing *which finalists to canary*
  (cost-aware Bayesian optimisation), not into the sweep.
- **Confidence by distance from what was measured.** Same GPU and model within the measured load range gives T1 with conformal
  intervals; outside that range the interval widens and is flagged extrapolated; an unprofiled GPU or precision is refused with
  "register this one too". The recommendation is the cheapest configuration whose **upper** bound meets the SLO, not its point
  estimate.
- **Decision accuracy is reported alongside metric error.**

**For managed endpoints** this phase reports that Phase 5's probe is the measurement and stops.

### Phase 7. Canary and verify  *(stage: Canaried)*

**What it is.** The recommended configuration meets real traffic, and the prediction is graded against what happened. A **canary** is
the first time a prediction meets reality. This is the phase where money changes hands, because it is simultaneously **the trust
mechanism** (it is the only way to earn T2), **the billing mechanism** (it produces the verified saving) and **the moat input** (every
canary adds a residual to a dataset competitors cannot download).

**Orbis never deploys.** It has no write access to production. The phase works in two beats, both the same stage:

**Beat 1: the manifest.** Run with no measurements and Orbis writes a manifest for *exactly what Phase 5 registered*, so what runs is
what was predicted:

- the `vllm serve` command (model, tensor-parallel size, dtype, quantization flag, max sequences, max model length)
- Helm values (replica count, resources, vLLM settings)
- a **LiteLLM router configuration for each rollout step (1%, 5%, 25%)** with the frontier model kept as a **holdout the whole time**
  (a managed endpoint gets a routing-only manifest)
- notes, for example that a non-16-bit precision is the least trustworthy prediction to grade

The customer applies it and runs **shadow** traffic (mirrored, zero user impact) or **weighted** traffic.

**Beat 2: grading.** The customer uploads two evidence files:

| Evidence | What it holds |
|---|---|
| `canary_requests` | One row per request for **both arms** (`canary`, `holdout`): time, token counts, end-to-end latency, time to first token, status, rollout weight, and whether it fell back to the API. Time per output token is derived when absent. |
| `canary_bill` | The real infrastructure bill per period (FOCUS `EffectiveCost`: amortised cost after discounts and commitments), optionally the holdout's real API spend. |

Running the stage again does the following:

1. **Windows.** The canary arm is cut into fixed windows (default 15 minutes, adjustable). A window needs at least **50 successful
   requests** or it is dropped as noise. Latency percentiles are over successful requests; errors are counted as an error rate, never
   averaged into latency.
2. **Load buckets.** Windows are grouped by the load they saw. A new level starts when the next load is clearly more than noise above
   the last (a window's own Poisson noise is about one over the square root of its request count), so one rate's ordinary spread stays
   one level.
3. **Prediction at the load that was seen.** The simulator is re-run once per bucket at the deployed replica count, on a trace sampled
   from that bucket's *measured* request sizes. Each window becomes one **pair**: (predicted, measured) for TTFT, TPOT and end-to-end
   at p50 and p90.
4. **Grading, validated on whole groups.** Alternate load buckets, in order of load, are **held out whole**. A 90% split-conformal
   interval is built from the other buckets' relative residuals, then checked against the held-out measurements. Error is reported
   **per load bucket, never pooled**, along with whether the SLO pass/fail call matched.
5. **The tier.** For every metric the customer constrained, **all** of these must hold to earn **T2 calibrated**: at least **20 held-out
   pairs**; held-out coverage **not significantly below 90%** (one-sided exact binomial test); held-out error (MAPE) **at most 15%**.
   Otherwise the result is T1 and lists every unmet condition. No pairs at all is T0. This is the only code in Orbis that can award T2.
6. **Rollout calls.** For each weight step: canary errors against the concurrent holdout's (Fisher exact test) and p90 latency against
   the customer's limits, giving **go** or **hold** with reasons. Orbis never widens anything itself.
7. **The verified saving (IPMVP Option D):**
   - **Baseline** = the tokens the canary arm actually served, priced at the frontier rates **pinned in the lock**. It is volume-adjusted
     on post-change traffic, so growth never looks like a saving.
   - **Post** = the real infrastructure bill + the API cost of any request that fell back + the lock's engineering/ops estimate.
   - Savings are written **line by line per bill period**. The holdout checks the pinned rates against the provider's own bill.
   - The **billable floor** is a one-sided 95% lower bound on the mean daily saving across bill periods; it exists only with at least
     seven periods, otherwise it says why not rather than guessing. The saving is measured at the canary's share of traffic and is
     **not extrapolated** to full cutover (that would be a prediction, not a verification).
8. **The constraints** the customer set are checked against the *measured* p90s and the real monthly bill.

**Tools that serve this phase.** `orbis.canary.make_trace` builds the traffic: it steps through several distinct load levels in whole
windows, starts with a warm-up, and **tells you before you pay for a GPU** whether the plan can earn T2. `orbis.canary.replay` replays
a trace (or a simulator run's own requests, with the same arrival gaps and token counts) against any OpenAI-compatible server and
writes the `canary_requests` rows, using only the Python standard library so it runs on the GPU box as it is. An AWS runbook describes
the whole procedure on EC2.

**What you get.** The manifest; measured arms side by side; rollout go/hold calls; predicted-versus-measured by load, with the tier and
the reasons for it; the constraint verdict on real numbers; the savings statement; and, once earned, the confidence tier that the rest
of the product honours.

### Phase 8. Drift watch  *(stage: Monitored)*

**What it is.** Continuous monitoring of the traffic fingerprint (and of prices and offers), flagging when the deployed configuration no
longer matches reality.

**Why it earns its place.** It is the recurring-revenue justification and the **honest expiry date on a calibrated answer**: a
conformal guarantee assumes the traffic stays like what it was calibrated on, and drift breaks that. It is also decision-relative,
which is a genuine differentiator: most statistically significant drift does not matter economically, so Orbis re-runs the cheap
simulator on the new traffic and alerts **only when the recommendation or the SLA verdict would change**. That avoids the alert fatigue
that gets monitoring tools muted.

**How it works.** Running the stage creates one watch per project, baselined on the traffic the decision was made on. A `drift_check`
job then runs every interval (default 24 hours) and **re-queues itself**; exactly one is ever waiting, and a failed check is recorded
while the schedule carries on.

Each check:

1. **Reads the baseline** from the *stored* evidence files the Profiled run pinned, parsed again, narrowed to the lock's routes. It
   never uses samples re-synthesised from fitted parameters.
2. **Reads the new traffic:** evidence uploaded since, after the baseline's last request, the most recent 14 days of it.
3. **Compares them with effect sizes against noise floors,** not p-values (KS rejects trivially at large n, and marginals miss joint
   structure):

| Signal | Statistic | Can trigger? |
|---|---|---|
| Request sizes (input and output together) | multivariate MMD, RBF kernel, in log space | yes |
| Input length, output length | 1-D Wasserstein distance in baseline standard deviations, with PSI | says *what* moved |
| Request rate | Page-Hinkley on the daily request-count series | yes |
| Burstiness | the ratio of the busiest hour to the mean hour | yes |

   **Every threshold is measured from the baseline itself:** the same statistic computed between random halves of the baseline (at the
   new sample's size, worst of 50) or between bootstrap resamples of baseline days (worst of 200, including the uncertainty of the
   baseline's own mean and spread). A signal is **material** only when it beats the worst the baseline did to itself, so a resample of
   the same traffic stays silent and the threshold follows how noisy *this* customer's traffic is. The joint statistic catches an
   input/output correlation shift that each marginal misses. Against a usage export only the request rate can be assessed, and the
   result says so; with too little data a signal is "not assessable" with the reason.
4. **Decision-relative check.** The cheap simulator (the same roofline Phase 5 uses, under the same constraints) is run on the baseline
   and on the new traffic, **both measured the same way**. It asks: would the **suggested configuration change**? Does the deployed one
   still **meet the latency limits and carry the new peak with headroom**, or can it no longer serve the requests at all (for example a
   context window exceeded)? Does the **cost** it needs move more than the customer's threshold (default 10%)? Is a **constraint**
   newly broken?
5. **Looks outward.** The registered configuration is re-priced on the newest GPU snapshots (a price drop or rise), and a **cheaper
   option** is flagged only if the market opened it *since the lock*: a gap that was already there when the decision was made is the
   customer's choice, not news.
6. **Alerts.** A traffic alert needs a material shift **and** a changed decision. Price changes alert on their own. An alert is raised
   when its finding *starts*, not on every check while it persists, and re-raises only after it clears and returns. Each alert carries
   its evidence and names the stage to run again, a **one-click re-decide**.
7. **Takes T2 back.** If the traffic moved materially and a canary had earned T2, the watch downgrades it to T1 with the reason, until a
   new canary re-earns it. This needs no decision change: exchangeability is gone either way.

**Delivery.** In-app alerts with acknowledge and history; an optional webhook with a Slack-compatible JSON body.

**Also watched:** exogenous change, namely GPU price moves and new cheaper options. The plan also names model releases (a better open
model) as a trigger.

### Phase 9. Change assurance  *(the CI gate)*

**What it is.** A CI check on infrastructure changes. A pull request that alters serving configuration receives a predicted cost and
latency impact, and can be blocked if it crosses a threshold. It is the tagline made literal: *"Your CI already blocks a merge that
fails tests; it should also block one that quietly triples your inference bill."*

**Why it earns its place.** It converts a periodic, consulting-shaped engagement into daily workflow presence, and workflow presence is
the stickiest thing a tool can have. Tools in the merge path are removed far less often than tools that send a monthly report.

**How it works.** It reuses everything already built: the scanner from Phase 1 runs on the PR diff, the fingerprint from Phase 2 gives
the traffic, the roofline and simulator give the impact, and the lock gives the baseline. The surface is one GitHub Action posting
**one comment** on the PR.

- **API-side changes** need only the first three phases: a model swap (for example a smaller model to a larger one), a new `tools=`
  argument that rules out the locked endpoint, a moved `max_tokens`, a new call site on a hot path. A **non-blocking cost comment**
  on these is useful at T0 or T1.
- **Self-host serving-configuration changes** (batch size, tensor parallelism, replicas) use Phase 6's simulator.
- **Blocking** is reserved for calibrated predictions, because only a calibrated answer (T2) is worth blocking a merge on.

---

## 9. Constraints: the limits you set

A real company has limits: a budget it cannot exceed, latency its product needs, hardware it is allowed to buy. Orbis lets the customer
state them **once** and judges every candidate against them.

**Where they live.** They are set in **Registration** (Phase 5) and stored as the customer's assumptions. Later phases show a read-only
summary and, because a run pins the constraints it used, **Simulation, Canary and Drift watch all judge against the ones Registration
pinned**. To change a limit, edit it in Registration and run Registered again; that re-run marks later phases stale, which is correct.

| Constraint | Meaning |
|---|---|
| Monthly budget | The most the configuration may cost per month |
| Time to first token / time per output token | Latency limits, judged on the simulator's p90 (and on the canary's measured p90) |
| Minimum throughput | The service must sustain at least this many requests per second |
| Allowed GPUs | Only these GPUs may be used (empty means any) |
| Allowed or excluded providers | Only, or never, these providers |
| Objective | Among candidates that satisfy every limit: **cheapest**, or **fastest end to end** |

**How they are used.**

- Each plan, suggestion and simulated candidate gets a row per limit: **holds**, **breaks**, or **can't tell** (a value that isn't
  known is never counted as a pass).
- **A candidate that breaks a limit is never recommended,** however cheap.
- If every candidate breaks something, the answer is a **refusal** that names the nearest candidate, what it breaks, and what would let
  it pass ("raise the budget to at least $3,862 a month, or change the configuration").
- Defaults are labelled as defaults and customer settings as set by the customer; a result always records the constraints it was judged
  against.

---

## 10. The simulation engines

Phase 6 is a pluggable ensemble behind one interface: given a configuration and a fingerprint, return TTFT, TPOT, throughput and cost
**plus whether the engine supports the configuration at all**. An engine that does not support a feature returns "unsupported", **never
a number**.

| Engine | Covers | Reported accuracy (self-reported by authors) | Role |
|---|---|---|---|
| **Vidur** (MLSys 2024) | Co-located dense models, TP/PP, batching, chunked prefill | under 9% overall; under 5% at 85% load; up to 12.65% at 95% load | Default for dense, co-located models |
| **LLMServingSim 2.0** | Heterogeneous hardware, prefill/decode disaggregation, MoE, prefix caching, power | about 0.97% average error | Primary upgrade for what Vidur cannot model |
| **Revati** | Runs real vLLM/SGLang scheduler code with time-warping over predicted kernel durations | under 5% across models and parallelism configs | Final-candidate validation without re-implementing fast-moving scheduler logic |
| **NVIDIA AIConfigurator** | Analytical; aggregated vs disaggregated; TP/PP/EP; worker counts | validated on 8xH100 with TensorRT-LLM | A free baseline Orbis benchmarks against publicly |

Accuracy figures are the authors' own, under their own testbeds, and independent replication across the field is thin, which is why
Orbis publishes **its own** predicted-versus-measured numbers instead of citing theirs. Vidur's own documented limits (no prefill/decode
disaggregation, mixture-of-experts, speculative decoding, CUDA graphs, prefix caching or quantization modelling) are why dense,
co-located, 16-bit models are the supported claim for it.

**Why an ensemble, not a single best engine.** The approaches fail differently: analytical models, discrete-event re-implementations,
and real-code emulation. When they **agree on the ranking** of the top candidates, confidence rises. When they **disagree**, especially
on whether a configuration crosses an SLA threshold, that is a principled trigger for a REFUSED answer or "this one needs a canary".
Outputs are never averaged; **agreement on the decision** matters, not agreement on the mean.

---

## 11. Pricing and verified savings

**Price: 15-20% of verified savings.** That sits at or below the reported market range for savings-share cost tools, so Orbis competes
on rigour rather than on discounting. Entry is a **free assessment** that produces a decision-and-savings report before any contract.
Architecture and sizing engagements may be used early to generate revenue and gather workload fingerprints, but are kept a minority of
revenue so Orbis stays a software product, not a consultancy.

The whole model rests on one thing: **the baseline is defined contractually before any change is made.** Otherwise every invoice
becomes an argument.

### 11.1 The borrowed playbook

Energy performance contracting solved this problem decades ago and its vocabulary is recognised by any CFO who has signed such a
contract. The **IPMVP** protocol's founding principle is that *savings cannot be measured, only estimated*, because savings are the
absence of consumption, always a comparison against a modelled counterfactual. Its **Option D** explicitly permits **calibrated
simulation** as the baseline method, which is precisely Orbis's architecture. Two lessons are taken directly: standard industry methods
tend to **underestimate** the uncertainty in savings estimates (so Orbis checks its interval coverage and bills on a lower bound), and
contracts routinely use a **minimum guaranteed savings floor keyed to the lower confidence bound**, which maps exactly onto conformal
intervals.

### 11.2 The six clauses of the Orbis M&V plan

Agreed with the customer up front:

1. **The counterfactual is defined before the change.** "Stay on the frontier API at the current mix," priced as the *measured token
   volume after the change* times the provider's rates at a snapshotted date. This normalises for growth, so a customer growing 40%
   does not see Orbis's savings evaporate.
2. **Actuals come from the bill, not from Orbis's model.** The FOCUS `EffectiveCost` column (amortised cost after discounts and
   prepaid commitments) is the right figure for reserved or purchased GPU capacity.
3. **All disputed cost lines are included from the start:** amortised purchase cost and depreciation for owned hardware, idle capacity,
   engineering and on-call time, egress. A quality regression from swapping models is handled by the SLA gate, not hidden as a cost
   line.
4. **A traffic holdout stays on the frontier API** during and after the canary. A concurrent control beats a before-and-after
   comparison and removes nearly every seasonality argument.
5. **Orbis bills on the lower confidence bound** of verified savings, with an annual true-up.
6. **The customer gets audit rights.** Buyer-side guides already advise negotiating exactly this with incumbent savings-share vendors,
   so offering it unprompted is a differentiator.

### 11.3 Disputes to pre-empt

| Dispute | Pre-emption |
|---|---|
| Inflated or idle baseline | Counterfactual priced on post-change token volume, not pre-change spend |
| Existing commitments excluded, overstating savings | Use EffectiveCost, which already nets commitments |
| Several tools acting at once | A written-down "first tool to touch the workload" attribution rule |
| The frontier provider cuts prices, erasing savings | Snapshotted rate cards, plus a collar on the fee |

The last is worth flagging to the customer unprompted: if a provider halves its prices, Orbis's fee falls with it. Saying so before
being asked is worth more than the revenue it costs. Self-hosting advice also survives a price cut; the breakeven just moves.

---

## 12. Why it is hard to copy

**Calibration data alone is a weak moat** and Orbis does not pitch it that way: NVIDIA ships per-GPU performance databases free,
LLMServingSim onboards a new accelerator with one command, profiling-cost-reduction work exists, and calibration decays with every
scheduler release and new attention kernel. Four things are genuinely hard to copy, and they compound:

1. **Residuals on real customer traffic shapes.** Not operator microbenchmarks: predicted-versus-measured outcomes on traffic that
   looks like specific companies' production. Public traces cover about six workload families and none covers enterprise agentic mixes
   well. A competitor can copy the simulator; they cannot copy thousands of canary residuals binned by regime, and those residuals are
   what make intervals tight enough to be useful.
2. **Tight intervals compound commercially.** Narrower intervals mean fewer refusals, more billable decisions and a higher lower bound
   to bill against. Accuracy converts directly into revenue, so the flywheel is real rather than rhetorical.
3. **Verification records the customer has already agreed to.** Once the baseline methodology is the contractual billing basis,
   switching vendors means renegotiating it, a genuine switching cost, not a feature comparison.
4. **Workflow presence.** The change gate puts Orbis in the path of every infrastructure change.

Two structural advantages that are not moats but are hard for the obvious competitor to copy: **neutrality** (no hardware to sell) and
**the honest brand** (published coverage, a public refusal log, billing on the lower bound).

---

## 13. The platform underneath

### 13.1 Architecture in layers

```
   Web UI (phases rail, evidence uploads, results, alerts)     CLI / API clients
                              |
                     FastAPI application
        projects - stage runs - evidence - credentials - prices - lock - ... - alerts
                              |
        +---------------------+----------------------+
        |                     |                      |
   Stage machine         Job queue + worker      Object store
   (gates, staleness,    (scans, simulations,    (raw evidence, price snapshots,
    pinned inputs)        drift checks)           artifacts, traces, results)
        |                     |                      |
        +---------------------+----------------------+
                              |
              Database (SQLite for local, Postgres in deployment)
                              |
   Domain engines:  detect - runtime - traffic - catalog - economics - canary - drift
                              |
   Physics adapters (Vidur, ...), pricing sources, benchmark data, provider data terms
```

### 13.2 The pieces

- **Stage machine.** A project's phases are a persisted state machine. A stage starts only when every earlier stage has a *current*
  run (the latest successful run that isn't stale) and nothing of its own is queued or running; a database constraint enforces the
  second rule too. Each stage module has the same shape: a **preparer** that fixes the run's inputs, an **executor** that writes
  artifacts and headline values, and an API.
- **Provenance values.** Every headline number is a provenance value (section 6), stored in the run record, so the UI always shows
  amount, unit, source, date, method and tier.
- **Evidence.** Customer files (gateway logs, usage exports, OTel traces, DNS/egress logs, Terraform JSON, cost allocations, assumptions,
  contracted rates, evaluation samples, canary measurements, canary bills) are stored content-addressed and never changed. Removing one
  only hides it from new runs, so a run that read it can still be regenerated.
- **Price snapshots.** Prices are collected from each source and stored dated and hashed; a run pins the snapshots it used.
- **Jobs.** A database-backed queue with leases, retries and event logs; a worker runs in-process for local use or as its own process in
  deployment. The drift watch is a self-rescheduling job on the same queue.
- **Credentials and audit.** Provider admin keys and cloud roles are encrypted at rest with rotation; every use is audit-logged.
- **Reproducibility.** A run's commit, evidence ids, price snapshot ids, upstream runs, parameters and code version are recorded; a
  stale marker propagates downstream when an upstream stage re-runs.

### 13.3 The data model (core entities)

`org`, `user`, `project`, `stage_run`, `job` and `job_event`, `credential`, `audit_log`; `detection` and `repo_source`;
`evidence`; `price_snapshot`; `decision_lock`; and for the later phases `monitor`, `drift_check` and `alert`. Per-stage results (the
fingerprint, the ROI assessment, the shortlist, the registration plan, the simulation, the canary result, each drift check) are stored
as artifacts in the object store, referenced from their runs.

### 13.4 What the user sees

A project page with the **phases rail** on the left and one view per phase: the evidence behind each result, its confidence tier, what
unlocks the next phase, an evidence uploader where the phase reads customer files, and (for the later phases) the manifest with copy
buttons, the predicted-versus-measured tables, the savings statement, and the drift watch with signals against their noise floors,
open alerts, and re-decide buttons. The first phase also offers an explorer of the infrastructure graph.

---

## 14. The wider vision

The first product is deliberately narrow: **inference decision assurance**, because that is where validated physics exists. The
longer-term idea is an **infrastructure decision simulator** that lets a team ask "what happens if I change this?" and eventually "what
should I change to achieve this?".

- A **Twin**: a versioned representation of the customer's infrastructure and service topology (built from the repository,
  infrastructure-as-code and, where available, runtime discovery, with provenance on every node and edge). It is not a copy of the
  system and does not by itself make a latency prediction more accurate; it provides **system context** around the inference decision
  (an inference budget inside an end-to-end SLO, the services a change could affect). The inference physics comes from the simulators;
  the Twin supplies the context. A scenario is always a **branch**, never a mutation of the customer's real system.
- A **Playground** with two modes: an **Inference Lab** ("what configuration should I run?": controls for model, GPU, precision,
  parallelism, traffic and constraints, with current-versus-scenario results) and an **Infrastructure Impact Lab** ("how does an
  infrastructure change affect my inference system?": servers failing, traffic doubling, a dependency slowing). In the second, the
  product separates **topology impact** (always shown), **supported quantitative simulation** (shown with its tier), and
  **unsupported prediction** (refused, with the experiment that would resolve it). Orbis never invents a number for what it has no
  validated physics for.
- The scope boundaries stay: no arbitrary distributed-system simulation, no autonomous infrastructure control, no autoscaling or
  routing in the request path, no generic AIOps, no LLM-predicted latency. Generalised behavioural system identification is a research
  north star, not part of the product.

---

## 15. Glossary

| Term | Meaning |
|---|---|
| **Frontier API** | A hosted proprietary model API (OpenAI, Anthropic, Google) |
| **Self-host** | Running an open model on GPUs the company controls (bought or rented) |
| **Managed endpoint** | A hosted open-weight model billed per token (Together, Fireworks, Bedrock and similar) |
| **Fingerprint** | The measured shape of a route's traffic: volume, token sizes, arrival pattern, latency |
| **Route** | One (provider, model, service) a company calls |
| **Archetype / prior** | A published workload shape used to fill a gap; always labelled T0 |
| **Breakeven** | The volume at which an alternative costs the same as today |
| **Lock** | The signed record of the chosen candidate; scopes everything after it |
| **Registration** | The one hardware run that profiles and benchmarks the locked model on the locked GPU |
| **Vidur** | Microsoft's discrete-event LLM-serving simulator, used as an evidence source |
| **TTFT / TPOT / E2E** | Time to first token / time per output token / end-to-end latency |
| **p50 / p90 / p99** | The latency below which 50% / 90% / 99% of requests fall |
| **SLO / SLA** | The latency or throughput target the service must meet |
| **Roofline** | A first-principles throughput estimate from memory bandwidth and compute limits |
| **Conformal prediction** | A distribution-free method giving intervals with a coverage guarantee, assuming exchangeable data |
| **Exchangeability** | The data used to calibrate resembles the data being predicted; drift breaks it |
| **T0 / T1 / T2 / REFUSED** | The evidence tiers (section 7) |
| **Canary** | Running the recommended configuration on a slice of real traffic to grade the prediction |
| **Shadow / weighted canary** | Mirroring traffic with zero user impact / sending a small, growing share to the new setup |
| **Holdout** | The share of traffic left on the old setup as a concurrent control |
| **Window / pair** | A fixed slice of canary traffic / one predicted-versus-measured comparison from it |
| **Held-out** | Validation data kept entirely out of calibration, by whole load level |
| **MAPE** | Mean absolute percentage error |
| **IPMVP, Option D** | The measurement-and-verification protocol; Option D allows calibrated simulation as the baseline |
| **M&V** | Measurement and verification of savings |
| **FOCUS / EffectiveCost** | The FinOps billing standard / its amortised-cost column |
| **MMD, Wasserstein, PSI, Page-Hinkley** | Distribution-shift statistics used by the drift watch |
| **Noise floor** | The largest value a statistic reaches between samples of the *same* traffic; a shift must beat it to count |
| **Decision-relative** | Judged by whether the decision would change, not by whether a statistic is significant |
| **Constraint** | A limit the customer sets (budget, latency, throughput, hardware, providers) |
| **Evidence** | A file the customer hands Orbis (logs, exports, measurements, bills) |
| **Provenance value** | A number with its unit, source, date, method and tier attached |

---

## 16. Where things live, and further reading

**The repository**

```
orbis/detect/        Phase 1 code scan (manifests, Semgrep rules, config/IaC, model resolution, usage detection)
orbis/runtime/       Phase 1 runtime layer (OTel, DNS, egress, reconciliation)
orbis/traffic/       Phase 2 parsers, arrival fits, fingerprints
orbis/catalog/       prices, GPUs, open models, benchmarks, quality, data terms, use-case fit
orbis/economics/     Phases 3-4 maths: roofline, TCO, Monte Carlo, breakeven, allocation, shortlist, routing, flip points, constraints
orbis/canary/        Phase 7: measurement parsing, grading and the tier, manifest, savings, trace and replay tools
orbis/drift/         Phase 8: samples and statistics
orbis/platform/      the application: stage machine, stages, API, jobs, repository sources, evidence, credentials, migrations
orbis/connect/       the System Graph library (repository, Terraform, AWS, GitHub connectors) and the web UI
docs/                design documents (below)
```

**Documents**

| Document | What it covers |
|---|---|
| `IMPLEMENTATION_PLAN.md` | The design of each step, with acceptance criteria |
| `NEXT_STEPS.md` | The handoff: how to run it, each phase as built, rules every stage obeys, how Phases 5-9 plug in |
| `docs/RUNBOOK.md` | Every step to install, start and use Orbis, with troubleshooting |
| `orbis/platform/README.md` | Operator's guide: configuration, deployment, API |
| `orbis/connect/README.md`, `orbis/detect/README.md` | The infrastructure graph and the detection engine |
| `docs/CANARY_AND_DRIFT.md` | Phases 7 and 8 in full technical detail, with every threshold |
| `docs/CANARY_AWS_RUNBOOK.md` | Grading the simulator on a real A100 using only AWS EC2 |
| The product plan (PDF, "Orbis: Product & Implementation Plan") | Positioning, buyers, the nine phases, the engine decision, the trust architecture, pricing and M&V, the moat, the demo and the roadmap |

**Running it locally**

```bash
python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]' semgrep
export ORBIS_CREDENTIAL_KEYS=...       # a base64 32-byte key, to store repository tokens (see the README)
./orbis-serve                         # http://127.0.0.1:8008: create a project, connect repositories, run Discovery
PATH=$PWD/.venv/bin:$PATH python -m pytest -q
```

Simulation additionally needs a Vidur checkout (`ORBIS_VIDUR_DIR`, `ORBIS_VIDUR_PYTHON`).
