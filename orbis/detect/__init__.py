"""
Frontier-API detection (milestone M1 of IMPLEMENTATION_PLAN.md): which of a
repository's services call OpenAI, Anthropic, Google, Bedrock or Azure OpenAI,
from where, and with which model. It also finds self-hosted engines that must
not be mistaken for them.

Every layer is independent evidence, read from files only; nothing in the
repository is ever executed:

  manifests   dependency manifests (openai, anthropic, google-genai, boto3,
              langchain-*, llama-index, litellm, @ai-sdk/*, ...)
  semgrep     a versioned Semgrep ruleset (rules/) for SDK call sites,
              clients and raw HTTP calls
  resolve     resolves each call site: which client and base URL it uses (so
              an OpenAI SDK pointed at vLLM isn't OpenAI), and the model
              through constants, env vars and config
  config      config and IaC: API-key and base-URL env vars, model settings,
              Azure OpenAI and Bedrock in Terraform, Helm values
  engines     self-hosted engines: vLLM, SGLang, TGI, Triton

scan.scan(root) runs them all and returns Findings grouped by service;
eval.py scores them against labeled repositories.
"""
