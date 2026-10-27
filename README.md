# Orbis

[![Lint Checks](https://github.com/Orbis-Calfus/orbis/actions/workflows/lint.yml/badge.svg?branch=main)](https://github.com/Orbis-Calfus/orbis/actions/workflows/lint.yml)
[![Unit Tests](https://github.com/Orbis-Calfus/orbis/actions/workflows/unit-tests.yml/badge.svg?branch=main)](https://github.com/Orbis-Calfus/orbis/actions/workflows/unit-tests.yml)
[![Semgrep Security Scanning](https://github.com/Orbis-Calfus/orbis/actions/workflows/semgrep.yml/badge.svg?branch=main)](https://github.com/Orbis-Calfus/orbis/actions/workflows/semgrep.yml)
[![Trivy Security Scan](https://github.com/Orbis-Calfus/orbis/actions/workflows/trivy.yml/badge.svg?branch=main)](https://github.com/Orbis-Calfus/orbis/actions/workflows/trivy.yml)

Orbis finds where a system calls AI models, then works out whether, where and
how that inference should run more cheaply, with every number labeled by how
it was obtained.

A customer grants Orbis **read-only access to their repositories**. Orbis
fetches them, reads what they declare (code, Terraform, compose and Kubernetes
manifests) and builds the **System Graph**: repositories, components,
workloads, infrastructure, and every model call, each edge citing the file and
line it rests on. The phases after Discovery read the customer's traffic and
bills to price the alternatives, shortlist and lock one, size it, and watch it.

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
| `orbis/economics`, `orbis/catalog` | pricing, TCO, breakeven, shortlist; price and model catalogs |
| `orbis/canary`, `orbis/drift` | canary measurement and drift statistics |

Principles that hold everywhere: every number is a provenance `Value`
(measured > estimated > prior, with a confidence tier); detection proposes and
a person confirms; a stage runs only on current upstream runs and pins its
inputs; nothing in the System Graph is inferred without evidence.

More: [`docs/ORBIS_OVERVIEW.md`](docs/ORBIS_OVERVIEW.md) (each phase, end to
end), [`IMPLEMENTATION_PLAN.md`](IMPLEMENTATION_PLAN.md) (the design),
[`NEXT_STEPS.md`](NEXT_STEPS.md) (state of the build).
