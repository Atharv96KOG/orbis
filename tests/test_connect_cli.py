"""Tests for orbis.connect.cli -- fake AWS/GitHub connectors, the real Terraform one on its fixture."""
import json
import logging
import re
from pathlib import Path

import pytest
import yaml
from connect_fixtures import make_obs

from orbis.connect import cli
from orbis.connect.connectors.base import Connector
from orbis.connect.models import EntityType

REPO = Path(__file__).resolve().parent.parent
FIXTURE_TF = REPO / "tests" / "fixtures" / "terraform"
SAMPLE_REPO = REPO / "tests" / "fixtures" / "repositories" / "support-app"
TOKEN = "ghp_" + "x" * 36
AWS_SECRET = "aws-secret-sentinel-0123456789"

OUTPUT_FILES = {
    "observations/aws.json", "observations/terraform.json", "observations/github.json",
    "graph/system_graph.json", "graph/entities.json", "graph/relationships.json",
    "reports/summary.json", "reports/summary.txt", "reports/diff.json", "graph/explorer.html",
}


class FakeConnector(Connector):
    def __init__(self, observations=(), error=None, warnings=(), block=None):
        self.observations, self.error, self.block = list(observations), error, block
        self._warnings = list(warnings)

    def collect(self):
        if self.block is not None:
            self.block.wait(30)  # stands in for a connector that hangs
        if self.error:
            raise self.error
        return self.observations


def fake(observations=(), error=None, warnings=(), block=None):
    return lambda section, base: FakeConnector(observations, error, warnings, block)


AWS_OBS = [make_obs("aws", "vpc-1", entity_type=EntityType.NETWORK, name="main")]
GITHUB_OBS = [make_obs("github", "repo:1", entity_type=EntityType.SOURCE, name="web")]


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", AWS_SECRET)
    monkeypatch.setitem(cli.FACTORIES, "aws", fake(AWS_OBS))
    monkeypatch.setitem(cli.FACTORIES, "github", fake(GITHUB_OBS))


def write_config(tmp_path, **connectors):
    connectors = connectors or {
        "aws": {"regions": ["us-east-1"]},
        "terraform": {"root": str(FIXTURE_TF)},
        "github": {"owner": "acme"},
    }
    path = tmp_path / "orbis.yaml"
    path.write_text(yaml.safe_dump({"output": "out", "connectors": connectors}))
    return path


def run(tmp_path, *args, config=None):
    config = config or write_config(tmp_path)
    return cli.main(["--config", str(config), *args])


def files(out):
    return {p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()} if out.exists() else set()


def read(out, rel):
    return json.loads((out / rel).read_text())


# --- flags --------------------------------------------------------------------

def test_help_lists_every_flag(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for flag in ("--help", "--config", "--connector", "--output", "--verbose", "--dry-run"):
        assert flag in out
    assert "aws,terraform,github,repository,all" in out


def test_connector_flag_rejects_unknown_values(tmp_path):
    with pytest.raises(SystemExit) as exc:
        run(tmp_path, "--connector", "gcp")
    assert exc.value.code == 2


# --- config validation --------------------------------------------------------

@pytest.mark.parametrize("config, message", [
    ({"connectors": {"aws": {"regions": "us-east-1"}}}, "connectors.aws.regions: must be a list"),
    ({"connectors": {"gcp": {}}}, "connectors.gcp: unknown connector"),
    ({"connectors": {"github": {}}}, "connectors.github.owner: required"),
    ({"connectors": {"terraform": {"root": "x", "workspace": "y"}}}, "connectors.terraform.workspace: unknown key"),
    ({"connectors": {}}, "connectors: required"),
    ({"connectors": {"aws": {}}, "extra": 1}, "extra: unknown key"),
    ({"connectors": {"github": {"owner": "acme", "token": "do-not-echo-me"}}}, "connectors.github.token: credentials must not"),
    ({"connectors": {"aws": {"secret_access_key": "do-not-echo-me"}}}, "connectors.aws.secret_access_key: credentials must not"),
    ({"connectors": {"github": {"owner": TOKEN}}}, "connectors.github.owner: credentials must not"),
])
def test_invalid_config_is_rejected_before_anything_runs(tmp_path, caplog, config, message, monkeypatch):
    monkeypatch.setitem(cli.FACTORIES, "aws", fake(error=AssertionError("must not run")))
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(config))
    assert run(tmp_path, config=path) == 2
    assert message in caplog.text
    assert TOKEN not in caplog.text and "do-not-echo-me" not in caplog.text
    assert files(tmp_path / "out") == set()


def test_selected_connector_must_be_enabled(tmp_path, caplog):
    config = write_config(tmp_path, aws={"enabled": False}, terraform={"root": str(FIXTURE_TF)})
    assert run(tmp_path, "--connector", "aws", config=config) == 2
    assert "'aws' is not configured and enabled" in caplog.text


def test_example_config_is_valid_and_safe():
    example = REPO / "orbis-connect.example.yaml"
    raw = yaml.safe_load(example.read_text())
    assert cli.validate_config(raw) == []
    assert not raw["connectors"]["aws"]["enabled"] and not raw["connectors"]["github"]["enabled"]
    assert cli.selected_connectors(raw, "all") == ["terraform", "repository"]


# --- dry run ------------------------------------------------------------------

def test_dry_run_calls_nothing_and_writes_nothing(tmp_path, capsys, monkeypatch):
    for name in ("aws", "terraform", "github"):
        monkeypatch.setitem(cli.FACTORIES, name, fake(error=AssertionError("must not run")))
    assert run(tmp_path, "--dry-run") == 0
    out = capsys.readouterr().out
    assert "aws" in out and "terraform" in out and "GITHUB_TOKEN: set" in out
    assert TOKEN not in out
    assert files(tmp_path / "out") == set()


# --- a full run ---------------------------------------------------------------

def test_all_connectors_succeed(tmp_path, capsys):
    assert run(tmp_path) == 0
    out = tmp_path / "out"
    assert files(out) == OUTPUT_FILES

    summary = read(out, "reports/summary.json")
    assert summary["status"] == "COMPLETE" and summary["complete"] is True
    assert {c["name"]: c["status"] for c in summary["connectors"]} == \
        {"aws": "SUCCESS", "terraform": "SUCCESS", "github": "SUCCESS"}

    system = read(out, "graph/system_graph.json")
    entities, relationships = read(out, "graph/entities.json"), read(out, "graph/relationships.json")
    assert system["complete"] is True
    assert len(system["graph"]["nodes"]) == len(entities) == summary["graph"]["entities"]
    assert len(system["graph"]["edges"]) == len(relationships) == summary["graph"]["relationships"]
    assert {o["external_id"] for o in read(out, "observations/aws.json")} == {"vpc-1"}
    assert "Graph: COMPLETE" in (out / "reports/summary.txt").read_text()
    assert "Graph: COMPLETE" in capsys.readouterr().out


def test_single_connector(tmp_path):
    assert run(tmp_path, "--connector", "terraform") == 0
    out = tmp_path / "out"
    assert "observations/aws.json" not in files(out) and "observations/terraform.json" in files(out)
    assert [c["name"] for c in read(out, "reports/summary.json")["connectors"]] == ["terraform"]


def test_output_flag_overrides_config(tmp_path):
    assert run(tmp_path, "--connector", "terraform", "--output", str(tmp_path / "elsewhere")) == 0
    assert "reports/summary.json" in files(tmp_path / "elsewhere")
    assert files(tmp_path / "out") == set()


def test_failed_connector_marks_graph_incomplete(tmp_path, monkeypatch):
    monkeypatch.setitem(cli.FACTORIES, "github", fake(error=RuntimeError("GitHub is down")))
    stale = tmp_path / "out" / "observations" / "github.json"
    stale.parent.mkdir(parents=True)
    stale.write_text("[]")  # left over from an earlier run

    assert run(tmp_path) == 1
    out = tmp_path / "out"
    summary = read(out, "reports/summary.json")
    assert summary["status"] == "INCOMPLETE" and summary["complete"] is False
    assert summary["failed_connectors"] == ["github"]
    github = next(c for c in summary["connectors"] if c["name"] == "github")
    assert github["status"] == "ERROR" and github["error"] == "RuntimeError: GitHub is down"

    assert read(out, "graph/system_graph.json")["complete"] is False  # still written, from aws + terraform
    assert not stale.exists()
    assert "github failed" in (out / "reports/summary.txt").read_text()


def test_empty_or_unresolved_connector_is_a_warning(tmp_path, monkeypatch):
    dangling = make_obs("aws", "subnet-1", entity_type=EntityType.NETWORK, relationships=[
        {"from": "vpc-gone", "relationship_type": "CONTAINS", "target": "subnet-1", "relationship_class": "structural"}])
    monkeypatch.setitem(cli.FACTORIES, "aws", fake([dangling]))
    monkeypatch.setitem(cli.FACTORIES, "github", fake([]))

    assert run(tmp_path) == 0  # warnings don't make the graph incomplete
    summary = read(tmp_path / "out", "reports/summary.json")
    status = {c["name"]: (c["status"], c["warnings"]) for c in summary["connectors"]}
    assert status["aws"] == ("WARNING", ["1 unresolved references"])
    assert status["github"] == ("WARNING", ["collected no observations"])
    assert status["terraform"] == ("SUCCESS", [])
    assert summary["complete"] is True and len(summary["unresolved_references"]) == 1


def test_invalid_graph_writes_no_graph_files(tmp_path, monkeypatch):
    def broken(observations):
        raise cli.GraphValidationError(["duplicate entity id abc"])

    monkeypatch.setattr(cli, "run_connect", broken)
    stale = tmp_path / "out" / "graph" / "entities.json"
    stale.parent.mkdir(parents=True)
    stale.write_text("[]")  # left over from an earlier run

    assert run(tmp_path) == 1
    out = tmp_path / "out"
    assert not any(f.startswith("graph/") for f in files(out))
    summary = read(out, "reports/summary.json")
    assert summary["status"] == "INVALID" and summary["graph"]["errors"] == ["duplicate entity id abc"]


# --- credentials --------------------------------------------------------------

def test_credentials_never_reach_output_or_logs(tmp_path, capsys, caplog, monkeypatch):
    leaky = make_obs("github", "repo:9", entity_type=EntityType.SOURCE, name=f"leak {TOKEN}")
    monkeypatch.setitem(cli.FACTORIES, "github", fake([leaky]))
    monkeypatch.setitem(cli.FACTORIES, "aws", fake(error=RuntimeError(f"auth failed with {AWS_SECRET}")))

    run(tmp_path, "--verbose")
    captured = capsys.readouterr()
    out = tmp_path / "out"
    texts = [captured.out, captured.err, *((out / f).read_text() for f in files(out))]
    for text in texts:
        assert TOKEN not in text and AWS_SECRET not in text
    assert "[REDACTED]" in (out / "observations/github.json").read_text()
    assert "auth failed with [REDACTED]" in captured.err
    # other handlers on the root logger (here pytest's) get redacted records too, tracebacks included
    assert AWS_SECRET not in caplog.text and "auth failed with [REDACTED]" in caplog.text


def test_verbose_enables_debug_for_orbis_only(tmp_path, capsys):
    run(tmp_path, "--connector", "terraform", "--verbose")
    assert "DEBUG orbis.connect: wrote" in capsys.readouterr().err
    assert not logging.getLogger("botocore").isEnabledFor(logging.DEBUG)


def test_without_verbose_there_is_no_debug(tmp_path, capsys):
    run(tmp_path, "--connector", "terraform")
    assert "DEBUG" not in capsys.readouterr().err


def test_redactor_catches_token_shapes_without_env():
    redact = cli.Redactor(env={})
    assert redact(f"x {TOKEN} AKIAABCDEFGHIJKLMNOP y") == "x [REDACTED] [REDACTED] y"


# --- connector warnings, timeouts ---------------------------------------------------

def test_a_connector_that_worked_around_a_problem_is_a_warning(tmp_path):
    with pytest.MonkeyPatch.context() as mp:
        warning = "111111111111/us-east-1: ec2:DescribeSubnets: UnauthorizedOperation; skipped"
        mp.setitem(cli.FACTORIES, "aws", fake(AWS_OBS, warnings=[warning]))
        assert run(tmp_path) == 0  # still a complete graph
    aws = next(c for c in read(tmp_path / "out", "reports/summary.json")["connectors"] if c["name"] == "aws")
    assert aws["status"] == "WARNING" and "UnauthorizedOperation" in aws["warnings"][0]


def test_a_connector_that_exceeds_its_timeout_is_an_error(tmp_path):
    import threading
    release = threading.Event()
    config = write_config(tmp_path, aws={"timeout_seconds": 1}, terraform={"root": str(FIXTURE_TF)})
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setitem(cli.FACTORIES, "aws", fake(AWS_OBS, block=release))
            assert run(tmp_path, config=config) == 1
    finally:
        release.set()
    summary = read(tmp_path / "out", "reports/summary.json")
    aws = next(c for c in summary["connectors"] if c["name"] == "aws")
    assert (aws["status"], aws["error"]) == ("ERROR", "timed out after 1s")
    assert summary["status"] == "INCOMPLETE"


# --- new config keys ----------------------------------------------------------

@pytest.mark.parametrize("section, message", [
    ({"aws": {"accounts": {"ids": ["222222222222"]}}}, "connectors.aws.accounts.role_name: required"),
    ({"aws": {"accounts": {"role_name": "R"}}}, "needs ids, organization: true, or both"),
    ({"aws": {"accounts": {"role_name": "R", "ids": ["12"]}}}, "'12' is not a 12-digit account ID"),
    ({"aws": {"accounts": {"role_name": "R", "organization": True, "extra": 1}}}, "connectors.aws.accounts.extra: unknown"),
    ({"aws": {"timeout_seconds": 0}}, "timeout_seconds: must be positive"),
    ({"aws": {"timeout_seconds": True}}, "timeout_seconds: must be a int"),
    ({"github": {"owner": "acme", "api_url": "http://ghe.example.com"}}, "must be an https:// URL"),
    ({"repository": {}}, "connectors.repository.root: required"),
])
def test_new_config_keys_are_validated(section, message):
    assert any(message in e for e in cli.validate_config({"connectors": section})), cli.validate_config(
        {"connectors": section})


def test_full_config_is_valid():
    assert cli.validate_config({"connectors": {
        "aws": {"regions": ["us-east-1"], "timeout_seconds": 600,
                "accounts": {"role_name": "OrbisReadOnly", "ids": ["222222222222"], "organization": True}},
        "terraform": {"root": ".", "state": "s3://tf-state/prod.tfstate", "state_region": "us-east-1"},
        "github": {"owner": "acme", "api_url": "https://github.example.com/api/v3"},
        "repository": {"root": ".", "repository_url": "https://github.com/acme/web"},
    }}) == []


def test_dry_run_describes_accounts_state_and_repository(tmp_path, capsys):
    config = write_config(
        tmp_path,
        aws={"accounts": {"role_name": "OrbisReadOnly", "organization": True}},
        terraform={"root": str(FIXTURE_TF), "state": "s3://tf-state/prod.tfstate"},
        repository={"root": str(SAMPLE_REPO), "repository_url": "https://github.com/acme/agent"},
    )
    assert run(tmp_path, "--dry-run", config=config) == 0
    out = capsys.readouterr().out
    assert "every ACTIVE account in the organization via role OrbisReadOnly" in out
    assert "state: s3://tf-state/prod.tfstate" in out
    assert "repository: https://github.com/acme/agent" in out


def test_repository_connector_runs_through_the_cli(tmp_path):
    config = write_config(tmp_path, repository={"root": str(SAMPLE_REPO)})
    assert run(tmp_path, config=config) == 0
    observed = read(tmp_path / "out", "observations/repository.json")
    assert any(o["external_id"] == "workload:support-app/k8s/deployment.yaml#Deployment/inference-svc" for o in observed)


# --- incremental runs and the diff --------------------------------------------

def test_incremental_reuses_other_connectors_observations(tmp_path):
    assert run(tmp_path) == 0
    full = read(tmp_path / "out", "graph/entities.json")

    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(cli.FACTORIES, "terraform", fake(error=AssertionError("must not run")))
        mp.setitem(cli.FACTORIES, "github", fake(error=AssertionError("must not run")))
        assert run(tmp_path, "--connector", "aws", "--incremental") == 0

    out = tmp_path / "out"
    summary = read(out, "reports/summary.json")
    status = {c["name"]: (c["status"], c["reused"]) for c in summary["connectors"]}
    assert status == {"aws": ("SUCCESS", False), "terraform": ("WARNING", True), "github": ("WARNING", True)}
    assert {e["id"] for e in read(out, "graph/entities.json")} == {e["id"] for e in full}  # the whole graph
    assert files(out) == OUTPUT_FILES  # reused observations are kept


def test_without_incremental_a_single_connector_run_drops_the_others(tmp_path):
    assert run(tmp_path) == 0
    assert run(tmp_path, "--connector", "aws") == 0
    assert "observations/terraform.json" not in files(tmp_path / "out")


def test_diff_against_the_previous_run(tmp_path):
    assert run(tmp_path) == 0
    first = read(tmp_path / "out", "reports/diff.json")
    assert first == {"previous_generated_at": None, "entities": None, "relationships": None}

    renamed = [make_obs("aws", "vpc-1", entity_type=EntityType.NETWORK, name="renamed")]
    extra = make_obs("aws", "vpc-2", entity_type=EntityType.NETWORK, name="new")
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(cli.FACTORIES, "aws", fake([*renamed, extra]))
        mp.setitem(cli.FACTORIES, "github", fake([]))
        run(tmp_path)

    out = tmp_path / "out"
    diff = read(out, "reports/diff.json")
    assert diff["previous_generated_at"] is not None
    assert [e["name"] for e in diff["entities"]["added"]] == ["new"]
    assert [e["name"] for e in diff["entities"]["removed"]] == ["web"]  # the github repo is gone
    [changed] = diff["entities"]["changed"]
    assert changed["name"] == "renamed" and "name" in changed["fields"]
    assert read(out, "reports/summary.json")["changes_since_previous_run"]["entities"] == \
        {"added": 1, "removed": 1, "changed": 1}
    assert "Changes since previous run: entities +1 -1 ~1" in (out / "reports/summary.txt").read_text()


def test_an_unchanged_rerun_has_an_empty_diff(tmp_path):
    run(tmp_path)
    run(tmp_path)
    diff = read(tmp_path / "out", "reports/diff.json")
    assert all(not v for kind in ("entities", "relationships") for v in diff[kind].values())


# --- redaction of registered credentials --------------------------------------

def test_credentials_registered_by_connectors_are_redacted(tmp_path, capsys):
    from orbis.connect import secrets
    from_profile = "secret-key-read-from-aws-credentials-file"  # never in the environment

    class Leaky(FakeConnector):
        def collect(self):
            secrets.register(from_profile)
            raise RuntimeError(f"signing failed with {from_profile}")

    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(cli.FACTORIES, "aws", lambda section, base: Leaky())
        run(tmp_path)
    captured = capsys.readouterr()
    out = tmp_path / "out"
    for text in [captured.out, captured.err, *((out / f).read_text() for f in files(out))]:
        assert from_profile not in text
    assert "signing failed with [REDACTED]" in captured.err


def test_system_graph_keeps_each_relationships_reporting_source(tmp_path):
    config = write_config(tmp_path, terraform={"root": str(FIXTURE_TF)})
    assert run(tmp_path, config=config) == 0
    edges = read(tmp_path / "out", "graph/system_graph.json")["graph"]["edges"]
    assert edges and all(e["source"] == "terraform" for e in edges)  # not overwritten by an endpoint id
    assert all(e["source_entity"] and e["target_entity"] for e in edges)


def test_explorer_embeds_the_run(tmp_path):
    assert run(tmp_path) == 0
    html = (tmp_path / "out" / "graph" / "explorer.html").read_text()
    data = json.loads(re.search(r'id="orbis-data">(.*?)</script>', html, re.DOTALL).group(1))
    assert data["status"] == "COMPLETE"
    assert {c["name"] for c in data["connectors"]} == {"aws", "terraform", "github"}
    assert len(data["entities"]) == len(read(tmp_path / "out", "graph/entities.json"))


# --- several Terraform roots, named repositories -----------------------------------

@pytest.mark.parametrize("section, message", [
    ({"terraform": {}}, "connectors.terraform.root: required (or roots, for several)"),
    ({"terraform": {"root": ".", "roots": ["."]}}, "use root or roots, not both"),
    ({"terraform": {"roots": ["."], "state": "x.tfstate"}}, "only with a single root"),
    ({"terraform": {"roots": ["."], "state_profile": "ops"}}, "only with a single root"),
    ({"terraform": {"roots": [{"state": "s3://b/k"}]}}, "connectors.terraform.roots[0].root: required"),
    ({"terraform": {"roots": [{"root": ".", "profile": "ops"}]}}, "connectors.terraform.roots[0].profile: unknown key"),
    ({"terraform": {"roots": [3]}}, "connectors.terraform.roots[0]: must be a path, or a mapping"),
    ({"terraform": {"root": ".", "repository_url": "git@github.com:acme/x"}}, "repository_url: must be an https:// URL"),
    ({"github": {"owner": "acme", "repositories": "web"}}, "connectors.github.repositories: must be a list"),
])
def test_roots_and_repositories_are_validated(section, message):
    assert any(message in e for e in cli.validate_config({"connectors": section}))


def test_terraform_roots_are_named_from_their_common_parent(tmp_path):
    for name in ("infra", "infra/bootstrap", "infra/persistent"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    named = cli._terraform_roots({"roots": ["infra", "infra/bootstrap", "infra/persistent"]}, tmp_path)
    assert [s for _, s, _ in named] == ["terraform:infra", "terraform:infra/bootstrap", "terraform:infra/persistent"]


def test_each_root_gets_its_own_state_and_profile(tmp_path):
    for name in ("infra", "infra/bootstrap"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    section = {"repository_url": "https://github.com/acme/infra", "roots": [
        {"root": "infra", "state": "s3://tf-state/cluster.tfstate", "state_region": "ap-south-1", "state_profile": "ops"},
        "infra/bootstrap",
    ]}
    assert cli.validate_config({"connectors": {"terraform": section}}) == []
    infra, bootstrap = cli._terraform(section, tmp_path).connectors
    assert (infra.state, infra.state_region, infra.state_profile) == ("s3://tf-state/cluster.tfstate", "ap-south-1", "ops")
    assert (bootstrap.state, bootstrap.state_profile) == (None, None)
    assert {infra.repository_url, bootstrap.repository_url} == {"https://github.com/acme/infra"}


def test_dry_run_shows_each_roots_state_and_profile(tmp_path, capsys):
    (tmp_path / "infra").mkdir()
    config = write_config(tmp_path, terraform={"roots": [
        {"root": str(tmp_path / "infra"), "state": "s3://tf-state/cluster.tfstate", "state_profile": "ops"}]})
    assert run(tmp_path, "--dry-run", config=config) == 0
    assert "state: s3://tf-state/cluster.tfstate (AWS profile ops)" in capsys.readouterr().out


def test_terraform_roots_run_through_the_cli(tmp_path):
    config = write_config(tmp_path, terraform={"roots": [str(FIXTURE_TF), str(REPO / "tests/fixtures/e2e/terraform")]})
    assert run(tmp_path, "--connector", "terraform", config=config) == 0
    sources = {o["source"] for o in read(tmp_path / "out", "observations/terraform.json")}
    assert len(sources) == 2 and all(s.startswith("terraform:") for s in sources)
