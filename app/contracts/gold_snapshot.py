"""Versioned contract of the persistent Gold observed-history snapshot (schema_version 1).

Historical Gold aggregates only: never operational scoring inputs and never the Neon
prediction archive. Validation is closed (extra fields are rejected) and fail-closed.
"""

import hashlib
import hmac
import json
import re
from datetime import date
from typing import Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

from app.contracts.analytics import AnalyticsResponse

SCHEMA_VERSION = 1
KIND = "gold_observed_history_snapshot"
SOURCE_TABLE = "rome_transport.silver.realtime_enriched_observations"
VIEWS = ("overview", "routes", "stops", "temporal")
MAX_SNAPSHOT_BYTES = 1_000_000
MAX_TEMPORAL_ROWS = 1488  # 31 service dates x 2 feed weekdays x 24 hours
SNAPSHOT_FILE = "observed.json"
CHECKSUM_FILE = "observed.json.sha256"
SHA256 = re.compile(r"[0-9a-f]{64}")
# Canonical checksum file, byte-for-byte the format the browser reader accepts:
# lowercase hex digest, two spaces, the file name, optional final LF (no CR, no extra tokens).
CHECKSUM_LINE = re.compile(r"([0-9a-f]{64})  observed\.json\n?")
DIGITS = re.compile(r"[0-9]{1,20}")
POSITIVE_RUN_ID = re.compile(r"(?!0+$)[0-9]{1,20}")  # the publisher refuses run id 0
# Wire format of every instant/date in observed.json, identical to the browser reader:
# ISO-8601 with "T", at most 6 fractional digits and an explicit offset (Z or +hh:mm).
INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})")
ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
TEMPORAL_COLUMNS = (
    "key",
    "service_date",
    "weekday",
    "hour",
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


class SnapshotError(Exception):
    """Stable machine code plus a short, secret-free message. Details belong in logs."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code, self.message = code, message


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Attribution(Closed):
    source: str = Field(max_length=256)
    licence_note: str = Field(max_length=256)


class TemporalSource(Closed):
    """Original-grain temporal rows (service date x feed weekday x hour).

    Kept so custom service-date ranges can be derived later without a new schema version.
    """

    period_from: date | None
    period_to: date | None
    columns: list[str]
    rows: list[list]

    @model_validator(mode="after")
    def shape(self):
        if tuple(self.columns) != TEMPORAL_COLUMNS:
            raise ValueError("Unexpected temporal columns")
        if len(self.rows) > MAX_TEMPORAL_ROWS or any(
            len(r) != len(self.columns) for r in self.rows
        ):
            raise ValueError("Invalid temporal rows")
        return self


class GoldSnapshot(Closed):
    schema_version: Literal[1]
    kind: Literal["gold_observed_history_snapshot"]
    refresh_id: str
    refreshed_at: AwareDatetime
    source_watermark: AwareDatetime
    source_table: Literal["rome_transport.silver.realtime_enriched_observations"]
    source_version: int = Field(ge=0, strict=True)
    scoring_version: int = Field(ge=0, strict=True)
    gold_versions: dict[str, int] = Field(max_length=16)
    quality_status: Literal["PASSED"]
    dashboard_ready: Literal["YES"]
    ops_status: Literal["PINNED_INPUT_ALIGNED"]
    generated_at: AwareDatetime
    producer_job_run_id: str
    payload_sha256: str
    attribution: Attribution
    views: dict[str, AnalyticsResponse]
    temporal_source: TemporalSource

    @model_validator(mode="after")
    def coherent(self):
        if not POSITIVE_RUN_ID.fullmatch(self.producer_job_run_id) or not SHA256.fullmatch(
            self.payload_sha256
        ):
            raise ValueError("Invalid provenance")
        if tuple(sorted(self.views)) != tuple(sorted(VIEWS)):
            raise ValueError("Exactly the four Gold views are required")
        for name, view in self.views.items():
            if (
                view.view != name
                or view.release_id != self.refresh_id
                or view.source_version != self.source_version
                or view.scoring_version != self.scoring_version
                or view.source_watermark != self.source_watermark
                or view.refreshed_at != self.refreshed_at
            ):
                raise ValueError("View provenance differs from snapshot provenance")
        if any(
            not k.startswith("rome_transport.gold.") or v < 0 for k, v in self.gold_versions.items()
        ):
            raise ValueError("Invalid Gold versions")
        # View semantics produced by HistoricalAnalytics, enforced here too so that a
        # self-consistent checksum cannot bless a structurally plausible but empty view.
        for name, view in self.views.items():
            if name == "temporal":
                if view.items or view.period_from is None or view.period_to is None:
                    raise ValueError("Temporal view carries buckets over a service-date period")
            elif view.daily or view.hourly or view.heatmap or view.period_from or view.period_to:
                raise ValueError("Non-temporal views carry neither buckets nor periods")
        if len(self.views["overview"].items) != 1:
            raise ValueError("Overview has exactly one network row")
        if (self.temporal_source.period_from is None) != (self.temporal_source.period_to is None):
            raise ValueError("Temporal source period must be complete or absent")
        return self


def parse_checksum(raw: bytes | None) -> str | None:
    """Strict UTF-8 decode of a checksum file; None when it cannot be decoded."""
    if raw is None:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def checksum_line(digest: str) -> str:
    return f"{digest}  {SNAPSHOT_FILE}\n"


def canonical_bytes(snapshot: GoldSnapshot) -> bytes:
    text = json.dumps(
        snapshot.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return (text + "\n").encode("utf-8")


def verify_snapshot_bytes(data: bytes, checksum_text: str) -> GoldSnapshot:
    """Bytes must match the published checksum exactly and satisfy the closed schema."""
    if len(data) > MAX_SNAPSHOT_BYTES:
        raise SnapshotError("SNAPSHOT_TOO_LARGE")
    line = CHECKSUM_LINE.fullmatch(checksum_text) if isinstance(checksum_text, str) else None
    if line is None:
        raise SnapshotError("CHECKSUM_INVALID")
    expected = line.group(1)
    if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), expected):
        raise SnapshotError("CHECKSUM_MISMATCH")
    try:
        raw = json.loads(data.decode("utf-8"), parse_constant=_reject_constant)
        _check_wire_format(raw)
        # strict JSON mode: no numbers for dates, no strings for integers (browser parity)
        return GoldSnapshot.model_validate_json(data, strict=True)
    except (ValueError, ValidationError, UnicodeDecodeError, TypeError, KeyError):
        raise SnapshotError("SNAPSHOT_INVALID") from None


def _check_wire_format(raw) -> None:
    """Exact string form of instants and dates (pydantic alone also accepts e.g. a space
    separator, lowercase designators, `+0100` or 7 fractional digits; the browser does not)."""

    def instant(value, nullable=False):
        if value is None and nullable:
            return
        if not isinstance(value, str) or not INSTANT.fullmatch(value):
            raise ValueError("instant format")

    def day(value):
        if value is not None and (not isinstance(value, str) or not ISO_DATE.fullmatch(value)):
            raise ValueError("date format")

    if not isinstance(raw, dict):
        raise ValueError("root")
    for name in ("refreshed_at", "source_watermark", "generated_at"):
        instant(raw.get(name))
    source = raw.get("temporal_source")
    if isinstance(source, dict):
        day(source.get("period_from"))
        day(source.get("period_to"))
    views = raw.get("views")
    for view in views.values() if isinstance(views, dict) else ():
        if not isinstance(view, dict):
            continue  # left to the schema
        for name in ("refreshed_at", "source_watermark", "query_generated_at"):
            instant(view.get(name))
        day(view.get("period_from"))
        day(view.get("period_to"))
        for item in view.get("items") or ():
            if isinstance(item, dict):
                instant(item.get("first_feed"), nullable=True)
                instant(item.get("last_feed"), nullable=True)
                day(item.get("service_date"))


def _reject_constant(name):
    raise ValueError(f"Non-finite constant {name}")
