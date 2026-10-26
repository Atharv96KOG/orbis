"""
End-to-end harness: runs the real orbis-connect CLI over tests/fixtures/e2e.

Terraform reads the fixture directory for real. AWS and GitHub run their real
connectors, but every AWS response is a botocore Stubber mock from aws.json
and every GitHub response comes from github.json -- no credentials, no
network. The clock is frozen, so two runs over the same fixture must produce
byte-identical output.

  python3 tests/connect_e2e.py OUTPUT_DIR
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import sys
import tempfile
import types
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qsl, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import boto3
from botocore.stub import Stubber

from orbis.connect import cli, pipeline
from orbis.connect.connectors.aws.connector import AwsConnector
from orbis.connect.connectors.github import GitHubConnector

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "e2e"
GITHUB_TOKEN = "e2e-fake-github-token"


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 1, 1, 12, 0, tzinfo=UTC)


def _aws_factory(section, base):
    session = boto3.Session(aws_access_key_id="testing", aws_secret_access_key="testing", region_name="us-east-1")
    connector = AwsConnector(session=session, regions=section.get("regions"))
    stubbers: dict[str, Stubber] = {}
    for service, operation, response, params in json.loads((FIXTURE / "aws.json").read_text()):
        if service not in stubbers:
            stubbers[service] = Stubber(connector.client(service, "us-east-1"))
        stubbers[service].add_response(operation, response, params)
    for stubber in stubbers.values():
        stubber.activate()
    return connector


def _github_factory(section, base):
    routes = {}
    for route in json.loads((FIXTURE / "github.json").read_text()):
        if "file" in route:
            text = (FIXTURE / route["file"]).read_text()
            body = {"type": "file", "encoding": "base64", "content": base64.b64encode(text.encode()).decode()}
        else:
            body = route["body"]
        routes[(route["path"], tuple(sorted(route.get("params", {}).items())))] = body

    def transport(url, headers):
        parts = urlsplit(url)
        body = routes.get((parts.path, tuple(sorted(parse_qsl(parts.query)))))
        return (404, {}, b"{}") if body is None else (200, {}, json.dumps(body).encode())

    return GitHubConnector(section["owner"], include_codeowners=section.get("include_codeowners", False),
                           transport=transport)


def run(output: Path) -> int:
    with contextlib.ExitStack() as stack, tempfile.TemporaryDirectory() as empty:
        stack.enter_context(mock.patch.dict(os.environ, {
            "GITHUB_TOKEN": GITHUB_TOKEN,
            "AWS_CONFIG_FILE": f"{empty}/none", "AWS_SHARED_CREDENTIALS_FILE": f"{empty}/none",
            "AWS_EC2_METADATA_DISABLED": "true",
        }))
        for var in ("AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
            os.environ.pop(var, None)
        for module in ("orbis.connect.cli", "orbis.connect.connectors.terraform",
                       "orbis.connect.connectors.github", "orbis.connect.connectors.aws.connector"):
            stack.enter_context(mock.patch(f"{module}.datetime", FrozenDatetime))
        stack.enter_context(mock.patch.object(pipeline, "time", types.SimpleNamespace(monotonic=lambda: 0.0)))
        stack.enter_context(mock.patch.dict(cli.FACTORIES, {"aws": _aws_factory, "github": _github_factory}))
        return cli.main(["--config", str(FIXTURE / "config.yaml"), "--output", str(output)])


if __name__ == "__main__":
    sys.exit(run(Path(sys.argv[1])))
