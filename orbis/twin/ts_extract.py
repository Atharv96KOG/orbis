"""
Stage 3 of the repo-to-twin pipeline: tree-sitter structural extraction.

Real, working tree-sitter parsing (not a mock). Extracts:
  - top-level definitions (functions, classes) per file
  - imports
  - call expressions (name-based, per the plan's documented limitation:
    this is imprecise across dynamic dispatch, which is acceptable for an
    architecture-level twin -- see ORBIS_PLAN.md Area 2B)

Currently wired for Python, since that's what the demo repo uses. Adding a
language is: (1) `tree_sitter_languages.get_parser("<lang>")`, (2) a query
string for that grammar's node types. The plan calls for Python + one more
language in the MVP; JS/TS is the natural second (see NEXT_STEPS.md).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from tree_sitter_language_pack import get_parser

_PARSERS: dict[str, object] = {}


def _parser_for(language: str):
    if language not in _PARSERS:
        _PARSERS[language] = get_parser(language)
    return _PARSERS[language]


@dataclass
class Definition:
    name: str
    kind: str  # 'function' | 'class' | 'method'
    line: int


@dataclass
class ImportEdge:
    module: str
    names: list[str]
    line: int


@dataclass
class CallEdge:
    callee_name: str
    line: int


@dataclass
class FileStructure:
    rel_path: str
    language: str
    definitions: list[Definition] = field(default_factory=list)
    imports: list[ImportEdge] = field(default_factory=list)
    calls: list[CallEdge] = field(default_factory=list)


def _text(node, source: bytes) -> str:
    return source[node.start_byte:node.end_byte].decode("utf-8", errors="ignore")


def extract_python(source_bytes: bytes, rel_path: str) -> FileStructure:
    parser = _parser_for("python")
    tree = parser.parse(source_bytes)
    root = tree.root_node
    fs = FileStructure(rel_path=rel_path, language="python")

    def walk(node, in_class=False):
        if node.type == "function_definition":
            name_node = node.child_by_field_name("name")
            if name_node:
                fs.definitions.append(Definition(
                    name=_text(name_node, source_bytes),
                    kind="method" if in_class else "function",
                    line=node.start_point[0] + 1,
                ))
        elif node.type == "class_definition":
            name_node = node.child_by_field_name("name")
            if name_node:
                fs.definitions.append(Definition(
                    name=_text(name_node, source_bytes),
                    kind="class",
                    line=node.start_point[0] + 1,
                ))
        elif node.type == "import_statement":
            names = []
            for child in node.children:
                if child.type == "dotted_name":
                    names.append(_text(child, source_bytes))
            if names:
                fs.imports.append(ImportEdge(module=names[0], names=names, line=node.start_point[0] + 1))
        elif node.type == "import_from_statement":
            module_node = node.child_by_field_name("module_name")
            module = _text(module_node, source_bytes) if module_node else "?"
            fs.imports.append(ImportEdge(module=module, names=[module], line=node.start_point[0] + 1))
        elif node.type == "call":
            fn_node = node.child_by_field_name("function")
            if fn_node is not None:
                # attribute call (e.g. requests.post, client.chat.completions.create)
                # -> take the rightmost identifier as the callee name
                name = _rightmost_identifier(fn_node, source_bytes)
                if name:
                    fs.calls.append(CallEdge(callee_name=name, line=node.start_point[0] + 1))

        next_in_class = in_class or node.type == "class_definition"
        for child in node.children:
            walk(child, in_class=next_in_class)

    walk(root)
    return fs


def _rightmost_identifier(node, source_bytes: bytes) -> str | None:
    if node.type == "identifier":
        return _text(node, source_bytes)
    if node.type == "attribute":
        attr = node.child_by_field_name("attribute")
        if attr is not None:
            return _text(attr, source_bytes)
    # fall back: last identifier token under this subtree
    last = None
    for child in node.children:
        found = _rightmost_identifier(child, source_bytes)
        if found:
            last = found
    return last


def extract_file(path: Path, rel_path: str, language: str) -> FileStructure | None:
    if language != "python":
        # MVP scope: Python is fully wired; other languages return an
        # empty-but-present structure so the graph still gets a node for
        # the file, rather than silently dropping it.
        return FileStructure(rel_path=rel_path, language=language)
    source_bytes = path.read_bytes()
    return extract_python(source_bytes, rel_path)


if __name__ == "__main__":
    import sys
    p = Path(sys.argv[1])
    fs = extract_file(p, p.name, "python")
    print(f"{fs.rel_path}: {len(fs.definitions)} defs, {len(fs.imports)} imports, {len(fs.calls)} calls")
    for d in fs.definitions:
        print(f"  def  {d.kind:8s} {d.name}  (line {d.line})")
    for i in fs.imports:
        print(f"  import {i.module}  (line {i.line})")
    for c in fs.calls[:15]:
        print(f"  call  {c.callee_name}  (line {c.line})")
