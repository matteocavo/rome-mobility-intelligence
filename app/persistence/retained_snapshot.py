"""PostgreSQL store for the last valid public retained snapshot (M3-3 part B).

Write-through on organic builds only; read only on the error, cooldown, concurrent-refresh
and cache-only paths. Never raises into serving: every failure degrades to "no persisted
snapshot". The strictly increasing source watermark is enforced by the database statement
itself; the in-process watermark only avoids needless connections.
"""

import hashlib
import json
import logging
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from threading import Lock

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from app.contracts.operational_ml import HASH
from app.contracts.retained_snapshot import (
    MAX_PAYLOAD_BYTES,
    MAX_ROWS,
    PAYLOAD_VERSION,
    RetainedSnapshotPayload,
)
from app.persistence.database import DatabaseUnavailable
from app.persistence.models import public_current_snapshot as table

logger = logging.getLogger(__name__)

# Statement budgets (approved): they bound each SQL statement server-side. They are not
# the end-to-end latency, which also includes pool wait, connection and commit and is
# bounded by the engine's existing pool_timeout and connect_timeout.
READ_STATEMENT_MS = 1000
WRITE_STATEMENT_MS = 1500
LOCK_TIMEOUT_MS = 500
# A failed, absent or invalid read may be tried again on a later organic access, never
# sooner than this (no polling, no immediate retry).
RELOAD_INTERVAL_SECONDS = 30
MAX_SOURCE_AGE_SECONDS = 86400
CLOCK_SKEW_SECONDS = 300


class InvalidSnapshot(ValueError):
    """Stored snapshot rejected; the reason is a fixed label."""


def canonical(payload: RetainedSnapshotPayload) -> str:
    return json.dumps(
        payload.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def digest(serialized: str) -> str:
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _reject_constant(value):
    raise InvalidSnapshot("non_finite_number")


def check_payload(payload: RetainedSnapshotPayload, identity: dict, now: datetime):
    """Same-build coherence, model identity and the unchanged 24 h window."""
    build, summary, aggregate = payload.build, payload.summary, payload.network_aggregate
    watermark, generated = build.source_watermark, build.population_generated_at
    if (
        build.model_version != identity.get("model_version")
        or build.feature_contract_hash != HASH
        or build.feature_contract_hash != identity.get("feature_contract_hash")
        or build.threshold != identity.get("threshold")
    ):
        raise InvalidSnapshot("model_identity")
    if summary.status != "ok" or summary.snapshot_state != "available":
        raise InvalidSnapshot("summary_state")
    if summary.source_watermark != watermark or summary.query_generated_at != generated:
        raise InvalidSnapshot("summary_build")
    if (
        aggregate.coverage != "current_scoring_population"
        or aggregate.snapshot_state != "available"
        or aggregate.source_watermark != watermark
        or aggregate.query_generated_at != generated
        or aggregate.total != summary.scored_count
        or aggregate.major_count != summary.major_delay_count
    ):
        raise InvalidSnapshot("aggregate_build")
    rows = payload.rows
    if len(rows) != min(MAX_ROWS, summary.scored_count) or len(
        {row.observation_id for row in rows}
    ) != len(rows):
        raise InvalidSnapshot("rows_shape")
    order = [(-row.major_delay_probability, row.observation_id) for row in rows]
    if order != sorted(order):
        raise InvalidSnapshot("rows_order")
    for row in rows:
        if (
            row.source_watermark != watermark
            or row.prediction_generated_at != generated
            or row.threshold != build.threshold
            or row.predicted_major_delay != (row.major_delay_probability >= build.threshold)
        ):
            raise InvalidSnapshot("rows_build")
    age = (now - watermark).total_seconds()
    if not 0 <= age <= MAX_SOURCE_AGE_SECONDS:
        raise InvalidSnapshot("outside_window")


class RetainedSnapshotStore:
    def __init__(self, database, *, clock=time.monotonic, wall=None):
        self.database, self.clock = database, clock
        self.wall = wall or (lambda: datetime.now(timezone.utc))
        self._lock = Lock()  # at most one snapshot operation per process
        self._loaded = None
        self._next_load = 0.0
        self._last_watermark = None
        self.stats = Counter()

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.database, "configured", False))

    def _log(self, operation, outcome, started, budget_ms):
        logger.info(
            "public_snapshot_store operation=%s outcome=%s statement_budget_ms=%d duration_ms=%d",
            operation,
            outcome,
            budget_ms,
            round((time.perf_counter() - started) * 1000),
        )

    def load(self, identity: dict):
        """Validated payload or None. Never raises."""
        if not self.enabled:
            return None
        loaded = self._loaded
        if loaded is not None:
            try:
                check_payload(loaded, identity, self.wall())
                return loaded
            except InvalidSnapshot:
                self._loaded = None
        if self.clock() < self._next_load or not self._lock.acquire(blocking=False):
            return None
        started, outcome = time.perf_counter(), "failed"
        try:
            self._next_load = self.clock() + RELOAD_INTERVAL_SECONDS
            self.stats["load_attempts"] += 1
            with self.database.session() as session:
                session.execute(text(f"SET LOCAL statement_timeout = '{READ_STATEMENT_MS}ms'"))
                session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT_MS}ms'"))
                row = session.execute(select(table).where(table.c.slot == 1)).mappings().first()
            if row is None:
                outcome = "absent"
                self.stats["loads_absent"] += 1
                return None
            payload = self.verify(row, identity)
            self._loaded = payload
            self._remember(payload.build.source_watermark)
            outcome = "found"
            self.stats["loads_found"] += 1
            return payload
        except InvalidSnapshot as error:
            outcome = f"invalid_{error}"
            self.stats["loads_invalid"] += 1
            return None
        except DatabaseUnavailable:
            outcome = "unavailable"
            self.stats["load_failures"] += 1
            return None
        except Exception:
            outcome = "failed"
            self.stats["load_failures"] += 1
            return None
        finally:
            self._lock.release()
            self._log("read", outcome, started, READ_STATEMENT_MS)

    def verify(self, row, identity: dict) -> RetainedSnapshotPayload:
        if row["payload_version"] != PAYLOAD_VERSION:
            raise InvalidSnapshot("version")
        serialized = row["payload"]
        if not isinstance(serialized, str) or len(serialized.encode("utf-8")) > MAX_PAYLOAD_BYTES:
            raise InvalidSnapshot("size")
        if digest(serialized) != row["content_sha256"]:
            raise InvalidSnapshot("digest")
        try:
            raw = json.loads(serialized, parse_constant=_reject_constant)
            payload = RetainedSnapshotPayload.model_validate(raw)
        except InvalidSnapshot:
            raise
        except Exception:
            raise InvalidSnapshot("contract") from None
        build = payload.build
        if (
            row["source_watermark"] != build.source_watermark
            or row["population_generated_at"] != build.population_generated_at
            or row["model_version"] != build.model_version
            or row["feature_contract_hash"] != build.feature_contract_hash
            or row["threshold"] != build.threshold
        ):
            raise InvalidSnapshot("header")
        check_payload(payload, identity, self.wall())
        return payload

    def _remember(self, watermark):
        if self._last_watermark is None or watermark > self._last_watermark:
            self._last_watermark = watermark

    def save(self, payload: RetainedSnapshotPayload, identity: dict) -> str:
        """Outcome label. Never raises. Database decides strict monotonicity."""
        if not self.enabled:
            return "disabled"
        watermark = payload.build.source_watermark
        now = self.wall()
        if watermark > now + timedelta(seconds=CLOCK_SKEW_SECONDS):
            self.stats["writes_rejected_future"] += 1
            return "rejected_future"
        try:
            check_payload(payload, identity, now)
        except InvalidSnapshot as error:
            self.stats["writes_rejected_invalid"] += 1
            return f"rejected_{error}"
        if self._last_watermark is not None and watermark <= self._last_watermark:
            self.stats["writes_skipped_not_newer"] += 1
            return "skipped_not_newer"
        if not self._lock.acquire(blocking=False):
            self.stats["writes_skipped_busy"] += 1
            return "skipped_busy"
        started, outcome = time.perf_counter(), "failed"
        try:
            serialized = canonical(payload)
            if len(serialized.encode("utf-8")) > MAX_PAYLOAD_BYTES:
                outcome = "rejected_size"
                self.stats["writes_rejected_invalid"] += 1
                return outcome
            self.stats["write_attempts"] += 1
            build = payload.build
            values = {
                "slot": 1,
                "payload_version": PAYLOAD_VERSION,
                "source_watermark": build.source_watermark,
                "population_generated_at": build.population_generated_at,
                "model_version": build.model_version,
                "feature_contract_hash": build.feature_contract_hash,
                "threshold": build.threshold,
                "content_sha256": digest(serialized),
                "payload": serialized,
            }
            statement = insert(table).values(**values)
            excluded = statement.excluded
            statement = statement.on_conflict_do_update(
                index_elements=[table.c.slot],
                set_={
                    **{name: excluded[name] for name in values if name != "slot"},
                    "stored_at": text("now()"),
                },
                where=excluded.source_watermark > table.c.source_watermark,
            ).returning(table.c.slot)
            with self.database.session() as session:
                session.execute(text(f"SET LOCAL statement_timeout = '{WRITE_STATEMENT_MS}ms'"))
                session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT_MS}ms'"))
                written = session.execute(statement).first() is not None
            if written:
                outcome = "written"
                self.stats["writes"] += 1
                self._loaded = payload
            else:
                outcome = "monotonic_conflict"
                self.stats["monotonic_conflicts"] += 1
            self._remember(watermark)
            return outcome
        except DatabaseUnavailable:
            outcome = "unavailable"
            self.stats["write_failures"] += 1
            return outcome
        except Exception:
            outcome = "failed"
            self.stats["write_failures"] += 1
            return outcome
        finally:
            self._lock.release()
            self._log("write", outcome, started, WRITE_STATEMENT_MS)
