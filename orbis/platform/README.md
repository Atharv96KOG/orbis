# Orbis platform

The persistent layer every Orbis stage builds on: a FastAPI app over
SQLAlchemy 2 models with Alembic migrations, a DB-backed job queue, the
provenance `Value`, the project stage state machine, read-only repository
access, encrypted credentials with an audit log, an object store, and the one
web page.

## Run it locally: one server, on 8008

```sh
pip install -e '.[dev]'                  # plus Semgrep: brew install semgrep
export ORBIS_CREDENTIAL_KEYS="$(python -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())")"
./orbis-serve
```

`orbis-serve` (`orbis/serve.py`) brings the database to the latest schema and
serves Orbis on http://127.0.0.1:8008, on loopback only and with no sign-in
(`ORBIS_AUTH=local`). It answers only to a loopback Host header and refuses
writes from other sites, so neither another site nor DNS rebinding can drive
it. Keep the credential key: tokens stored under it open only with it.

In the page:

1. **Create a project**, one per system.
2. **Connect its repositories** (Phases → Discovery → Repositories): through
   the Orbis GitHub App, with a read-only access token, or, for a public
   repository, with none. See *Repository access* below.
3. **Run Discovery.** The worker fetches every repository read-only, maps the
   System Graph from them (`system_graph.py`), and finds the model calls in
   them (`orbis.detect`). The page reloads onto the new graph.
   - **Inference leads the graph** (`inference.py`). Each model call becomes an
     endpoint node ("OpenAI API") and a CALLS edge from the component or
     repository that holds it, carrying the model and file:line. That call
     path wears the orb's color, and the view opens framed on it.
   - Infrastructure mapped from Terraform gets its own view, module by module,
     beside the inference path.
4. **Run the phases after it** from the Phases view, in the server's worker
   thread. Runtime and traffic evidence is uploaded there too.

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
| `ORBIS_CODE_VERSION` | package version + git commit | the build recorded on every stage run |
| `ORBIS_GITHUB_APP_ID` | none | the Orbis GitHub App, for repository access (without it, repositories connect with a token) |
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

## Repository access and discovery

A project's code comes from its **repositories** (`sources.py`), one or more.
Orbis only ever lists refs and fetches (`git ls-remote`, `git fetch`): it
never pushes, and it runs nothing it fetched.

**The Orbis GitHub App**, the strongest guarantee. Register an App with two
repository permissions, Contents: Read-only and Metadata: Read-only, and no
webhooks. Set `ORBIS_GITHUB_APP_ID` and `ORBIS_GITHUB_APP_PRIVATE_KEY_FILE`.
The customer installs it on their account; the installation ID is in the
installation's URL.

- Orbis refuses an installation with any permission beyond read.
- Each use mints a token scoped to that one repository and read-only, and
  audit-logs the mint (`github_app.installation_token`). Tokens last an hour
  and are never stored.

**An access token**, for any HTTPS git host: GitHub (a fine-grained token with
Contents read-only), GitLab (`read_repository`), Bitbucket, Azure DevOps, a
self-hosted server.

- The token is sealed with `ORBIS_CREDENTIAL_KEYS` and opened only to read,
  each use audit-logged (`credential.use`). The API never returns it.
- Where the host says what a token may do, Orbis refuses one that can write:
  a GitHub classic token's scopes, a GitLab token's scopes. Where it can't
  tell (a GitHub fine-grained token, other hosts), the source is marked
  `read_only: unverified`.
- Connecting checks access right away (`git ls-remote`) and records the
  default branch. Disconnecting revokes the stored token.

**A public repository** needs no token, and Orbis then holds no credential.

| Endpoint | What |
|---|---|
| `GET /api/projects/<id>/sources` | the repositories, and whether the App and token storage are set up |
| `POST …/sources/github` `{installation_id, repository, name?}` | connect through the GitHub App |
| `POST …/sources/git` `{url, token?, branch?, name?, username?}` | connect with a token, or a public repository without one |
| `DELETE …/sources/<source>` | disconnect it (its token is revoked) |

**The Discovered run.** Starting it pins every repository's input, the head
commit of its default branch, as a snapshot ID `repo:<source>@<commit>`. (A
project with one repository may ask for a commit instead.) The worker then:
1. makes a fresh private workspace
2. fetches exactly each pinned commit, shallow, with no hooks, filters,
   submodules, symlinks or user git config, into a directory named after the
   repository: every path Discovery reports starts with it
3. stores a snapshot of the files as the run's `source.zip`
4. runs `orbis.detect` (see `orbis/detect/README.md`), each repository its own
   service boundary
5. records each finding as a `detection` row, and the whole result as
   `detections.json`
6. reconciles code with the runtime evidence the run pinned (`runtime.json`)
7. builds the System Graph from the same files (`graph.json`,
   `system_graph.py`): repositories, components (directories with a build
   marker), compose and Kubernetes workloads with the dependencies their
   files declare, and every Terraform root module found. Every edge cites the
   file and line it rests on; nothing is linked on a resemblance of names.
8. removes the workspace

Nothing from a repository is ever executed. `GET /api/projects/<id>/graph`
returns the current run's graph with the model calls overlaid; the page
embeds the same.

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

## The stages after Discovery: evidence, prices, the gate, the lock and on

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

Registered plans the benchmark on the locked GPU and reads the customer's results
(`registration_results` evidence) when they're uploaded; Simulated sizes the deployment (Vidur or
LLMServingSim when configured); Canaried and Monitored read canary and new-traffic evidence
(`docs/CANARY_AND_DRIFT.md`).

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
endpoints), Shadeform, the Vast.ai marketplace (the median reliable listing per
device and GPU count), RunPod pods (Secure and Community Cloud, live stock per
pod size; `GET /api/prices/gpu-market` compares them per device, and
`GET /api/projects/{id}/backup-plan` names backup providers and writes a SkyPilot
file for the sized deployment), AWS and Azure list prices, GCP with
`ORBIS_GCP_API_KEY`, and dated seeds (serverless GPUs, TPU, and purchase quotes,
labeled unverified).

## Extend it

A stage executor (each stage module registers its own, as `discovery.py` does for Discovered):

```python
from orbis.platform import stages
from orbis.platform.models import Stage
from orbis.platform.objectstore import run_key

@stages.executor(Stage.PROFILED)
def profile(ctx: stages.StageContext) -> stages.StageResult:
    key = run_key(ctx.project.id, ctx.run.id, "fingerprints.json")
    ctx.store.put(key, build_fingerprints(ctx.session, ctx.run))
    return stages.StageResult(artifacts=[key], headline={"routes": Value(...)})
```

A different background job: `@jobs.handler("drift_check")` on a function
`fn(ctx, payload) -> dict | None`, then `jobs.enqueue(session, "drift_check", {...})`.

A new table, for a later milestone: add the model to its own module, run
`alembic revision --autogenerate -m "..."`, and replace the app types it
renders with plain ones (see `migrations/versions/0001_*`).

## Not yet

- OAuth is a stub; run with `ORBIS_AUTH=local` (orbis-serve) or `off` until it's real.
- The object store is local only.
- Repository access is GitHub App or token over HTTPS; no GitLab App or SSH.
- Helm charts are read as values and templates for model settings, never rendered, so the workloads they
  template aren't in the System Graph.
- Orbis rents no hardware: Registered plans the benchmark and reads the results the customer uploads.
- The quality check runs only with the customer's sample prompts and an OpenRouter key; until then each
  option shows the public-preference prior, labeled as such.
