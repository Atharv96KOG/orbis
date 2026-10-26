"""
The Orbis job worker as its own process, for deployment:

  python -m orbis.worker          run jobs until stopped; SIGTERM/SIGINT let the
                                  current job finish first
  python -m orbis.worker --once   run every job that's due, then exit

It reads the same ORBIS_* settings as the API (orbis/platform/settings.py). Set
ORBIS_WORKER=off on the API processes so jobs run only here. Locally the API
runs a worker in a thread instead, and this isn't needed.
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading

log = logging.getLogger("orbis.worker")


class _RedactingFormatter(logging.Formatter):
    """Log lines with credentials scrubbed (orbis.connect.cli.Redactor), tracebacks included."""

    def __init__(self):
        from orbis.connect.cli import Redactor
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")
        self._redact = Redactor()

    def format(self, record: logging.LogRecord) -> str:
        return self._redact(super().format(record))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m orbis.worker", description="Run Orbis jobs from the database queue.")
    parser.add_argument("--once", action="store_true", help="run every job that's due, then exit")
    parser.add_argument("--poll-interval", type=float, default=1.0, metavar="SECONDS",
                        help="how often to check for new jobs (default 1)")
    args = parser.parse_args(argv)

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_RedactingFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])

    import orbis.platform.stages  # noqa: F401 -- registers the stage_run job handler
    from orbis.platform import discovery, sources  # registers the Discovered stage
    from orbis.platform.app import PHASE_MODULES  # registers the stages after it
    from orbis.platform.db import make_engine, session_factory
    from orbis.platform.jobs import Worker
    from orbis.platform.objectstore import object_store
    from orbis.platform.settings import Settings

    settings = Settings.from_env()
    discovery.configure(settings)
    sources.configure(settings)
    for phase in PHASE_MODULES:
        phase.configure(settings)
    engine = make_engine(settings.database_url)
    worker = Worker(session_factory(engine), store=object_store(settings.object_store),
                    poll_interval=args.poll_interval)
    try:
        if args.once:
            ran = 0
            while worker.run_one():
                ran += 1
            log.info("ran %d job(s)", ran)
            return 0
        stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        worker.run_forever(stop)
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
