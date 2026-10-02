# Orbis detect (M1)

This package answers "which services call which frontier model API, from
where, and with which model?" It covers OpenAI, Anthropic, Google, Bedrock and
Azure OpenAI. It also finds self-hosted engines (vLLM, SGLang, TGI, Triton), so
code that only *looks* like frontier usage isn't mistaken for it.

```python
from orbis.detect.scan import scan
result = scan("path/to/checkout")    # read-only; nothing in the repo is run
for service, findings in result.by_service().items(): ...
```

Each finding has the shape of a Detection:
`{layer, file, line, provider, model | None, service, evidence[], confidence}`.

## Layers

Each layer is independent evidence.

| Layer | Reads | Finds |
|---|---|---|
| dependency (`manifests.py`) | requirements*.txt, pyproject.toml, Pipfile, setup.py/cfg (as text), package.json, go.mod, pom.xml, build.gradle | openai, anthropic, google-genai, boto3, langchain-*, llama-index-*, litellm, @ai-sdk/*, the Go and Java SDKs, vllm/sglang |
| call_site (`rules/` + `resolve.py`) | Python, JS/TS, Go, Java, through the Semgrep ruleset | SDK calls, framework model objects (LangChain, LlamaIndex, the AI SDK, litellm), raw HTTP to provider endpoints |
| config (`config.py`) | .env files, Dockerfile ENV/ARG, compose, Kubernetes, Helm values and templates, workflows, Terraform | API-key and base-URL env vars; model settings; Azure OpenAI accounts and deployments; Bedrock resources and IAM grants |
| engine (`engines.py`) | Dockerfiles, compose, Kubernetes, Helm, shell scripts | vLLM, SGLang, TGI and Triton images and launch commands, with the model each serves |

Notes on the layers:
- A secret's value never reaches a finding or the env index. For key, token,
  secret and password variables only the name is kept.
- `boto3` alone isn't Bedrock: it counts only when the service shows Bedrock
  elsewhere.

## Resolving a call site

Semgrep finds the shape of a call, and `resolve.py` decides what it means.

1. **Which client.** The call's receiver is traced to the client built for it:
   by name in the same file, else the one client of that SDK in the file, else
   in the service.
2. **Where it points.** The client's `base_url` is classified as a provider's
   endpoint or a self-hosted server. When the client has none, the SDK's own
   env var (such as `OPENAI_BASE_URL`) is taken from the service's config. An
   OpenAI SDK pointed at vLLM is reported as vLLM, not OpenAI.
3. **The model.** It's resolved from:
   - a literal
   - a constant: in the file, else unique in the service, else unique in the
     repo
   - an f-string or concatenation of those
   - an env var: its value in the service's config, else its default in code
   - a settings field
   - an SDK constant (`ChatModel.GPT_4O`, `openai.ChatModelGPT4oMini`)
   - a provider prefix (`anthropic/…` in litellm, `openai:…` in LangChain)
   - an Azure deployment, mapped to its model through Terraform

   Anything else stays unresolved and is never guessed.

Two filters keep the results honest:
- A call whose SDK the file never imports, with no known client and no
  dependency in its service, is dropped as a look-alike.
- Raw HTTP calls are kept only when their URL resolves to a provider endpoint.

## The ruleset

`rules/*.yaml` is the versioned Semgrep ruleset, and `rules/VERSION` is its
version. A run records `orbis-rules@<VERSION>+<fingerprint of the rule files>`,
so an edited rule always reads as a new ruleset. Bump VERSION when you change
the rules.

Semgrep is an external CLI, not a Python dependency: its pinned packages
conflict with the platform's. Install it with `brew install semgrep` or
`pipx install semgrep`, and point `ORBIS_SEMGREP` at another binary if needed.

Semgrep runs with:
- metrics and version checks off
- a minimal environment, so no Orbis or cloud credentials reach it
- a throwaway copy of exactly the files the other layers read, so a repo's
  ignore files can't hide code from it

Its JSON doesn't include metavariable bindings without a login, so each rule
writes its receiver into the message between `⟦C⟧ … ⟦/C⟧`.

To add a rule, put it in the language's file with `metadata.kind` (`client`,
`call` or `http`) and `metadata.provider`. For a receiver-based call that might
match a look-alike, add `metadata.imports`. Then add or extend a fixture (below).

## The eval

```sh
python -m orbis.detect.eval                  # tests/fixtures/detect
python -m orbis.detect.eval --json
python -m orbis.detect.eval --corrections    # also replay customer corrections (ORBIS_DATABASE_URL)
```

A fixture is a directory holding `repo/` and `labels.yaml`:

```yaml
description: Python FastAPI app on the OpenAI SDK
negative: false          # true: must yield no frontier call site
call_sites:              # every frontier call site, at the line its call starts on
  - {file: app/llm.py, line: 9, provider: openai, model: gpt-4o-mini}   # model: null if the code can't say
```

Scoring covers frontier call sites only; dependency, config and engine findings
support them. A detection matches a label on file, line and provider.

- **Recall:** matched labels / labels.
- **Precision:** matched detections / frontier call-site detections.
- **Model resolution:** matched labels whose detection has exactly the labeled
  model / matched labels that name a model.
- **Negatives clean:** negative repos with no frontier call site / negative
  repos.

The seed set has 13 repos and 19 labeled call sites across Python, TypeScript,
Go and Java: SDKs, LangChain, litellm, the AI SDK, Bedrock, Azure (with the
Terraform mapping) and raw HTTP. Three are negative:
- an OpenAI SDK pointed at a vLLM container
- an OpenAI SDK sent to TGI by Kubernetes env
- an LLM-free shop with boto3 and a look-alike `completions.create`

All three score 100%. `tests/test_detect_eval.py` holds the detectors to the
plan's bar: at least 95% recall, 90% precision and 80% model resolution, with
every negative clean.

**Labels are written from the source, never from detector output.**

## Corrections become test cases

When a person corrects, rejects or adds a detection
(`orbis.platform.discovery`), the platform saves a `DetectorTestCase`: the
run's source snapshot, the file and line, what the detector said, and what the
person said. `--corrections` unpacks each snapshot, rescans it and checks the
expectation. A failing case is a detector bug to fix.

## Not yet

- SCIP resolution, for precise client tracing across files and wrappers. It's
  the next sub-step; today a call's client is matched by name, then file, then
  service.
- Rendering Helm charts. Values and templates are read statically.
- Cross-checking an extracted price or model against an independent source.
  That's M3's reconciliation.
