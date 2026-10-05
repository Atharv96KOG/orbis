"""
How each model call is used: tool calling, an agent loop, structured output, classification, retrieval,
multi-turn chat, streaming to a user, batch processing, images, reasoning, embeddings.

Read from the code, not guessed. The call expression at the detected line is located in the syntax tree
(tree-sitter, Python and JS/TS; a bracket-balanced window elsewhere), and each signal is tied to where it
was found, which sets how much it can be relied on:

  definite   an argument or the API of the call itself: tools=..., response_format=..., stream=True,
             client.beta.chat.completions.parse(...), embeddings.create(...), logit_bias=...
  strong     the function the call sits in: a loop handling tool_calls, history appended to, a web route
             handler, a queue task, image parts in the messages
  likely     the file or service around it: an agent framework imported, a vector store in the service

Prompt wording ("summarize", "classify") is never used: it says what someone hoped, not what the code does.
Only definite and strong signals drive decisions downstream (feature requirements, latency targets); likely
ones shape which benchmarks a quality verdict reads, and are shown as such. Stage 2 adds measured signals from
traffic (Batch API share, streamed responses), the strongest of all.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from orbis.detect.files import RepoFiles

TAGS = {
    "tool_use": "Tool calling", "agent": "Agent loop", "structured_output": "Structured output",
    "classification": "Classification", "retrieval": "Retrieval (RAG)", "multi_turn": "Multi-turn chat",
    "streaming": "Streaming", "interactive": "Serves user requests", "batch": "Batch / offline",
    "vision": "Images in", "reasoning": "Reasoning", "embedding": "Embeddings",
}
STRENGTH = {"measured": 3, "definite": 2, "strong": 1, "likely": 0}
DECIDES = ("measured", "definite", "strong")  # strengths that may drive decisions

LANGS = {".py": "python", ".ts": "typescript", ".tsx": "tsx", ".js": "javascript", ".jsx": "javascript",
         ".mjs": "javascript", ".cjs": "javascript"}
CALL_TYPES = {"call", "call_expression"}
FUNCTION_TYPES = {"function_definition", "function_declaration", "method_definition", "arrow_function",
                  "function_expression", "function", "generator_function_declaration"}

# (tag, pattern) on the call's own text: definite
CALL_RULES = [
    ("tool_use", r"\b(tools|functions|tool_choice|function_call|tool_config|function_declarations)\s*[=:]"),
    ("tool_use", r"\.bind_tools\s*\("),
    ("structured_output", (r"\b(response_format|text_format|response_model|output_schema|response_schema|"
                          r"responseSchema|experimental_output|responseMimeType)\s*[=:]")),
    ("structured_output", (r"\b(completions|responses)\.parse\s*\(|\bgenerateObject\s*\(|\bstreamObject\s*\(|"
                          r"with_structured_output\s*\(")),
    ("streaming", r"\bstream\s*[=:]\s*(True|true)\b|\.(a?stream)\s*\(|\bstreamText\s*\(|\bstreamObject\s*\("),
    ("reasoning", r"\b(reasoning_effort|reasoningEffort|reasoning|thinking)\s*[=:]"),
    ("classification", (r"\blogit_bias\s*[=:]|\b(max_tokens|max_completion_tokens|maxTokens|max_output_tokens)"
                       r"\s*[=:]\s*([1-9]|1[0-6])\b(?!\s*[-+*/<.])")),  # a literal cap, not 4 * 1024
    ("embedding", r"\bembeddings\.create\s*\(|\.embed(_query|_documents|Content|Many)?\s*\(|\bembed\s*\("),
    ("vision", r"image_url|input_image|[\"']type[\"']\s*:\s*[\"']image[\"']|inline_data|ImagePart"),
    ("agent", r"\b(maxSteps|stopWhen)\s*:"),
    ("batch", r"\bbatches\.create\s*\(|/v1/batch"),
]
# an agent loop: the model call itself sits in a loop, and the function hands tool calls back to the model
TOOL_RESULT = (r"\.tool_calls\b|finish_reason\s*==\s*[\"']tool_calls|stop_reason\s*==\s*[\"']tool_use|"
               r"\.function_call\b")
LOOP_TYPES = {"while_statement", "for_statement", "for_in_statement", "do_statement"}
# on the enclosing function: strong
SCOPE_RULES = [
    ("tool_use", r"\.bind_tools\s*\(|\btools\s*=\s*\["),
    ("multi_turn", (r"\b(messages|history|conversation|chat_history)\.(append|push|extend)\s*\(|\.add_message\s*\(|"
                   r"ChatMessageHistory|ConversationBufferMemory|RunnableWithMessageHistory")),
    ("vision", r"image_url|input_image|[\"']type[\"']\s*:\s*[\"']image[\"']"),
    ("structured_output", r"with_structured_output\s*\(|\bresponse_format\s*="),
    ("retrieval", r"similarity_search|as_retriever\s*\(|\.query\s*\(\s*(query_)?(embedding|vector)|retriever\."),
    ("interactive", (r"@(app|router|bp|api|blueprint)\.(get|post|put|patch|delete|route|websocket)\s*\(|"
                    r"\bexport\s+(async\s+)?function\s+(GET|POST|PUT)\b|\b(req|request)\s*,\s*(res|reply)\b")),
    ("batch", (r"@(shared_task|app\.task|celery\.task|task|periodic_task)\b|@dag\b|schedule\.every|"
              r"\bdef\s+handle\s*\(\s*self\s*,\s*\*args")),
]
# on the file or service: likely
FILE_RULES = [
    ("agent", (r"^\s*(from|import)\s+(langgraph|crewai|autogen|smolagents|pydantic_ai|agents)\b|AgentExecutor|"
              r"create_react_agent|create_tool_calling_agent|llama_index\.core\.agent|@openai/agents|langchain/agents|"
              r"@langchain/langgraph")),
    ("retrieval", (r"\b(pinecone|chromadb|weaviate|qdrant_client|qdrant|pgvector|faiss|lancedb|pymilvus|milvus|"
                  r"turbopuffer)\b|VectorStore|vectorstore|as_retriever")),
    ("batch", r"\bfrom\s+airflow\b|\bfrom\s+celery\b|BackgroundScheduler|\bbatches\.create\s*\("),
]

_PARSERS: dict[str, object] = {}


@dataclass(frozen=True)
class Signal:
    tag: str
    strength: str      # definite | strong | likely | measured
    evidence: str      # where, and what was matched

    def to_dict(self) -> dict:
        return {"tag": self.tag, "strength": self.strength, "evidence": self.evidence}


def _parser(language: str):
    if language not in _PARSERS:
        try:
            from tree_sitter_language_pack import get_parser
            _PARSERS[language] = get_parser(language)
        except Exception:  # noqa: BLE001 -- a missing grammar falls back to the bracket window
            _PARSERS[language] = None
    return _PARSERS[language]


def _window(text: str, line: int) -> str:
    """The call starting at `line`, by balancing brackets (for languages without a parser here)."""
    lines = text.splitlines()
    start = max(0, line - 1)
    out, depth, opened = [], 0, False
    for row in lines[start:start + 80]:
        out.append(row)
        for ch in row:
            if ch in "([{":
                depth, opened = depth + 1, True
            elif ch in ")]}":
                depth -= 1
        if opened and depth <= 0:
            break
    return "\n".join(out)


# string literals, so text inside them can be blanked: '...', "...", triple-quoted, and JS template strings
STRING_PATTERNS = (
    r'"""(?:\\.|[^\\])*?"""', r"'''(?:\\.|[^\\])*?'''",  # triple-quoted
    r'"(?:\\.|[^"\\\n])*"', r"'(?:\\.|[^'\\\n])*'",            # one line, either quote
    r"`(?:\\.|[^`\\])*`",                                       # a JS template string
)
STRINGS = re.compile("|".join(STRING_PATTERNS), re.DOTALL)
COMMENTS = re.compile(r"(^|\s)(?:#|//)[^\n]*", re.MULTILINE)


def code_only(text: str) -> str:
    """`text` with the contents of every string that holds whitespace blanked (same length, newlines kept). A
    string with spaces is prose (a prompt that says "use the tools: ..."), never a sign of what the code does;
    keys and type names ("tools", "image_url", "json_object") have none, so they stay readable."""
    def blank(m: re.Match) -> str:
        body = m.group(0)
        return body if not re.search(r"\s", body) else re.sub(r"[^\n]", " ", body)
    # then comments (# and //, after whitespace so a URL's // stays): a commented-out tools=... isn't a tool
    return COMMENTS.sub(lambda m: m.group(1) + " " * (len(m.group(0)) - len(m.group(1))), STRINGS.sub(blank, text))


def spans(text: str, rel: str, line: int) -> tuple[str, str, bool | None]:
    """(the call's text, the enclosing function's text with decorators, whether the call sits in a loop inside
    that function). The call is the widest call expression starting on `line`, else the smallest one containing
    it. A call outside any function has no scope beyond itself: module-level code is never read as one function.
    Without a parse, a bracket-balanced window stands for both and the loop is unknown (None)."""
    ext = "." + rel.rsplit(".", 1)[-1] if "." in rel else ""
    parser = _parser(LANGS[ext]) if ext in LANGS else None
    if parser is None:
        window = _window(text, line)
        return window, window, None
    source = text.encode()
    tree = parser.parse(source)
    starting, containing = None, None
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.start_point[0] > line - 1 or node.end_point[0] < line - 1:
            continue
        if node.type in CALL_TYPES:
            size = node.end_byte - node.start_byte
            if node.start_point[0] == line - 1 and (starting is None or size > starting.end_byte - starting.start_byte):
                starting = node
            if containing is None or size < containing.end_byte - containing.start_byte:
                containing = node
        stack.extend(node.children)
    best = starting or containing
    if best is None:
        window = _window(text, line)
        return window, window, None
    call_text = source[best.start_byte:best.end_byte].decode(errors="replace")
    scope, in_loop = best, False
    while scope.parent is not None and scope.type not in FUNCTION_TYPES:
        scope = scope.parent
        in_loop = in_loop or scope.type in LOOP_TYPES
    if scope.type not in FUNCTION_TYPES:
        return call_text, call_text, in_loop
    holder = scope.parent if scope.parent is not None and scope.parent.type == "decorated_definition" else scope
    return call_text, source[holder.start_byte:holder.end_byte].decode(errors="replace"), in_loop


class UsageAnalyzer:
    """Usage signals for call sites, with the service around each one read once."""

    def __init__(self, files: RepoFiles, service_of):
        self.files = files
        self.service_of = service_of
        self._service_text: dict[str, str] = {}

    def _service(self, service: str) -> str:
        if service not in self._service_text:
            texts = [self.files.text(p) for p in self.files.paths
                     if self.service_of(p) == service and ("." + p.rsplit(".", 1)[-1]) in {*LANGS, ".go", ".java"}]
            self._service_text[service] = "\n".join(texts)[:2_000_000]
        return self._service_text[service]

    def signals(self, rel: str, line: int) -> list[Signal]:
        text = self.files.text(rel)
        call, scope, in_loop = spans(text, rel, line)
        call, scope = code_only(call), code_only(scope)
        found: dict[str, Signal] = {}

        def add(tag: str, strength: str, where: str, match: re.Match) -> None:
            snippet = re.sub(r"\s+", " ", match.group(0))[:60]
            current = found.get(tag)
            if current is None or STRENGTH[strength] > STRENGTH[current.strength]:
                found[tag] = Signal(tag, strength, f"{where}: {snippet}")

        for tag, pattern in CALL_RULES:
            if m := re.search(pattern, call):
                add(tag, "definite", f"{rel}:{line} (the call)", m)
        for tag, pattern in SCOPE_RULES:
            if m := re.search(pattern, scope, re.MULTILINE):
                add(tag, "strong", f"{rel}:{line} (its function)", m)
        # an agent loop: the call re-runs in a loop that feeds tool calls back (a single pass over tool_calls
        # after one call isn't one)
        if in_loop and (m := re.search(TOOL_RESULT, scope)):
            add("agent", "strong", f"{rel}:{line} (called in a loop that handles tool calls)", m)
        service = self.service_of(rel)
        for tag, pattern in FILE_RULES:
            if m := re.search(pattern, text, re.MULTILINE):
                add(tag, "likely", f"{rel} (its file)", m)
            elif m := re.search(pattern, self._service(service), re.MULTILINE):
                add(tag, "likely", f"service {service}", m)
        if "streaming" in found and "interactive" not in found:  # streaming tokens is serving someone live
            found["interactive"] = Signal("interactive", found["streaming"].strength, found["streaming"].evidence)
        return sorted(found.values(), key=lambda s: (-STRENGTH[s.strength], s.tag))


def merge(groups) -> list[dict]:
    """One signal per tag across call sites (or call sites and traffic), the strongest kept."""
    best: dict[str, dict] = {}
    for signals in groups:
        for s in signals:
            s = s if isinstance(s, dict) else s.to_dict()
            if s["tag"] not in best or STRENGTH[s["strength"]] > STRENGTH[best[s["tag"]]["strength"]]:
                best[s["tag"]] = s
    return sorted(best.values(), key=lambda s: (-STRENGTH[s["strength"]], s["tag"]))


def decided(usage: list[dict]) -> set[str]:
    """The tags strong enough to drive a decision (requirements, latency targets)."""
    return {s["tag"] for s in usage if s["strength"] in DECIDES}


def describe(usage: list[dict]) -> str:
    """A short name for how a call is used, from its decided tags."""
    tags = decided(usage)
    if "embedding" in tags:
        return "Embeddings"
    if "agent" in tags:
        return "Agent with tools"
    if "tool_use" in tags:
        return "Tool calling"
    if tags & {"structured_output", "classification"}:
        return "Classification" if "classification" in tags else "Structured extraction"
    if "batch" in tags:
        return "Batch processing"
    if tags & {"multi_turn", "streaming"}:
        return "Chat assistant" + (" with retrieval" if "retrieval" in {s["tag"] for s in usage} else "")
    return "Text generation"
