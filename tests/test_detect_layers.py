"""Unit tests for the detection layers: manifests, config/IaC, engines, argument extraction and resolution."""
import shutil
import textwrap

import pytest

from orbis.detect import args, config, engines, manifests
from orbis.detect.files import list_files
from orbis.detect.model import Layer, Provider
from orbis.detect.resolve import Resolver, _sdk_constant
from orbis.detect.scan import scan
from orbis.detect.services import Services

needs_semgrep = pytest.mark.skipif(shutil.which("semgrep") is None, reason="semgrep isn't installed")


def repo(tmp_path, files: dict[str, str]):
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(content).lstrip("\n"))
    found = list_files(tmp_path)
    return found, Services(found, "repo")


# --- files and services --------------------------------------------------------------

def test_vendored_large_and_symlinked_files_are_skipped(tmp_path):
    (tmp_path / "node_modules" / "openai").mkdir(parents=True)
    (tmp_path / "node_modules" / "openai" / "index.js").write_text("x")
    (tmp_path / "big.py").write_text("x" * 1_000_001)
    (tmp_path / "app.py").write_text("print(1)\n")
    (tmp_path / "link.py").symlink_to("/etc/hosts")
    assert list_files(tmp_path).paths == ["app.py"]


def test_a_file_belongs_to_the_nearest_service(tmp_path):
    _files, services = repo(tmp_path, {"services/api/Dockerfile": "FROM python", "services/api/app/x.py": "",
                                      "infra/main.tf": "", "tools/run.py": ""})
    assert services.of("services/api/app/x.py") == "services/api"
    assert services.of("infra/main.tf") == "infra"
    assert services.of("tools/run.py") == "repo"


# --- manifests -------------------------------------------------------------------------

def test_dependencies_from_every_manifest_kind(tmp_path):
    files, services = repo(tmp_path, {
        "requirements.txt": "openai==1.5  # chat\n-r base.txt\n",
        "pyproject.toml": '[project]\ndependencies = ["anthropic>=0.40", "Google_GenAI"]\n'
                          '[tool.poetry.dependencies]\nlitellm = "*"\n',
        "web/package.json": '{"dependencies": {"@ai-sdk/openai": "1", "react": "18"}, "devDependencies": {"ai": "4"}}',
        "go/go.mod": "module x\nrequire (\n\tgithub.com/openai/openai-go/v2 v2.0.0\n)\n",
        "java/pom.xml": "<dependency><groupId>com.anthropic</groupId>\n<artifactId>anthropic-java</artifactId></dependency>",
        "setup.py": 'setup(install_requires=["vllm>=0.6", "numpy"])\n',
    })
    found = {(f.file, f.provider.value, f.evidence[0].removeprefix("dependency: ").split(" declared")[0])
             for f in manifests.dependency_findings(files, services)}
    assert found == {
        ("requirements.txt", "openai", "openai"), ("pyproject.toml", "anthropic", "anthropic"),
        ("pyproject.toml", "google", "Google_GenAI"), ("pyproject.toml", "unknown", "litellm"),
        ("web/package.json", "openai", "@ai-sdk/openai"), ("web/package.json", "unknown", "ai"),
        ("go/go.mod", "openai", "github.com/openai/openai-go/v2"),
        ("java/pom.xml", "anthropic", "com.anthropic:anthropic-java"), ("setup.py", "vllm", "vllm"),
    }
    lines = {f.file: f.line for f in manifests.dependency_findings(files, services)}
    assert lines["requirements.txt"] == 1 and lines["go/go.mod"] == 3


# --- config and IaC --------------------------------------------------------------------

def test_secret_values_never_reach_the_index_or_a_finding(tmp_path):
    files, services = repo(tmp_path, {".env": "OPENAI_API_KEY=sk-proj-realsecret123\nCHAT_MODEL=gpt-4o\n"})
    scanned = config.scan_config(files, services, {})
    assert [v.value for v in scanned.env.values["OPENAI_API_KEY"]] == [None]
    assert "realsecret" not in repr(scanned.findings)
    assert {(f.provider.value, f.model) for f in scanned.findings} == {("openai", None), ("openai", "gpt-4o")}


@pytest.mark.parametrize("url, provider", [
    ("https://api.openai.com/v1", Provider.OPENAI), ("https://acme.openai.azure.com/", Provider.AZURE_OPENAI),
    ("https://api.anthropic.com", Provider.ANTHROPIC),
    ("https://generativelanguage.googleapis.com/v1beta/openai/", Provider.GOOGLE),
    ("https://bedrock-runtime.us-east-1.amazonaws.com", Provider.BEDROCK),
    ("http://localhost:8000/v1", Provider.SELF_HOSTED), ("http://10.0.3.7:8080", Provider.SELF_HOSTED),
    ("http://llm:8000/v1", Provider.SELF_HOSTED), ("http://vllm.internal/v1", Provider.VLLM),
    ("https://openrouter.ai/api/v1", Provider.UNKNOWN), ("/v1/chat", None),
])
def test_base_urls_are_classified(url, provider):
    assert config.classify_url(url) == provider


def test_env_from_compose_kubernetes_helm_dockerfile_and_terraform(tmp_path):
    files, services = repo(tmp_path, {
        "docker-compose.yml": "services:\n  api:\n    environment:\n      - OPENAI_BASE_URL=http://llm:8000/v1\n",
        "k8s/d.yaml": "spec:\n  containers:\n    - env:\n        - name: CHAT_MODEL\n          value: gpt-4o-mini\n",
        "chart/values.yaml": "env:\n  AZURE_OPENAI_ENDPOINT: https://x.openai.azure.com/\n",
        "Dockerfile": "FROM python\nENV ANTHROPIC_MODEL=claude-3-5-haiku-latest\n",
        "main.tf": 'environment {\n  variables = {\n    MODEL_ID = "anthropic.claude-3-haiku-20240307-v1:0"\n  }\n}\n',
    })
    index = config.env_index(files, services)
    assert index.lookup("OPENAI_BASE_URL", "repo").value == "http://llm:8000/v1"
    assert index.lookup("CHAT_MODEL", "repo").value == "gpt-4o-mini"
    assert index.lookup("AZURE_OPENAI_ENDPOINT", "chart").value == "https://x.openai.azure.com/"
    assert index.lookup("ANTHROPIC_MODEL", "repo").value == "claude-3-5-haiku-latest"
    assert index.lookup("MODEL_ID", "repo").line == 3


def test_azure_openai_and_bedrock_in_terraform(tmp_path):
    files, services = repo(tmp_path, {"infra/main.tf": '''
        resource "azurerm_cognitive_account" "oai" {
          kind = "OpenAI"
        }
        resource "azurerm_cognitive_deployment" "chat" {
          name = "chat-prod"
          model {
            name = "gpt-4o"
          }
        }
        resource "aws_bedrockagent_agent" "helper" {
          foundation_model = "anthropic.claude-3-5-sonnet-20240620-v1:0"
        }
        data "aws_iam_policy_document" "invoke" {
          statement {
            actions   = ["bedrock:InvokeModel"]
            resources = ["arn:aws:bedrock:*::foundation-model/amazon.titan-embed-text-v2:0"]
          }
        }
    '''})
    scanned = config.scan_config(files, services, {})
    assert scanned.azure_deployments == {"chat-prod": "gpt-4o"}
    assert {(f.line, f.provider.value, f.model) for f in scanned.findings} == {
        (1, "azure_openai", None), (4, "azure_openai", "gpt-4o"),
        (10, "bedrock", "anthropic.claude-3-5-sonnet-20240620-v1:0"), (15, "bedrock", "amazon.titan-embed-text-v2:0")}


def test_a_bedrock_deny_is_not_bedrock_use(tmp_path):
    # a budget's hard stop denies InvokeModel: that's no evidence the system calls Bedrock
    files, services = repo(tmp_path, {"infra/budget.tf": '''
        resource "aws_iam_policy" "deny" {
          policy = jsonencode({
            Statement = [{ Sid = "DenyBedrock", Effect = "Deny", Action = ["bedrock:InvokeModel"], Resource = "*" }]
          })
        }
        data "aws_iam_policy_document" "stop" {
          statement {
            effect  = "Deny"
            actions = ["bedrock:InvokeModelWithResponseStream"]
          }
        }
    '''})
    assert config.scan_config(files, services, {}).findings == []


# --- engines ---------------------------------------------------------------------------

def test_engines_from_images_commands_and_their_hosts(tmp_path):
    files, services = repo(tmp_path, {
        "docker-compose.yml": "services:\n  llm:\n    image: lmsysorg/sglang:latest\n"
                              "    command: python3 -m sglang.launch_server --model-path Qwen/Qwen2.5-7B-Instruct\n",
        "k8s/triton.yaml": "kind: Deployment\nmetadata:\n  name: triton\nspec:\n  containers:\n"
                           "    - image: nvcr.io/nvidia/tritonserver:24.08-py3\n      args: [tritonserver, --model-repository=/m]\n",
        "serve.sh": "#!/bin/sh\nexec vllm serve meta-llama/Llama-3.1-8B-Instruct --port 8000\n",
        "Dockerfile.tgi": "FROM ghcr.io/huggingface/text-generation-inference:2.4\n",
    })
    found, hosts = engines.scan_engines(files, services)
    assert {(f.file, f.provider.value, f.model) for f in found} == {
        ("docker-compose.yml", "sglang", "Qwen/Qwen2.5-7B-Instruct"), ("k8s/triton.yaml", "triton", None),
        ("serve.sh", "vllm", "meta-llama/Llama-3.1-8B-Instruct"), ("Dockerfile.tgi", "tgi", None)}
    assert hosts == {"llm": Provider.SGLANG, "triton": Provider.TRITON}
    assert all(f.layer is Layer.ENGINE and not f.frontier for f in found)


# --- arguments and resolution -----------------------------------------------------------

def test_arguments_by_language():
    assert args.call_args("python", 'c.chat.completions.create(model=M, **{"temperature": 0})').keywords == {
        "model": "M", "temperature": "0"}
    assert args.call_args("js", 'c.create({ model: "gpt-4o", n: f(a, b) }) // x').get("model") == '"gpt-4o"'
    assert args.call_args("go", "c.New(ctx, P{\n\tModel: openai.ChatModelGPT4o, // c\n\tN: 1,\n})").get("Model") \
        == "openai.ChatModelGPT4o"
    assert args.call_args("java", "c.create(P.builder().model(Model.CLAUDE_3_5_HAIKU_LATEST).build())").get(
        "model") == "Model.CLAUDE_3_5_HAIKU_LATEST"


@pytest.mark.parametrize("expr, lang, model", [
    ("ChatModel.GPT_4O_MINI", "java", "gpt-4o-mini"), ("ChatModel.GPT_4_1", "java", "gpt-4.1"),
    ("Model.CLAUDE_3_5_HAIKU_LATEST", "java", "claude-3-5-haiku-latest"),
    ("openai.ChatModelGPT4oMini", "go", "gpt-4o-mini"), ("openai.ChatModelO3Mini", "go", "o3-mini"),
    ("anthropic.ModelClaude3_5HaikuLatest", "go", "claude-3-5-haiku-latest"), ("MODEL", "go", None),
])
def test_sdk_constants(expr, lang, model):
    assert _sdk_constant(expr, lang) == model


def test_expressions_resolve_through_constants_env_and_templates(tmp_path):
    files, services = repo(tmp_path, {
        "requirements.txt": "openai\n",
        "app/settings.py": 'class Settings:\n    chat_model: str = "gpt-4o"\n',
        "app/llm.py": 'import os\nBASE = "https://api.openai.com"\nMODEL = os.getenv("MODEL", "gpt-4o-mini")\n'
                      'PREFERRED = os.environ.get("PREFERRED_MODEL") or "o3-mini"\n',
        ".env.example": "PREFERRED_MODEL=gpt-4.1\n",
    })
    resolver = Resolver(files, services, config.env_index(files, services), {}, {}, [])
    value = lambda expr: resolver.string(expr, "app/llm.py", "python").value
    assert value('"gpt-4o"') == "gpt-4o"
    assert value("MODEL") == "gpt-4o-mini"            # an env default
    assert value("PREFERRED") == "gpt-4.1"            # the env var's configured value wins over the fallback
    assert value('f"{BASE}/v1/chat/completions"') == "https://api.openai.com/v1/chat/completions"
    assert value('BASE + "/v1"') == "https://api.openai.com/v1"
    assert value("settings.chat_model") == "gpt-4o"   # a field in another module of the service
    assert value("request.model") is None            # never guessed


@needs_semgrep
def test_a_look_alike_call_without_the_sdk_is_dropped(tmp_path):
    (tmp_path / "search.py").write_text("def suggest(index, q):\n    return index.completions.create(prefix=q)\n")
    assert scan(tmp_path).findings == []


@needs_semgrep
def test_an_openai_sdk_pointed_at_a_provider_endpoint_takes_that_provider(tmp_path):
    (tmp_path / "requirements.txt").write_text("openai\n")
    (tmp_path / "gemini.py").write_text(
        'from openai import OpenAI\n'
        'client = OpenAI(base_url="https://generativelanguage.googleapis.com/v1beta/openai/")\n'
        'client.chat.completions.create(model="gemini-2.0-flash", messages=[])\n')
    [call] = [f for f in scan(tmp_path).findings if f.layer is Layer.CALL_SITE]
    assert (call.provider, call.model, call.line) == (Provider.GOOGLE, "gemini-2.0-flash", 3)
