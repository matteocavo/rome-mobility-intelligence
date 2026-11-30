"""GTFS-RT vehicles: local fixtures only; the provider is never contacted."""

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient
from google.transit import gtfs_realtime_pb2

from app.core.config import Settings
from app.main import create_app
from app.services.realtime_vehicles import (
    FeedError,
    RealtimeDisabled,
    RealtimeUnavailable,
    RealtimeVehicleService,
    parse_feed,
)

URL = "https://romamobilita.it/sites/default/files/feed.pb"


def feed(vehicles=((1, "64", 41.9, 12.5),), timestamp=1_800_000_000, version="2.0"):
    message = gtfs_realtime_pb2.FeedMessage()
    message.header.gtfs_realtime_version = version
    message.header.timestamp = timestamp
    for ident, route, lat, lon in vehicles:
        entity = message.entity.add()
        entity.id = str(ident)
        v = entity.vehicle
        v.vehicle.id = f"bus{ident}"
        v.trip.route_id = route
        v.trip.trip_id = f"t{ident}"
        v.trip.direction_id = 1
        v.position.latitude, v.position.longitude = lat, lon
        v.position.bearing, v.position.speed = 90, 5
        v.timestamp = timestamp
    return message.SerializeToString()


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def make(handler, **kwargs):
    cfg = Settings(_env_file=None, environment="test", **kwargs)
    clock = Clock()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    cfg.realtime_vehicle_positions_url = URL
    service = RealtimeVehicleService(
        cfg, client, clock=lambda: 1_800_000_030 + clock.now - 1000, monotonic=clock
    )
    return service, clock


def run(coro):
    return asyncio.run(coro)


def test_parse_valid_and_filters_invalid_coordinates():
    vehicles, ts = parse_feed(feed([(1, "64", 41.9, 12.5), (2, "64", 0, 0)]), 10)
    assert [v.id for v in vehicles] == ["bus1"] and ts == 1_800_000_000
    assert vehicles[0].direction_id == 1


def test_parse_rejects_garbage_bad_version_and_all_invalid():
    for payload in (b"\xff\xfenot protobuf", feed(version="9"), feed([(1, "1", 0, 0)])):
        with pytest.raises(FeedError):
            parse_feed(payload, 10)


def test_parse_caps_vehicle_count():
    vehicles, _ = parse_feed(feed([(i, "1", 41.9, 12.5) for i in range(20)]), 5)
    assert len(vehicles) == 5


def test_ttl_cache_single_flight_and_route_filter():
    calls = []

    async def handler(request):
        calls.append(1)
        await asyncio.sleep(0.05)
        return httpx.Response(200, content=feed([(1, "64", 41.9, 12.5), (2, "H", 41.8, 12.4)]))

    service, clock = make(handler)

    async def scenario():
        results = await asyncio.gather(*(service.vehicles() for _ in range(10)))
        assert len(calls) == 1 and all(r.total_vehicles == 2 for r in results)
        clock.now += 59
        await service.vehicles()
        assert len(calls) == 1
        clock.now += 2
        only = await service.vehicles("H")
        assert len(calls) == 2 and only.returned_vehicles == 1 and only.route_ids == ["64", "H"]

    run(scenario())


def test_no_request_without_users_and_status_never_fetches():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, content=feed())

    service, clock = make(handler)
    assert service.status().state == "idle"
    clock.now += 3600
    assert service.status().state == "idle" and calls == []


def test_redirect_followed_and_foreign_host_rejected():
    def handler(request):
        if request.url.path == "/start":
            return httpx.Response(301, headers={"location": "https://romamobilita.it/wp/feed.pb"})
        return httpx.Response(200, content=feed())

    service, _ = make(handler)
    service.cfg.realtime_vehicle_positions_url = "https://romamobilita.it/start"
    assert run(service.vehicles()).total_vehicles == 1

    def evil(request):
        return httpx.Response(200, content=feed())

    service, _ = make(evil)
    service.cfg.realtime_vehicle_positions_url = "https://evil.example/feed.pb"
    with pytest.raises(RealtimeUnavailable):
        run(service.vehicles())


def test_size_limit_enforced():
    service, _ = make(lambda r: httpx.Response(200, content=b"x" * 5000), realtime_max_bytes=1024)
    with pytest.raises(RealtimeUnavailable):
        run(service.vehicles())


def test_stale_fallback_backoff_and_recovery():
    state = {"ok": True, "calls": 0}

    def handler(request):
        state["calls"] += 1
        return httpx.Response(200, content=feed()) if state["ok"] else httpx.Response(503)

    service, clock = make(
        handler, realtime_backoff_base_seconds=15, realtime_backoff_max_seconds=60
    )

    async def scenario():
        assert (await service.vehicles()).state == "fresh"
        state["ok"] = False
        clock.now += 61
        stale = await service.vehicles()
        assert stale.stale and stale.state == "stale" and state["calls"] == 2
        assert service.status().state == "stale" and service.status().retry_in_seconds == 15
        clock.now += 5
        await service.vehicles()
        assert state["calls"] == 2  # still backing off: no provider request
        clock.now += 11
        await service.vehicles()
        assert state["calls"] == 3 and service.failures == 2  # backoff doubles to 30
        assert service.status().retry_in_seconds == 30
        state["ok"] = True
        clock.now += 31
        recovered = await service.vehicles()
        assert recovered.state == "fresh" and service.failures == 0

    run(scenario())


def test_stale_snapshot_expires_and_first_failure_is_unavailable():
    service, clock = make(lambda r: httpx.Response(500))
    with pytest.raises(RealtimeUnavailable):
        run(service.vehicles())
    assert service.status().state == "unavailable"

    ok = {"v": True}
    service, clock = make(
        lambda r: httpx.Response(200, content=feed()) if ok["v"] else httpx.Response(500),
        realtime_max_stale_seconds=120,
    )
    run(service.vehicles())
    ok["v"] = False
    clock.now += 200
    with pytest.raises(RealtimeUnavailable):
        run(service.vehicles())


def test_kill_switch_makes_no_provider_request():
    calls = []
    service, _ = make(
        lambda r: calls.append(1) or httpx.Response(200, content=feed()), realtime_enabled=False
    )
    with pytest.raises(RealtimeDisabled):
        run(service.vehicles())
    assert calls == [] and service.status().state == "disabled"


def test_old_feed_timestamp_is_marked_stale_even_when_just_fetched():
    service, _ = make(lambda r: httpx.Response(200, content=feed(timestamp=1_800_000_030 - 900)))
    result = run(service.vehicles())
    assert result.stale and result.age_seconds >= 900


def api(handler, **kwargs):
    cfg = Settings(_env_file=None, environment="test", **kwargs)
    app = create_app(cfg)
    client = TestClient(app)
    return app, client


def test_api_contract_limits_and_attribution():
    app, client = api(None)
    with client:
        service, _ = make(lambda r: httpx.Response(200, content=feed()))
        app.state.realtime = service
        body = client.get("/public/realtime/vehicles")
        assert body.status_code == 200
        data = body.json()
        assert data["attribution"] == "Roma Servizi per la Mobilità"
        assert "informativo" in data["disclaimer"] and data["vehicles"][0]["route_id"] == "64"
        assert data["source_kind"] == "gtfs-realtime-vehicle-positions"
        assert client.get("/public/realtime/vehicles?route_id=64").json()["returned_vehicles"] == 1
        assert (
            client.get("/public/realtime/vehicles?route_id=nope").json()["returned_vehicles"] == 0
        )
        for bad in ("?x=1", "?route_id=a&route_id=b", "?route_id=a%20b", "?route_id=" + "9" * 40):
            assert client.get("/public/realtime/vehicles" + bad).status_code == 422
        assert client.get("/public/realtime/status").json()["state"] == "fresh"
        assert client.get("/public/realtime/status?x=1").status_code == 422
        assert client.get("/public/realtime/vehicles").headers["cache-control"] == "no-store"


def test_api_unavailable_and_disabled_are_503_without_provider():
    app, client = api(None, realtime_enabled=False)
    with client:
        assert client.get("/public/realtime/vehicles").status_code == 503
        assert client.get("/public/realtime/status").json()["state"] == "disabled"
    app, client = api(None)
    with client:
        service, _ = make(lambda r: httpx.Response(500))
        app.state.realtime = service
        assert client.get("/public/realtime/vehicles").status_code == 503


def test_realtime_routes_use_public_rate_limit():
    app, client = api(None, rate_limit_public=2)
    with client:
        service, _ = make(lambda r: httpx.Response(200, content=feed()))
        app.state.realtime = service
        codes = [client.get("/public/realtime/status").status_code for _ in range(3)]
        assert codes == [200, 200, 429]
