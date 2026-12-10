"""M3-3 part B: persistent retained snapshot (write-through organic, D1-a reads).

Unit tests use no database. The PostgreSQL tests are opt-in (TEST_DATABASE_URL, loopback
only), run in a throwaway schema and use synthetic data only.
"""

import importlib.util
import json
import os
import random
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from pydantic import ValidationError
from sqlalchemy import inspect, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.contracts.operational_ml import HASH
from app.contracts.public import AggregateQuery, PageQuery
from app.contracts.retained_snapshot import RetainedSnapshotPayload
from app.core.config import Settings
from app.data.databricks_client import DataAccessError
from app.ml.fixtures import synthetic_frame
from app.persistence.database import Database, DatabaseTimeout, DatabaseUnavailable
from app.persistence.models import public_current_snapshot
from app.persistence.retained_snapshot import (
    RELOAD_INTERVAL_SECONDS,
    InvalidSnapshot,
    RetainedSnapshotStore,
    canonical,
    check_payload,
    digest,
)
from app.services.public_population import PublicPopulation, model_identity

MODEL_VERSION = "a" * 64


def make_model(version=MODEL_VERSION, threshold=0.35, rows=101):
    model = Mock(
        metadata=SimpleNamespace(synthetic=False, feature_contract_hash=HASH),
        threshold=threshold,
        model_version=version,
    )
    model.predict_proba.return_value = np.linspace(0, 0.99, rows)
    return model


def make_frame(rows=101, feed=None):
    frame = synthetic_frame(rows)
    feed = feed if feed is not None else int(datetime.now(timezone.utc).timestamp()) - 120
    frame["feed_timestamp"] = feed
    frame["target_next_stop_id"] = "target-stop"
    frame["route_id"] = ["557" if i % 2 else "85" for i in range(rows)]
    frame["vehicle_id"] = [f"fixture-vehicle-{i}" for i in range(rows)]
    return frame


GEOGRAPHY = SimpleNamespace(
    stops={"fixture-stop": {"name": "Piazza di Sant'Agnese · Città", "lat": 41.9, "lon": 12.5}}
)


def make_service(store, model=None, frame=None):
    repository = Mock()
    repository.population.return_value = frame if frame is not None else make_frame()
    model = model or make_model()
    return PublicPopulation(repository, lambda: model, GEOGRAPHY, store=store), repository, model


class RecordingStore:
    """In-memory stand-in: records saves, serves the last payload on load."""

    def __init__(self, payload=None):
        self.saved, self.loads, self.payload = [], 0, payload

    def save(self, payload, identity):
        self.saved.append((payload, identity))
        self.payload = payload
        return "written"

    def load(self, identity):
        self.loads += 1
        return self.payload


def built_payload():
    store = RecordingStore()
    service, _, model = make_service(store)
    service.summary()
    return store.saved[-1][0], model_identity(model)


# --- unit: producer and D1-a consumer -------------------------------------------------


def test_organic_build_writes_one_same_build_payload_after_lock_release():
    store = RecordingStore()
    service, repository, model = make_service(store)
    lock_states = []
    original = store.save
    store.save = lambda p, i: (lock_states.append(service._lock.locked()), original(p, i))[1]
    summary = service.summary()
    assert repository.population.call_count == 1 and len(store.saved) == 1
    assert lock_states == [False]  # written after the population lock is released
    payload, identity = store.saved[0]
    assert identity == model_identity(model)
    assert payload.build.source_watermark == summary.source_watermark
    assert payload.build.population_generated_at == summary.query_generated_at
    assert len(payload.rows) == 20 and payload.network_aggregate.total == 101
    # The network aggregate is the one served live, computed from the full population.
    live = service.aggregate(AggregateQuery())
    assert live.total == payload.network_aggregate.total
    assert live.major_count == payload.network_aggregate.major_count
    assert live.probability_bins == payload.network_aggregate.probability_bins
    check_payload(payload, identity, datetime.now(timezone.utc))
    assert store.loads == 0  # a successful build never reads the store


def test_restart_serves_persisted_snapshot_without_any_warehouse_query_cache_only():
    payload, _ = built_payload()
    service, repository, _ = make_service(RecordingStore(payload))
    summary = service.summary(cache_only=True)
    page = service.page(PageQuery(), cache_only=True)
    network = service.aggregate(AggregateQuery(), cache_only=True)
    assert repository.population.call_count == 0
    assert summary.snapshot_state == page.snapshot_state == network.snapshot_state == "retained"
    assert summary.source_watermark == payload.build.source_watermark
    assert summary.query_generated_at == payload.build.population_generated_at
    assert network.query_generated_at == payload.build.population_generated_at
    assert page.total == 101 and [i.observation_id for i in page.items] == [
        r.observation_id for r in payload.rows
    ]
    for params in ({"page": 2}, {"page_size": 50}, {"sort": "delay_desc"}, {"route": "557"}):
        with pytest.raises(DataAccessError):
            service.page(PageQuery(**params), cache_only=True)
    with pytest.raises(DataAccessError, match="aggregates unavailable"):
        service.aggregate(AggregateQuery(route="557"), cache_only=True)
    assert repository.population.call_count == 0


def test_failed_build_falls_back_to_persisted_snapshot_and_keeps_cooldown():
    payload, _ = built_payload()
    store = RecordingStore(payload)
    service, repository, _ = make_service(store)
    repository.population.side_effect = DataAccessError("warehouse")
    assert service.summary().snapshot_state == "retained"
    assert repository.population.call_count == 1
    assert service.retry_after() is not None  # cooldown unchanged
    assert service.summary().snapshot_state == "retained"  # in cooldown: no new query
    assert repository.population.call_count == 1 and store.saved == []


def test_concurrent_refresh_path_reads_persisted_snapshot():
    payload, _ = built_payload()
    service, repository, _ = make_service(RecordingStore(payload))
    assert service._lock.acquire(blocking=False)
    try:
        assert service.summary().snapshot_state == "retained"
    finally:
        service._lock.release()
    assert repository.population.call_count == 0


def test_organic_read_with_working_warehouse_does_not_read_the_store():
    payload, _ = built_payload()
    store = RecordingStore(payload)
    service, repository, _ = make_service(store)
    assert service.summary().snapshot_state == "available"
    assert store.loads == 0 and repository.population.call_count == 1


def test_no_store_and_store_errors_keep_todays_behaviour():
    service, repository, _ = make_service(None)
    with pytest.raises(DataAccessError):
        service.summary(cache_only=True)
    broken = Mock()
    broken.load.side_effect = RuntimeError("boom")
    broken.save.side_effect = RuntimeError("boom")
    service, repository, _ = make_service(broken)
    with pytest.raises(DataAccessError):
        service.summary(cache_only=True)
    assert service.summary().snapshot_state == "available"  # save failure is invisible


def test_model_without_identity_is_never_persisted():
    store = RecordingStore()
    model = make_model()
    del model.model_version
    model.model_version = None
    service, _, _ = make_service(store, model=model)
    service.summary()
    assert store.saved == []


# --- unit: validation ------------------------------------------------------------------


def _row(snapshot, /, **overrides):
    serialized = canonical(snapshot)
    build = snapshot.build
    row = {
        "payload_version": 1,
        "payload": serialized,
        "content_sha256": digest(serialized),
        "source_watermark": build.source_watermark,
        "population_generated_at": build.population_generated_at,
        "model_version": build.model_version,
        "feature_contract_hash": build.feature_contract_hash,
        "threshold": build.threshold,
    }
    row.update(overrides)
    return row


def _store():
    return RetainedSnapshotStore(SimpleNamespace(configured=True))


def test_verify_accepts_exact_bytes_and_rejects_every_tampering():
    payload, identity = built_payload()
    store = _store()
    assert store.verify(_row(payload), identity) == payload
    raw = json.loads(canonical(payload))
    cases = {
        "version": _row(payload, payload_version=2),
        "digest": _row(payload, content_sha256="0" * 64),
        "header": _row(payload, model_version="b" * 64),
    }
    extra = dict(raw, unexpected=1)
    text_extra = json.dumps(extra, sort_keys=True, separators=(",", ":"))
    cases["contract"] = _row(payload, payload=text_extra, content_sha256=digest(text_extra))
    nan = canonical(payload).replace(
        f'"average_probability":{raw["network_aggregate"]["average_probability"]}',
        '"average_probability":NaN',
    )
    cases["non_finite_number"] = _row(payload, payload=nan, content_sha256=digest(nan))
    big = canonical(payload) + " " * 262144
    cases["size"] = _row(payload, payload=big, content_sha256=digest(big))
    for reason, row in cases.items():
        with pytest.raises(InvalidSnapshot, match=reason):
            store.verify(row, identity)


@pytest.mark.parametrize("field", ["model_version", "feature_contract_hash", "threshold"])
def test_identity_mismatch_rejects(field):
    payload, identity = built_payload()
    other = dict(identity, **{field: 0.5 if field == "threshold" else "c" * 64})
    with pytest.raises(InvalidSnapshot, match="model_identity"):
        check_payload(payload, other, datetime.now(timezone.utc))


def test_mixed_builds_and_shape_are_rejected():
    payload, identity = built_payload()
    now = datetime.now(timezone.utc)
    later = payload.build.population_generated_at + timedelta(seconds=1)
    variants = {
        "summary_build": payload.model_copy(
            update={"summary": payload.summary.model_copy(update={"query_generated_at": later})}
        ),
        "aggregate_build": payload.model_copy(
            update={
                "network_aggregate": payload.network_aggregate.model_copy(update={"total": 100})
            }
        ),
        "rows_build": payload.model_copy(
            update={
                "rows": [payload.rows[0].model_copy(update={"prediction_generated_at": later})]
                + payload.rows[1:]
            }
        ),
        "rows_shape": payload.model_copy(update={"rows": payload.rows[:19]}),
        "rows_order": payload.model_copy(update={"rows": list(reversed(payload.rows))}),
    }
    for reason, variant in variants.items():
        with pytest.raises(InvalidSnapshot, match=reason):
            check_payload(variant, identity, now)
    with pytest.raises(ValidationError, match="at most 20"):
        RetainedSnapshotPayload.model_validate(
            dict(payload.model_dump(), rows=payload.model_dump()["rows"] + [{}])
        )


def test_24h_window_edges():
    payload, identity = built_payload()
    watermark = payload.build.source_watermark
    check_payload(payload, identity, watermark + timedelta(seconds=86400))
    with pytest.raises(InvalidSnapshot, match="outside_window"):
        check_payload(payload, identity, watermark + timedelta(seconds=86401))
    with pytest.raises(InvalidSnapshot, match="outside_window"):
        check_payload(payload, identity, watermark - timedelta(seconds=1))


def test_save_rejects_future_watermark_and_skips_not_newer_without_connecting():
    payload, identity = built_payload()
    database = SimpleNamespace(configured=True, session=Mock(side_effect=AssertionError))
    wall = payload.build.source_watermark - timedelta(seconds=301)
    store = RetainedSnapshotStore(database, wall=lambda: wall)
    assert store.save(payload, identity) == "rejected_future"
    store = RetainedSnapshotStore(database)
    store._last_watermark = payload.build.source_watermark
    assert store.save(payload, identity) == "skipped_not_newer"
    assert RetainedSnapshotStore(SimpleNamespace(configured=False)).save(payload, identity) == (
        "disabled"
    )


def test_unavailable_database_read_is_retried_only_after_interval():
    payload, identity = built_payload()
    clock = SimpleNamespace(now=1000.0)
    calls = []

    @contextmanager
    def session():
        calls.append(1)
        raise DatabaseUnavailable("down")
        yield

    store = RetainedSnapshotStore(
        SimpleNamespace(configured=True, session=session), clock=lambda: clock.now
    )
    assert store.load(identity) is None and store.stats["load_failures"] == 1
    assert store.load(identity) is None and len(calls) == 1  # no immediate retry
    clock.now += RELOAD_INTERVAL_SECONDS
    assert store.load(identity) is None and len(calls) == 2


# --- PostgreSQL (opt-in, loopback, synthetic data, throwaway schema) -------------------

requires_pg = pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL"), reason="Local PostgreSQL opt-in not set"
)


def _migration(name):
    path = Path(f"alembic/versions/{name}.py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def pg():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    dsn = os.environ["TEST_DATABASE_URL"]
    if make_url(dsn).host not in {"localhost", "127.0.0.1", "::1"}:
        pytest.fail("Integration tests require an explicitly configured loopback PostgreSQL")
    settings = Settings(_env_file=None, database_url=dsn, enable_prediction_persistence=True)
    database = Database(settings)
    original = database.engine
    schema = "rmi_test_" + uuid.uuid4().hex
    with original.begin() as connection:
        connection.execute(CreateSchema(schema))
    engine = original.execution_options(schema_translate_map={"public": schema})
    database._engine = engine
    database._factory = sessionmaker(engine, expire_on_commit=False)

    def migrate(direction, *names):
        with engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                for name in names:
                    getattr(_migration(name), direction)()

    migrate("upgrade", "0001_prediction_history", "0002_public_current_snapshot")
    try:
        yield SimpleNamespace(
            database=database, engine=engine, schema=schema, migrate=migrate, original=original
        )
    finally:
        with original.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))
        database.dispose()


def _stored(pg):
    with pg.database.session() as session:
        return session.execute(select(public_current_snapshot)).mappings().all()


@requires_pg
def test_pg_migration_downgrade_drops_only_the_snapshot_table(pg):
    with pg.engine.connect() as connection:
        tables = set(inspect(connection).get_table_names(schema=pg.schema))
    assert {"prediction_history", "public_current_snapshot"} <= tables
    pg.migrate("downgrade", "0002_public_current_snapshot")
    with pg.engine.connect() as connection:
        tables = set(inspect(connection).get_table_names(schema=pg.schema))
    assert "prediction_history" in tables and "public_current_snapshot" not in tables
    pg.migrate("upgrade", "0002_public_current_snapshot")


@requires_pg
def test_pg_restart_end_to_end_and_exact_digest_roundtrip(pg):
    store = RetainedSnapshotStore(pg.database)
    service, repository, model = make_service(store)
    service.summary()
    assert store.stats["writes"] == 1 and store.stats["write_attempts"] == 1
    (row,) = _stored(pg)
    assert row["content_sha256"] == digest(row["payload"])
    assert row["stored_at"] is not None and row["source_watermark"] != row["stored_at"]
    # Same feed rebuilt: the in-process gate avoids even opening a connection.
    service._expires = 0
    service.summary()
    assert store.stats["write_attempts"] == 1 and store.stats["writes_skipped_not_newer"] == 1
    # "Restart": new process objects, same database, warehouse unavailable.
    fresh_store = RetainedSnapshotStore(pg.database)
    fresh, fresh_repository, _ = make_service(fresh_store, model=model)
    summary = fresh.summary(cache_only=True)
    page = fresh.page(PageQuery(), cache_only=True)
    network = fresh.aggregate(AggregateQuery(), cache_only=True)
    assert fresh_repository.population.call_count == 0
    assert summary.snapshot_state == "retained" and page.total == 101
    assert network.total == 101 and network.source_watermark == summary.source_watermark
    assert fresh_store.stats["loads_found"] == 1
    assert fresh.page(PageQuery(), cache_only=True).items == page.items
    assert page.items[0].stop_name == "Piazza di Sant'Agnese · Città"


@requires_pg
def test_pg_payload_text_preserves_edge_numbers(pg):
    payload, identity = built_payload()
    rows = [r.model_copy() for r in payload.rows]
    rows[0] = rows[0].model_copy(update={"observed_current_delay_seconds": 0.1 + 0.2})
    rows[1] = rows[1].model_copy(update={"observed_current_delay_seconds": 1e-05})
    rows[2] = rows[2].model_copy(update={"stop_sequence": 2**53 - 1})
    payload = payload.model_copy(update={"rows": rows})
    store = RetainedSnapshotStore(pg.database)
    assert store.save(payload, identity) == "written"
    (row,) = _stored(pg)
    assert row["payload"] == canonical(payload)
    assert RetainedSnapshotStore(pg.database).verify(row, identity) == payload


@requires_pg
def test_pg_strictly_increasing_watermark_enforced_by_database(pg):
    payload, identity = built_payload()
    base = payload.build.source_watermark

    def shifted(seconds):
        when = base + timedelta(seconds=seconds)
        return payload.model_copy(
            update={
                "build": payload.build.model_copy(update={"source_watermark": when}),
                "summary": payload.summary.model_copy(update={"source_watermark": when}),
                "network_aggregate": payload.network_aggregate.model_copy(
                    update={"source_watermark": when}
                ),
                "rows": [r.model_copy(update={"source_watermark": when}) for r in payload.rows],
            }
        )

    assert RetainedSnapshotStore(pg.database).save(shifted(-10), identity) == "written"
    # Separate stores: no in-process gate, the database alone decides.
    assert RetainedSnapshotStore(pg.database).save(shifted(-20), identity) == ("monotonic_conflict")
    assert RetainedSnapshotStore(pg.database).save(shifted(-10), identity) == ("monotonic_conflict")
    # Same feed, other model identity: never a lateral overwrite.
    other = dict(identity, model_version="b" * 64)
    lateral = shifted(-10)
    lateral = lateral.model_copy(
        update={"build": lateral.build.model_copy(update={"model_version": "b" * 64})}
    )
    assert RetainedSnapshotStore(pg.database).save(lateral, other) == "monotonic_conflict"
    assert _stored(pg)[0]["model_version"] == identity["model_version"]
    # The stored snapshot is then rejected for the new identity (fail-closed).
    assert RetainedSnapshotStore(pg.database).load(other) is None
    assert RetainedSnapshotStore(pg.database).save(shifted(0), identity) == "written"

    offsets = list(range(-60, 0, 5))
    random.Random(7).shuffle(offsets)
    pg_reset = text(f'TRUNCATE "{pg.schema}".public_current_snapshot')
    with pg.original.begin() as connection:
        connection.execute(pg_reset)
    barrier = threading.Barrier(len(offsets))

    def write(offset):
        barrier.wait()
        return RetainedSnapshotStore(pg.database).save(shifted(offset), identity)

    with ThreadPoolExecutor(max_workers=len(offsets)) as pool:
        outcomes = list(pool.map(write, offsets))
    assert set(outcomes) <= {"written", "monotonic_conflict", "unavailable"}
    rows = _stored(pg)
    assert len(rows) == 1
    winners = [o for o, out in zip(offsets, outcomes, strict=True) if out == "written"]
    assert rows[0]["source_watermark"] == base + timedelta(seconds=max(winners))
    if "unavailable" not in outcomes:
        assert max(winners) == max(offsets)


@requires_pg
def test_pg_tampered_row_is_rejected_and_counted(pg):
    payload, identity = built_payload()
    RetainedSnapshotStore(pg.database).save(payload, identity)
    with pg.database.session() as session:
        session.execute(update(public_current_snapshot).values(payload=text("payload || ' '")))
    store = RetainedSnapshotStore(pg.database)
    assert store.load(identity) is None and store.stats["loads_invalid"] == 1


@requires_pg
def test_pg_lock_timeout_bounds_a_blocked_write(pg):
    payload, identity = built_payload()
    RetainedSnapshotStore(pg.database).save(payload, identity)
    newer = payload.build.source_watermark + timedelta(seconds=1)
    payload = payload.model_copy(
        update={
            "build": payload.build.model_copy(update={"source_watermark": newer}),
            "summary": payload.summary.model_copy(update={"source_watermark": newer}),
            "network_aggregate": payload.network_aggregate.model_copy(
                update={"source_watermark": newer}
            ),
            "rows": [r.model_copy(update={"source_watermark": newer}) for r in payload.rows],
        }
    )
    with pg.original.connect() as holder:
        transaction = holder.begin()
        holder.execute(
            text(f'SELECT 1 FROM "{pg.schema}".public_current_snapshot WHERE slot = 1 FOR UPDATE')
        )
        started = time.perf_counter()
        outcome = RetainedSnapshotStore(pg.database).save(payload, identity)
        elapsed = time.perf_counter() - started
        transaction.rollback()
    assert outcome == "unavailable" and elapsed < 1.5


@requires_pg
def test_pg_runtime_role_has_no_delete_or_ddl(pg):
    role = "rmi_rt_" + uuid.uuid4().hex[:12]
    table = f'"{pg.schema}".public_current_snapshot'
    with pg.original.begin() as connection:
        connection.execute(text(f"CREATE ROLE {role} NOLOGIN"))
        connection.execute(text(f'GRANT USAGE ON SCHEMA "{pg.schema}" TO {role}'))
        connection.execute(text(f"GRANT SELECT, INSERT, UPDATE ON {table} TO {role}"))
    try:
        for statement in (f"DELETE FROM {table}", f"DROP TABLE {table}"):
            with pg.original.connect() as connection:
                transaction = connection.begin()
                connection.execute(text(f"SET LOCAL ROLE {role}"))
                with pytest.raises(Exception, match="permission denied|must be owner"):
                    connection.execute(text(statement))
                transaction.rollback()
    finally:
        with pg.original.begin() as connection:
            connection.execute(text(f"REVOKE ALL ON {table} FROM {role}"))
            connection.execute(text(f'REVOKE ALL ON SCHEMA "{pg.schema}" FROM {role}'))
            connection.execute(text(f"DROP ROLE {role}"))


def test_database_timeout_is_a_database_unavailable():
    assert issubclass(DatabaseTimeout, DatabaseUnavailable)
