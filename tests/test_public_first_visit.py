"""First visit with a cold backend: a valid retained snapshot is the first answer (A).

No database and no warehouse: the store and the repository are in-memory stand-ins.
"""

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.contracts.public import AggregateQuery, PageQuery
from app.core.config import Settings
from app.main import create_app
from tests.test_public_retained_snapshot import (
    RecordingStore,
    built_payload,
    make_frame,
    make_service,
)

# --- A: `prefer` answers from a valid retained snapshot, without a warehouse query -----


def test_prefer_serves_valid_retained_snapshot_without_warehouse_query():
    payload, _ = built_payload()
    service, repository, _ = make_service(RecordingStore(payload))
    summary = service.summary(prefer=True)
    page = service.page(PageQuery(), prefer=True)
    network = service.aggregate(AggregateQuery(), prefer=True)
    assert repository.population.call_count == 0
    assert summary.snapshot_state == page.snapshot_state == network.snapshot_state == "retained"
    assert summary.source_watermark == payload.build.source_watermark


def test_prefer_without_valid_retained_snapshot_is_a_normal_build():
    service, repository, _ = make_service(RecordingStore(None))
    summary = service.summary(prefer=True)
    assert repository.population.call_count == 1
    assert summary.snapshot_state == "available"


def test_prefer_returns_fresh_live_cache_before_the_retained_snapshot():
    store = RecordingStore()
    service, repository, _ = make_service(store)
    service.summary()  # organic build: live cache and a saved payload
    assert service.summary(prefer=True).snapshot_state == "available"
    assert repository.population.call_count == 1


def test_prefer_ignores_outdated_retained_snapshot():
    old = int((datetime.now(timezone.utc) - timedelta(hours=25)).timestamp())
    producer = RecordingStore()
    make_service(producer, frame=make_frame(feed=old))[0].summary()
    stale = producer.saved[-1][0]  # this stand-in stores anything; the real store would not
    service, repository, _ = make_service(RecordingStore(stale))
    assert service.summary(prefer=True).snapshot_state == "available"
    assert repository.population.call_count == 1


def test_prefer_is_ignored_for_queries_the_retained_snapshot_cannot_answer():
    payload, _ = built_payload()
    service, repository, _ = make_service(RecordingStore(payload))
    page = service.page(PageQuery(route="85"), prefer=True)
    aggregate = service.aggregate(AggregateQuery(route="85"), prefer=True)
    assert repository.population.call_count == 1  # one build, then the live cache
    assert page.snapshot_state == aggregate.snapshot_state == "available"


# --- HTTP boundary ---------------------------------------------------------------------


def _public_client(service):
    client = TestClient(create_app(Settings(_env_file=None, environment="test")))
    client.__enter__()
    client.app.state.public_population = service
    return client


def test_public_routes_accept_cache_prefer_and_reject_other_values():
    payload, _ = built_payload()
    service, repository, _ = make_service(RecordingStore(payload))
    client = _public_client(service)
    try:
        for path in (
            "/public/summary",
            "/public/predictions/current",
            "/public/predictions/current/aggregate",
        ):
            response = client.get(path, params={"cache": "prefer"})
            assert response.status_code == 200
            assert response.json()["snapshot_state"] == "retained"
            assert client.get(path, params={"cache": "maybe"}).status_code == 422
        assert repository.population.call_count == 0
        # /public/status keeps its no-parameter contract.
        assert client.get("/public/status", params={"cache": "prefer"}).status_code == 422
    finally:
        client.__exit__(None, None, None)
