"""Build, transport and order-check the persistent Gold observed-history snapshot.

Offline and warehouse-free: the producer (a Databricks job task) extracts the Gold rows with
the job's own compute; this module only validates and projects them by reusing
HistoricalAnalytics through a frozen repository, so validation is not duplicated.
"""

import base64
import binascii
import gzip
import hashlib
import hmac
import json
import zlib
from datetime import date, datetime, timezone

import pandas as pd

from app.contracts.analytics import AnalyticsQuery
from app.contracts.gold_snapshot import (
    DIGITS,
    KIND,
    SCHEMA_VERSION,
    SHA256,
    SOURCE_TABLE,
    TEMPORAL_COLUMNS,
    VIEWS,
    Attribution,
    GoldSnapshot,
    SnapshotError,
    TemporalSource,
    canonical_bytes,
    checksum_line,
    verify_snapshot_bytes,
)
from app.data.gold_repository import PREFIX, TABLES
from app.services.historical_analytics import HistoricalAnalytics

PAYLOAD_VERSION = 1
DISPATCH_CHAR_BUDGET = 60_000  # prudent margin under GitHub's 65,535-character input limit
MAX_DECOMPRESSED = 2_000_000
CAPACITY_WARNING = 45_000  # chars of dispatch inputs: early warning
CAPACITY_CRITICAL = 54_000  # chars: act before the 60,000 ceiling
ROW_CAPS = {"overview": 1, "routes": 20, "stops": 20, "temporal": 1488}
COMMON = (
    "total",
    "known",
    "missing",
    "major",
    "mean_seconds",
    "median_seconds",
    "p90_seconds",
    "first_feed",
    "last_feed",
    "ops_release_id",
    "ops_source_version",
    "ops_metric_definition",
)
COLUMNS = {
    "overview": ("key", *COMMON),
    "routes": ("key", "name", *COMMON),
    "stops": ("key", "name", *COMMON),
    "temporal": TEMPORAL_COLUMNS,
}
MANIFEST_KEYS = (
    "refresh_id",
    "refresh_timestamp",
    "gold_versions_json",
    "quality_status",
    "dashboard_ready",
    "ops_status",
    "ops_source_table",
    "ops_source_version",
    "ops_scoring_version",
    "ops_latest_feed_timestamp",
    "ops_observation_count",
)
ATTRIBUTION = Attribution(
    source="Roma Servizi per la Mobilità, GTFS Realtime: aggregated by RMI via Databricks Gold",
    licence_note="Reuse conditions: see THIRD_PARTY_NOTICES.md",
)


def _no_constant(name):
    raise ValueError(f"Non-finite constant {name}")


def capacity_level(chars: int) -> str:
    """OK | WARNING (>=45,000) | CRITICAL (>=54,000) | OVER_BUDGET (>60,000)."""
    if chars > DISPATCH_CHAR_BUDGET:
        return "OVER_BUDGET"
    if chars >= CAPACITY_CRITICAL:
        return "CRITICAL"
    if chars >= CAPACITY_WARNING:
        return "WARNING"
    return "OK"


def capacity_report(payload_b64: str, payload_sha256: str, source_run_id: str) -> dict:
    chars = (
        len("payload")
        + len(payload_b64 or "")
        + len("payload_sha256")
        + len(payload_sha256 or "")
        + len("source_run_id")
        + len(source_run_id or "")
    )
    return {"capacity_chars": chars, "capacity_level": capacity_level(chars)}


# ---- transport -------------------------------------------------------------------------


def encode_payload(payload: dict, source_run_id: str) -> dict:
    """Compress and check the whole workflow_dispatch input set against the budget."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    packed = gzip.compress(raw, 9, mtime=0)
    inputs = {
        "payload": base64.b64encode(packed).decode("ascii"),
        "payload_sha256": hashlib.sha256(packed).hexdigest(),
        "source_run_id": str(source_run_id),
    }
    if sum(len(k) + len(v) for k, v in inputs.items()) > DISPATCH_CHAR_BUDGET:
        raise SnapshotError(
            "PAYLOAD_TOO_LARGE", "inline transport budget exceeded; no data altered"
        )
    return inputs


def decode_payload(payload_b64: str, payload_sha256: str) -> dict:
    if not isinstance(payload_b64, str) or len(payload_b64) > DISPATCH_CHAR_BUDGET:
        raise SnapshotError("PAYLOAD_TOO_LARGE")
    if not SHA256.fullmatch(payload_sha256 or ""):
        raise SnapshotError("CHECKSUM_INVALID")
    try:
        packed = base64.b64decode(payload_b64, validate=True)
    except (binascii.Error, ValueError):
        raise SnapshotError("PAYLOAD_INVALID", "not base64") from None
    if not hmac.compare_digest(hashlib.sha256(packed).hexdigest(), payload_sha256):
        raise SnapshotError("CHECKSUM_MISMATCH")
    inflater = zlib.decompressobj(wbits=31)
    try:
        raw = inflater.decompress(packed, MAX_DECOMPRESSED + 1)
    except zlib.error:
        raise SnapshotError("PAYLOAD_INVALID", "not gzip") from None
    if len(raw) > MAX_DECOMPRESSED or inflater.unconsumed_tail:
        raise SnapshotError("DECOMPRESSION_LIMIT")
    if not inflater.eof or inflater.unused_data:
        raise SnapshotError("PAYLOAD_INVALID", "truncated or trailing data")
    try:
        payload = json.loads(raw.decode("utf-8"), parse_constant=_no_constant)
    except (ValueError, UnicodeDecodeError):
        raise SnapshotError("PAYLOAD_INVALID", "not JSON") from None
    validate_payload_shape(payload)
    return payload


def validate_payload_shape(payload) -> None:
    def bad(message):
        raise SnapshotError("PAYLOAD_INVALID", message)

    if not isinstance(payload, dict) or set(payload) != {
        "payload_version",
        "producer",
        "manifest",
        "tables",
    }:
        bad("top-level keys")
    if payload["payload_version"] != PAYLOAD_VERSION or type(payload["payload_version"]) is not int:
        bad("payload_version")
    producer = payload["producer"]
    if not isinstance(producer, dict) or set(producer) != {"job_run_id", "generated_at"}:
        bad("producer")
    if not isinstance(producer["job_run_id"], str) or not DIGITS.fullmatch(producer["job_run_id"]):
        bad("job_run_id")
    if not isinstance(payload["manifest"], dict) or set(payload["manifest"]) != set(MANIFEST_KEYS):
        bad("manifest keys")
    tables = payload["tables"]
    if not isinstance(tables, dict) or set(tables) != set(VIEWS):
        bad("tables")
    for view, table in tables.items():
        if not isinstance(table, dict) or set(table) != {"version", "columns", "rows"}:
            bad(f"table {view}")
        if type(table["version"]) is not int or table["version"] < 0:
            bad(f"version {view}")
        if tuple(table["columns"] or ()) != COLUMNS[view]:
            bad(f"columns {view}")
        rows = table["rows"]
        if not isinstance(rows, list) or len(rows) > ROW_CAPS[view]:
            bad(f"rows {view}")
        if any(not isinstance(r, list) or len(r) != len(COLUMNS[view]) for r in rows):
            bad(f"row shape {view}")


# ---- frozen repository (replaces warehouse reads) ---------------------------------------


class FrozenGoldRepository:
    """Serves the manifest and the pre-extracted rows with the GoldRepository interface."""

    def __init__(self, payload: dict):
        self.payload = payload

    def manifest(self):
        return dict(self.payload["manifest"])

    def read(self, view, version, release_id, source_version, start=None, end=None):
        table = self.payload["tables"][view]
        manifest = self.payload["manifest"]
        if (
            version != table["version"]
            or release_id != manifest["refresh_id"]
            or source_version != int(manifest["ops_source_version"])
        ):
            raise ValueError("Frozen rows are not the pinned Gold release")
        frame = pd.DataFrame(table["rows"], columns=list(table["columns"]))
        if view == "temporal":
            frame["service_date"] = frame["service_date"].map(date.fromisoformat)
            frame = frame[(frame["service_date"] >= start) & (frame["service_date"] <= end)]
        return frame.reset_index(drop=True)


# ---- build -----------------------------------------------------------------------------


def _classify(error: Exception) -> SnapshotError:
    text = str(error)
    if "not validated" in text:
        return SnapshotError(
            "GATE_NOT_PASSED", "Gold manifest gate is not PASSED/YES/PINNED_INPUT_ALIGNED"
        )
    if any(k in text for k in ("Mixed Gold release", "pinned Gold release", "manifest")):
        return SnapshotError("MANIFEST_MISMATCH", "rows do not belong to the manifest release")
    return SnapshotError("CONTRACT_INVALID", "aggregates violate the Gold contract")


def build_snapshot(
    payload: dict, payload_sha256: str, *, now: datetime | None = None
) -> GoldSnapshot:
    validate_payload_shape(payload)
    repository = FrozenGoldRepository(payload)
    generated = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    views = {}
    try:
        for name in VIEWS:  # one engine per view: no cross-view failure backoff
            query = AnalyticsQuery.model_validate({"view": name})
            views[name] = HistoricalAnalytics(repository).get(query)
        rows = payload["tables"]["temporal"]["rows"]
        dates = sorted({date.fromisoformat(r[1]) for r in rows})
        if dates:
            full = AnalyticsQuery.model_validate(
                {"view": "temporal", "from": dates[0].isoformat(), "to": dates[-1].isoformat()}
            )
            HistoricalAnalytics(repository).get(full)  # validates the whole original-grain window
    except SnapshotError:
        raise
    except Exception as error:
        raise _classify(error) from None
    manifest = payload["manifest"]
    first = views["overview"]
    versions = json.loads(manifest["gold_versions_json"])
    needed = {PREFIX + t for t in TABLES.values()}
    return GoldSnapshot(
        schema_version=SCHEMA_VERSION,
        kind=KIND,
        refresh_id=manifest["refresh_id"],
        refreshed_at=first.refreshed_at,
        source_watermark=first.source_watermark,
        source_table=SOURCE_TABLE,
        source_version=first.source_version,
        scoring_version=first.scoring_version,
        gold_versions={k: v for k, v in sorted(versions.items()) if k in needed},
        quality_status=manifest["quality_status"],
        dashboard_ready=manifest["dashboard_ready"],
        ops_status=manifest["ops_status"],
        generated_at=generated,
        producer_job_run_id=payload["producer"]["job_run_id"],
        payload_sha256=payload_sha256,
        attribution=ATTRIBUTION,
        views={k: v.model_copy(update={"query_generated_at": generated}) for k, v in views.items()},
        temporal_source=TemporalSource(
            period_from=dates[0] if dates else None,
            period_to=dates[-1] if dates else None,
            columns=list(TEMPORAL_COLUMNS),
            rows=rows,
        ),
    )


def serialize(snapshot: GoldSnapshot) -> tuple[bytes, str]:
    data = canonical_bytes(snapshot)
    digest = hashlib.sha256(data).hexdigest()
    verify_snapshot_bytes(data, checksum_line(digest))  # round-trip before anything is published
    return data, digest


def _source_version(release):
    """(source_table, source_version) when known; legacy floors without it yield None."""
    table = getattr(release, "source_table", None)
    version = getattr(release, "source_version", None)
    if (
        table is None
        or version is None
        or isinstance(version, bool)
        or not isinstance(version, int)
    ):
        return None
    return table, version


def ordering_pairs(new, reference) -> list[tuple]:
    """Comparable (new, reference) values. source_version is compared only within the same
    source table (same Delta sequence) and only when both sides record it: never invented."""
    pairs = [
        (new.refreshed_at, reference.refreshed_at),
        (new.source_watermark, reference.source_watermark),
    ]
    a, b = _source_version(new), _source_version(reference)
    if a is not None and b is not None and a[0] == b[0]:
        pairs.append((a[1], b[1]))
    return pairs


def is_strictly_ahead(new, reference) -> bool:
    """No regression on any comparable field AND strict advance on at least one."""
    pairs = ordering_pairs(new, reference)
    return all(n >= r for n, r in pairs) and any(n > r for n, r in pairs)


def compare_order(new: GoldSnapshot, current) -> str:
    """NEWER | SAME | NOT_NEWER. Only a strictly forward-consistent release is NEWER.

    Two different releases with identical ordering values are NOT_NEWER (never both NEWER),
    and a regression on any comparable field is NOT_NEWER even if another field advances.
    """
    if current is None:
        return "NEWER"
    if new.refresh_id == current.refresh_id:
        return "SAME"
    return "NEWER" if is_strictly_ahead(new, current) else "NOT_NEWER"


def future_timestamps(release, now: datetime) -> bool:
    """True when the release claims a refresh or a feed watermark after the reference clock."""
    reference = now.astimezone(timezone.utc)
    return release.refreshed_at > reference or release.source_watermark > reference
