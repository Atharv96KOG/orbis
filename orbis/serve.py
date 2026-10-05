"""
orbis-serve: discovery on this machine, then the one Orbis server.

  ./orbis-serve --config orbis-connect.yaml [--repo PATH] [--name NAME] [--port 8008]
                [--evidence KIND=PATH ...]

1. Discovery, before the server starts:
   - orbis-connect maps the system: AWS, Terraform, GitHub and the repository's
     twin, as the identity graph, written to the config's output directory.
   - orbis.detect finds the frontier model API calls in the repository's local
     checkout: --repo, else the twin connector's root. The result is recorded
     as the project's Discovered run. If nothing has changed since the last
     run (same commit, same files, same evidence, same Orbis), that run is
     kept, so later phases don't go stale on a restart.
   - --evidence KIND=PATH (repeatable) stores a file as the project's evidence
     first (orbis.platform.evidence): runtime evidence such as
     otel_traces=traces.jsonl, dns_logs=resolver.log, egress_logs=envoy.log,
     terraform_json=plan.json, service_aliases=aliases.json or
     cost_allocation=allocation.json is read by discovery; the other kinds by
     the phases after it.
2. The server, on 127.0.0.1 only and with no sign-in:
   - the identity graph at /
   - the phases after discovery at /phases, where you run them (in the
     server's worker thread)

Credentials are the ones orbis-connect uses: GITHUB_TOKEN and the AWS
credential chain. Nothing in the repository is executed.
"""
from __future__ import annotations

import argparse
import dataclasses
import logging
import socket
import sys
import uuid
from pathlib import Path

log = logging.getLogger("orbis.serve")

DEFAULT_PORT = 8008


def migrate(database_url: str) -> None:
    """Bring the database to the latest schema, with the migrations that ship in the package."""
    from alembic import command
    from alembic.config import Config

    import orbis.platform

    config = Config()
    config.set_main_option("script_location", str(Path(orbis.platform.__file__).resolve().parent / "migrations"))
    config.set_main_option("sqlalchemy.url", database_url)
    config.attributes["configure_logger"] = False
    command.upgrade(config, "head")


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def parse_evidence(values: list[str]) -> list[tuple[str, Path]]:
    """--evidence KIND=PATH values as (kind, path); ValueError says what's wrong with one."""
    from orbis.platform.models import EvidenceKind

    out = []
    for value in values:
        kind, sep, path = value.partition("=")
        if not sep or not path:
            raise ValueError(f"--evidence takes KIND=PATH, got {value!r}")
        if kind not in {k.value for k in EvidenceKind}:
            raise ValueError(f"unknown evidence kind {kind!r}; one of {', '.join(k.value for k in EvidenceKind)}")
        if not Path(path).is_file():
            raise ValueError(f"evidence file not found: {path}")
        out.append((kind, Path(path)))
    return out


def discover(settings, repo: Path, name: str, repo_url: str | None, evidence_files: list[tuple[str, Path]] = ()):
    """Run local discovery for project `name`; (the Discovered run, kept unchanged)."""
    from sqlalchemy import select

    from orbis.platform import auth, discovery, evidence
    from orbis.platform.audit import user_actor
    from orbis.platform.db import make_engine, session_factory
    from orbis.platform.models import Project
    from orbis.platform.objectstore import object_store

    migrate(settings.database_url)
    discovery.configure(settings)
    engine = make_engine(settings.database_url)
    try:
        with session_factory(engine)() as session:
            user = auth.local_user(session)
            project = session.scalars(select(Project).where(Project.org_id == user.org_id, Project.name == name)).first()
            if project is None:
                project = Project(id=uuid.uuid4(), org_id=user.org_id, name=name, repo_url=repo_url)
                session.add(project)
            elif repo_url and project.repo_url != repo_url:
                project.repo_url = repo_url
            session.commit()
            store = object_store(settings.object_store)
            for kind, path in evidence_files:
                evidence.store_evidence(session, store, project, kind, path.name, path.read_bytes(),
                                        actor=user_actor(user.id), created_by=user.id)
                print(f"    evidence: {kind} {path.name}")
            session.commit()
            return discovery.discover_local(session, store, project, repo, user=user,
                                            repo_name=name, note=lambda message, **_: print(f"    {message}"))
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orbis-serve", description="Run discovery here, then serve Orbis.")
    parser.add_argument("--config", type=Path, required=True, help="the orbis-connect config (orbis-connect.yaml)")
    parser.add_argument("--repo", type=Path, help="the repository's local checkout (default: the twin connector's root)")
    parser.add_argument("--name", help="the project's name (default: the repository's)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"default {DEFAULT_PORT}")
    parser.add_argument("--evidence", action="append", default=[], metavar="KIND=PATH",
                        help="store a file as evidence before discovery (repeatable), e.g. otel_traces=traces.jsonl")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    from orbis.connect import cli as connect

    try:
        config = connect.load_config(args.config)
    except connect.ConfigError as e:
        print(f"orbis-serve: {e}", file=sys.stderr)
        return 2
    base = args.config.resolve().parent
    output = (base / config["output"]).resolve() if "output" in config else Path(connect.DEFAULT_OUTPUT).resolve()
    twin = config["connectors"].get("twin", {})
    repo = args.repo or (base / twin["root"] if twin.get("root") else None)
    if repo is None or not repo.is_dir():
        print("orbis-serve: give --repo (the repository's local checkout), or set connectors.twin.root in the config",
              file=sys.stderr)
        return 2
    repo = repo.resolve()
    try:
        evidence_files = parse_evidence(args.evidence)
    except ValueError as e:
        print(f"orbis-serve: {e}", file=sys.stderr)
        return 2
    repo_url = twin.get("repository_url")
    name = args.name or (repo_url or "").rstrip("/").rsplit("/", 1)[-1] or repo.name
    if not port_free(args.port):
        print(f"orbis-serve: port {args.port} is in use; stop what's on it, or pass --port", file=sys.stderr)
        return 1

    print("1/3  Mapping the system with orbis-connect")
    if connect.main(["--config", str(args.config)]) == 2:
        return 2

    from orbis.platform.settings import Settings

    settings = dataclasses.replace(Settings.from_env(), auth="local", worker="thread", graph_dir=str(output),
                                   project=name)
    print(f"\n2/3  Finding frontier model API calls in {repo}")
    run, kept = discover(settings, repo, name, repo_url, evidence_files)
    if kept:
        print(f"    unchanged since run {str(run.id)[:8]}: keeping it")
    elif run.status.value == "succeeded":
        print(f"    Discovered (run {str(run.id)[:8]})")
    else:
        print(f"    discovery failed: {run.error}\n    the server starts anyway; the phases page shows the error")

    import uvicorn

    from orbis.platform.app import create_app

    print(f"\n3/3  Orbis is up: http://127.0.0.1:{args.port}  (Ctrl-C to stop)")
    uvicorn.run(create_app(settings), host="127.0.0.1", port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
