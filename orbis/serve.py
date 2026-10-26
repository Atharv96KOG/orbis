"""
orbis-serve: the one Orbis server, on this machine.

  ./orbis-serve [--port 8008]

It brings the database to the latest schema, then serves Orbis on 127.0.0.1
only, with no sign-in (ORBIS_AUTH=local) and jobs in a worker thread. In the
page, create a project, connect its repositories (Repositories) and run
Discovery: Orbis fetches them read-only and maps the System Graph from them.

Every other setting is the platform's (orbis/platform/settings.py): to connect
repositories with an access token set ORBIS_CREDENTIAL_KEYS, and to connect
them through the Orbis GitHub App set ORBIS_GITHUB_APP_ID and
ORBIS_GITHUB_APP_PRIVATE_KEY_FILE.
"""
from __future__ import annotations

import argparse
import dataclasses
import logging
import socket
import sys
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orbis-serve", description="Serve Orbis on this machine.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"default {DEFAULT_PORT}")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    from orbis.platform.settings import Settings, SettingsError

    try:
        settings = dataclasses.replace(Settings.from_env(), auth="local", worker="thread")
    except SettingsError as e:
        print(f"orbis-serve: {e}", file=sys.stderr)
        return 2
    if not port_free(args.port):
        print(f"orbis-serve: port {args.port} is in use; stop what's on it, or pass --port", file=sys.stderr)
        return 1
    if settings.database_url.startswith("sqlite:///"):
        Path(settings.database_url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
    migrate(settings.database_url)

    import uvicorn

    from orbis.platform.app import create_app

    print(f"Orbis is up: http://127.0.0.1:{args.port}  (Ctrl-C to stop)")
    uvicorn.run(create_app(settings), host="127.0.0.1", port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
