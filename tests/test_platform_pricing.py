"""Price snapshots (orbis.platform.pricing): refresh, seeds, pinning, reloading, the job and the API."""
import gzip
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from platform_fixtures import (  # noqa: F401 -- fixtures
    KEY,
    generic_stages,
    new_project,
    sessions,
    store,
)
from sqlalchemy import select

from orbis.catalog import collect
from orbis.catalog.types import EndpointOffer, GpuOffer, ModelPrice, SnapshotKind
from orbis.platform import jobs, pricing
from orbis.platform.app import create_app
from orbis.platform.db import Base, make_engine
from orbis.platform.models import Job, PriceSnapshot
from orbis.platform.settings import Settings

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "catalog"


def fake_fetch(fail: set[str] = frozenset()):
    """A fetch that answers from the fixtures, by URL; a URL containing anything in `fail` raises."""
    endpoints = json.loads((FIXTURES / "openrouter_endpoints.json").read_bytes())

    def fetch(url, headers):
        if any(f in url for f in fail):
            raise OSError(f"connection refused: {url}")
        if "litellm" in url:
            return (FIXTURES / "litellm.json").read_bytes()
        if url.endswith("/api/v1/models"):
            return (FIXTURES / "openrouter_models.json").read_bytes()
        if url.endswith("/endpoints"):
            model_id = url.split("/models/", 1)[1].rsplit("/endpoints", 1)[0]
            return json.dumps(endpoints.get(model_id, {"data": {"endpoints": []}})).encode()
        if "shadeform" in url:
            return (FIXTURES / "shadeform.json").read_bytes()
        if "awsstatic" in url:
            return gzip.decompress((FIXTURES / "aws_us_east_1.json.gz").read_bytes())
        if "prices.azure.com" in url:
            return (FIXTURES / "azure.json").read_bytes()
        raise AssertionError(f"unexpected fetch {url}")
    return fetch


CONFIG = collect.CollectConfig(aws_regions=("US East (N. Virginia)",))


@pytest.fixture
def s(sessions):  # noqa: F811
    with sessions() as session:
        yield session


def test_refresh_snapshots_every_source_and_records_failures_and_skips(s, store):  # noqa: F811
    rows = pricing.refresh(s, store, fetch=fake_fetch(fail={"shadeform"}), config=CONFIG)
    status = {r.source: r.status for r in rows}
    assert status == {"litellm": "ok", "openrouter": "ok", "openrouter_endpoints": "ok", "shadeform": "failed",
                      "aws": "ok", "azure": "ok", "gcp": "skipped"}
    failed = next(r for r in rows if r.source == "shadeform")
    assert "connection refused" in failed.error and failed.key is None
    assert "ORBIS_GCP_API_KEY" in next(r for r in rows if r.source == "gcp").error
    ok = next(r for r in rows if r.source == "aws")
    assert ok.records == 11 and ok.parser_version == "aws-1" and store.exists(ok.key)
    assert ok.key == f"prices/aws/{ok.sha256}"


def test_refresh_refuses_unknown_sources(s, store):  # noqa: F811
    with pytest.raises(pricing.PricingError, match="unknown price source"):
        pricing.refresh(s, store, ["nope"], fetch=fake_fetch(), config=CONFIG)


def test_seeds_import_once_with_their_own_date(s, store):  # noqa: F811
    added = pricing.ensure_seeds(s, store)
    assert {r.source for r in added} >= {"seed:serverless_gpus", "seed:gcp_tpu", "seed:buy_quotes"}
    assert all(r.retrieved_at == datetime(2026, 10, 4, tzinfo=UTC) for r in added)
    assert pricing.ensure_seeds(s, store) == []  # idempotent


def test_pin_takes_the_latest_good_snapshot_of_each_source_and_load_is_reproducible(s, store):  # noqa: F811
    pricing.refresh(s, store, ["litellm", "aws"], fetch=fake_fetch(), config=CONFIG)
    later = pricing.refresh(s, store, ["aws", "shadeform"], fetch=fake_fetch(fail={"shadeform"}), config=CONFIG)
    pins = pricing.pin(s, store, [SnapshotKind.GPU_OFFERS])
    pinned_sources = {s.get(PriceSnapshot, uuid.UUID(p.split(":", 1)[1])).source for p in pins}
    assert pinned_sources == {"aws", "seed:serverless_gpus", "seed:gcp_tpu", "seed:buy_quotes"}  # no failed shadeform
    assert f"price:{later[0].id}" in pins  # the newer aws snapshot
    offers = pricing.load(s, store, pins + ["evidence:abc"], SnapshotKind.GPU_OFFERS)
    assert offers and all(isinstance(o, GpuOffer) for o in offers)
    assert {o.snapshot_id for o in offers} <= set(pins)
    assert offers == pricing.load(s, store, list(reversed(pins)), SnapshotKind.GPU_OFFERS)


def test_litellm_snapshots_serve_both_frontier_prices_and_managed_endpoints(s, store):  # noqa: F811
    pricing.refresh(s, store, ["litellm"], fetch=fake_fetch(), config=CONFIG)
    frontier = pricing.pin(s, store, [SnapshotKind.FRONTIER_PRICES])
    managed = pricing.pin(s, store, [SnapshotKind.MANAGED_ENDPOINTS])
    assert set(frontier) & set(managed)  # the same LiteLLM snapshot
    prices = pricing.load(s, store, frontier, SnapshotKind.FRONTIER_PRICES)
    endpoints = pricing.load(s, store, managed, SnapshotKind.MANAGED_ENDPOINTS)
    assert prices and all(isinstance(p, ModelPrice) for p in prices)
    assert endpoints and all(isinstance(e, EndpointOffer) for e in endpoints)


def test_load_refuses_a_snapshot_whose_bytes_changed(s, store):  # noqa: F811
    [row] = pricing.refresh(s, store, ["aws"], fetch=fake_fetch(), config=CONFIG)
    path = store._path(row.key)
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(pricing.PricingError, match="changed in the object store"):
        pricing.load(s, store, [f"price:{row.id}"], SnapshotKind.GPU_OFFERS)


def test_staleness():
    now = datetime(2026, 10, 20, tzinfo=UTC)
    assert pricing.is_stale(now - timedelta(days=8), now)
    assert not pricing.is_stale(now - timedelta(days=6), now)


def test_the_refresh_job_runs_in_the_worker(sessions, store, monkeypatch):  # noqa: F811
    monkeypatch.setitem(pricing._config, "collect", CONFIG)
    monkeypatch.setattr(collect, "default_fetch", fake_fetch())
    monkeypatch.setattr(pricing.refresh, "__defaults__", (None,), raising=False)
    with sessions() as session:
        job = jobs.enqueue(session, pricing.JOB, {"sources": ["aws"]})
        session.commit()
    original = pricing.refresh
    monkeypatch.setattr(pricing, "refresh", lambda session, store_, sources: original(
        session, store_, sources, fetch=fake_fetch(), config=CONFIG))
    assert jobs.Worker(sessions, store=store).run_one()
    with sessions() as session:
        done = session.get(Job, job.id)
        assert done.status.value == "succeeded", done.error
        assert done.result["snapshots"]["aws"] == {"status": "ok", "records": 11}
        assert session.scalars(select(PriceSnapshot).where(PriceSnapshot.source == "seed:gcp_tpu")).first()


def test_the_api_queues_a_refresh_and_lists_snapshots(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'orbis.db'}"
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    settings = Settings(database_url=url, object_store=str(tmp_path / "objects"), credential_keys=(KEY,),
                        session_secret="t", worker="off", auth="local")
    with TestClient(create_app(settings), base_url="http://127.0.0.1") as client:
        listed = client.get("/api/prices/snapshots").json()
        assert {s["source"] for s in listed["snapshots"]} >= {"seed:serverless_gpus", "seed:buy_quotes"}
        assert all(s["seed"] and s["status"] == "ok" for s in listed["snapshots"])
        assert "litellm" in listed["sources"] and listed["max_age_days"] == 7
        assert client.post("/api/prices/refresh", json={"sources": ["bogus"]}).status_code == 422
        queued = client.post("/api/prices/refresh", json={"sources": ["aws"]})
        assert queued.status_code == 202 and uuid.UUID(queued.json()["job_id"])
