"""
The arguments of a matched call, as source text: keyword arguments and
positional ones, plus the fields of an object or struct literal passed to it
(`{model: "gpt-4o"}`, `Params{Model: ...}`) and builder settings
(`.model(...)`).

Python is parsed with `ast` (the code is parsed, never run). JavaScript,
TypeScript, Go and Java share a small scanner that respects brackets and
string literals.
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field

LANGUAGES = {".py": "python", ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js", ".ts": "js", ".tsx": "js",
             ".mts": "js", ".cts": "js", ".go": "go", ".java": "java"}


def language(rel: str) -> str | None:
    return next((lang for suffix, lang in LANGUAGES.items() if rel.endswith(suffix)), None)


@dataclass
class CallArgs:
    positional: list[str] = field(default_factory=list)
    keywords: dict[str, str] = field(default_factory=dict)  # kwargs, and fields of literal arguments

    def get(self, *names: str) -> str | None:
        return next((self.keywords[n] for n in names if n in self.keywords), None)


def call_args(lang: str, text: str) -> CallArgs:
    if lang == "python":
        return _python_args(text)
    return _c_like_args(text, lang)


# --- Python ---------------------------------------------------------------------------

def _python_args(text: str) -> CallArgs:
    for source in (f"({text})", text):
        try:
            tree = ast.parse(source, mode="exec")
            break
        except SyntaxError:
            continue
    else:
        return CallArgs()
    call = next((n for n in ast.walk(tree) if isinstance(n, ast.Call)), None)
    if call is None:
        return CallArgs()
    args = CallArgs(positional=[ast.get_source_segment(source, a) or "" for a in call.args])
    for kw in call.keywords:
        value = ast.get_source_segment(source, kw.value) or ""
        if kw.arg:
            args.keywords[kw.arg] = value
        elif isinstance(kw.value, ast.Dict):  # **{"model": ...}
            for k, v in zip(kw.value.keys, kw.value.values, strict=True):
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    args.keywords[k.value] = ast.get_source_segment(source, v) or ""
    return args


# --- C-like: JavaScript/TypeScript, Go, Java --------------------------------------------

_OPEN, _CLOSE = "([{", ")]}"
_QUOTES = "\"'`"


def _scan(text: str):
    """Yield (index, char, depth) for characters outside string literals and comments."""
    depth, i, n = 0, 0, len(text)
    while i < n:
        c = text[i]
        if c in _QUOTES:
            quote, i = c, i + 1
            while i < n and text[i] != quote:
                i += 2 if text[i] == "\\" else 1
            i += 1
            continue
        if text.startswith("//", i):
            newline = text.find("\n", i)
            i = n if newline < 0 else newline
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        if c in _OPEN:
            yield i, c, depth
            depth += 1
        elif c in _CLOSE:
            depth -= 1
            yield i, c, depth
        else:
            yield i, c, depth
        i += 1


def split_top(text: str, sep: str = ",") -> list[str]:
    parts, start = [], 0
    for i, c, depth in _scan(text):
        if c == sep and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return [p.strip() for p in parts if p.strip()]


def split_top_op(text: str, op: str) -> tuple[str, str] | None:
    """Split once at the first top-level `op` (a multi-character operator such as ?? or || or " or ")."""
    for i, _c, depth in _scan(text):
        if depth == 0 and text.startswith(op, i):
            return text[:i].strip(), text[i + len(op):].strip()
    return None


def _split_once(text: str, sep: str) -> tuple[str, str] | None:
    for i, c, depth in _scan(text):
        if c == sep and depth == 0:
            return text[:i].strip(), text[i + 1:].strip()
    return None


def _last_group(text: str, opener: str = "(") -> str | None:
    """The contents of the last top-level `opener ... closer` group: a call's argument list."""
    closer = _CLOSE[_OPEN.index(opener)]
    begin, found = None, None
    for i, c, depth in _scan(text):
        if c == opener and depth == 0:
            begin = i
        elif c == closer and depth == 0 and begin is not None:
            found, begin = text[begin + 1:i], None
    return found


def literal_fields(text: str) -> dict[str, str]:
    """Fields of the first top-level { ... } in `text`: JS objects and Go struct literals."""
    body = None
    for i, c, depth in _scan(text):
        if c == "{" and depth == 0:
            body = text[i:]
            break
    if body is None:
        return {}
    inner = _last_group(body, "{")
    out = {}
    for part in split_top(inner or ""):
        pair = _split_once(part, ":")
        if pair:
            out[pair[0].strip("\"'` ")] = pair[1]
        elif re.fullmatch(r"[A-Za-z_$][\w$]*", part):  # shorthand { model }
            out[part] = part
    return out


def _builder_settings(text: str) -> dict[str, str]:
    """Java builder calls: .model(X) .modelId(X) .baseUrl(X) ..."""
    out = {}
    for m in re.finditer(r"\.(\w+)\(", text):
        start = i = m.end()
        depth = 1
        while i < len(text) and depth:
            depth += {"(": 1, ")": -1}.get(text[i], 0)
            i += 1
        out.setdefault(m.group(1), text[start:i - 1].strip())
    return out


def strip_comments(text: str) -> str:
    """`text` with // and /* */ comments blanked out (string literals left alone)."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c in _QUOTES:
            j = i + 1
            while j < n and text[j] != c:
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith("//", i):
            newline = text.find("\n", i)
            i = n if newline < 0 else newline
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            out.append(" ")
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _c_like_args(text: str, lang: str) -> CallArgs:
    text = strip_comments(text)
    inner = _last_group(text, "(")
    args = CallArgs(positional=split_top(inner or ""))
    for positional in args.positional:
        if lang == "java":
            continue
        fields = literal_fields(positional)
        if fields:
            args.keywords.update({k: v for k, v in fields.items() if k not in args.keywords})
    if lang == "java":
        args.keywords.update(_builder_settings(text))
    return args
