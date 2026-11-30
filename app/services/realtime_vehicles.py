"""On-demand GTFS-Realtime Vehicle Positions: TTL cache, single-flight, backoff, stale fallback.

No background task: the provider is contacted only while a user request needs fresh data.
"""

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

from app.contracts.realtime import RealtimeStatus, RealtimeVehicle, RealtimeVehicles

logger = logging.getLogger(__name__)
# Loose Rome-area box: drops 0,0 / corrupt coordinates without hiding the metropolitan network.
LAT_RANGE, LON_RANGE = (41.0, 42.8), (11.5, 13.3)


class RealtimeDisabled(Exception):
    pass


class RealtimeUnavailable(Exception):
    pass


class FeedError(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    vehicles: tuple[RealtimeVehicle, ...]
    fetched_at: float  # wall clock
    fetched_mono: float
    feed_timestamp: float | None


def _dt(value):
    return datetime.fromtimestamp(value, tz=timezone.utc) if value else None


def parse_feed(payload: bytes, max_vehicles: int):
    from google.transit import gtfs_realtime_pb2

    feed = gtfs_realtime_pb2.FeedMessage()
    try:
        feed.ParseFromString(payload)
    except Exception:
        raise FeedError("invalid protobuf") from None
    if feed.header.gtfs_realtime_version not in {"1.0", "2.0"}:
        raise FeedError("unsupported GTFS-Realtime version")
    vehicles = []
    for entity in feed.entity:
        if not entity.HasField("vehicle") or not entity.vehicle.HasField("position"):
            continue
        v = entity.vehicle
        lat, lon = v.position.latitude, v.position.longitude
        if not (LAT_RANGE[0] <= lat <= LAT_RANGE[1] and LON_RANGE[0] <= lon <= LON_RANGE[1]):
            continue
        trip = v.trip if v.HasField("trip") else None
        direction = (
            trip.direction_id if trip is not None and trip.HasField("direction_id") else None
        )
        vehicles.append(
            RealtimeVehicle(
                id=(v.vehicle.id or entity.id)[:64],
                route_id=(trip.route_id[:32] or None) if trip is not None else None,
                trip_id=(trip.trip_id[:64] or None) if trip is not None else None,
                direction_id=direction if direction in (0, 1) else None,
                lat=lat,
                lon=lon,
                bearing=v.position.bearing
                if v.position.HasField("bearing") and 0 <= v.position.bearing <= 360
                else None,
                speed_mps=v.position.speed
                if v.position.HasField("speed") and 0 <= v.position.speed <= 100
                else None,
                stop_id=(v.stop_id[:32] or None) if v.HasField("stop_id") else None,
                timestamp=_dt(v.timestamp) if v.HasField("timestamp") else None,
            )
        )
        if len(vehicles) >= max_vehicles:
            break
    if not vehicles and len(feed.entity) > 0:
        raise FeedError("no valid vehicle positions")
    return tuple(vehicles), (feed.header.timestamp or None)


class RealtimeVehicleService:
    def __init__(self, cfg, client=None, clock=time.time, monotonic=time.monotonic):
        self.cfg, self.clock, self.mono = cfg, clock, monotonic
        self._client = client
        self._lock = asyncio.Lock()
        self.snapshot: Snapshot | None = None
        self.failures = 0
        self.retry_at = 0.0
        self.attempts = 0

    def _http(self):
        if self._client is None:
            c = self.cfg
            self._client = httpx.AsyncClient(
                follow_redirects=True,
                max_redirects=3,
                timeout=httpx.Timeout(
                    c.realtime_read_timeout_seconds,
                    connect=c.realtime_connect_timeout_seconds,
                ),
                headers={"User-Agent": "rome-mobility-intelligence/realtime", "Accept": "*/*"},
            )
        return self._client

    async def aclose(self):
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _age(self, snap):
        return max(0, int(self.mono() - snap.fetched_mono))

    async def _download(self) -> bytes:
        c = self.cfg
        async with self._http().stream("GET", c.realtime_vehicle_positions_url) as response:
            host = urlsplit(str(response.url))
            if host.scheme != "https" or host.hostname not in c.realtime_allowed_hosts:
                raise FeedError("unexpected host")
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > c.realtime_max_bytes:
                    raise FeedError("feed too large")
            return bytes(body)

    async def _refresh(self):
        c = self.cfg
        self.attempts += 1
        try:
            payload = await self._download()
            vehicles, ts = await asyncio.to_thread(parse_feed, payload, c.realtime_max_vehicles)
        except Exception as error:
            self.failures += 1
            delay = min(
                c.realtime_backoff_max_seconds,
                c.realtime_backoff_base_seconds * 2 ** (self.failures - 1),
            )
            self.retry_at = self.mono() + delay
            logger.warning(
                "realtime_refresh_failed kind=%s failures=%d", type(error).__name__, self.failures
            )
            return
        self.failures, self.retry_at = 0, 0.0
        self.snapshot = Snapshot(vehicles, self.clock(), self.mono(), ts)

    def _fresh(self, snap):
        return snap is not None and self._age(snap) < self.cfg.realtime_ttl_seconds

    async def vehicles(self, route_id: str | None = None) -> RealtimeVehicles:
        if not self.cfg.realtime_enabled:
            raise RealtimeDisabled
        if not self._fresh(self.snapshot):
            async with self._lock:  # single-flight: waiters reuse the leader's result
                if not self._fresh(self.snapshot) and self.mono() >= self.retry_at:
                    await self._refresh()
        snap = self.snapshot
        if snap is None or self._age(snap) > self.cfg.realtime_max_stale_seconds:
            raise RealtimeUnavailable
        return self._response(snap, route_id)

    def _response(self, snap, route_id):
        age = self._age(snap)
        feed_age = (self.clock() - snap.feed_timestamp) if snap.feed_timestamp else age
        stale = (
            age >= self.cfg.realtime_ttl_seconds or feed_age > self.cfg.realtime_feed_stale_seconds
        )
        chosen = [v for v in snap.vehicles if route_id is None or v.route_id == route_id]
        routes = sorted({v.route_id for v in snap.vehicles if v.route_id})[:1000]
        return RealtimeVehicles(
            state="stale" if stale else "fresh",
            stale=stale,
            fetched_at=_dt(snap.fetched_at),
            feed_timestamp=_dt(snap.feed_timestamp),
            age_seconds=max(0, int(max(age, feed_age))),
            total_vehicles=len(snap.vehicles),
            returned_vehicles=len(chosen),
            route_ids=routes,
            vehicles=chosen,
        )

    def status(self) -> RealtimeStatus:
        """Never contacts the provider."""
        snap, c = self.snapshot, self.cfg
        retry = max(0, int(self.retry_at - self.mono())) if self.retry_at else 0
        if not c.realtime_enabled:
            state = "disabled"
        elif snap is None:
            state = "unavailable" if self.failures else "idle"
        elif self._age(snap) > c.realtime_max_stale_seconds:
            state = "unavailable"
        else:
            state = "fresh" if self._fresh(snap) and not self.failures else "stale"
        return RealtimeStatus(
            state=state,
            enabled=c.realtime_enabled,
            ttl_seconds=c.realtime_ttl_seconds,
            last_success_at=_dt(snap.fetched_at) if snap else None,
            feed_timestamp=_dt(snap.feed_timestamp) if snap else None,
            age_seconds=self._age(snap) if snap else None,
            vehicle_count=len(snap.vehicles) if snap else 0,
            consecutive_failures=self.failures,
            retry_in_seconds=retry,
        )
