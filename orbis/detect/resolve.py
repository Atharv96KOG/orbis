"""
Call-site resolution: from a Semgrep match to a call-site Finding.

1. The client. A call's receiver (`self.client`) is traced to the client
   built for it: in the same file by name, else the one client of that SDK
   in the file, else in the service. A client built inline counts too.
2. The base URL. The client's base_url (or the SDK's env var, such as
   OPENAI_BASE_URL, from the service's config) is classified: a provider's
   endpoint, or a self-hosted server. An OpenAI SDK pointed at vLLM is vLLM,
   not OpenAI, and is not flagged as frontier usage.
3. The model, from the resolved call: a literal; a constant (in the file,
   else unique in the service, else unique in the repo); an f-string or
   concatenation of those; an env var (its value in the service's config,
   else its default in code); a settings field; an SDK enum constant
   (ChatModel.GPT_4O); a provider prefix (litellm's "anthropic/...",
   LangChain's "openai:..."); an Azure deployment, mapped to its model by
   Terraform. Anything else stays unresolved, never guessed.
4. Raw HTTP calls are kept only when their URL resolves to a provider's
   endpoint, and the model is read from the request body.

A call whose SDK the file never imports, with no known client and no
dependency in its service, is dropped as a look-alike.
"""
from __future__ import annotations

import ast
import re
from collections import defaultdict
from dataclasses import dataclass

from orbis.detect.args import (
    CallArgs,
    call_args,
    language,
    split_top,
    split_top_op,
    strip_comments,
)
from orbis.detect.config import EnvIndex, classify_url, model_provider
from orbis.detect.files import RepoFiles
from orbis.detect.model import FRONTIER, Finding, Layer, Provider
from orbis.detect.semgrep import Match
from orbis.detect.services import Services

P = Provider
MAX_DEPTH = 5
MODEL_SHAPE = re.compile(r"^[\w./:@+-]{1,120}$")

ENV_CALLS = {
    "python": [r"os\.environ\.get\(\s*[\"'](\w+)[\"']\s*(?:,\s*(.+?))?\s*\)",
               r"os\.getenv\(\s*[\"'](\w+)[\"']\s*(?:,\s*(.+?))?\s*\)",
               r"os\.environ\[\s*[\"'](\w+)[\"']\s*\]",
               r"(?:environ|env)\.get\(\s*[\"'](\w+)[\"']\s*(?:,\s*(.+?))?\s*\)",
               r"getenv\(\s*[\"'](\w+)[\"']\s*(?:,\s*(.+?))?\s*\)"],
    "js": [r"process\.env\.(\w+)", r"process\.env\[\s*[\"'](\w+)[\"']\s*\]", r"import\.meta\.env\.(\w+)"],
    "go": [r"os\.Getenv\(\s*\"(\w+)\"\s*\)"],
    "java": [r"System\.getenv\(\s*\"(\w+)\"\s*\)"],
}
SDK_BASE_ENV = {"openai": ("OPENAI_BASE_URL", "OPENAI_API_BASE"), "azure": ("AZURE_OPENAI_ENDPOINT",),
                "anthropic": ("ANTHROPIC_BASE_URL",), "genai": ()}
LITELLM_PREFIXES = {
    "openai": P.OPENAI, "azure": P.AZURE_OPENAI, "azure_ai": P.AZURE_OPENAI, "anthropic": P.ANTHROPIC,
    "bedrock": P.BEDROCK, "bedrock_converse": P.BEDROCK, "gemini": P.GOOGLE, "vertex_ai": P.GOOGLE,
    "hosted_vllm": P.VLLM, "ollama": P.SELF_HOSTED, "ollama_chat": P.SELF_HOSTED, "huggingface": P.TGI,
}
LANGCHAIN_PROVIDERS = {"openai": P.OPENAI, "azure_openai": P.AZURE_OPENAI, "anthropic": P.ANTHROPIC,
                       "bedrock": P.BEDROCK, "bedrock_converse": P.BEDROCK, "google_genai": P.GOOGLE,
                       "google_vertexai": P.GOOGLE}
AI_SDK_PROVIDERS = {"openai": P.OPENAI, "anthropic": P.ANTHROPIC, "google": P.GOOGLE, "vertex": P.GOOGLE,
                    "bedrock": P.BEDROCK, "azure": P.AZURE_OPENAI}
AI_SDK_FACTORIES = {"createOpenAI": P.OPENAI, "createAnthropic": P.ANTHROPIC, "createGoogleGenerativeAI": P.GOOGLE,
                    "createAzure": P.AZURE_OPENAI, "createAmazonBedrock": P.BEDROCK,
                    "createOpenAICompatible": P.SELF_HOSTED}
INLINE_CLIENTS = {"OpenAI": ("openai", P.OPENAI), "AsyncOpenAI": ("openai", P.OPENAI),
                  "AzureOpenAI": ("openai", P.AZURE_OPENAI), "AsyncAzureOpenAI": ("openai", P.AZURE_OPENAI),
                  "Anthropic": ("anthropic", P.ANTHROPIC), "AsyncAnthropic": ("anthropic", P.ANTHROPIC),
                  "AnthropicBedrock": ("anthropic", P.BEDROCK), "AnthropicVertex": ("anthropic", P.GOOGLE),
                  "GoogleGenAI": ("genai", P.GOOGLE), "Client": ("genai", P.GOOGLE)}
HTTP_URL_POSITION = {"go-http-call": {"NewRequest": 1, "NewRequestWithContext": 2, "Post": 0}}
SETTINGS_OBJECTS = re.compile(r"^(settings|config|cfg|conf|env|app_settings|app_config)$|(settings|config)$",
                              re.IGNORECASE)
FILE_BASE_URL = re.compile(r"""WithBaseURL\(\s*("[^"]*")|\.baseUrl\(\s*("[^"]*")|\bBaseURL\s*[:=]\s*("[^"]*")""")


@dataclass(frozen=True)
class Resolved:
    value: str | None
    how: str


@dataclass(frozen=True)
class Client:
    var: str
    family: str  # openai | anthropic | genai: which calls it serves
    provider: Provider
    file: str
    line: int
    service: str
    base: Resolved | None  # None: no base URL passed, so the SDK's env var or default applies
    deployment: Resolved | None


def _family(rule: str) -> str:
    return "anthropic" if "anthropic" in rule else "genai" if "genai" in rule else "openai"


class Resolver:
    def __init__(self, files: RepoFiles, services: Services, env: EnvIndex, engine_hosts: dict[str, Provider],
                 azure_deployments: dict[str, str], dependencies: list[Finding]):
        self.files, self.services, self.env = files, services, env
        self.engine_hosts, self.azure_deployments = engine_hosts, azure_deployments
        self.dependency_providers: dict[str, set[Provider]] = defaultdict(set)
        for d in dependencies:
            self.dependency_providers[d.service].add(d.provider)
        self.clients: list[Client] = []
        self._strings: dict[tuple[str | None, str, str, int], Resolved] = {}  # string() is pure; names fan out
        self._assigned: dict[tuple[str, str, str, bool], list[str]] = {}

    # --- entry point -------------------------------------------------------------------

    def call_sites(self, matches: list[Match]) -> list[Finding]:
        # One call can match two patterns (client.chat.completions.create is also $C.completions.create
        # with $C = client.chat): keep the shortest receiver, the client itself.
        best: dict[tuple[str, int, int], Match] = {}
        for m in matches:
            key = (m.file, m.start, m.end)
            if key not in best or len(m.receiver or "") < len(best[key].receiver or ""):
                best[key] = m
        unique = sorted(best.values(), key=lambda m: (m.file, m.start))
        for m in unique:
            if m.kind == "client" and language(m.file):
                self.clients.append(self._client(m))
        findings = []
        for m in unique:
            if not language(m.file):
                continue
            finding = self._http(m) if m.kind == "http" else self._call(m) if m.kind == "call" else None
            if finding:
                findings.append(finding)
        return findings

    def _text(self, m: Match) -> str:
        return (self.files.root / m.file).read_bytes()[m.start:m.end].decode("utf-8", errors="replace")

    # --- clients -----------------------------------------------------------------------

    def _client(self, m: Match) -> Client:
        lang = language(m.file)
        args = call_args(lang, self._text(m))
        base_expr = args.get("base_url", "api_base", "azure_endpoint", "baseURL", "endpoint")
        deployment = args.get("azure_deployment", "deployment")
        return Client(
            var=m.receiver or "", family=_family(m.rule), provider=m.provider, file=m.file, line=m.line,
            service=self.services.of(m.file),
            base=self.string(base_expr, m.file, lang) if base_expr else None,
            deployment=self.string(deployment, m.file, lang) if deployment else None,
        )

    def _client_for(self, m: Match, family: str) -> Client | None:
        receiver = m.receiver or ""
        inline = re.search(r"\b(\w+)\s*\(", receiver)
        if inline and inline.group(1) in INLINE_CLIENTS and INLINE_CLIENTS[inline.group(1)][0] == family:
            lang = language(m.file)
            args = call_args(lang, receiver[inline.start():])
            base_expr = args.get("base_url", "baseURL", "azure_endpoint", "endpoint")
            return Client(receiver, family, INLINE_CLIENTS[inline.group(1)][1], m.file, m.line,
                          self.services.of(m.file), self.string(base_expr, m.file, lang) if base_expr else None, None)
        candidates = [c for c in self.clients if c.family == family]
        same_file = [c for c in candidates if c.file == m.file]
        for c in same_file:
            if c.var == receiver or c.var.rsplit(".", 1)[-1] == receiver.rsplit(".", 1)[-1]:
                return c
        for group in (same_file, [c for c in candidates if c.service == self.services.of(m.file)]):
            kinds = {(c.provider, c.base.value if c.base else None) for c in group}
            if len(kinds) == 1:
                return group[0]
        return None

    # --- SDK and framework calls -----------------------------------------------------

    def _call(self, m: Match) -> Finding | None:
        lang = language(m.file)
        text = self._text(m)
        args = call_args(lang, text)
        service = self.services.of(m.file)
        evidence = [f"semgrep: {m.rule}"]
        confidence = 0.9
        provider, model, base = m.provider, None, None

        if m.rule.endswith(("-openai-call", "-anthropic-call", "-genai-call", "-openai-legacy-call")):
            family = _family(m.rule)
            client = self._client_for(m, family) if "legacy" not in m.rule else None
            if not self._plausible(m, client, service):
                return None
            if client:
                provider = client.provider
                evidence.append(f"client: {client.var or 'inline'} ({client.file}:{client.line})")
                base = client.base
            else:
                confidence -= 0.1
                if lang in ("go", "java") and (found := FILE_BASE_URL.search(self.files.text(m.file))):
                    base = self.string(next(g for g in found.groups() if g), m.file, lang)
            if base is None:
                base = self._sdk_env_base("azure" if provider is P.AZURE_OPENAI else family, service)
            model = self._model_arg(lang, args, text, m)
            if model.value is None and client and client.deployment:
                model = client.deployment
            if provider is P.AZURE_OPENAI:
                model = self._azure_model(model)
        elif m.rule.endswith("-bedrock-call"):
            if not self._plausible(m, None, service):
                return None
            model = self._resolve_first(lang, m.file, args.get("modelId", "ModelId", "model_id"), args, text, "modelId")
        elif m.rule == "js-ai-sdk-call":
            provider, model, base, extra = self._ai_sdk(args.get("model"), m.file)
            if provider is None:
                return None
            evidence += extra
        elif m.rule in ("py-litellm-call",):
            model = self.string(args.get("model") or (args.positional[0] if args.positional else None), m.file, lang)
            provider, model = _prefixed(model, LITELLM_PREFIXES, "/")
            base = self.string(args.get("api_base", "base_url"), m.file, lang) if args.get("api_base", "base_url") else None
        elif m.rule == "py-langchain-init-chat-model":
            model = self.string(args.get("model") or (args.positional[0] if args.positional else None), m.file, lang)
            explicit = self.string(args.get("model_provider"), m.file, lang) if args.get("model_provider") else None
            if explicit and explicit.value in LANGCHAIN_PROVIDERS:
                provider = LANGCHAIN_PROVIDERS[explicit.value]
            else:
                provider, model = _prefixed(model, LANGCHAIN_PROVIDERS, ":")
            base = self.string(args.get("base_url"), m.file, lang) if args.get("base_url") else None
        else:  # framework constructors (LangChain, LlamaIndex), legacy Gemini, vLLM offline
            names = ("model", "model_name", "modelName", "model_id", "azure_deployment", "deployment_name")
            model = self._resolve_first(lang, m.file, args.get(*names) or (
                args.positional[0] if args.positional and m.rule in ("py-genai-legacy-model", "py-vllm-offline")
                else None), args, text, "model")
            base_expr = args.get("base_url", "openai_api_base", "api_base", "baseURL") or _js_configuration_base(args)
            base = self.string(base_expr, m.file, lang) if base_expr else None
            if provider is P.AZURE_OPENAI:
                model = self._azure_model(model)
            confidence = 0.85

        provider, base_note, confidence = self._apply_base(provider, base, confidence)
        if base_note:
            evidence.append(base_note)
        model_value = model.value if model and model.value and MODEL_SHAPE.match(model.value) else None
        if model and model.how:
            evidence.append(f"model: {model.how}")
        if model_value is None:
            confidence -= 0.1
        return Finding(Layer.CALL_SITE, m.file, m.line, provider, model_value, service, tuple(evidence),
                       max(0.3, round(confidence, 2)))

    def _plausible(self, m: Match, client: Client | None, service: str) -> bool:
        if client or not m.imports:
            return True
        if any(imp in self.files.text(m.file) for imp in m.imports):
            return True
        wanted = {m.provider} | ({P.AZURE_OPENAI} if m.provider is P.OPENAI else set())
        return bool(self.dependency_providers[service] & wanted)

    def _sdk_env_base(self, family: str, service: str) -> Resolved | None:
        for name in SDK_BASE_ENV.get(family, ()):
            found = self.env.lookup(name, service)
            if found:
                return Resolved(found.value, f"{name}={found.value} ({found.file}:{found.line})")
        return None

    def _apply_base(self, provider: Provider, base: Resolved | None, confidence: float):
        if base is None:
            return provider, None, confidence
        if base.value is None:
            return provider, f"base URL: {base.how}, not resolved", confidence - 0.2
        target = classify_url(base.value, self.engine_hosts)
        if target is None:
            return provider, f"base URL: {base.value!r} isn't a URL", confidence - 0.2
        note = ("a provider endpoint" if target in FRONTIER else
                "not a provider endpoint" if target is P.UNKNOWN else "self-hosted")
        return target, f"base URL: {base.value} ({note}; {base.how})", confidence

    def _azure_model(self, model: Resolved | None) -> Resolved | None:
        if model and model.value in self.azure_deployments:
            return Resolved(self.azure_deployments[model.value],
                            f"Azure deployment {model.value!r} serves {self.azure_deployments[model.value]} (Terraform)")
        if model and model.value:
            return Resolved(None, f"Azure deployment {model.value!r}; its model isn't declared here")
        return model

    def _model_arg(self, lang: str, args: CallArgs, text: str, m: Match) -> Resolved:
        return self._resolve_first(lang, m.file, args.get("model", "Model"), args, text, "model")

    def _resolve_first(self, lang: str, rel: str, expr: str | None, args: CallArgs, text: str, key: str) -> Resolved:
        if expr is None and len(args.positional) >= 1 and lang in ("java", "go"):
            # a params object built elsewhere: client.messages().create(params)
            for arg in args.positional:
                definition = _definition(self.files.text(rel), arg, lang)
                if definition:
                    found = call_args(lang, f"x({definition})").get(key, key[0].upper() + key[1:])
                    if found:
                        expr = found
                        break
        if expr is None:
            return Resolved(None, f"no {key} argument")
        return self.string(expr, rel, lang)

    def _ai_sdk(self, expr: str | None, rel: str, depth: int = 0):
        """(provider, model, base, evidence) for an AI SDK model: openai("gpt-4o"), anthropic.chat("..."), ..."""
        if not expr or depth > MAX_DEPTH:
            return None, None, None, []
        expr = expr.strip()
        literal = _literal(expr, "js")
        if literal and ":" in literal:  # a provider registry id, "openai:gpt-4o"
            prefix, _, name = literal.partition(":")
            return AI_SDK_PROVIDERS.get(prefix, P.UNKNOWN), Resolved(name, "provider registry id"), None, []
        m = re.fullmatch(r"([A-Za-z_$][\w$]*)(?:\.(\w+))?\(\s*(.*?)\s*\)", expr, re.DOTALL)
        if not m:
            definition = _definition(self.files.text(rel), expr, "js") if re.fullmatch(r"[\w$]+", expr) else None
            return self._ai_sdk(definition, rel, depth + 1) if definition else (None, None, None, [])
        fn, arg = m.group(1), m.group(3)
        model = self.string(split_top(arg)[0], rel, "js") if arg else Resolved(None, "no model argument")
        if fn in AI_SDK_PROVIDERS:
            return AI_SDK_PROVIDERS[fn], model, None, [f"AI SDK provider {fn}"]
        factory = _definition(self.files.text(rel), fn, "js")
        f = re.match(r"(\w+)\(", factory or "")
        if f and f.group(1) in AI_SDK_FACTORIES:
            fields = call_args("js", factory).keywords
            base = self.string(fields["baseURL"], rel, "js") if "baseURL" in fields else None
            return AI_SDK_FACTORIES[f.group(1)], model, base, [f"AI SDK provider {fn} = {f.group(1)}(...)"]
        return None, None, None, []

    # --- raw HTTP -------------------------------------------------------------------

    def _http(self, m: Match) -> Finding | None:
        lang = language(m.file)
        text = self._text(m)
        args = call_args(lang, text)
        position = 0
        callee = re.match(r"[\w.]*?(\w+)\s*\(", text)
        if m.rule in HTTP_URL_POSITION and callee:
            position = HTTP_URL_POSITION[m.rule].get(callee.group(1), 0)
        expr = args.get("url") or (args.positional[position] if len(args.positional) > position else None)
        if not expr:
            return None
        url = self.string(expr, m.file, lang)
        provider = classify_url(url.value, self.engine_hosts) if url.value else None
        if provider not in FRONTIER:
            return None
        model = self._http_model(m, text, lang)
        if provider is P.AZURE_OPENAI and url.value:
            deployment = re.search(r"/deployments/([\w.-]+)/", url.value)
            model = self._azure_model(Resolved(deployment.group(1), "deployment in the URL")) if deployment else model
        evidence = [f"semgrep: {m.rule}", f"HTTP to {url.value} ({url.how})"]
        if model.how:
            evidence.append(f"model: {model.how}")
        value = model.value if model.value and MODEL_SHAPE.match(model.value) else None
        return Finding(Layer.CALL_SITE, m.file, m.line, provider, value, self.services.of(m.file), tuple(evidence),
                       0.85 if value else 0.75)

    def _http_model(self, m: Match, text: str, lang: str) -> Resolved:
        pattern = re.compile(r"""["']?\bmodel["']?\s*[:=]\s*("[^"]*"|'[^']*'|`[^`]*`|[\w.]+(?:\([^)]*\))?)""")
        found = pattern.search(text)
        if not found:  # the body built just before the call
            before = (self.files.root / m.file).read_bytes()[:m.start].decode("utf-8", errors="replace")
            window = "\n".join(before.splitlines()[-40:])
            hits = pattern.findall(window)
            if hits:
                return self.string(hits[-1], m.file, lang)
            return Resolved(None, "no model in the request body")
        return self.string(found.group(1), m.file, lang)

    # --- expressions ----------------------------------------------------------------

    def string(self, expr: str | None, rel: str, lang: str, depth: int = 0) -> Resolved:
        """The string value `expr` has, as far as static reading can tell, and how we know."""
        # memoized: a common name (url, model) is assigned in many files, and each assignment's right-hand side is
        # resolved the same way, so without it a large repo's lookups grow exponentially with depth
        key = (expr, rel, lang, depth)
        if key not in self._strings:
            self._strings[key] = self._string(expr, rel, lang, depth)
        return self._strings[key]

    def _string(self, expr: str | None, rel: str, lang: str, depth: int) -> Resolved:
        if expr is None:
            return Resolved(None, "")
        expr = _strip_trailing(expr.strip(), lang)
        if depth > MAX_DEPTH or not expr:
            return Resolved(None, expr)
        literal = _literal(expr, lang)
        if literal is not None:
            return Resolved(literal, "literal" if depth == 0 else f"{expr}")
        template = self._template(expr, rel, lang, depth)
        if template:
            return template
        for op in ((" or ",) if lang == "python" else ("??", "||")):
            parts = split_top_op(expr, op)
            if parts:  # X or "default": X if it's configured, else the default
                first = self.string(parts[0], rel, lang, depth + 1)
                if first.value is not None and not first.how.startswith("default of"):
                    return first
                second = self.string(parts[1], rel, lang, depth + 1)
                if second.value is not None:
                    return Resolved(second.value, f"{first.how or parts[0]}, else {second.value!r}")
                return first
        env = self._env(expr, rel, lang, depth)
        if env:
            return env
        pieces = split_top(expr, "+")
        if len(pieces) > 1:
            resolved = [self.string(p, rel, lang, depth + 1) for p in pieces]
            if all(r.value is not None for r in resolved):
                return Resolved("".join(r.value for r in resolved), f"concatenation of {expr}")
            return Resolved(None, expr)
        constant = _sdk_constant(expr, lang)
        if constant:
            return Resolved(constant, f"SDK constant {expr}")
        if re.fullmatch(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*", expr):
            return self._name(expr, rel, lang, depth)
        return Resolved(None, expr)

    def _env(self, expr: str, rel: str, lang: str, depth: int) -> Resolved | None:
        for pattern in ENV_CALLS.get(lang, ()):
            m = re.fullmatch(pattern, expr, re.DOTALL)
            if not m:
                continue
            name = m.group(1)
            configured = self.env.lookup(name, self.services.of(rel))
            if configured:
                return Resolved(configured.value, f"env {name}={configured.value} ({configured.file}:{configured.line})")
            default = m.group(2) if m.lastindex and m.lastindex >= 2 else None
            if default:
                value = self.string(default, rel, lang, depth + 1)
                if value.value is not None:
                    return Resolved(value.value, f"default of env {name}")
            return Resolved(None, f"env {name}, set at deploy time")
        return None

    def _template(self, expr: str, rel: str, lang: str, depth: int) -> Resolved | None:
        if lang == "python":
            m = re.fullmatch(r"[fF][rR]?(\"\"\"|'''|\"|')(.*)\1", expr, re.DOTALL)
            holes = r"\{([^{}]+)\}"
        elif lang == "js":
            m = re.fullmatch(r"(`)(.*)`", expr, re.DOTALL)
            holes = r"\$\{([^{}]+)\}"
        else:
            return None
        if not m:
            return None
        body, unresolved = m.group(2), []

        def fill(hole: re.Match) -> str:
            value = self.string(hole.group(1).split("!")[0].split(":")[0], rel, lang, depth + 1)
            if value.value is None:
                unresolved.append(hole.group(1))
                return ""
            return value.value

        filled = re.sub(holes, fill, body)
        return Resolved(None if unresolved else filled, f"template {expr}")

    def _assignments(self, path: str, name: str, lang: str, attribute: bool) -> list[str]:
        key = (path, name, lang, attribute)  # every lookup of a name reads every file: once per file is enough
        if key not in self._assigned:
            self._assigned[key] = _assignments(self.files.text(path), name, lang, attribute=attribute)
        return self._assigned[key]

    def _name(self, expr: str, rel: str, lang: str, depth: int) -> Resolved:
        name = expr.rsplit(".", 1)[-1]
        service = self.services.of(rel)
        owner = expr.rsplit(".", 2)[-2] if "." in expr else ""
        if lang == "python" and SETTINGS_OBJECTS.search(owner):  # pydantic settings read NAME from the env first
            configured = self.env.lookup(name.upper(), service)
            if configured:
                return Resolved(configured.value, f"env {name.upper()}={configured.value} ({configured.file}:{configured.line})")
        same_lang = [p for p in self.files.paths if language(p) == lang]
        for scope in ([rel], [p for p in same_lang if self.services.of(p) == service and p != rel],
                      [p for p in same_lang if self.services.of(p) != service]):
            values: dict[str, tuple[str, Resolved]] = {}
            for path in scope:
                for rhs in self._assignments(path, name, lang, "." in expr):
                    resolved = self.string(rhs, path, lang, depth + 1)
                    if resolved.value is not None:
                        values.setdefault(resolved.value, (path, resolved))
            if len(values) == 1:
                value, (path, resolved) = next(iter(values.items()))
                via = "" if path == rel else f" in {path}"
                return Resolved(value, f"{expr} = {resolved.how if resolved.how != 'literal' else repr(value)}{via}")
            if len(values) > 1:
                return Resolved(None, f"{expr} has several values: {', '.join(sorted(values))}")
        return Resolved(None, expr)


# --- helpers ---------------------------------------------------------------------------

def _prefixed(model: Resolved | None, prefixes: dict[str, Provider], sep: str) -> tuple[Provider, Resolved | None]:
    if not model or not model.value:
        return P.UNKNOWN, model
    prefix, found, rest = model.value.partition(sep)
    if found and prefix in prefixes:
        return prefixes[prefix], Resolved(rest, f"{model.how}; provider prefix {prefix!r}")
    return model_provider(model.value) or P.UNKNOWN, model


def _js_configuration_base(args: CallArgs) -> str | None:
    configuration = args.keywords.get("configuration")
    if configuration:
        fields = call_args("js", f"x({configuration})").keywords
        return fields.get("baseURL")
    return None


def _strip_trailing(expr: str, lang: str) -> str:
    """Drop a trailing comment, semicolon or comma from a right-hand side."""
    if lang == "python":
        out, quote = [], None
        for c in expr:
            if quote:
                quote = None if c == quote else quote
            elif c in "\"'":
                quote = c
            elif c == "#":
                break
            out.append(c)
        expr = "".join(out)
    else:
        expr = strip_comments(expr)
    return expr.strip().rstrip(";,").strip()


def _literal(expr: str, lang: str) -> str | None:
    if lang == "python":
        if re.match(r"^[fF]", expr):
            return None
        try:
            node = ast.parse(expr, mode="eval").body
        except SyntaxError:
            return None
        return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None
    m = re.fullmatch(r"\"((?:[^\"\\]|\\.)*)\"|'((?:[^'\\]|\\.)*)'|`([^`$]*)`", expr, re.DOTALL)
    if m:
        return next(g for g in m.groups() if g is not None)
    return None


def _sdk_constant(expr: str, lang: str) -> str | None:
    """ChatModel.GPT_4O -> gpt-4o; openai.ChatModelGPT4oMini -> gpt-4o-mini; Model.CLAUDE_3_5_HAIKU_LATEST -> ..."""
    if lang == "java":
        m = re.fullmatch(r"(?:[\w.]+\.)?(ChatModel|Model|EmbeddingModel|ResponsesModel)\.([A-Z][A-Z0-9_]*)", expr)
        if not m:
            return None
        name = m.group(2).lower().replace("_", "-")
    elif lang == "go":
        m = re.fullmatch(r"(?:\w+\.)?(?:ChatModel|Model|EmbeddingModel|ResponsesModel)([A-Z]\w*)", expr)
        if not m:
            return None
        camel = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", m.group(1))
        camel = re.sub(r"^(GPT|Claude|Gemini)(?=\d)", r"\1-", camel)
        name = camel.lower().replace("_", "-")
    else:
        return None
    if name.startswith(("gpt-", "o1", "o3", "o4", "text-embedding")):  # OpenAI writes versions with dots
        name = re.sub(r"(?<=\d)-(?=\d)", ".", name)
    return name


def _assignments(text: str, name: str, lang: str, attribute: bool = False) -> list[str]:
    """Right-hand sides assigned to `name` in a file."""
    n = re.escape(name)
    if lang == "python":
        patterns = [rf"(?m)^[ \t]*(?:self\.|cls\.)?{n}\s*(?::\s*[^=\n]+?)?\s*=(?!=)\s*(.+)$"]
    elif lang == "js":
        patterns = [(rf"(?m)(?:\b(?:const|let|var)\s+|\bthis\.|^\s*(?:readonly\s+|static\s+|private\s+|public\s+)*){n}"
                     rf"\s*(?::\s*[^=\n]+?)?\s*=(?![=>])\s*(.+)$")]
        if attribute:
            patterns.append(rf"(?<![\w$.]){n}\s*:\s*([\"'`][^\"'`\n]*[\"'`])")
    elif lang == "go":
        patterns = [rf"(?m)\b{n}\s*(?:[\w.\[\]*]+\s*)?(?::=|=)(?!=)\s*(.+)$",
                    rf"(?m)\b{n}\s*:\s*(\"[^\"\n]*\")"]
    else:
        patterns = [rf"\b{n}\s*=(?!=)\s*([^;]+);"]
    out = []
    for pattern in patterns:
        out += [m.group(1).strip() for m in re.finditer(pattern, text)]
    return out


def _definition(text: str, name: str, lang: str) -> str | None:
    """The expression a variable is defined as: `const m = openai("x")`, `params := ...{...}`, `X p = ...;`."""
    if not re.fullmatch(r"[A-Za-z_$][\w$]*", name):
        return None
    start = re.search(rf"(?:\b(?:const|let|var)\s+|\b){re.escape(name)}\s*(?::\s*[^=\n]+?)?\s*:?=(?![=>])\s*", text)
    if not start:
        return None
    rest = text[start.end():]
    depth, i = 0, 0
    while i < len(rest):
        c = rest[i]
        if c in "\"'`":
            end = rest.find(c, i + 1)
            i = len(rest) if end < 0 else end + 1
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif (c == ";" or (c == "\n" and lang in ("go", "python", "js"))) and depth <= 0:
            break
        i += 1
    return rest[:i].strip() or None
