"""
Price snapshots: the collectors behind Stages 3 and 4, and the job that
refreshes them.

A refresh collects each price source (orbis.catalog.collect) and stores what
it fetched, byte for byte, under prices/<source>/<sha256>, with a PriceSnapshot
row: when, how many records parsed, and the parser's version. A source that
fails is recorded as failed (with the error) rather than stopping the others;
one that can't run as configured (GCP without a key) is recorded as skipped.

Seeds (orbis/catalog/seed) are imported as snapshots too, idempotently, with
their own date as retrieved_at, so a seed ages and goes stale like anything
else.

A stage run pins prices when it's created: pin() names the latest good
snapshot of every source of the kinds it reads, as "price:<id>" snapshot IDs,
and load() re-parses exactly those (each checked against its SHA-256). So a
run prices with the same numbers however often it's regenerated, and newer
snapshots only reach runs started after them.

With ORBIS_PRICE_REFRESH_HOURS set, the server keeps one scheduled refresh of
every source queued, so prices don't go stale while nobody refreshes them.

  POST /api/prices/refresh     queue a refresh job (optionally for some sources)
  GET  /api/prices/snapshots   the latest snapshot of each source, and its age
  GET  /api/prices/gpu-market  where to rent a GPU: every rent offer per device, cheapest and in-stock first
                               (?gpu=A100-80GB&gpus=4&acquisition=on_demand&in_stock=true)

  python -m orbis.platform.pricing refresh [SOURCE ...]   refresh now, from the command line
"""
# No `from __future__ import annotations` here: FastAPI resolves the app's dependency aliases (DB, CurrentUser) in
# register_routes from live annotations.
import argparse
import hashlib
import os
import sys
import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from orbis.catalog import collect, market
from orbis.catalog.collect import CollectConfig, Fetch, SourceSkipped
from orbis.catalog.gpus import SPECS
from orbis.catalog.sources import seed
from orbis.catalog.types import Acquisition, SnapshotKind
from orbis.connect import secrets as secret_registry
from orbis.platform import jobs
from orbis.platform.db import utcnow
from orbis.platform.models import Job, JobStatus, PriceSnapshot
from orbis.platform.objectstore import ObjectStore
from orbis.platform.settings import Settings

PREFIX = "price:"
JOB = "price_refresh"
MAX_AGE_DAYS = 7
MAX_ERROR = 2000

_config: dict[str, Any] = {"collect": CollectConfig()}


class PricingError(ValueError):
    pass


def configure(settings: Settings, env=os.environ) -> None:
    """Read the optional collector settings: ORBIS_SHADEFORM_API_KEY, ORBIS_GCP_API_KEY, ORBIS_RUNPOD_API_KEY (adds
    RunPod's interruptible bids), and ORBIS_AWS_PRICE_REGIONS (AWS region names, ';'-separated, e.g.
    "US East (N. Virginia);EU (Ireland)")."""
    regions = tuple(r.strip() for r in env.get("ORBIS_AWS_PRICE_REGIONS", "").split(";") if r.strip())
    runpod_key = env.get("ORBIS_RUNPOD_API_KEY") or None
    if runpod_key:
        secret_registry.register(runpod_key)
    _config["collect"] = CollectConfig(shadeform_api_key=env.get("ORBIS_SHADEFORM_API_KEY") or None,
                                       gcp_api_key=env.get("ORBIS_GCP_API_KEY") or None,
                                       runpod_api_key=runpod_key,
                                       **({"aws_regions": regions} if regions else {}))


def is_stale(retrieved_at: datetime, now: datetime | None = None, max_age_days: int = MAX_AGE_DAYS) -> bool:
    """Whether a price read at `retrieved_at` is older than the shortlist allows (IMPLEMENTATION_PLAN Step 4)."""
    return (now or utcnow()) - retrieved_at > timedelta(days=max_age_days)


def _store_raw(store: ObjectStore, source: str, data: bytes) -> tuple[str, str]:
    digest = hashlib.sha256(data).hexdigest()
    key = f"prices/{source.replace(':', '_')}/{digest}"
    if not store.exists(key):
        store.put(key, data)
    return key, digest


def _record(session: Session, *, source: str, kind: SnapshotKind, retrieved_at: datetime, parser_version: str,
            status: str, key: str | None = None, digest: str | None = None, records: int = 0,
            error: str | None = None) -> PriceSnapshot:
    row = PriceSnapshot(id=uuid.uuid4(), source=source, kind=kind.value, retrieved_at=retrieved_at, key=key,
                        sha256=digest, records=records, parser_version=parser_version, status=status,
                        error=error[:MAX_ERROR] if error else None)
    session.add(row)
    return row


def refresh(session: Session, store: ObjectStore, sources: Iterable[str] | None = None, *,
            fetch: Fetch = collect.default_fetch, config: CollectConfig | None = None) -> list[PriceSnapshot]:
    """Collect `sources` (default: all) now. Each gets a PriceSnapshot row: ok, failed or skipped. Doesn't commit."""
    config = config or _config["collect"]
    names = list(sources) if sources is not None else list(collect.SOURCES)
    unknown = [n for n in names if n not in collect.SOURCES]
    if unknown:
        raise PricingError(f"unknown price source(s): {', '.join(unknown)}; known: {', '.join(collect.SOURCES)}")
    rows = []
    for name in names:
        source = collect.SOURCES[name]
        now = utcnow()
        try:
            raw = source.collect(fetch, config)
            records = source.parse(raw, snapshot_id=f"{PREFIX}check", retrieved_at=now)
        except SourceSkipped as e:
            rows.append(_record(session, source=name, kind=source.kind, retrieved_at=now,
                                parser_version=source.parser_version, status="skipped", error=str(e)))
            continue
        except Exception as e:  # noqa: BLE001 -- one source failing mustn't stop the others; it's recorded
            rows.append(_record(session, source=name, kind=source.kind, retrieved_at=now,
                                parser_version=source.parser_version, status="failed",
                                error=f"{type(e).__name__}: {e}"))
            continue
        key, digest = _store_raw(store, name, raw)
        rows.append(_record(session, source=name, kind=source.kind, retrieved_at=now,
                            parser_version=source.parser_version, status="ok" if records else "failed", key=key,
                            digest=digest, records=len(records),
                            error=None if records else "the response parsed to no records"))
    session.flush()
    return rows


def ensure_seeds(session: Session, store: ObjectStore) -> list[PriceSnapshot]:
    """Import every bundled seed not already imported (same name and bytes). Returns the rows it added."""
    added = []
    for path in seed.seed_files():
        raw = path.read_bytes()
        head = seed.header(raw)
        name = f"seed:{head['name']}"
        digest = hashlib.sha256(raw).hexdigest()
        exists = session.scalars(select(PriceSnapshot.id).where(
            PriceSnapshot.source == name, PriceSnapshot.sha256 == digest)).first()
        if exists:
            continue
        records = seed.parse(raw, snapshot_id=f"{PREFIX}check", retrieved_at=head["retrieved_at"])
        key, digest = _store_raw(store, name, raw)
        added.append(_record(session, source=name, kind=head["kind"], retrieved_at=head["retrieved_at"],
                             parser_version=seed.PARSER_VERSION, status="ok", key=key, digest=digest,
                             records=len(records)))
    session.flush()
    return added


def _kinds_of(source: str, kind: str) -> set[str]:
    registered = collect.SOURCES.get(source)
    return {k.value for k in registered.kinds} if registered else {kind}


def latest(session: Session, kinds: Iterable[SnapshotKind] | None = None, *, ok_only: bool = True) \
        -> list[PriceSnapshot]:
    """The latest snapshot of each source (only good ones by default), of sources yielding any of `kinds`."""
    wanted = {SnapshotKind(k).value for k in kinds} if kinds is not None else None
    query = select(PriceSnapshot)
    if ok_only:
        query = query.where(PriceSnapshot.status == "ok")
    best: dict[str, PriceSnapshot] = {}
    for row in session.scalars(query.order_by(PriceSnapshot.retrieved_at, PriceSnapshot.created_at)):
        if wanted is None or _kinds_of(row.source, row.kind) & wanted:
            best[row.source] = row
    return [best[s] for s in sorted(best)]


def pin(session: Session, store: ObjectStore, kinds: Iterable[SnapshotKind]) -> list[str]:
    """The snapshot IDs a new run pins: the latest good snapshot of every source of `kinds` (seeds included)."""
    ensure_seeds(session, store)
    return [f"{PREFIX}{row.id}" for row in latest(session, kinds)]


RECORD_TYPES = {"ModelPrice": SnapshotKind.FRONTIER_PRICES, "GpuOffer": SnapshotKind.GPU_OFFERS,
                "EndpointOffer": SnapshotKind.MANAGED_ENDPOINTS}


def load_all(session: Session, store: ObjectStore, snapshot_ids: Iterable[str]) -> dict[SnapshotKind, list]:
    """Every record in the pinned price snapshots (other snapshot IDs are ignored), by kind. Each snapshot is read,
    checked against its SHA-256 and parsed once. Deterministic: the same pins give the same records."""
    out: dict[SnapshotKind, list] = {kind: [] for kind in SnapshotKind}
    for snapshot_id in sorted(snapshot_ids):
        if not snapshot_id.startswith(PREFIX):
            continue
        row = session.get(PriceSnapshot, uuid.UUID(snapshot_id[len(PREFIX):]))
        if row is None or row.status != "ok" or row.key is None:
            raise PricingError(f"{snapshot_id} isn't a usable price snapshot")
        raw = store.get(row.key)
        if hashlib.sha256(raw).hexdigest() != row.sha256:
            raise PricingError(f"price snapshot {snapshot_id} ({row.source}) changed in the object store")
        kinds = _kinds_of(row.source, row.kind)
        for record in collect.parse_snapshot(row.source, raw, snapshot_id=snapshot_id, retrieved_at=row.retrieved_at):
            kind = RECORD_TYPES.get(type(record).__name__)
            if kind is not None and kind.value in kinds:
                out[kind].append(record)
    return out


def load(session: Session, store: ObjectStore, snapshot_ids: Iterable[str], kind: SnapshotKind | str) -> list:
    """The records of `kind` in the pinned price snapshots (see load_all)."""
    return load_all(session, store, snapshot_ids)[SnapshotKind(kind)]


def snapshot_json(row: PriceSnapshot, now: datetime | None = None) -> dict[str, Any]:
    return {"id": f"{PREFIX}{row.id}", "source": row.source, "kind": row.kind, "status": row.status,
            "retrieved_at": row.retrieved_at.isoformat(), "records": row.records, "sha256": row.sha256,
            "parser_version": row.parser_version, "error": row.error, "seed": row.source.startswith("seed:"),
            "stale": is_stale(row.retrieved_at, now)}


# --- the job and the API --------------------------------------------------------------

def schedule_refresh(session: Session, every_hours: float, *, now: datetime | None = None) -> Job:
    """Queue the next scheduled refresh of every source, unless one is already waiting: `every_hours` after the
    newest GPU-offer snapshot, or now if there is none or that time has passed."""
    now = now or utcnow()
    for job in session.scalars(select(Job).where(Job.kind == JOB, Job.status == JobStatus.QUEUED)):
        if (job.payload or {}).get("every_hours"):
            return job
    newest = max((r.retrieved_at for r in latest(session, [SnapshotKind.GPU_OFFERS])
                  if not r.source.startswith("seed:")), default=None)
    job = jobs.enqueue(session, JOB, {"sources": None, "every_hours": every_hours}, max_attempts=1)
    job.run_after = max(now, newest + timedelta(hours=every_hours)) if newest else now
    return job


def _schedule_next(session: Session, job: Job) -> None:
    """A scheduled refresh queues its successor when it's claimed, in that transaction, so the schedule goes on
    whatever this one does: fails, or its worker dies."""
    hours = (job.payload or {}).get("every_hours")
    if hours:
        schedule_refresh(session, hours).run_after = utcnow() + timedelta(hours=hours)


@jobs.handler(JOB, on_start=_schedule_next)
def _refresh_job(ctx: jobs.JobContext, payload: dict) -> dict:
    if ctx.store is None:
        raise PricingError("refreshing prices needs an object store")
    ensure_seeds(ctx.session, ctx.store)
    rows = refresh(ctx.session, ctx.store, payload.get("sources"))
    for row in rows:
        ctx.event(f"{row.source}: {row.status}, {row.records} records", error=row.error)
    return {"snapshots": {row.source: {"status": row.status, "records": row.records} for row in rows}}


class RefreshIn(BaseModel):
    sources: list[str] | None = None
    project_id: uuid.UUID | None = None  # attach the job to a project, so GET /api/jobs/{id} shows it
    model_config = {"extra": "forbid"}


def register_routes(app: FastAPI, *, DB, CurrentUser, own_project, store: ObjectStore, **_: Any) -> None:
    @app.post("/api/prices/refresh", status_code=202)
    def refresh_prices(body: RefreshIn, user: CurrentUser, session: DB):
        unknown = [s for s in body.sources or [] if s not in collect.SOURCES]
        if unknown:
            raise HTTPException(422, f"Unknown price source(s): {', '.join(unknown)}")
        project_id = own_project(session, user, body.project_id).id if body.project_id else None
        job = jobs.enqueue(session, JOB, {"sources": body.sources}, project_id=project_id, max_attempts=1)
        session.commit()
        return {"job_id": str(job.id)}

    @app.get("/api/prices/snapshots")
    def list_snapshots(user: CurrentUser, session: DB):
        ensure_seeds(session, store)
        session.commit()
        now = utcnow()
        return {"snapshots": [snapshot_json(r, now) for r in latest(session, ok_only=False)],
                "sources": sorted(collect.SOURCES), "max_age_days": MAX_AGE_DAYS}

    @app.get("/api/prices/gpu-market")
    def gpu_market(user: CurrentUser, session: DB, gpu: str | None = None,
                   gpus: Annotated[int | None, Query(ge=1, le=16)] = None,
                   acquisition: Acquisition | None = None, in_stock: bool = False,
                   limit: Annotated[int, Query(ge=1, le=100)] = 10):
        if gpu is not None and gpu not in SPECS:
            raise HTTPException(422, f"Unknown GPU {gpu!r}; known: {', '.join(sorted(SPECS))}")
        offers = load(session, store, pin(session, store, [SnapshotKind.GPU_OFFERS]), SnapshotKind.GPU_OFFERS)
        session.commit()
        return market.market(offers, now=utcnow(), max_age_days=MAX_AGE_DAYS, gpu=gpu, gpus=gpus,
                             acquisition=acquisition, in_stock=in_stock, limit=limit)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m orbis.platform.pricing", description="Refresh price snapshots.")
    parser.add_argument("command", choices=["refresh"])
    parser.add_argument("sources", nargs="*", help=f"default: all ({', '.join(collect.SOURCES)})")
    args = parser.parse_args(argv)

    from orbis.platform.db import make_engine, session_factory
    from orbis.platform.objectstore import object_store

    settings = Settings.from_env()
    configure(settings)
    engine = make_engine(settings.database_url)
    try:
        with session_factory(engine)() as session:
            store = object_store(settings.object_store)
            ensure_seeds(session, store)
            rows = refresh(session, store, args.sources or None)
            session.commit()
    finally:
        engine.dispose()
    for row in rows:
        print(f"{row.source:22s} {row.status:8s} {row.records:6d} records  {row.error or ''}")
    return 0 if all(r.status != "failed" for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
