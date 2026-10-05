# Orbis platform (M0-M4)

The persistent layer every Orbis stage builds on (`IMPLEMENTATION_PLAN.md`,
Phase 0 and milestone M0): a FastAPI app over SQLAlchemy 2 models with Alembic
migrations, a DB-backed job queue, the provenance `Value`, the project stage
state machine, encrypted credentials with an audit log, an object store, and a
web shell with the project list and the stage rail.

## Run it locally: one server, on 8008

```sh
pip install -r requirements.txt          # plus Semgrep: brew install semgrep
GITHUB_TOKEN="$(gh auth token)" ./orbis-serve --config orbis-connect.yaml
```

`orbis-serve` (`orbis/serve.py`) runs discovery on this machine first, then
starts the one Orbis server on http://127.0.0.1:8008.

1. **Discovery.**
   - orbis-connect maps the system (AWS, Terraform, GitHub and the repo's
     twin) into the identity graph.
   - `orbis.detect` finds the frontier model API calls in the repository's
     local checkout: `--repo`, else `connectors.twin.root`.
   - The result is recorded as the project's Discovered run. When nothing has
     changed (same commit, same files, same Orbis), the run is kept, so a
     restart doesn't stale the later phases.
2. **The server.** It serves one page: the identity graph explorer.
   - **Inference leads the graph** (`inference.py`). Each model call Discovery
     found becomes an endpoint node ("OpenAI API") and a CALLS edge from the
     code that makes it, carrying the model and file:line. That call path,
     with the services that run it, wears the orb's color. The view opens
     framed on it, and an Inference section heads the side panel.
   - **Phases** is the third view beside Graph and List, at `/#view=phases`,
     with the same header, logo, theme switch and controls. The phases after
     discovery are run there, in the server's worker thread.
   - A phase whose milestone hasn't landed shows "Not built yet" and can't
     be run. Stages 1-4 (Discovered through Locked) are built.

Runtime and traffic evidence can be handed over at startup too:
`./orbis-serve --config ... --evidence egress_logs=egress.jsonl --evidence cost_allocation=alloc.json`
(any kind from the evidence table below), or uploaded from the Phases view.

It serves on loopback only, with no sign-in (`ORBIS_AUTH=local`). It answers
only to a loopback Host header and refuses writes from other sites, so
neither another site nor DNS rebinding can drive it.

The app also runs on its own, with the stub sign-in:
`alembic upgrade head`, then `uvicorn --factory orbis.platform.app:create_app`.

## Configuration

All configuration is environment variables; the full list is in `settings.py`.

| Variable | Default | |
|---|---|---|
| `ORBIS_DATABASE_URL` | `sqlite:///orbis-data/orbis.db` | Postgres in deployment, same models: `postgresql+psycopg://user@host/orbis` (`pip install '.[postgres]'`) |
| `ORBIS_OBJECT_STORE` | `orbis-data/objects` | a local directory; S3/MinIO later |
| `ORBIS_CREDENTIAL_KEYS` | none | base64 32-byte keys, comma-separated; the first seals. Needed to store or use credentials |
| `ORBIS_SESSION_SECRET` | random per process | signs login cookies; set it for more than one API process |
| `ORBIS_WORKER` | `thread` | `off` leaves jobs to `python -m orbis.worker` |
| `ORBIS_AUTH` | `stub` | `off` disables sign-in. The stub signs in whoever asks. `local` (orbis-serve): no sign-in, loopback only |
| `ORBIS_GRAPH_DIR` | none | an orbis-connect output directory; `/` shows its identity graph |
| `ORBIS_PROJECT` | none | the project the page is about (orbis-serve sets it) |
| `ORBIS_CODE_VERSION` | package version + git commit | the build recorded on every stage run |
| `ORBIS_GITHUB_APP_ID` | none | the Orbis GitHub App, for repository access |
| `ORBIS_GITHUB_APP_PRIVATE_KEY_FILE` | none | its private key, as a PEM file (an env var would leak to git and Semgrep) |
| `ORBIS_GITHUB_API_URL` | `https://api.github.com` | GitHub Enterprise: its `/api/v3` |
| `ORBIS_SEMGREP` | `semgrep` | the Semgrep binary |
| `ORBIS_SCAN_DIR` | the system temp dir | where scan workspaces are made |

Make a credential key with:

```sh
python -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
```

## Deploy

- Point `ORBIS_DATABASE_URL` at Postgres and run `alembic upgrade head` once per
  release.
- Run the API with `ORBIS_WORKER=off`, and one or more `python -m orbis.worker`
  processes beside it. SIGTERM lets a worker finish its current job before it
  exits. On SQLite, use a single worker.
- Set `ORBIS_AUTH=off` until real OAuth replaces the stub, and set
  `ORBIS_SESSION_SECRET`, `ORBIS_CREDENTIAL_KEYS` and `ORBIS_CODE_VERSION`.

## How it fits together

**Stages** (`stages.py`) run in this order: Discovered → Profiled → ROI-assessed →
Shortlisted → Locked → Registered → Simulated → Canaried → Monitored.

- **Gating.** A stage starts only when every stage before it has a *current*
  run: its latest successful run that isn't stale. It must also have no run
  queued or running; a unique index enforces that in the database too.
- **Recorded inputs.** A run records its inputs when it's created: the commit
  SHA (inherited from its predecessor's run if not given; a different one is
  refused), the current run of every upstream stage, the snapshot IDs it reads,
  and the code version.
- **Stale-marking.** When a run succeeds, every succeeded run of a later stage
  is marked stale, and the project falls back to that stage. A run that finishes
  after an upstream stage re-ran under it is stale as soon as it finishes. A
  failed run changes nothing downstream.

**Jobs** (`jobs.py`):
- **Claiming.** A worker claims a job with a conditional UPDATE that only one
  worker can win, and holds a lease that a heartbeat renews. When a worker dies,
  its lease runs out and the job can be claimed again.
- **Committing.** A handler's writes commit together with the job's success,
  and only while that worker still holds the lease.
- **Failure.** On failure the handler's writes roll back, and the job retries
  with backoff until `max_attempts`. Stage jobs get one attempt: a stage re-runs
  only when someone asks.

**Provenance** (`provenance.py`):
- Every stored headline number is a
  `Value(amount, unit, source, retrieved_at, method, confidence_tier)`. The
  `stage_run.headline` column refuses a bare number.
- A prior is always `T0_prior`.
- `derive()` gives a computed number its weakest input's tier and its oldest
  input's `retrieved_at`.

**Credentials** (`credentials.py`):
- Secrets are sealed with AES-256-GCM. The credential's org and id are the
  associated data, so a ciphertext moved onto another row won't open.
- The secret comes out only through `use()`. That function first writes and
  commits an `audit_log` row with the purpose and the outcome (ok, denied or
  error).
- The API never returns a secret. The audit log is append-only.

## Repository access and discovery (M1)

**GitHub App.** Register an App with two repository permissions, Contents:
Read-only and Metadata: Read-only, and no webhooks. Set `ORBIS_GITHUB_APP_ID`
and `ORBIS_GITHUB_APP_PRIVATE_KEY_FILE`. The customer installs it on their
account, and the installation ID is in the installation's URL. Then:

```sh
curl -X PUT .../api/projects/<id>/source/github -d '{"installation_id": 7, "repository": "acme/web"}'
```

- Orbis refuses an installation with any permission beyond read.
- Each use mints a token scoped to that one repository and read-only, and
  audit-logs the mint (`github_app.installation_token`). Tokens last an hour
  and are never stored.

**Zip upload**, the fallback:

```sh
curl -X PUT --data-binary @repo.zip -H 'Content-Type: application/zip' .../api/projects/<id>/source/zip
```

It's limited to 200 MB and checked before it's stored. Entries that leave the
archive, symlinks, special and encrypted files, and archives over 100,000
entries or 1 GB unpacked are refused.

**The Discovered run.** Starting it pins the input: the default branch's head
commit, or the upload's SHA-256. The worker then:
1. makes a fresh private workspace
2. fetches exactly that commit, shallow, with no hooks, filters, submodules,
   symlinks or user git config (or unpacks the upload)
3. stores a snapshot of the scanned files as the run's `source.zip`
4. runs `orbis.detect` (see `orbis/detect/README.md`)
5. records each finding as a `detection` row, and the whole result as
   `detections.json`
6. removes the workspace

Nothing from the repository is ever executed.

**Review API**, scoped to the user's org:

| | |
|---|---|
| `GET /api/projects/<id>/detections[?run_id=]` | the current run's detections, grouped by service |
| `POST …/detections/<det>/confirm` | keep it as found |
| `POST …/detections/<det>/correct` `{provider?, model?, service?, reject?, note?}` | fix it, or reject it |
| `POST …/detections` `{file, line, provider, model?, service?, layer?, note?}` | add one the detectors missed |
| `GET /api/projects/<id>/detector-test-cases` | the corrections, saved as test cases |

The detector's own fields never change; a correction is recorded beside them.
Every correction and addition is saved as a `detector_test_case`, tied to the
run's snapshot. `python -m orbis.detect.eval --corrections` replays them all.

## Stages 2-4: evidence, prices, the gate and the lock (M2-M4)

Stage runs pin their inputs when they're created, as snapshot IDs, so every
run can be regenerated: `evidence:<id>` for an uploaded file and
`price:<id>` for a price snapshot. A run's `params` are what a person chose
(the candidate to lock, the reason for overriding a gate).

| Stage | Module | Reads | Writes |
|---|---|---|---|
| Discovered (runtime layer) | `runtime.py`, `orbis/runtime` | `otel_traces`, `service_graph`, `dns_logs`, `egress_logs`, `terraform_json`, `service_aliases`, `cost_allocation` | `runtime.json`: code vs traffic per (service, provider), every edge labeled by source |
| Profiled | `profiling.py`, `orbis/traffic` | `gateway_logs`, `usage_export`, `otel_traces`, admin keys (`openai_admin_key`, `anthropic_admin_key` credentials) | `fingerprints.json`: one fingerprint per route, tier computed from its sources |
| ROI-assessed | `roi.py`, `orbis/economics/breakeven.py` | the fingerprints, `assumptions`, `contracted_rates`, price snapshots | `roi.json`: the breakeven verdict, an interval labeled pre-registration |
| Shortlisted | `shortlist.py`, `orbis/economics/shortlist.py` | the same | `shortlist.json`: up to 11 options per workload beside "stay on the API", each with its bill, a quality verdict (benchmarks) and data terms |
| Locked | `shortlist.py` | `params.candidate_id` | `lock.json` and a `decision_lock` row, HMAC-signed |

Shortlisted is gated on ROI-assessed's verdict: while it says "stay on the
API" (or lacks evidence), the rail shows it as `gated` and a start is refused
unless `params.override_reason` gives a reason, which the run records.

| Endpoint | What |
|---|---|
| `PUT /api/projects/<id>/evidence/<kind>?name=...` (raw body) | upload an evidence file |
| `GET /api/projects/<id>/evidence`, `DELETE …/evidence/<eid>` | list, or hide one from new runs |
| `GET /api/projects/<id>/runtime` | the current Discovered run's runtime reconciliation |
| `GET /api/projects/<id>/fingerprints` | the current Profiled run's fingerprints |
| `GET`/`PUT /api/projects/<id>/assumptions` | the effective TCO assumptions; set overrides |
| `GET /api/projects/<id>/roi`, `…/shortlist`, `…/lock` | each stage's current result (the lock with `verified`) |
| `POST /api/prices/refresh`, `GET /api/prices/snapshots` | refresh the price catalogs; their ages |
| `POST /api/projects/<id>/quality-checks` `{model, max_samples?, judge_model?}`, `GET …/quality-checks` | the opt-in quality check on the customer's own sample prompts (`eval_samples` evidence, an `openrouter_api_key` credential) |

Every option on the shortlist carries its **bill** (a typical month, line by line: GPUs for average traffic,
spare capacity for peaks, headroom, the N+1 replica, unused GPUs in whole instances, egress, monitoring,
engineering and on-call), a **quality verdict** from tagged objective benchmarks (Epoch AI, BFCL;
`orbis/catalog/benchmarks.py`, with the LMArena preference prior in `orbis/catalog/quality.py` as fallback) or a
**measured** quality check when one has run
(`quality.py`), and its **data terms** (`orbis/catalog/data_policy.py`, read by hand from each provider's
pages, dated, with sources) checked against the assumptions' data requirements: `require_no_training`,
`max_retention_days`, `require_zero_retention`, `required_certifications`. Options that fail are left out;
unknown terms are flagged.

`python -m orbis.platform.pricing refresh` refreshes prices from the command
line. Sources: LiteLLM's price map, OpenRouter (models and per-provider
endpoints), Shadeform, AWS and Azure list prices, GCP with
`ORBIS_GCP_API_KEY`, and dated seeds (serverless GPUs, TPU, purchase quotes).

## Extend it

A stage executor, for example M1's Discovered:

```python
from orbis.platform import stages
from orbis.platform.models import Stage
from orbis.platform.objectstore import run_key

@stages.executor(Stage.DISCOVERED)
def discover(ctx: stages.StageContext) -> stages.StageResult:
    key = run_key(ctx.project.id, ctx.run.id, "system_map.json")
    ctx.store.put(key, build_system_map(ctx.project.repo_url, ctx.run.commit_sha))
    return stages.StageResult(artifacts=[key], headline={"call_sites": Value(...)})
```

A different background job: `@jobs.handler("drift_check")` on a function
`fn(ctx, payload) -> dict | None`, then `jobs.enqueue(session, "drift_check", {...})`.

A new table, for a later milestone: add the model to its own module, run
`alembic revision --autogenerate -m "..."`, and replace the app types it
renders with plain ones (see `migrations/versions/0001_*`).

## Not yet

See `NEXT_STEPS.md` for the full state of the build and the plan for Stages 5-9.


- OAuth is a stub.
- Registered, Simulated, Canaried and Monitored have no executor.
- The object store is local only.
- Discovery's SCIP resolution is a later sub-step of M1.
- The quality check runs only with the customer's sample prompts and an OpenRouter key; until then each
  option shows the public-preference prior, labeled as such.
