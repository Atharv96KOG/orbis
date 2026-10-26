"""
The graph explorer: one self-contained HTML file that shows an orbis-connect
graph -- markup, styles, script, font and data all inline, so it opens
offline from disk and, by its Content-Security-Policy, makes no network
requests at all.

orbis-connect writes it as <output>/graph/explorer.html on every run. To
build one for an existing output directory:

  python3 -m orbis.connect.explorer <output-dir>

Without data the page opens empty and offers to open a graph/system_graph.json.
"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any

UI = Path(__file__).resolve().parent / "ui"


SCRIPT_HEADER = """/*
 * Orbis graph explorer. No dependencies, no network: the graph arrives inline
 * (written by orbis-connect, or served by the Orbis app) or from a file the
 * user opens.
 *
 * Served by the Orbis app, the same page leads with inference and adds the
 * Repositories and Phases views: the model calls Discovery found come in the
 * payload (endpoint nodes, CALLS edges, and the inference path, which wear
 * the orb's color), and the views talk to the app's API, the only network this
 * page ever uses, and only when it's served.
 *
 * Every string that comes from the graph is inserted with textContent or as a
 * DOM node, never as HTML.
 */
"""


def script() -> str:
    """The page's script: the files in ui/js, in order, as one closure (they share its scope; no build step)."""
    parts = [path.read_text() for path in sorted((UI / "js").glob("*.js"))]
    return SCRIPT_HEADER + '(() => {\n  "use strict";\n\n' + "\n".join(parts) + "})();\n"


def _template() -> str:
    font = base64.b64encode((UI / "fonts" / "InstrumentSans-latin.woff2").read_bytes()).decode("ascii")
    css = (UI / "explorer.css").read_text().replace("__FONT_INSTRUMENT_SANS__", f"data:font/woff2;base64,{font}", 1)
    js = script()
    html = (UI / "explorer.html").read_text()
    return html.replace("/*__CSS__*/", css, 1).replace("/*__JS__*/", js, 1)


def embed_json(data: Any) -> str:
    """JSON that is safe inside <script type="application/json">: no `<`, `>` or `&` can close the tag."""
    return (json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


OFFLINE_POLICY = "connect-src 'none'"


def render_explorer(data: dict[str, Any] | None, *, served: bool = False) -> str:
    """The explorer page, with `data` (JSON-ready: see explorer_payload) embedded, or empty if None.

    served=True is the page the Orbis app serves (orbis/platform/app.py): titled "Orbis", and allowed to
    talk to its own origin only, for the phases view. The file orbis-connect writes never fetches anything.
    """
    page = _template()
    if served:
        assert page.count(OFFLINE_POLICY) == 1
        page = page.replace(OFFLINE_POLICY, "connect-src 'self'", 1)
        page = page.replace("<title>Orbis graph explorer</title>", "<title>Orbis</title>", 1)
    # the data goes in last, so nothing in it can be mistaken for a placeholder
    return page.replace("__DATA__", "null" if data is None else embed_json(data), 1)


def explorer_payload(summary: dict[str, Any], entities: list[dict], relationships: list[dict]) -> dict[str, Any]:
    """What the explorer needs from one run: the graph plus the run's status, connectors and review items."""
    return {
        "generated_at": summary["generated_at"],
        "status": summary["status"],
        "failed_connectors": summary["failed_connectors"],
        "connectors": summary["connectors"],
        "entities": entities,
        "relationships": relationships,
        "candidates": summary["candidate_matches"],
        "unresolved": summary["unresolved_references"],
    }


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python3 -m orbis.connect.explorer <orbis-connect output directory>", file=sys.stderr)
        return 2
    out = Path(args[0])
    try:
        summary = json.loads((out / "reports" / "summary.json").read_text())
        entities = json.loads((out / "graph" / "entities.json").read_text())
        relationships = json.loads((out / "graph" / "relationships.json").read_text())
    except FileNotFoundError as e:
        print(f"not an orbis-connect output directory with a valid graph: {e.filename} is missing", file=sys.stderr)
        return 1
    target = out / "graph" / "explorer.html"
    target.write_text(render_explorer(explorer_payload(summary, entities, relationships)))
    print(target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
