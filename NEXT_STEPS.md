# Next steps, in priority order

## Milestone status (IMPLEMENTATION_PLAN.md)

- **M0, the platform: built** (`orbis/platform`, `orbis/worker.py`; see
  `orbis/platform/README.md`). Its parts:
  - the FastAPI app, with SQLAlchemy 2 models and Alembic migrations, configured
    through `ORBIS_DATABASE_URL`
  - the eight core tables
  - the provenance `Value`
  - the stage state machine, with stale-marking and recorded inputs per run
  - the DB-backed job queue: a thread locally, or `python -m orbis.worker`
  - credentials encrypted at rest, with every use audit-logged
  - a local object store
  - the web shell: project list and stage rail
  
  Still stubbed: OAuth is a stub, and no stage has an executor; Discovered's
  arrives with M1.
- **M1, discovery: built, except SCIP** (`orbis/detect`,
  `orbis/platform/discovery.py`; see `orbis/detect/README.md`). Its parts:
  - repository access: the read-only GitHub App, with zip upload as fallback
  - scans of a fresh clone in an isolated workspace, with nothing executed
  - detection layers: dependency manifests, the versioned Semgrep ruleset,
    config and IaC, model resolution, self-hosted engines
  - Detection records grouped by service
  - the confirm/correct/add API, which saves every correction as a detector
    test case
  - the eval harness: 13 labeled fixture repos (3 negative), scoring 100%
    recall, precision and model resolution
  
  Run it all with `./orbis-serve --config orbis-connect.yaml`. That runs
  discovery locally, then one server on 8008: the identity graph at `/`, and
  the phases after discovery at `/phases`.

  Next in M1:
  - SCIP resolution for cross-file clients
  - growing the fixture set toward the plan's 50 open-source repos
  - a confirm UI on the stage panel

## 1. Wire real Vidur (highest priority, biggest credibility gap)

`orbis/sim/llm_serving.py` is the one module in this codebase that is a
documented stand-in rather than the real thing, because Vidur needs a
real GPU profiling pass and this sandbox has none. This is genuinely the
next thing to do, not a nice-to-have:

- Get access to at least one GPU (a single A100/H100 rented for a few
  hours is enough -- Vidur's own paper profiles once, then simulates on
  CPU).
- Install Vidur (`pip install vidur` or clone the repo), run its
  profiling step against the models/GPUs you actually plan to demo.
- Replace `estimate_llm_serving()`'s body with a call into Vidur's API.
  Every caller in `decision/search.py` and `decision/confidence.py`
  depends only on the `ServingEstimate` dataclass shape, so this is a
  contained swap.
- Once real Vidur numbers exist, run the backtest protocol from
  `ORBIS_PLAN.md` Area 3C: hold out real config changes, predict them
  from the twin, compare against measured outcomes, and *that* is what
  finally justifies moving a result from T0/T1 to T2_calibrated.

## 2. Real traffic capture, to replace the archetype-only fingerprint

Right now the fingerprint is always synthesized from a matched archetype
because there's no live system to capture traffic from. Next:

- Point `fingerprint/fit.py` at a real gateway access log or vLLM's own
  Prometheus metrics (`vllm:num_requests_waiting`, per-request token
  counts) from an actual running deployment.
- This is a data-source change, not a model change -- `fit_fingerprint()`
  already takes raw `(timestamps, input_tokens, output_tokens)` arrays;
  it doesn't care whether they came from a log file or a synthesizer.

## 3. A second language for the twin

`ts_extract.py` is fully wired for Python only. JS/TS is the natural
second language (per `ORBIS_PLAN.md` Area 2B) -- swap in
`get_parser("typescript")` and write the equivalent tree-sitter queries
for `import`/`call_expression`/`class_declaration` node types. The
boundary detectors (`LLM_CALL_MARKERS`, `DB_CALL_MARKERS` in
`twin/graph.py`) already work on callee *names*, so they need no changes
-- only the extraction stage is language-specific.

## 4. Precision upgrade: SCIP instead of name-based call resolution

The current call-graph edges are name-based (`ts_extract.py`'s
`_rightmost_identifier`), which is imprecise across dynamic dispatch --
documented and accepted for an MVP twin. When precision starts to matter
(a customer asks "are you sure that's really calling *our* LLM client and
not some other `.create()`?"), add a SCIP-indexer pass
(`scip-python`/`scip-typescript`) and use it to upgrade specific edges
from `confidence=medium` to `confidence=high` without changing the graph
schema.

## 5. A live UI instead of a static report

`orchestrator/report.py` renders one run to a static HTML file. The
natural next step is a small FastAPI + HTMX (or React) app that lets
someone submit a repo URL, watches the twin build in real time, and asks
follow-up questions interactively -- reusing every function in
`orchestrator/pipeline.py` unchanged.

## 6. Real backtest data before claiming T2 anywhere

Nothing in this codebase should say `T2_calibrated` until it has been
backed by an actual held-out prediction-vs-measured comparison. Fake this
convincingly for a demo (replay a public trace like BurstGPT as
"production," per `ORBIS_PLAN.md`'s day-10 note) but say so explicitly if
asked -- that's the whole product's credibility on the line.
