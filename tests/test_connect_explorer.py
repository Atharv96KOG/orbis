"""Tests for orbis.connect.explorer -- the self-contained graph explorer page."""
import json
import re
import shutil
import subprocess

import pytest
import yaml

from orbis.connect import cli, explorer

PLACEHOLDERS = ("__DATA__", "/*__CSS__*/", "/*__JS__*/", "__FONT_INSTRUMENT_SANS__", "__RING_PATH__", "__WORD_PATH__")
DATA_TAG = re.compile(r'<script type="application/json" id="orbis-data">(.*?)</script>', re.DOTALL)


def embedded(html):
    [raw] = DATA_TAG.findall(html)
    return json.loads(raw)


def test_every_placeholder_is_filled():
    html = explorer.render_explorer(None)
    for marker in PLACEHOLDERS:
        assert marker not in html, marker
    assert embedded(html) is None  # opens on the empty state


def test_the_page_is_self_contained_and_offline():
    html = explorer.render_explorer(None)
    assert "connect-src 'none'" in html and "default-src 'none'" in html
    assert "data:font/woff2;base64," in html
    assert not re.findall(r"""(?:src|href)\s*=\s*["']https?://""", html)
    assert "url(http" not in html and "@import" not in html


def test_embedded_data_cannot_break_out_of_its_script_tag():
    data = {"entities": [{"id": "x", "name": "</script><script>alert(1)</script> <!-- &  "}], "relationships": []}
    html = explorer.render_explorer(data)
    [raw] = DATA_TAG.findall(html)
    assert "</script" not in raw and "<" not in raw
    assert embedded(html) == data


def test_payload_carries_the_run_and_the_graph():
    summary = {"generated_at": "t", "status": "COMPLETE", "failed_connectors": [], "connectors": [{"name": "aws"}],
               "candidate_matches": [{"entity_a": "a"}], "unresolved_references": []}
    payload = explorer.explorer_payload(summary, [{"id": "a"}], [{"id": "r"}])
    assert payload == {"generated_at": "t", "status": "COMPLETE", "failed_connectors": [], "connectors": [{"name": "aws"}],
                       "entities": [{"id": "a"}], "relationships": [{"id": "r"}], "candidates": [{"entity_a": "a"}],
                       "unresolved": []}


def test_redaction_leaves_the_page_itself_untouched():
    html = explorer.render_explorer(None)
    assert cli.Redactor(env={})(html) == html


def test_rebuilding_from_an_output_directory_matches_what_the_cli_wrote(tmp_path):
    config = tmp_path / "orbis.yaml"
    fixture = cli.Path(__file__).resolve().parent / "fixtures" / "terraform"
    config.write_text(yaml.safe_dump({"output": "out", "connectors": {"terraform": {"root": str(fixture)}}}))
    assert cli.main(["--config", str(config)]) == 0
    page = tmp_path / "out" / "graph" / "explorer.html"
    written = page.read_text()
    assert len(embedded(written)["entities"]) > 0

    page.unlink()
    assert explorer.main([str(tmp_path / "out")]) == 0
    assert page.read_text() == written


def test_rebuilding_needs_an_output_directory(tmp_path, capsys):
    assert explorer.main([str(tmp_path)]) == 1
    assert "missing" in capsys.readouterr().err
    assert explorer.main([]) == 2


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_script_parses(tmp_path):
    """The assembled script (every ui/js file in one closure) parses, and so does each file on its own."""
    assembled = tmp_path / "explorer.js"
    assembled.write_text(explorer.script())
    for path in [assembled, *sorted((explorer.UI / "js").glob("*.js"))]:
        done = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True, check=False)
        assert done.returncode == 0, f"{path.name}: {done.stderr}"
