# Orbis

[![Lint Checks](https://github.com/Atharv96KOG/orbis/actions/workflows/lint.yml/badge.svg?branch=main)](https://github.com/Atharv96KOG/orbis/actions/workflows/lint.yml)
[![Unit Tests](https://github.com/Atharv96KOG/orbis/actions/workflows/unit-tests.yml/badge.svg?branch=main)](https://github.com/Atharv96KOG/orbis/actions/workflows/unit-tests.yml)
[![Semgrep Security Scanning](https://github.com/Atharv96KOG/orbis/actions/workflows/semgrep.yml/badge.svg?branch=main)](https://github.com/Atharv96KOG/orbis/actions/workflows/semgrep.yml)
[![Trivy Security Scan](https://github.com/Atharv96KOG/orbis/actions/workflows/trivy.yml/badge.svg?branch=main)](https://github.com/Atharv96KOG/orbis/actions/workflows/trivy.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)

Orbis finds where a system calls AI models, then works out whether, where and
how that inference should run more cheaply — with every number labeled by how
it was obtained: measured, estimated, or a documented prior.

A customer grants Orbis **read-only access to their repositories**. Orbis
fetches them, reads what they declare (code, Terraform, compose and Kubernetes
manifests) and builds the **System Graph**: repositories, components,
workloads, infrastructure, and every model call, each edge citing the file and
line it rests on. The phases after Discovery read the customer's traffic and
bills to price the alternatives, shortlist and lock one, size it, and watch it
in production.

## Why

Teams calling OpenAI, Anthropic or Bedrock rarely know, with evidence, whether
self-hosting an open model would be cheaper, how much cheaper, or on which
GPU. Orbis answers that with a full audit trail instead of a back-of-envelope
estimate: it finds the calls in your code, measures your real traffic, prices
every real alternative (hosted endpoints, rented GPUs, your own hardware), and
proves the saving with a canary on live traffic before anyone commits to it.

## The pipeline

Nine stages, each one gated on the last, each one's inputs pinned so it can
always be regenerated exactly:

| # | Stage | Answers |
|---|---|---|
| 1 | **Discovered** | Which repositories call which models, where, and through what provider |
| 2 | **Profiled** | What the real traffic looks like: volume, token sizes, latency |
| 3 | **ROI-assessed** | Is moving off the API worth considering at all (the breakeven gate) |
| 4 | **Shortlisted** | Every priced alternative, ranked, with a recommendation and its data-handling terms |
| 5 | **Registered** | A real benchmark of the locked model on the locked GPU |
| 6 | **Simulated** | Replicas, precision and batch size, sized and simulated against your workload |
| 7 | **Canaried** | Predicted vs. measured on a slice of live traffic, with the frontier API held out as the control |
| 8 | **Monitored** | Usage, prices and model releases watched continuously, with an alert only when something material changes |

## What makes this build different

- **GPU marketplaces, not just hyperscalers.** Vast.ai and RunPod are read
  alongside AWS, Azure, GCP and Shadeform — including RunPod's live
  free-to-rent status per machine size, since a cheap GPU nobody can start is
  worthless. See [`orbis/catalog/sources/vast.py`](orbis/catalog/sources/vast.py)
  and [`orbis/catalog/sources/runpod.py`](orbis/catalog/sources/runpod.py).
- **A GPU price comparison**, `GET /api/prices/gpu-market`, with free-to-rent
  capacity ranked ahead of capacity that's sold out, at any price.
- **A backup GPU plan.** For the locked deployment, Orbis names up to three
  backup providers for the same GPU and writes a [SkyPilot](https://skypilot.co)
  service file that starts on the first one with free machines and moves down
  the list when one is full ([`orbis/economics/backup.py`](orbis/economics/backup.py)).
- **Marketplace GPUs are flagged, not assumed safe.** A machine on Vast.ai or
  RunPod Community Cloud is owned by an individual host, not the customer —
  Orbis says so, and leaves those options out under strict data requirements
  ([`orbis/catalog/data_policy.py`](orbis/catalog/data_policy.py)).
- **Two real simulation engines**, [Vidur](https://github.com/microsoft/vidur)
  and [LLMServingSim 2.0](https://github.com/casys-kaist/LLMServingSim), picked
  per model — including mixture-of-experts models Vidur can't simulate at all.
  Orbis refuses to simulate a model or GPU neither has a real profile for,
  rather than borrow another one's numbers.
- **Kubernetes output that's ready to scale**: KEDA queue-depth autoscaling
  (including to zero), Prometheus scrape annotations, and a Karpenter
  `NodePool` on AWS so GPU machines come and go with the pods.
- **A scheduled price refresh** (`ORBIS_PRICE_REFRESH_HOURS`) keeps every
  source current without a cron job of your own.

## Run it

**Step by step, with every command, option and fix: [`docs/RUNBOOK.md`](docs/RUNBOOK.md).** In short:

```sh
pip install -e '.[dev]'            # Python 3.11+; and Semgrep: brew install semgrep (or pip install semgrep)
export ORBIS_CREDENTIAL_KEYS="$(python -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())")"
./orbis-serve                      # http://127.0.0.1:8008
```

Then, in the page: create a project, connect its repositories, and run
Discovery. Keep the credential key somewhere safe: stored repository tokens
open only with it.

Repositories connect in one of three ways:

| | Read-only guarantee |
|---|---|
| **The Orbis GitHub App** (`ORBIS_GITHUB_APP_ID`, `ORBIS_GITHUB_APP_PRIVATE_KEY_FILE`) | enforced: Orbis refuses an installation that can write, and mints a one-hour, one-repository, read-only token per use |
| **An access token**, any HTTPS git host | the token is stored encrypted and used only to fetch; Orbis refuses a token the host says can write (GitHub classic, GitLab) and marks the others unverified |
| **No token**, for a public repository | Orbis holds no credential at all |

Orbis only ever runs `git ls-remote` and `git fetch` against a repository, and
never runs anything it fetched. Details: [`orbis/platform/README.md`](orbis/platform/README.md).

Tests: `PATH=$PWD/.venv/bin:$PATH python -m pytest -q` (a few skip without Semgrep or Node).
Lint: `ruff check orbis tests`.

## How it fits together

```
repositories (read-only)
   │  orbis/platform/sources.py      GitHub App or token; ls-remote, shallow fetch of a pinned commit
   ▼
Discovered run                        orbis/platform/discovery.py
   ├─ orbis/detect                    model calls, config, self-hosted engines → Detections (reviewable)
   ├─ orbis/platform/system_graph.py  the System Graph, from:
   │     orbis/connect/connectors/repository.py   repositories, components, workloads, declared edges
   │     orbis/connect/connectors/terraform.py    every Terraform root found, its blocks and references
   │     orbis/connect (identity, relationships, validation)
   └─ orbis/runtime                   code reconciled with uploaded traffic evidence
   ▼
Profiled → ROI-assessed → Shortlisted → Locked → Registered → Simulated → Canaried → Monitored
   orbis/platform/{profiling,roi,shortlist,registration,simulation,canary,monitoring}.py
   over orbis/{traffic,economics,catalog,canary,drift}
```

| Package | What |
|---|---|
| `orbis/platform` | the app: API, stage state machine, jobs, sources, credentials, object store, migrations |
| `orbis/detect` | the detectors: Semgrep rules, config and IaC, engines, usage ([README](orbis/detect/README.md)) |
| `orbis/connect` | the graph library and the `orbis-connect` command, with live AWS and GitHub connectors too ([README](orbis/connect/README.md)) |
| `orbis/connect/ui` | the one web page: graph, list and phases views (`ui/js`, concatenated in order, no build step) |
| `orbis/runtime` | runtime evidence (OTel, DNS, egress) reconciled with the code |
| `orbis/traffic` | traffic fingerprints from gateway logs, usage exports and traces |
| `orbis/economics`, `orbis/catalog` | pricing, TCO, breakeven, shortlist, GPU marketplaces and the backup plan; price and model catalogs |
| `orbis/canary`, `orbis/drift` | canary measurement and drift statistics |

Principles that hold everywhere: every number is a provenance `Value`
(measured > estimated > prior, with a confidence tier); detection proposes and
a person confirms; a stage runs only on current upstream runs and pins its
inputs; nothing in the System Graph is inferred without evidence.

## Project layout

```
orbis/            the platform: stages, detection, connectors, economics, catalog
orbis-connect      CLI entry point for the standalone graph connector
orbis-serve        CLI entry point for the web server
docs/              runbook and architecture overview
tests/             pytest suite (unit tests per package, fixtures under tests/fixtures)
```

More: [`docs/ORBIS_OVERVIEW.md`](docs/ORBIS_OVERVIEW.md) (each phase, end to
end), [`IMPLEMENTATION_PLAN.md`](IMPLEMENTATION_PLAN.md) (the design),
[`NEXT_STEPS.md`](NEXT_STEPS.md) (state of the build).

## Contributing

Issues and pull requests are welcome. Before opening one: run the test suite
and `ruff check`, and keep changes scoped — see [`NEXT_STEPS.md`](NEXT_STEPS.md)
for what's already planned.

## License

No license file is included yet, so default copyright applies: all rights
reserved. Open an issue if you'd like to use this under specific terms.
