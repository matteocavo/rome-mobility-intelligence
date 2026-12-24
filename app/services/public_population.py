"""Bounded whole-current-population inference/cache, with page operations after global filters."""

import hashlib
import heapq
import logging
import math
import time
from bisect import bisect_right
from collections import namedtuple
from datetime import datetime, timezone
from threading import Lock

import numpy as np
import pandas as pd

from app.contracts.operational_ml import FEATURES
from app.contracts.public import (
    BIN_EDGES,
    PageQuery,
    PredictionAggregate,
    PublicPrediction,
    page_response,
    probability_bins,
)
from app.contracts.retained_snapshot import (
    MAX_ROWS,
    PAYLOAD_VERSION,
    RetainedBuild,
    RetainedSnapshotPayload,
)
from app.core.memory_usage import log_memory, reclaim_unused_memory
from app.data.databricks_client import DataAccessError
from app.services.public_summary import NetworkSummary, RouteRisk

# Immutable tuple storage has no per-row dict/fields-set. Pydantic validation still
# covers every source row; only the selected <=50 rows become response models.
PublicRow = namedtuple("PublicRow", PublicPrediction.model_fields)
# `aggregate`: unfiltered network aggregate computed from the full population of the
# same build (never recomputed from the twenty retained rows); None when unknown.
RetainedSnapshot = namedtuple(
    "RetainedSnapshot", "rows summary expires aggregate", defaults=(None,)
)
logger = logging.getLogger(__name__)
# Existing serving limits, named so Retry-After derives from them (values unchanged).
REFRESH_BUDGET_SECONDS = 150
FAILURE_COOLDOWN_SECONDS = 30


def row_matcher(query):
    text_query = query.query.casefold()

    def matches(entry):
        item, text = entry
        probability = item.major_delay_probability
        return (
            (not query.route or item.route_id == query.route)
            and (not query.stop or item.stop_id == query.stop)
            and (not text_query or text_query in text)
            and (query.mode == "all" or item.route_type == (3 if query.mode == "bus" else 0))
            and (
                query.risk_class == "all"
                or query.risk_class == "major"
                and item.predicted_major_delay
                or query.risk_class == "moderate"
                and not item.predicted_major_delay
                and probability >= 0.2
                or query.risk_class == "regular"
                and not item.predicted_major_delay
                and probability < 0.2
            )
        )

    return matches


def model_identity(model):
    """Identity a persisted snapshot must match: manifest digest, contract, threshold."""
    if model is None:
        return {}
    return {
        "model_version": getattr(model, "model_version", None),
        "feature_contract_hash": getattr(
            getattr(model, "metadata", None), "feature_contract_hash", None
        ),
        "threshold": getattr(model, "threshold", None),
    }


def network_aggregate(rows, summary, metadata, generated_at):
    """Unfiltered aggregate over the full population of one build."""
    return compute_aggregate(rows, summary, lambda entry: True, metadata, generated_at)


def compute_aggregate(rows, summary, matches, metadata, generated_at):
    counts, total, major, observed, top = [0] * 10, 0, 0, 0, None
    probability_sum = 0.0
    for entry in rows:
        if not matches(entry):
            continue
        item = entry[0]
        total += 1
        major += int(item.predicted_major_delay)
        probability_sum += item.major_delay_probability
        counts[bisect_right(BIN_EDGES, item.major_delay_probability)] += 1
        delay = item.observed_current_delay_seconds
        if delay is not None:
            observed += 1
            top = delay if top is None else max(top, delay)
    return PredictionAggregate(
        **metadata,
        coverage="current_scoring_population",
        total=total,
        major_count=major,
        observed_delay_count=observed,
        average_probability=probability_sum / total if total else None,
        max_observed_delay_seconds=top,
        probability_bins=probability_bins(counts),
        source_watermark=summary.source_watermark,
        query_generated_at=generated_at,
    )


class PublicPopulation:
    def __init__(self, repository, model_getter, geography, *, test_mode=False, store=None):
        self.repository, self.model_getter, self.geography = repository, model_getter, geography
        self.test_mode = test_mode
        # Optional persistent store of the last valid retained snapshot (M3-3 part B).
        # Read only on the error, cooldown, concurrent-refresh and cache-only paths
        # (D1-a); written only after an organic build. Never a reason to refresh.
        self.store = store
        self._lock, self._expires, self._failed_until = Lock(), 0, 0
        self._refresh_started = None
        self._rows, self._summary = [], None
        self._snapshot = None
        self._network_aggregate = None
        self._retained_cache = None
        self._last_save_outcome = None

    def _retained(self, snapshot=None):
        snapshot = snapshot if snapshot is not None else self._retained_cache
        if snapshot is None:
            return None
        watermark = snapshot[1].source_watermark
        if (
            watermark is None
            or not 0 <= (datetime.now(timezone.utc) - watermark).total_seconds() <= 86400
        ):
            return None
        if isinstance(snapshot, RetainedSnapshot):
            return snapshot
        aggregate = self._network_aggregate
        if aggregate is not None and (
            aggregate.source_watermark != watermark
            or aggregate.query_generated_at != snapshot[1].query_generated_at
        ):
            aggregate = None
        # At most twenty existing immutable public rows; never retain a second
        # complete population, feature frame or filter/search index.
        rows = heapq.nsmallest(
            20,
            (entry[0] for entry in snapshot[0]),
            key=lambda row: (-row.major_delay_probability, row.observation_id),
        )
        return RetainedSnapshot(rows, snapshot[1], snapshot[2], aggregate)

    def _persisted(self):
        """Last valid persisted snapshot, validated fail-closed, or None. Never raises."""
        if self.store is None:
            return None
        try:
            payload = self.store.load(model_identity(self.model_getter()))
        except Exception:
            return None
        if payload is None:
            return None
        rows = [
            PublicRow(*(getattr(row, field) for field in PublicRow._fields)) for row in payload.rows
        ]
        retained = self._retained(
            RetainedSnapshot(rows, payload.summary, 0, payload.network_aggregate)
        )
        if retained is not None and self._retained_cache is None:
            self._retained_cache = retained
        return retained

    def _fallback(self, cached):
        retained = self._retained(cached)
        return retained if retained is not None else self._persisted()

    def _save(self, payload, identity):
        try:
            outcome = self.store.save(payload, identity)
        except Exception:
            outcome = "failed"
        self._last_save_outcome = outcome
        logger.info("public_population_persist outcome=%s", outcome)

    def refresh_retained(self):
        """Service-triggered rebuild after a Persist cycle (B1). Returns (outcome, watermark).

        One normal build of the latest feed, ignoring the 300 s in-memory cache so the
        snapshot follows the feed the Persist cycle just read. Never runs concurrently
        with another build and never retries: the caller treats any outcome as final.
        """
        if self.store is None or not getattr(self.store, "enabled", False):
            return "disabled", None
        if self._lock.locked():
            return "busy", None
        self._last_save_outcome = None
        snapshot = self._ensure(force=True)
        watermark = snapshot[1].source_watermark if snapshot[1] is not None else None
        if isinstance(snapshot, RetainedSnapshot):
            # Lost the lock race or the build failed and the fallback answered.
            return "not_built", watermark
        if snapshot[1].status == "no_data":
            return "no_data", None
        return self._last_save_outcome or "not_saved", watermark

    def _metadata(self, snapshot):
        return {
            "snapshot_state": "retained" if isinstance(snapshot, RetainedSnapshot) else "available"
        }

    def _ensure(self, cache_only=False, *, prefer=False, force=False):
        cached = self._snapshot
        if not force and cached is not None and time.monotonic() < min(self._expires, cached[2]):
            return cached
        # prefer: a first browser read (`cache=prefer`). A valid retained snapshot is
        # the immediate answer, so the first visitor never waits for the warehouse;
        # the client then asks for live data with a normal read. Without a valid
        # retained snapshot it behaves exactly like a normal read.
        if prefer and not cache_only:
            retained = self._fallback(cached)
            if retained is not None:
                return retained
        # cache_only: an automatic client re-read. It may return the in-memory cache or
        # the retained snapshot, but never starts a refresh, so it cannot cause a query.
        if (
            cache_only
            or time.monotonic() < self._failed_until
            or not self._lock.acquire(blocking=False)
        ):
            retained = self._fallback(cached)
            if retained is not None:
                return retained
            raise DataAccessError("Current population temporarily unavailable")
        to_save = None
        try:
            cached = self._snapshot
            if (
                not force
                and cached is not None
                and time.monotonic() < min(self._expires, cached[2])
            ):
                return cached
            self._refresh_started = time.monotonic()
            model = self.model_getter()
            if model is None or (model.metadata.synthetic and not self.test_mode):
                raise DataAccessError("Operational model unavailable")
            self._retained_cache = self._retained(cached)
            self._rows, self._summary, self._snapshot = [], None, None
            self._network_aggregate = None
            cached = None
            # Release the full population before loading its replacement. Retained
            # reads are explicitly restricted to summary and the default first page.
            reclaim_unused_memory()
            started = time.monotonic()
            source_started = time.perf_counter()
            log_memory("source_start")
            frame = self.repository.population()
            log_memory("source_ready")
            logger.info(
                "public_population_source rows=%d dataframe_bytes=%d duration_ms=%d",
                len(frame),
                int(frame.memory_usage(deep=True).sum()) if not frame.empty else 0,
                round((time.perf_counter() - source_started) * 1000),
            )
            if frame.empty:
                now = datetime.now(timezone.utc)
                self._summary = NetworkSummary(
                    status="no_data",
                    query_generated_at=now,
                    source_watermark=None,
                    source_age_seconds=None,
                    scored_count=0,
                    route_count=0,
                    observed_delay_count=0,
                    median_observed_delay_seconds=None,
                    p90_observed_delay_seconds=None,
                    major_delay_count=0,
                    major_delay_rate=None,
                    risk_status="no_current_observations",
                    observed_delay_distribution=dict(
                        early=0, minor=0, moderate=0, major=0, critical=0
                    ),
                )
                self._expires = time.monotonic() + 300
                self._snapshot = (self._rows, self._summary, self._expires)
                self._retained_cache = None
                return self._snapshot
            # Inference uses only the reviewed, fixed current-source feature contract.
            values = np.empty(len(frame), dtype=np.float64)
            inference_started = time.perf_counter()
            for start in range(0, len(frame), 1024):
                end = min(start + 1024, len(frame))
                values[start:end] = model.predict_proba(
                    frame.iloc[start:end].loc[:, list(FEATURES)]
                )
            if len(values) != len(frame) or not np.isfinite(values).all():
                raise ValueError("Invalid current population probabilities")
            log_memory("inference_ready")
            logger.info(
                "public_population_inference rows=%d duration_ms=%d",
                len(values),
                round((time.perf_counter() - inference_started) * 1000),
            )
            # Inference/contract audit are complete; do not retain 47 features and
            # repeated lineage columns while building the public population.
            context = [
                "entity_id",
                "route_id",
                "route_type",
                "stop_id",
                "stop_sequence",
                "target_next_stop_id",
                "trip_id",
                "vehicle_id",
                "current_arrival_delay_seconds",
                "feed_timestamp",
            ]
            frame = frame.loc[:, [name for name in context if name in frame.columns]]
            now = datetime.now(timezone.utc)
            watermark = datetime.fromtimestamp(int(frame.feed_timestamp.iloc[0]), timezone.utc)
            cache_started = time.perf_counter()
            result = []
            columns = list(frame.columns)
            for index, values_row in enumerate(frame.itertuples(index=False, name=None)):
                row = dict(zip(columns, values_row, strict=True))
                stop = self.geography.stops.get(str(row["stop_id"]), {})
                probability = float(values[index])
                observed = row["current_arrival_delay_seconds"]
                observed = None if pd.isna(observed) else float(observed)
                route = getattr(self.geography, "routes", {}).get(str(row.get("route_id")), {})
                route_type = route.get("route_type", row.get("route_type"))
                route_type = None if pd.isna(route_type) else int(route_type)
                grain = (row["entity_id"], row["trip_id"], row["stop_sequence"], row["stop_id"])
                item = PublicPrediction(
                    observation_id=hashlib.sha256(str((watermark, grain)).encode()).hexdigest()[
                        :24
                    ],
                    route_id=str(row["route_id"]) if pd.notna(row["route_id"]) else None,
                    stop_id=str(row["stop_id"]),
                    stop_sequence=int(row["stop_sequence"]),
                    target_next_stop_id=(
                        str(row["target_next_stop_id"])
                        if pd.notna(row["target_next_stop_id"])
                        else None
                    ),
                    trip_id=str(row["trip_id"]),
                    vehicle_id=str(row["vehicle_id"]) if pd.notna(row.get("vehicle_id")) else None,
                    route_type=route_type,
                    route_short_name=route.get("route_short_name"),
                    stop_name=stop.get("name"),
                    stop_lat=stop.get("lat"),
                    stop_lon=stop.get("lon"),
                    observed_current_delay_seconds=observed,
                    major_delay_probability=probability,
                    predicted_major_delay=probability >= model.threshold,
                    threshold=model.threshold,
                    source_watermark=watermark,
                    prediction_generated_at=now,
                )
                search = (
                    " ".join(
                        str(row.get(key) or "")
                        for key in ("route_id", "stop_id", "trip_id", "vehicle_id")
                    )
                    + " "
                    + stop.get("name", "")
                    + " "
                    + route.get("route_short_name", "")
                    + " "
                    + route.get("route_long_name", "")
                )
                result.append(
                    (
                        PublicRow(*(getattr(item, field) for field in PublicRow._fields)),
                        search.casefold(),
                    )
                )
            delays = pd.to_numeric(frame.current_arrival_delay_seconds, errors="coerce").dropna()
            if not np.isfinite(delays).all() or time.monotonic() - started > REFRESH_BUDGET_SECONDS:
                raise DataAccessError("Current population budget exceeded")
            total = len(result)
            major = sum(item.predicted_major_delay for item, _ in result)
            route_groups = {}
            for item, _ in result:
                if item.route_id is None:
                    continue
                group = route_groups.setdefault(
                    item.route_id, {"count": 0, "major": 0, "types": set()}
                )
                group["count"] += 1
                group["major"] += int(item.predicted_major_delay)
                if item.route_type is not None:
                    group["types"].add(item.route_type)
            critical_routes = [
                RouteRisk(
                    route_id=key,
                    route_type=next(iter(value["types"])) if len(value["types"]) == 1 else None,
                    scored_count=value["count"],
                    major_delay_count=value["major"],
                    major_delay_rate=value["major"] / value["count"],
                )
                for key, value in route_groups.items()
            ]
            critical_routes.sort(
                key=lambda value: (
                    -value.major_delay_rate,
                    -value.major_delay_count,
                    value.route_id,
                )
            )
            summary = NetworkSummary(
                query_generated_at=now,
                source_watermark=watermark,
                source_age_seconds=(now - watermark).total_seconds(),
                critical_routes=critical_routes[:5],
                scored_count=total,
                route_count=int(frame.route_id.nunique()),
                observed_delay_count=len(delays),
                median_observed_delay_seconds=float(delays.median()) if len(delays) else None,
                p90_observed_delay_seconds=float(delays.quantile(0.9)) if len(delays) else None,
                major_delay_count=major,
                major_delay_rate=major / total if total else None,
                risk_status="complete_operational_model_population",
                observed_delay_distribution=dict(
                    early=int((delays < 0).sum()),
                    minor=int(((delays >= 0) & (delays < 120)).sum()),
                    moderate=int(((delays >= 120) & (delays < 300)).sum()),
                    major=int(((delays >= 300) & (delays < 600)).sum()),
                    critical=int((delays >= 600).sum()),
                ),
            )
            # Free features/probabilities before publishing the compact public cache.
            del frame, values, delays
            reclaim_unused_memory()
            # Network aggregate of this same build, from the full population.
            aggregate = network_aggregate(result, summary, {}, now)
            self._rows, self._summary = result, summary
            self._network_aggregate = aggregate
            self._expires = time.monotonic() + 300
            self._snapshot = (self._rows, self._summary, self._expires)
            self._retained_cache = None
            if self.store is not None:
                to_save = self._payload(result, summary, aggregate, model)
            log_memory("cache_ready")
            logger.info(
                "public_population_cache rows=%d routes=%d duration_ms=%d total_ms=%d",
                total,
                summary.route_count,
                round((time.perf_counter() - cache_started) * 1000),
                round((time.monotonic() - started) * 1000),
            )
            return self._snapshot
        except Exception:
            log_memory("failed")
            self._failed_until = time.monotonic() + FAILURE_COOLDOWN_SECONDS
            retained = self._fallback(cached)
            if retained is not None:
                return retained
            raise
        finally:
            self._refresh_started = None
            self._lock.release()
            # After the population lock is released: the write is bounded by the
            # store's statement budgets and never changes the response.
            if to_save is not None:
                self._save(*to_save)

    @staticmethod
    def _payload(result, summary, aggregate, model):
        identity = model_identity(model)
        try:
            top = heapq.nsmallest(
                MAX_ROWS,
                (entry[0] for entry in result),
                key=lambda row: (-row.major_delay_probability, row.observation_id),
            )
            payload = RetainedSnapshotPayload(
                payload_version=PAYLOAD_VERSION,
                build=RetainedBuild(
                    source_watermark=summary.source_watermark,
                    population_generated_at=summary.query_generated_at,
                    model_version=identity["model_version"],
                    feature_contract_hash=identity["feature_contract_hash"],
                    threshold=identity["threshold"],
                ),
                summary=summary,
                rows=[PublicPrediction.model_validate(row._asdict()) for row in top],
                network_aggregate=aggregate,
            )
        except Exception:
            logger.info("public_population_persist outcome=rejected_contract")
            return None
        return payload, identity

    def retry_after(self):
        """Whole seconds until a read can succeed without a new refresh, or None.

        Derived only from the existing cooldown and refresh budget: it never
        schedules work, and a None means the client should not be told to wait.
        """
        now = time.monotonic()
        if now < self._failed_until:
            return max(1, min(FAILURE_COOLDOWN_SECONDS, math.ceil(self._failed_until - now)))
        started = self._refresh_started
        if started is not None and self._lock.locked():
            remaining = REFRESH_BUDGET_SECONDS - (now - started)
            return max(1, min(REFRESH_BUDGET_SECONDS, math.ceil(remaining)))
        return None

    def summary(self, cache_only=False, prefer=False):
        snapshot = self._ensure(cache_only, prefer=prefer)
        summary = snapshot[1]
        return summary.model_copy(
            update={
                **self._metadata(snapshot),
                "source_age_seconds": (
                    datetime.now(timezone.utc) - summary.source_watermark
                ).total_seconds()
                if summary.source_watermark
                else None,
            }
        )

    @staticmethod
    def _check(query, rows):
        if query.from_at or query.to_at:
            raise ValueError("Time filters belong to history")
        if (
            query.mode != "all"
            and rows
            and not any(item.route_type is not None for item, _ in rows)
        ):
            raise DataAccessError("Route mode metadata unavailable")

    def aggregate(self, query, cache_only=False, prefer=False):
        # A retained snapshot answers only the unfiltered aggregate: never prefer it
        # for a filtered query (that would turn a normal read into a 503).
        prefer = prefer and query.model_dump() == type(query)().model_dump()
        snapshot = self._ensure(cache_only, prefer=prefer)
        if isinstance(snapshot, RetainedSnapshot):
            # Only the unfiltered network aggregate of the same build, as computed
            # from its full population; filtered aggregates stay unavailable.
            if snapshot.aggregate is None or query.model_dump() != type(query)().model_dump():
                raise DataAccessError("Retained aggregates unavailable")
            return snapshot.aggregate.model_copy(update=self._metadata(snapshot))
        rows, summary, _ = snapshot
        self._check(query, rows)
        return compute_aggregate(
            rows,
            summary,
            row_matcher(query),
            self._metadata(snapshot),
            datetime.now(timezone.utc),
        )

    def page(self, query, cache_only=False, prefer=False):
        prefer = prefer and query.model_dump() == PageQuery().model_dump()
        snapshot = self._ensure(cache_only, prefer=prefer)
        if isinstance(snapshot, RetainedSnapshot):
            if query.model_dump() != PageQuery().model_dump():
                raise DataAccessError("Retained snapshot supports only the default first page")
            summary = snapshot.summary
            return page_response(
                query,
                total=summary.scored_count,
                items=[PublicPrediction.model_validate(row._asdict()) for row in snapshot.rows],
                coverage="current_scoring_population",
                watermark=summary.source_watermark,
                now=datetime.now(timezone.utc),
                generated=summary.query_generated_at,
                source_route_count=summary.route_count,
            ).model_copy(
                update={
                    **self._metadata(snapshot),
                    "population_summary": summary.model_copy(
                        update=self._metadata(snapshot)
                    ).model_dump(mode="json"),
                }
            )
        rows, summary, _ = snapshot
        self._check(query, rows)
        matches = row_matcher(query)

        selected = [item for entry in rows if matches(entry) for item in [entry[0]]]
        keys = {
            "risk_desc": lambda item: (-item.major_delay_probability, item.observation_id),
            "delay_desc": lambda item: (
                item.observed_current_delay_seconds is None,
                -(item.observed_current_delay_seconds or 0),
                item.observation_id,
            ),
            "route_asc": lambda item: (item.route_id or "", item.observation_id),
            "time_desc": lambda item: (-item.source_watermark.timestamp(), item.observation_id),
        }
        selected.sort(key=keys[query.sort])
        start = (query.page - 1) * query.page_size
        return page_response(
            query,
            total=len(selected),
            items=[
                PublicPrediction.model_validate(item._asdict())
                for item in selected[start : start + query.page_size]
            ],
            coverage="current_scoring_population",
            watermark=summary.source_watermark,
            now=datetime.now(timezone.utc),
            generated=summary.query_generated_at,
            source_route_count=summary.route_count,
        ).model_copy(
            update={
                **self._metadata(snapshot),
                "population_summary": summary.model_copy(
                    update=self._metadata(snapshot)
                ).model_dump(mode="json"),
            }
        )
