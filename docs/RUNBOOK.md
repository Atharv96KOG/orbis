# Running Orbis: the runbook

Every step to get Orbis running on one machine and take a system from "connect its repositories" to the later
phases. Follow it top to bottom the first time. Each step says what to run, where to run it, and what you should see.

Commands are for macOS or Linux, in a terminal, **from the repository root** (the directory holding `pyproject.toml`)
unless a step says otherwise. Paths like `orbis-data/` are relative to that directory.

---

## 0. What you need

| Requirement | Check with | Notes |
|---|---|---|
| Python **3.11 or newer** | `python3 --version` | |
| git | `git --version` | Orbis calls `git ls-remote` and `git fetch` to read repositories |
| Internet access | | to reach GitHub (or your git host) and the price sources |
| The Orbis repository, cloned | `ls pyproject.toml` | |

Semgrep (the code scanner) is installed in step 1. Node is only needed to run the UI's syntax test.

---

## 1. Install (once)

```sh
cd /path/to/orbis                      # the repository root
python3 -m venv .venv                  # a virtual environment in .venv/
.venv/bin/pip install -e '.[dev]' semgrep
```

Check it worked:

```sh
.venv/bin/semgrep --version            # prints a version, e.g. 1.170.0
.venv/bin/orbis-serve --help           # prints "usage: orbis-serve [-h] [--port PORT]"
```

From now on, put the virtual environment first on your `PATH` in every terminal you use for Orbis, so Orbis finds
Semgrep:

```sh
export PATH="$PWD/.venv/bin:$PATH"
```

(Or `source .venv/bin/activate`, which does the same.)

---

## 2. Make the credential key (once)

Orbis encrypts every repository access token it stores with this key. A token stored under one key opens **only**
with that key, so make it once and keep it.

```sh
mkdir -p orbis-data
[ -s orbis-data/credential.key ] || .venv/bin/python -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())" > orbis-data/credential.key
chmod 600 orbis-data/credential.key
wc -c orbis-data/credential.key        # 45 bytes: a 44-character key and a newline
```

The `[ -s … ] ||` part makes it safe to run again: an existing key is never overwritten.

`orbis-data/` is ignored by git, so the key is never committed. If you lose it, the stored tokens can't be opened:
disconnect those repositories and connect them again.

Skip this step only if every repository you'll connect is public.

---

## 3. Start Orbis

In a terminal at the repository root:

```sh
export PATH="$PWD/.venv/bin:$PATH"
export ORBIS_CREDENTIAL_KEYS="$(cat orbis-data/credential.key)"
./orbis-serve
```

You should see:

```
Orbis is up: http://127.0.0.1:8008  (Ctrl-C to stop)
```

Open **http://127.0.0.1:8008** in a browser. A new install shows "No System Graph yet".

What `orbis-serve` does:
- it creates or upgrades the database (`orbis-data/orbis.db`) and keeps artifacts in `orbis-data/objects/`
- it listens on **127.0.0.1 only**, with no sign-in: it's a single-user tool for this machine
- it runs jobs (Discovery and every phase) in the same process

Options:
- **Another port:** `./orbis-serve --port 8010`. Use this if you see `port 8008 is in use`.
- **Data somewhere else:** set both, before starting:
  `export ORBIS_DATABASE_URL=sqlite:////absolute/path/orbis.db ORBIS_OBJECT_STORE=/absolute/path/objects`

> The default data paths are relative to the directory you start from. Always start Orbis from the repository root
> (or set the two variables above), or you'll be looking at a different, empty database.

**Stop it** with Ctrl-C. **Restart it** with the same three commands as above. Projects, repositories and runs are kept.

---

## 4. Load prices (once, then refresh weekly)

The Breakeven gate and the Shortlist price your traffic against current model and GPU prices. Load them in a
**second terminal** at the repository root, while Orbis runs or not:

```sh
export PATH="$PWD/.venv/bin:$PATH"
python -m orbis.platform.pricing refresh
```

It prints one line per price source, e.g. `litellm  ok  2143 records`. A source that fails (no network, or one that
needs a key, like GCP's `ORBIS_GCP_API_KEY`) is reported, and the others are still stored. Run it again whenever you
want fresher prices. Each refresh is a new dated snapshot, and runs record which snapshot they used.

To refresh one source, name it: `python -m orbis.platform.pricing refresh vastai runpod`. Neither needs a key. Vast.ai
makes about 20 requests and takes about 20 seconds. RunPod makes one request and reports live stock for each pod size;
with `ORBIS_RUNPOD_API_KEY` set it adds interruptible (spot) bids.

To keep prices fresh without thinking about it, start the server with `ORBIS_PRICE_REFRESH_HOURS=24`. It then keeps one
refresh of every source scheduled.

To see where a GPU is cheapest to rent right now, across every source, with in-stock offers first:

```sh
curl -s 'http://127.0.0.1:8008/api/prices/gpu-market?gpu=A100-80GB&gpus=4&in_stock=true' | python -m json.tool
```

Leave out `gpu` for every device, add `acquisition=on_demand` (or `spot`, `serverless`, `reserved_1y`) to narrow it.

If every source fails with `CERTIFICATE_VERIFY_FAILED` on macOS, your Python (the python.org installer) has no CA
certificates. Run `export SSL_CERT_FILE="$(python -m certifi)"` before refreshing and before `./orbis-serve`.

If you set `ORBIS_DATABASE_URL` in step 3, set it to the same value here.

---

## 5. Create a project

A project is one system: the repositories it's built from and what Orbis finds in them.

1. In the page, click **Phases** (top right).
2. Under "Start a project", type a name and click **Create project**.

To add more projects later, use **New project** at the top right of the Phases view. Use **Switch project…** to move
between them.

---

## 6. Connect the repositories

Connect every repository that makes up the system: application code, infrastructure (Terraform), and deployment
manifests (Kubernetes, compose). Discovery reads them all into one graph.

In **Phases → 1 Discovery**, the **Repositories** panel has the connect form (once a repository is connected, it's
behind **Connect another repository**). Under **How Orbis gets read access**, pick one of three ways for each
repository: **Public repository**, **Access token** or **GitHub App**. A way this server isn't set up for is greyed
out and says so.

Orbis only ever lists branches and fetches one commit (`git ls-remote`, `git fetch`). It never pushes and never runs
anything it fetched.

### 6a. A public repository: no token

1. Choose **Public repository**.
2. **Repository URL:** the HTTPS clone URL, e.g. `https://github.com/acme/shop.git`.
3. Optional, under **Branch and name**: a **Branch** (default: the repository's default branch) and a **Name in Orbis**
   (default: the repository's name; every path Discovery reports starts with it).
4. Click **Connect repository**. Orbis checks it can read the repository; a problem is shown in red beside the button.

The repository appears with the badge **Public, no token**.

### 6b. A private repository: an access token

Create a token that can **only read** that repository, then connect it as in 6a, but choose **Access token** and
paste the token into **Access token**. Once you've typed the URL, the hint under the token field says what to create
on that host. The token is stored encrypted (step 2's key) and the page never shows it again.

| Host | How to make the token | Badge you'll see |
|---|---|---|
| **GitHub** | Settings → Developer settings → Personal access tokens → **Fine-grained tokens** → Generate new token. **Resource owner:** the account or organization that owns the repository (an organization may need to approve it). **Repository access:** Only select repositories, then pick them. **Permissions → Repository permissions → Contents: Read-only.** Metadata becomes read-only by itself. Set nothing else. | Read-only unverified (GitHub doesn't report what a fine-grained token may do) |
| **GitHub** (classic token) | Not recommended: a classic token that can read private repositories has the `repo` scope, which can write. **Orbis refuses it.** Use a fine-grained token or the GitHub App. | |
| **GitLab** | The project → Settings → **Access tokens** → Add new token: role **Reporter**, scope **read_repository** only. | Read-only (Orbis checks the scopes and refuses any write scope) |
| **Bitbucket** | The repository → Repository settings → **Access tokens** → Create: **Repositories: Read**. | Read-only unverified |
| **Azure DevOps** | User settings → **Personal access tokens** → New token: scope **Code: Read**, limited to the organization. | Read-only unverified |
| Any other HTTPS git server | a read-only token or deploy token | Read-only unverified |

The **username** sent with the token is chosen per host (`x-access-token`, `oauth2` for GitLab, `x-token-auth` for
Bitbucket). Only set it, through the API's `username` field, if your server needs a specific one.

### 6c. Through the Orbis GitHub App (strongest guarantee)

Orbis refuses an installation that can write, and mints a one-hour, one-repository, read-only token for each fetch.
Nothing is stored. This needs a one-time setup by whoever runs Orbis.

**One time, as the Orbis operator:**
1. GitHub → Settings → Developer settings → **GitHub Apps** → **New GitHub App**.
2. **Name:** anything, e.g. `Orbis (yourcompany)`. **Homepage URL:** any URL.
3. **Webhook:** untick **Active**.
4. **Repository permissions:** **Contents: Read-only**. **Metadata: Read-only** is set automatically. Leave everything
   else at "No access".
5. **Where can this GitHub App be installed:** "Any account" if customers will install it, else "Only on this account".
6. Click **Create GitHub App**. Note the **App ID** shown at the top of the App's page.
7. On the same page, click **Generate a private key**. A `.pem` file downloads. Move it somewhere safe and lock it down:
   ```sh
   mkdir -p ~/.orbis && mv ~/Downloads/<app-name>.*.private-key.pem ~/.orbis/github-app.pem && chmod 600 ~/.orbis/github-app.pem
   ```
8. Stop Orbis (Ctrl-C) and start it again with two more variables:
   ```sh
   export ORBIS_GITHUB_APP_ID=<the App ID>
   export ORBIS_GITHUB_APP_PRIVATE_KEY_FILE="$HOME/.orbis/github-app.pem"
   ./orbis-serve
   ```
   For GitHub Enterprise Server, also set `ORBIS_GITHUB_API_URL=https://<your-host>/api/v3`.

**For each account whose repositories Orbis should read:**
1. The App's page → **Install App** → choose the account → **Only select repositories** → pick them → **Install**.
2. Copy the **installation ID**: it's the number at the end of the page's URL after installing,
   `…/settings/installations/<installation ID>`.
3. In Orbis, in the connect form, choose **GitHub App**. Fill in **Installation ID**, then **Repository** as
   `owner/name`, and click **Connect repository**.

The repository appears with the badge **Read-only**.

**Disconnecting** a repository (the **Disconnect** button) revokes its stored token. Runs that already read it keep
their results.

---

## 7. Run Discovery

1. In **Phases → 1 Discovery**, click **Run Discovery** in the Repositories panel (or **Run**, next to "Discovered"
   at the top right of the phase). The panel prompts you again whenever the connected repositories have changed since
   the last run.
2. The status goes **Queued**, then **Running**. Discovery fetches each repository at the head of its branch, scans
   it, and builds the System Graph. Small repositories take seconds; large ones a few minutes.
3. When it finishes, the page reloads by itself.

What you get:
- **Graph** (top right): the System Graph, opened on the **inference path**: every model call (in the orb's color),
  the code that makes it, and the provider it calls. If the repositories hold Terraform, switch between
  **Inference** and **Infrastructure** at the top left of the graph. Click any entity to see where it came from:
  every edge lists the file and line it rests on.
- **List:** the same graph as a table, searchable.
- **Phases → 1 Discovery:** the numbers. Under **Workings** are every model call and setting found, grouped by
  service, each with its `file:line`.

**Review the calls.** The page lists them but has no review buttons yet, so review goes through the API. While
Orbis runs, from any terminal:

```sh
curl -s http://127.0.0.1:8008/api/projects                       # find your project's "id"
P=<project id>
curl -s http://127.0.0.1:8008/api/projects/$P/detections         # every finding, grouped by service, each with an "id"

# keep one as found
curl -s -X POST http://127.0.0.1:8008/api/projects/$P/detections/<detection id>/confirm
# fix its provider, model or service
curl -s -X POST http://127.0.0.1:8008/api/projects/$P/detections/<detection id>/correct \
     -H 'Content-Type: application/json' -d '{"model": "gpt-4.1-mini", "note": "pinned in prod"}'
# reject it
curl -s -X POST http://127.0.0.1:8008/api/projects/$P/detections/<detection id>/correct \
     -H 'Content-Type: application/json' -d '{"reject": true}'
# add one the scan missed (the file path starts with the repository's name, as in the list)
curl -s -X POST http://127.0.0.1:8008/api/projects/$P/detections \
     -H 'Content-Type: application/json' -d '{"file": "shop/app/llm.py", "line": 42, "provider": "openai", "model": "gpt-4o"}'
```

Providers are `openai`, `anthropic`, `google`, `bedrock`, `azure_openai`, `vllm`, `sglang`, `tgi`, `triton`,
`self_hosted` and `unknown`. Every correction is kept as a test case for the detectors, and the later phases use the
calls as you reviewed them. Reload the page to see the change.

**Run it again** (the **Run again** button) after the repositories change: it fetches the new head commits. A new
Discovery run marks the later phases' results as stale until you run them again.

If it **fails**, the error is shown in red under Workings. See section 10.

### Optional: runtime evidence

Under **1 Discovery → Workings → Evidence** you can add what production shows, and Discovery reconciles it with the
code on its next run ("in code but no traffic", "traffic but no code"). Accepted kinds:
- OTel traces (OTLP JSON or JSONL), service-graph metrics (Prometheus text)
- DNS logs (Route 53 Resolver, CoreDNS) and egress logs (Envoy, Squid)
- `terraform show -json` plan or state
- service aliases (JSON: IP, pod or host → service)
- a cost allocation (JSON: the services your allocation covers)

Add the files, then **Run again**.

---

## 8. The phases after Discovery

Each phase runs from its page in **Phases**, with the **Run** button at the top right. A phase starts only when every
phase before it has a current result; the button explains what's missing otherwise. Files are added under each
phase's **Workings**.

| Phase | Before you click Run | What you get |
|---|---|---|
| **2 Traffic fingerprint** (Profiled) | Add your traffic: a provider **usage export** (OpenAI or Anthropic usage or cost API exports, or a dashboard CSV with date, model, requests, input/output tokens) and, if you have them, **gateway logs** (LiteLLM, Langfuse, Helicone, Portkey, or JSONL with timestamp, model, input_tokens, output_tokens). 30 days is a good amount. | Volume, token sizes and arrival shape per route, each labeled with how it was measured |
| **3 Breakeven gate** (ROI-assessed) | Prices loaded (section 4). Optionally edit the TCO assumptions under Workings, and add **contracted rates** (JSON) if you pay less than list price. | What the same traffic costs on the alternatives, and whether moving is worth it. If it says stay, the shortlist needs an override with a reason. |
| **4 Shortlist, then lock** (Shortlisted, Locked) | Nothing more. For the optional quality check, paste an OpenRouter key and add **eval samples** (JSONL of `{"prompt": …}` or `{"messages": …}`) | Up to 11 options per workload with their bills, quality and data terms. Click **Lock this** on one (or **Lock it** on the recommendation): the decision is signed. |
| **5 Measure** (Registered) | Nothing more | The benchmark plan for the locked GPU and its cost, plus a kit to run. Orbis rents no hardware: run the kit yourself and upload its result files (**registration results**). The next run marks the plan measured. |
| **6 Size and configure** (Simulated) | Nothing for sizing. A Vidur simulation also needs `ORBIS_VIDUR_DIR` and `ORBIS_VIDUR_PYTHON` set before starting Orbis (a Vidur checkout and its own Python, 3.10). | Replicas, GPUs, precision, batch size, and launch settings |
| **7 Canary** (Canaried) | Upload **canary requests** (JSONL, one row per request, arm `canary` or `holdout`) and the **canary bill** (JSON) from running the recommended configuration on part of your traffic | Predicted against measured, the calibrated tier, and the verified saving |
| **8 Drift watch** (Monitored) | Click **Start watching**, then keep uploading new usage | Alerts when the recommendation changes, the SLO is at risk, or cost moves |

Optional: if a webhook should receive drift alerts, set `ORBIS_ALERT_WEBHOOK_URL` (e.g. a Slack incoming webhook)
before starting Orbis.

---

## 9. Reset, back up, move

- **Back up:** stop Orbis and copy `orbis-data/`. It holds the database, the artifacts and the credential key.
- **Start over:** stop Orbis and delete `orbis-data/orbis.db` and `orbis-data/objects/`. Keep
  `orbis-data/credential.key` if you want to keep using it. The next start creates an empty database.
- **Delete one project's repositories:** use **Disconnect** on each. Projects themselves have no delete button.

---

## 10. Troubleshooting

| You see | Cause | Fix |
|---|---|---|
| `orbis-serve: port 8008 is in use` | something else is on 8008 (often another Orbis) | stop it, or `./orbis-serve --port 8010` |
| The page shows none of your projects | Orbis was started from another directory, so it opened another database | stop it and start it from the repository root (or set `ORBIS_DATABASE_URL`) |
| Startup fails with `ORBIS_CREDENTIAL_KEYS entry 1 isn't a base64-encoded 32-byte key` | the variable holds something else | `export ORBIS_CREDENTIAL_KEYS="$(cat orbis-data/credential.key)"` and start again |
| The token form says "This server can't store tokens" | `ORBIS_CREDENTIAL_KEYS` wasn't set when Orbis started | stop, set it (step 3), start again |
| Connect: `git ls-remote failed: … Authentication failed` or `… not found` | the token can't read that repository, or the URL is wrong | check the URL is the HTTPS clone URL; give the token access to that repository (GitHub: an organization may need to approve a fine-grained token) |
| Connect: `this GitHub token can write (repo)` | a classic GitHub token | make a fine-grained token (6b) or use the GitHub App (6c) |
| Connect: `GitHub answered 404 … with this token` | the fine-grained token's repository access doesn't include it | edit the token's "Repository access" |
| Connect: `the Orbis GitHub App isn't configured` | the App variables weren't set at startup | 6c, step 8 |
| Connect: `installation … can write` | the App was created with more than read permissions | edit the App: only Contents and Metadata, both read-only, then have the account accept the new permissions |
| Discovery failed: `Semgrep isn't installed` | Orbis started without the virtual environment on `PATH` | `export PATH="$PWD/.venv/bin:$PATH"` before `./orbis-serve`, or set `ORBIS_SEMGREP=/path/to/semgrep` |
| Discovery failed: `… the access token can't be used: the key that sealed this credential … isn't configured` | Orbis was started with a different credential key | start with the original key; if it's lost, disconnect and reconnect the repository |
| Discovery failed: `a repository this run pinned was disconnected` | a repository was removed while the run was queued | run Discovery again |
| The graph has the repositories but no workloads | the system is deployed with Helm charts, which aren't rendered, or with something other than compose or Kubernetes manifests | expected for now; the model calls and Terraform are still mapped |
| A model call you know exists isn't found | it goes through an in-house client or gateway the detectors don't recognise | add it through the API (section 7, "Review the calls"): it's kept and used, and becomes a test case |
| Breakeven routes say they couldn't be priced | no price snapshot yet | section 4, then run the phase again |

---

## 11. Configuration reference

Set these as environment variables **before** `./orbis-serve`. A change needs a restart.

| Variable | Default | When to set it |
|---|---|---|
| `ORBIS_CREDENTIAL_KEYS` | none | always, unless every repository is public (step 2). Several keys, comma-separated, rotate: the first seals new tokens, all open old ones |
| `ORBIS_GITHUB_APP_ID`, `ORBIS_GITHUB_APP_PRIVATE_KEY_FILE` | none | to connect through the GitHub App (6c) |
| `ORBIS_GITHUB_API_URL` | `https://api.github.com` | GitHub Enterprise Server: `https://<host>/api/v3` |
| `ORBIS_DATABASE_URL` | `sqlite:///orbis-data/orbis.db` | another location, or Postgres (`postgresql+psycopg://user@host/orbis`, after `pip install -e '.[postgres]'`) |
| `ORBIS_OBJECT_STORE` | `orbis-data/objects` | another location |
| `ORBIS_SEMGREP` | `semgrep` on `PATH` | Semgrep installed elsewhere |
| `ORBIS_SCAN_DIR` | the system temp directory | where Discovery's private workspaces are made |
| `ORBIS_GCP_API_KEY` | none | to include Google Cloud GPU prices in the price refresh |
| `ORBIS_RUNPOD_API_KEY` | none | to add RunPod's interruptible (spot) bids; sent only in a header, never in a URL |
| `ORBIS_PRICE_REFRESH_HOURS` | `0` (off) | refresh every price source on a schedule, e.g. `24` |
| `ORBIS_VIDUR_DIR`, `ORBIS_VIDUR_PYTHON` | none | Vidur simulations in phase 6 |
| `ORBIS_LLMSERVINGSIM_DIR`, `ORBIS_LLMSERVINGSIM_CONTAINER` | none, `servingsim` | LLMServingSim simulations for mixture-of-experts models |
| `ORBIS_ALERT_WEBHOOK_URL` | none | drift alerts posted to a webhook |

The full list, with details, is in `orbis/platform/settings.py`.

---

## 12. Running it for a team

`orbis-serve` is for one person on one machine: no sign-in, loopback only. A shared deployment runs the app and the
worker separately. Sign-in (OAuth) is still a stub, so put it behind your own access control.

1. A Postgres database: `ORBIS_DATABASE_URL=postgresql+psycopg://…`, then `alembic upgrade head` once per release.
2. The API: `ORBIS_WORKER=off ORBIS_AUTH=off uvicorn --factory orbis.platform.app:create_app --host 0.0.0.0 --port 8008`.
3. One or more workers beside it: `python -m orbis.worker`.
4. Set `ORBIS_SESSION_SECRET`, `ORBIS_CREDENTIAL_KEYS` (from a secret manager, not a file) and `ORBIS_CODE_VERSION`
   (the build's tag or commit) the same on every process.

Details: `orbis/platform/README.md`, section "Deploy".
