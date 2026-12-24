"""B1: retained snapshot refreshed by the service after a Persist cycle (issue #106).

No database and no warehouse: the store and the repository are in-memory stand-ins.
"""

from unittest.mock import Mock

import pytest

from app.data.databricks_client import (
    DataAccessError,
    DataQuotaExhaustedError,
    QueryTimeoutError,
)
from tests.test_inference_api import api as api  # noqa: F401
from tests.test_public_retained_snapshot import RecordingStore, built_payload, make_service


class EnabledStore(RecordingStore):
    enabled = True


# --- B1: service-triggered refresh after a Persist cycle ------------------------------


def test_refresh_rebuilds_ignoring_the_in_memory_cache_and_saves():
    store = EnabledStore()
    service, repository, _ = make_service(store)
    service.summary()
    outcome, watermark = service.refresh_retained()
    assert outcome == "written"
    assert repository.population.call_count == 2  # the 300 s cache was bypassed
    assert watermark == store.saved[-1][0].build.source_watermark
    assert not service._lock.locked()


def test_refresh_is_disabled_without_a_configured_store():
    service, repository, _ = make_service(RecordingStore())  # no `enabled`
    assert service.refresh_retained() == ("disabled", None)
    assert repository.population.call_count == 0


def test_refresh_never_runs_concurrently_with_another_build():
    service, repository, _ = make_service(EnabledStore())
    service._lock.acquire()
    try:
        assert service.refresh_retained() == ("busy", None)
    finally:
        service._lock.release()
    assert repository.population.call_count == 0


def test_refresh_failure_propagates_without_retry_and_sets_cooldown():
    service, repository, _ = make_service(EnabledStore(None))
    repository.population.side_effect = DataAccessError("boom")
    with pytest.raises(DataAccessError):
        service.refresh_retained()
    assert repository.population.call_count == 1
    assert service.retry_after() is not None  # existing 30 s cooldown applies


def test_refresh_with_failed_build_and_valid_fallback_reports_not_built():
    payload, _ = built_payload()
    store = EnabledStore(payload)
    service, repository, _ = make_service(store)
    repository.population.side_effect = DataAccessError("boom")
    outcome, watermark = service.refresh_retained()
    assert outcome == "not_built" and watermark == payload.build.source_watermark


@pytest.fixture
def service_client(api):
    service, repository, _ = make_service(EnabledStore())
    api.app.state.public_population = service
    return api, repository


def test_refresh_endpoint_requires_the_service_key(service_client):
    api, repository = service_client
    response = api.post("/predictions/current/retained-snapshot", headers={"X-RMI-Service-Key": ""})
    assert response.status_code == 401
    assert repository.population.call_count == 0


def test_refresh_endpoint_returns_only_a_fixed_outcome(service_client):
    api, repository = service_client
    response = api.post("/predictions/current/retained-snapshot")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"outcome", "source_watermark", "duration_ms"}
    assert body["outcome"] == "written" and repository.population.call_count == 1
    assert api.post("/predictions/current/retained-snapshot?x=1").status_code == 422
    assert api.post("/predictions/current/retained-snapshot", content=b"{}").status_code == 422


@pytest.mark.parametrize(
    "error,status,code",
    [
        (DataAccessError("PRIVATE"), 503, "databricks_unavailable"),
        (QueryTimeoutError("PRIVATE"), 504, "databricks_query_timeout"),
        (DataQuotaExhaustedError("PRIVATE"), 503, DataQuotaExhaustedError.error_code),
    ],
)
def test_refresh_endpoint_maps_failures_to_fixed_error_codes(service_client, error, status, code):
    api, _ = service_client
    api.app.state.public_population.refresh_retained = Mock(side_effect=error)
    response = api.post("/predictions/current/retained-snapshot")
    assert response.status_code == status
    assert response.json()["detail"]["error_code"] == code
    assert "PRIVATE" not in response.text
