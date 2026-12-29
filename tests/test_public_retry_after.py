"""Retry-After on the current-population routes: derived, bounded, CORS-readable."""

import threading
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient

from app.contracts.public import AggregateQuery, PageQuery
from app.core.config import Settings
from app.data.databricks_client import DataAccessError, QueryTimeoutError
from app.main import create_app
from app.services import public_population as module
from tests.test_public_pagination import population

ORIGIN = "https://frontend.example.org"


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def test_named_limits_keep_existing_values():
    assert module.REFRESH_BUDGET_SECONDS == 150
    assert module.FAILURE_COOLDOWN_SECONDS == 30


def test_idle_or_cached_service_gives_no_retry_after():
    service, _, _ = population()
    assert service.retry_after() is None
    service.summary()
    assert service.retry_after() is None


def test_cooldown_retry_after_counts_down_and_is_bounded():
    clock = Clock()
    service, _, repository = population()
    repository.population.side_effect = DataAccessError("PRIVATE")
    with patch.object(module.time, "monotonic", clock):
        with pytest.raises(DataAccessError):
            service.summary()
        assert service.retry_after() == 30
        clock.now += 12.2
        assert service.retry_after() == 18
        clock.now += 17.5
        assert service.retry_after() == 1
        clock.now += 0.4
        assert service.retry_after() is None
    repository.population.assert_called_once()


def test_refresh_in_progress_reports_remaining_budget_and_starts_no_second_refresh():
    clock = Clock()
    service, _, repository = population()
    entered, release = threading.Event(), threading.Event()
    frame = repository.population.return_value

    def slow_population():
        entered.set()
        assert release.wait(5)
        return frame

    repository.population.side_effect = slow_population
    with patch.object(module.time, "monotonic", clock):
        worker = threading.Thread(target=service.summary)
        worker.start()
        assert entered.wait(5)
        clock.now += 40.4
        assert service.retry_after() == 110
        with pytest.raises(DataAccessError):
            service.page(PageQuery())  # lock busy, no retained snapshot yet
        release.set()
        worker.join(5)
    assert service.retry_after() is None
    repository.population.assert_called_once()


def _client(service):
    cfg = Settings(_env_file=None, environment="test", cors_allowed_origins=[ORIGIN])
    client = TestClient(create_app(cfg))
    client.__enter__()
    client.app.state.public_population = service
    return client


@pytest.mark.parametrize(
    "path",
    [
        "/public/summary",
        "/public/status",
        "/public/predictions/current",
        "/public/predictions/current/aggregate",
    ],
)
@pytest.mark.parametrize(
    "error,code", [(DataAccessError("PRIVATE"), 503), (QueryTimeoutError("SECRET"), 504)]
)
def test_population_errors_carry_retry_after_readable_through_cors(path, error, code):
    service = Mock()
    for name in ("summary", "page", "aggregate"):
        getattr(service, name).side_effect = error
    service.retry_after.return_value = 27
    client = _client(service)
    try:
        response = client.get(path, headers={"Origin": ORIGIN})
    finally:
        client.__exit__(None, None, None)
    assert response.status_code == code
    assert response.headers["retry-after"] == "27"
    assert response.headers["access-control-allow-origin"] == ORIGIN
    exposed = response.headers["access-control-expose-headers"].lower()
    assert "retry-after" in exposed
    assert "PRIVATE" not in response.text and "SECRET" not in response.text


@pytest.mark.parametrize("value", [None, 0, -1, 151, 2.5, "12", True, Mock()])
def test_missing_or_invalid_service_value_sends_no_header(value):
    service = Mock()
    service.summary.side_effect = DataAccessError("PRIVATE")
    service.retry_after.return_value = value
    client = _client(service)
    try:
        response = client.get("/public/summary")
    finally:
        client.__exit__(None, None, None)
    assert response.status_code == 503 and "retry-after" not in response.headers


def test_failing_probe_or_missing_method_sends_no_header():
    service = Mock(spec=["summary"])
    service.summary.side_effect = DataAccessError("PRIVATE")
    client = _client(service)
    try:
        assert "retry-after" not in client.get("/public/summary").headers
        broken = Mock()
        broken.summary.side_effect = DataAccessError("PRIVATE")
        broken.retry_after.side_effect = RuntimeError("SECRET")
        client.app.state.public_population = broken
        response = client.get("/public/summary")
    finally:
        client.__exit__(None, None, None)
    assert response.status_code == 503 and "retry-after" not in response.headers
    assert "SECRET" not in response.text


def test_history_and_contract_errors_never_carry_retry_after():
    service = Mock()
    service.page.side_effect = ValueError("PRIVATE")
    service.retry_after.return_value = 27
    client = _client(service)
    try:
        assert "retry-after" not in client.get("/public/predictions/current").headers
        history = Mock()
        history.page.side_effect = DataAccessError("PRIVATE")
        history.retry_after.return_value = 27
        client.app.state.public_history = history
        response = client.get("/public/predictions/history")
    finally:
        client.__exit__(None, None, None)
    assert response.status_code == 503 and "retry-after" not in response.headers


# --- F01: automatic re-read after a browser timeout or a busy/cooldown 503 --------
# Offline reproduction of the five states the re-read can meet. `normal` is what a
# plain re-read would cost (for contrast); `cache_only` is what the client sends.


def _expire(service):
    service._expires = 0


@pytest.mark.parametrize("cache_only,extra_calls", [(False, 0), (True, 0)])
def test_case_build_in_progress(cache_only, extra_calls):
    clock = Clock()
    service, _, repository = population()
    entered, release = threading.Event(), threading.Event()
    frame = repository.population.return_value

    def slow():
        entered.set()
        assert release.wait(5)
        return frame

    repository.population.side_effect = slow
    with patch.object(module.time, "monotonic", clock):
        worker = threading.Thread(target=service.summary)
        worker.start()
        assert entered.wait(5)
        with pytest.raises(DataAccessError):
            service.summary(cache_only)
        release.set()
        worker.join(5)
    assert repository.population.call_count == 1 + extra_calls


@pytest.mark.parametrize("cache_only", [False, True])
def test_case_build_completed_cache_available(cache_only):
    service, _, repository = population()
    service.summary()
    assert service.summary(cache_only).snapshot_state == "available"
    assert service.page(PageQuery(), cache_only=cache_only).total == 101
    assert repository.population.call_count == 1


@pytest.mark.parametrize("cache_only", [False, True])
def test_case_build_failed_cooldown_active(cache_only):
    clock = Clock()
    service, _, repository = population()
    repository.population.side_effect = DataAccessError("PRIVATE")
    with patch.object(module.time, "monotonic", clock):
        with pytest.raises(DataAccessError):
            service.summary()
        clock.now += 29
        with pytest.raises(DataAccessError):
            service.summary(cache_only)
    assert repository.population.call_count == 1


@pytest.mark.parametrize("cache_only,expected_calls", [(False, 2), (True, 1)])
def test_case_build_failed_cooldown_expired(cache_only, expected_calls):
    clock = Clock()
    service, _, repository = population()
    repository.population.side_effect = DataAccessError("PRIVATE")
    with patch.object(module.time, "monotonic", clock):
        with pytest.raises(DataAccessError):
            service.summary()
        clock.now += 31
        with pytest.raises(DataAccessError):
            service.summary(cache_only)
    # A plain re-read would start a second warehouse query; cache-only never does.
    assert repository.population.call_count == expected_calls


@pytest.mark.parametrize("cache_only,expected_calls", [(False, 2), (True, 1)])
def test_case_cache_expired_serves_retained_without_query_when_cache_only(
    cache_only, expected_calls
):
    service, _, repository = population()
    service.summary()
    _expire(service)
    result = service.summary(cache_only)
    assert result.snapshot_state == ("retained" if cache_only else "available")
    if cache_only:
        page = service.page(PageQuery(), cache_only=True)
        assert page.snapshot_state == "retained" and len(page.items) == 20
        with pytest.raises(DataAccessError):
            service.page(PageQuery(page=2), cache_only=True)
        # Unfiltered network aggregate of the same build (M3-3 part B); filtered: 503.
        network = service.aggregate(AggregateQuery(), cache_only=True)
        assert network.snapshot_state == "retained" and network.total == result.scored_count
        with pytest.raises(DataAccessError):
            service.aggregate(AggregateQuery(route="557"), cache_only=True)
    assert repository.population.call_count == expected_calls


@pytest.mark.parametrize("cache_only,expected_calls", [(False, 1), (True, 0)])
def test_case_process_restarted(cache_only, expected_calls):
    service, _, repository = population()  # fresh process: no cache, no retained
    if cache_only:
        with pytest.raises(DataAccessError):
            service.summary(True)
    else:
        service.summary()
    assert repository.population.call_count == expected_calls


def _cache_client():
    service = Mock()
    service.retry_after.return_value = None
    client = _client(service)
    return client, service


@pytest.mark.parametrize(
    "path,method",
    [
        ("/public/summary?cache=only", "summary"),
        ("/public/predictions/current?cache=only", "page"),
        ("/public/predictions/current?page=1&page_size=20&cache=only", "page"),
        ("/public/predictions/current/aggregate?cache=only", "aggregate"),
    ],
)
def test_cache_only_parameter_reaches_the_service(path, method):
    client, service = _cache_client()
    try:
        getattr(service, method).side_effect = DataAccessError("PRIVATE")
        assert client.get(path).status_code == 503
    finally:
        client.__exit__(None, None, None)
    call = getattr(service, method).call_args
    assert call.kwargs.get("cache_only") is True or call.args[-1] is True
    if method == "page":
        assert call.args[0].model_dump() == PageQuery().model_dump()


@pytest.mark.parametrize(
    "path",
    [
        "/public/summary?cache=yes",
        "/public/summary?cache=only&cache=only",
        "/public/summary?other=1",
        "/public/status?cache=only",
        "/public/predictions/current?cache=",
        "/public/predictions/history?cache=only",
        "/public/predictions/history/aggregate?cache=only",
    ],
)
def test_cache_only_parameter_is_strict(path):
    client, service = _cache_client()
    try:
        response = client.get(path)
    finally:
        client.__exit__(None, None, None)
    assert response.status_code == 422
    service.summary.assert_not_called()
    service.page.assert_not_called()


def test_plain_reads_do_not_pass_cache_only():
    client, service = _cache_client()
    service.summary.side_effect = DataAccessError("PRIVATE")
    service.page.side_effect = DataAccessError("PRIVATE")
    try:
        client.get("/public/summary")
        client.get("/public/predictions/current")
    finally:
        client.__exit__(None, None, None)
    assert service.summary.call_args.args == () and service.summary.call_args.kwargs == {}
    assert "cache_only" not in service.page.call_args.kwargs


# --- Full App sequence after an automatic recovery (summary -> current -> aggregates) ---


def _app_with(service):
    client = _client(service)
    return client


def _recovered_state():
    """Build once, then cache expiry, a failed rebuild, and an expired cooldown."""
    clock = Clock()
    service, _, repository = population()
    with patch.object(module.time, "monotonic", clock):
        service.summary()
        _expire(service)
        repository.population.side_effect = DataAccessError("PRIVATE")
        # Failed rebuild: the retained snapshot answers and the cooldown starts.
        assert service.summary().snapshot_state == "retained"
        clock.now += 31  # cooldown expired
    repository.population.side_effect = None
    return service, repository, clock


def test_app_sequence_after_cache_only_recovery_starts_no_build():
    service, repository, clock = _recovered_state()
    calls = repository.population.call_count
    client = _app_with(service)
    try:
        with patch.object(module.time, "monotonic", clock):
            summary = client.get("/public/summary?cache=only")
            current = client.get(
                "/public/predictions/current?page=1&page_size=20&sort=risk_desc&cache=only"
            )
            network = client.get("/public/predictions/current/aggregate?cache=only")
            filtered = client.get("/public/predictions/current/aggregate?route=557&cache=only")
    finally:
        client.__exit__(None, None, None)
    assert summary.status_code == 200 and summary.json()["snapshot_state"] == "retained"
    assert current.status_code == 200 and current.json()["snapshot_state"] == "retained"
    # Same build: the page carries the summary's watermark and generation time.
    page = current.json()
    assert page["source_watermark"] == summary.json()["source_watermark"]
    assert page["population_summary"]["query_generated_at"] == summary.json()["query_generated_at"]
    assert len(page["items"]) == 20 and page["total"] == 101
    # Network aggregate computed at build time from the full population (never from
    # the 20 retained rows), same build identity; filtered aggregates: a fast 503.
    assert network.status_code == 200 and network.json()["snapshot_state"] == "retained"
    assert network.json()["source_watermark"] == summary.json()["source_watermark"]
    assert network.json()["query_generated_at"] == summary.json()["query_generated_at"]
    assert network.json()["total"] == 101
    assert filtered.status_code == 503
    assert repository.population.call_count == calls


def test_plain_dependent_reads_after_recovery_would_start_a_build():
    """Why the client must propagate cache-only to the reads that follow a recovery."""
    service, repository, clock = _recovered_state()
    calls = repository.population.call_count
    client = _app_with(service)
    try:
        with patch.object(module.time, "monotonic", clock):
            assert client.get("/public/summary?cache=only").json()["snapshot_state"] == "retained"
            client.get("/public/predictions/current?page=1&page_size=20&sort=risk_desc")
    finally:
        client.__exit__(None, None, None)
    assert repository.population.call_count == calls + 1


def test_organic_sequence_on_a_warm_cache_starts_no_extra_build():
    service, _, repository = population()
    client = _app_with(service)
    try:
        client.get("/public/summary")
        client.get("/public/predictions/current?page=1&page_size=20&sort=risk_desc")
        client.get("/public/predictions/current/aggregate")
    finally:
        client.__exit__(None, None, None)
    repository.population.assert_called_once()


def test_idle_cache_only_miss_is_a_recognisable_application_503():
    """Issue #106: the browser treats a 503 as "backend idle" only with this exact detail,
    CORS headers and no Retry-After. A proxy error page has neither CORS nor this body."""
    service, _, repository = population()  # fresh process: no cache, no retained, idle
    client = _client(service)
    try:
        response = client.get("/public/summary?cache=only", headers={"Origin": ORIGIN})
    finally:
        client.__exit__(None, None, None)
    assert response.status_code == 503
    assert response.json() == {"detail": "Current scoring summary temporarily unavailable"}
    assert "retry-after" not in response.headers
    assert response.headers["access-control-allow-origin"] == ORIGIN
    repository.population.assert_not_called()
